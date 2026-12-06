"""Phase 22: the materialized view cache, its honesty stamp, and the prewarm.

Every heavy web view (``/trends``, ``/leaderboards``, ``/views/*``,
``/keywords``, the HF rankings, and the matching exports) recomputes bulk
trend windows from ``star_daily``/``snapshots`` on every click, which on a
36k-repo index costs 5–15 seconds per click. This module is the *one owner*
of that cache: it builds every cache key, does every get/put, and does every
clear. Routes never touch the ``view_cache`` table directly.

Design (documented per the Phase 22 brief):

- The cached **payload is the fully rendered response body** (the HTML page,
  or the serialized CSV/Markdown/JSON export). Rendering the Jinja template
  costs milliseconds; the 5–15 s is the trend-engine computation above it, so
  a cached render answers a repeat click in tens of milliseconds without a
  second serialization format to keep honest. Exports share the same table
  and the same key-building rules under the ``exports`` view class (they are
  separate routes with their own bodies), so the prewarm warms pages *and*
  their default exports from one list.
- The cache **key** is ``sha256(CACHE_SCHEMA_VERSION + view + canonical
  URL)``, where the canonical URL is the path plus the sorted query string
  minus ``refresh``. Bumping ``CACHE_SCHEMA_VERSION`` (on any ranking-math
  change) moves every key at once, so an upgrade never serves stale math.
- **Honesty:** a cached page carries a "Computed at <timestamp>" stamp,
  injected at serve time over the ``STAMP_PLACEHOLDER`` marker in
  ``base.html`` (so the stamp always reflects the entry being served, never
  the template render). A stale entry is never served: the entry's stored
  data fingerprint (repos / star-days / snapshots / HF rows) is checked on
  every hit, and a mismatch recomputes synchronously — data writes are rare
  compared with clicks, so the instant-repeat-click win is untouched.
- **Invalidation** is belt-and-braces: the fingerprint catches every write
  path automatically, and explicit clears at write points (crawl-run
  completion in ``crawler.py``, ``hf-snapshot`` writes in the CLI,
  watchlist/saved-search mutations in the web app) keep the table small,
  all funneled through :meth:`ViewCache.clear`.
- **Prewarm** (:func:`prewarm`) renders the hot set through the real
  FastAPI app (so the cache can never hold a page the route would not
  render), in a daemon thread that never blocks startup or a request. A
  crawl that finishes outside the server process (the CLI) also warms the
  cache table directly, because the table lives in the shared SQLite
  database — the next server request reads it from disk.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import html
from urllib.parse import quote
import json
import logging
import threading
from typing import Any, Callable

from fastapi import Request
from fastapi.responses import Response

logger = logging.getLogger(__name__)

# Collapses concurrent warmers (startup + a crawl finishing mid-warm).
_warming = False

# Bump on any ranking-math change so old entries can never be served as new.
CACHE_SCHEMA_VERSION = "22"

# Views are coarse route classes, one segment of the cache key. ``cache-clear
# --view`` accepts exactly these (refusal-with-valid-list).
VIEW_HOME = "home"
VIEW_TRENDS = "trends"
VIEW_LEADERBOARDS = "leaderboards"
VIEW_KEYWORDS = "keywords"
VIEW_VIEWS = "views"
VIEW_HF = "hf"
VIEW_EXPORTS = "exports"
CACHE_VIEWS: tuple[str, ...] = (
    VIEW_HOME,
    VIEW_TRENDS,
    VIEW_LEADERBOARDS,
    VIEW_KEYWORDS,
    VIEW_VIEWS,
    VIEW_HF,
    VIEW_EXPORTS,
)

# Served HTML carries this marker in the footer; the stamp replaces it at
# serve time. Pages the cache does not answer leave it as an empty comment.
STAMP_PLACEHOLDER = "<!-- view-cache-stamp -->"

# Cache-Control policies (Phase 22.4). HTML views are private with a short
# max-age so a browser can back-switch instantly; exports live a little
# longer. Nothing user- or token-influenced is cached, so nothing needs
# ``no-store`` beyond the non-200/non-cacheable default set in
# :func:`cached_view_response`.
CACHE_CONTROL_VIEWS = "private, max-age=30"
CACHE_CONTROL_EXPORTS = "private, max-age=300"


def _utc_now() -> str:
    return (
        datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    )


@dataclass(frozen=True)
class CacheEntry:
    """One cached rendered response."""

    payload: str
    content_type: str
    computed_at: str
    meta: dict[str, Any] = field(default_factory=dict)

    def etag(self) -> str:
        return strong_etag(self.payload)


def strong_etag(payload: str) -> str:
    """Strong validator: the sha256 of the exact response payload."""
    return '"' + hashlib.sha256(payload.encode("utf-8")).hexdigest() + '"'


def canonical_url(request: Request) -> str:
    """Path + sorted query string, minus ``refresh`` (it is not content).

    Keys and values are percent-encoded before joining, so two distinct URLs
    can never collide on one cache key: a keyword whose literal value
    contains ``&`` or ``=`` must not produce the canonical string of a
    different query.
    """
    params = [
        (quote(str(key), safe=""), quote(value, safe=""))
        for key, value in sorted(request.query_params.items())
        if key != "refresh"
    ]
    query = "&".join(f"{key}={value}" for key, value in params)
    return request.url.path + ("?" + query if query else "")


class ViewCache:
    """SQLite-backed cache of rendered views. The only writer of the table."""

    def __init__(self, database: Any):
        self.database = database

    def key(self, view: str, url: str) -> str:
        material = f"{CACHE_SCHEMA_VERSION}\n{view}\n{url}"
        return hashlib.sha256(material.encode("utf-8")).hexdigest()

    def get(self, view: str, url: str) -> CacheEntry | None:
        material = self.key(view, url)
        try:
            with self.database.connect() as conn:
                row = conn.execute(
                    "SELECT payload, content_type, computed_at, meta "
                    "FROM view_cache WHERE key=?",
                    (material,),
                ).fetchone()
        except Exception:  # noqa: BLE001 - a cache read must never fail a view
            logger.exception("view_cache read failed")
            return None
        if row is None:
            return None
        try:
            meta = json.loads(row["meta"] or "{}")
        except ValueError:
            meta = {}
        return CacheEntry(
            payload=row["payload"],
            content_type=row["content_type"],
            computed_at=row["computed_at"],
            meta=meta,
        )

    def put(
        self,
        view: str,
        url: str,
        payload: str,
        content_type: str,
        meta: dict[str, Any] | None = None,
    ) -> None:
        material = self.key(view, url)
        # The view class always travels in the meta: the key hashes the URL,
        # so ``cache-clear --view`` matches entries through the meta.
        stored_meta = {
            "view": view,
            "fingerprint": self.data_fingerprint(),
            **(meta or {}),
        }
        try:
            with self.database.connect() as conn:
                conn.execute(
                    "INSERT INTO view_cache(key, payload, content_type, computed_at, meta) "
                    "VALUES(?, ?, ?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET payload=excluded.payload, "
                    "content_type=excluded.content_type, computed_at=excluded.computed_at, "
                    "meta=excluded.meta",
                    (
                        material,
                        payload,
                        content_type,
                        _utc_now(),
                        json.dumps(stored_meta, sort_keys=True),
                    ),
                )
        except Exception:  # noqa: BLE001 - a cache write must never fail a view
            logger.exception("view_cache write failed")

    def clear(self, view: str | None = None) -> int:
        """Drop every entry, or one view class's entries. Returns rows removed."""
        # Keys hash the URL too, so a view class is matched through the
        # stored meta, not the key alone.
        try:
            with self.database.connect() as conn:
                if view is None:
                    cursor = conn.execute("DELETE FROM view_cache")
                else:
                    cursor = conn.execute(
                        "DELETE FROM view_cache WHERE json_extract(meta, '$.view')=?",
                        (view,),
                    )
                return max(cursor.rowcount, 0)
        except Exception:  # noqa: BLE001 - a failed clear must never fail a view
            logger.exception("view_cache clear failed")
            return 0

    def data_fingerprint(self) -> str:
        """A cheap O(1) fingerprint of the underlying data.

        The `data_version` counter is bumped by every Database write — repos,
        star days, snapshots, HF rows, whether an insert or an in-place
        update (a backfill, a same-day re-crawl) — so any write moves it.
        A read failure is reported as a version the caller cannot mistake
        for a match with any stored entry (treated as stale).
        """
        try:
            return f"v{self.database.data_version()}"
        except Exception:  # noqa: BLE001 - a failed check serves nothing stale
            logger.exception("view_cache fingerprint failed")
            return ""

    def data_updated_since(self, entry: CacheEntry) -> bool:
        """Did the underlying data change after this entry was computed?

        The entry's stored fingerprint is compared with the current write
        generation: any data write since the entry was cached — insert or
        in-place update — mismatches, and the entry is stale. A missing or
        failed fingerprint on either side is treated as stale (recompute),
        never as fresh.
        """
        stored = entry.meta.get("fingerprint")
        if not stored:
            return True
        current = self.data_fingerprint()
        if not current:
            return True
        return current != stored


def _body_text(response: Response) -> str:
    """The response body as text, whatever concrete type Starlette stored."""
    body = response.body
    if isinstance(body, memoryview):
        body = body.tobytes()
    if isinstance(body, bytes):
        return body.decode("utf-8")
    return str(body)


def stamp_html(entry: CacheEntry | None, *, url: str) -> str:
    """The honest stamp for a served page, or an empty comment when uncached."""
    if entry is None:
        return STAMP_PLACEHOLDER
    stamp = f"Computed at {entry.computed_at}"
    separator = "&" if "?" in url else "?"
    href = html.escape(f"{url}{separator}refresh=1", quote=True)
    return (
        f'<span class="cache-stamp" data-computed-at="{entry.computed_at}">'
        f'{stamp} · <a href="{href}" rel="nofollow">Refresh</a></span>'
    )


def _inject_stamp(body: str, stamp: str) -> str:
    """Stamp exactly the template's marker, never user content.

    The placeholder appears exactly once when the page is template-rendered.
    If it shows up more often (a repo description pasted the literal comment),
    the stamp is skipped entirely — stamping the wrong spot would put a
    refresh link mid-content.
    """
    if body.count(STAMP_PLACEHOLDER) == 1:
        return body.replace(STAMP_PLACEHOLDER, stamp)
    return body


def _etag_matches(header_value: str | None, etag: str) -> bool:
    if not header_value:
        return False
    if header_value.strip() == "*":
        return True
    for candidate in header_value.split(","):
        candidate = candidate.strip()
        if candidate.startswith("W/"):
            candidate = candidate[2:]
        if candidate == etag:
            return True
    return False


def cached_view_response(
    request: Request,
    database: Any,
    view: str,
    render: Callable[[], Response],
    *,
    cache_control: str = "private, max-age=30",
    cacheable: bool = True,
    stamp: bool = True,
) -> Response:
    """Read-through cache for one heavy view.

    ``render`` is the route's own compute-and-render closure; it is called
    only on a miss (or a ``?refresh=1`` bypass, which repopulates). Cache
    hits rebuild the response from the stored payload plus the route-owned
    headers persisted in the entry's meta. Every served response carries
    ``X-Cache: hit|miss|bypass``, a strong ETag, and the view's
    ``Cache-Control`` policy.
    """
    cache = ViewCache(database)
    url = canonical_url(request)
    refresh = request.query_params.get("refresh") == "1"
    entry = None if (refresh or not cacheable) else cache.get(view, url)
    if entry is not None and cacheable and not cache.data_updated_since(entry):
        body = entry.payload
        if stamp:
            body = _inject_stamp(body, stamp_html(entry, url=url))
        response = Response(
            content=body,
            status_code=200,
            media_type=entry.content_type,
            headers={"X-Cache": "hit", "Cache-Control": cache_control},
        )
        # Route-owned headers (Content-Disposition on the exports, say) travel
        # in the entry's meta, so a hit serves exactly what the miss served.
        for name, value in (entry.meta.get("headers") or {}).items():
            response.headers.setdefault(name, value)
        return _finalize(request, response)
    response = render()
    if response.status_code != 200 or not cacheable:
        response.headers["X-Cache"] = "bypass"
        if "cache-control" not in response.headers:
            response.headers["Cache-Control"] = "no-store"
        return _finalize(request, response)
    # Miss: store the rendered body, then serve the original response with
    # the stamp injected, so every route-specific header survives.
    payload = _body_text(response)
    persist = {
        name: value
        for name, value in response.headers.items()
        if name.lower()
        not in {"content-length", "x-cache", "cache-control", "etag", "date"}
    }
    entry = CacheEntry(
        payload=payload,
        content_type=response.headers.get("content-type", "text/html"),
        computed_at=_utc_now(),
        meta={"view": view, "url": url, "headers": persist},
    )
    cache.put(view, url, payload, entry.content_type, meta=entry.meta)
    if stamp:
        stamped = _inject_stamp(_body_text(response), stamp_html(entry, url=url))
        response.body = stamped.encode("utf-8")
        response.headers["content-length"] = str(len(response.body))
    response.headers["X-Cache"] = "bypass" if refresh else "miss"
    response.headers.setdefault("Cache-Control", cache_control)
    return _finalize(request, response)


def _finalize(request: Request, response: Response) -> Response:
    """Attach the strong ETag and answer ``If-None-Match`` with a 304."""
    body = (
        response.body.decode("utf-8")
        if isinstance(response.body, bytes)
        else str(response.body)
    )
    etag = strong_etag(body)
    response.headers["ETag"] = etag
    if _etag_matches(request.headers.get("if-none-match"), etag):
        not_modified = Response(status_code=304)
        not_modified.headers["ETag"] = etag
        if "cache-control" in response.headers:
            not_modified.headers["Cache-Control"] = response.headers["cache-control"]
        if "x-cache" in response.headers:
            not_modified.headers["X-Cache"] = response.headers["x-cache"]
        return not_modified
    return response


def prewarm_urls() -> list[str]:
    """The hot set: every predefined keyword's trends, every default view, and
    the default trends exports. Ordered so the pages a user opens first warm
    first."""
    from .keywords import KEYWORD_BY_SLUG

    urls = [
        "/trends",
        "/leaderboards",
        "/views/languages",
        "/views/compare",
        "/views/new",
        "/keywords",
        "/hf",
        "/hf/trends",
        "/hf/boards",
        "/apps/trends",
        "/apps/trends/series.json",
        "/",
        "/export.csv?trends=1",
        "/export.md?trends=1",
        "/export.json?trends=1",
    ]
    for slug in sorted(KEYWORD_BY_SLUG):
        for window in ("today", "7d", "30d"):
            urls.append(f"/trends?keyword={slug}&window={window}")
    return urls


def prewarm(
    settings: Any,
    database: Any,
    *,
    log: Callable[[str], None] | None = None,
) -> dict[str, int]:
    """Render the hot set through the real app so the cache is populated.

    Builds the app with ``start_prewarm=False`` (no nested warmers), serves
    itself with Starlette's TestClient, and counts hits/misses. Never raises:
    a failed warm leaves an empty cache, never a broken server. Concurrent
    warmers are collapsed: a module flag makes a second call a no-op while
    one is running, so a crawl finishing mid-startup cannot double the work.
    """
    global _warming
    if _warming:
        return {"skipped": 1}
    _warming = True
    counts = {"hit": 0, "miss": 0, "bypass": 0, "error": 0}
    try:
        from fastapi.testclient import TestClient

        from .web.app import create_app

        app = create_app(settings, db=database, start_prewarm=False)
        with TestClient(app) as client:
            for url in prewarm_urls():
                try:
                    response = client.get(url)
                    state = response.headers.get("x-cache", "error")
                    counts[state] = counts.get(state, 0) + 1
                    if log is not None and state == "miss":
                        log(f"prewarmed {url}")
                except Exception:  # noqa: BLE001 - one failed view must not stop the warm
                    counts["error"] += 1
                    logger.exception("prewarm failed for %s", url)
    except Exception:  # noqa: BLE001
        logger.exception("view prewarm failed")
        counts["error"] += 1
    finally:
        _warming = False
    return counts


def prewarm_in_background(
    settings: Any,
    database: Any,
    *,
    delay: float = 2.0,
    log: Callable[[str], None] | None = None,
) -> threading.Thread:
    """Start the warmer as a daemon thread; never blocks startup or a request."""

    def target() -> None:
        if delay:
            threading.Event().wait(delay)
        try:
            counts = prewarm(settings, database, log=log)
            logger.info("view prewarm finished: %s", counts)
        except Exception:  # noqa: BLE001 - failures are logged, never raised
            logger.exception("view prewarm thread failed")

    thread = threading.Thread(target=target, daemon=True, name="view-cache-prewarm")
    thread.start()
    return thread
