"""Standalone crawler backend admin panel (docs/backend-architecture.md).

A small FastAPI app bound to loopback only: live status (queue depths, worker
heartbeats, account leases and probes, run progress, throughput) plus CRUD for
crawler accounts and custom keywords, and an export trigger. It reuses
``github_tool.db`` for the accounts registry and the custom_keywords table and
``github_tool.github.GitHubClient`` for probes, and speaks to RabbitMQ's
management HTTP API and Redis directly — the admin panel only ever OBSERVES
the broker and the Redis coordination keys, so it needs no pika/producer code
and stays read-only toward the pipeline.

Run standalone with ``python -m backend.admin`` or through the dispatcher
``python -m backend admin`` (wired by backend/__main__.py, owned by the core
backend module).
"""

from __future__ import annotations

import os
import subprocess
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import redis as redis_lib
import uvicorn
from fastapi import FastAPI, Form, Request
from fastapi.responses import PlainTextResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from backend.keywords_ext import get_plan_keywords
from backend.config import BackendConfig, load
from github_tool.config import Settings
from github_tool.db import Database, UNSET
from github_tool.github import GitHubClient

TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"

# Queues the dashboard reports. The DL queues answer "is anything permanently
# failing?" at a glance; both are part of the contract's topology.
QUEUE_NAMES = ("crawl.plan", "crawl.pages")
DL_QUEUE_NAMES = ("crawl.plan.dl", "crawl.pages.dl")
# Redis key patterns (docs/backend-architecture.md store table). The admin
# panel scans them read-only; backend/store.py remains the single owner of the
# writer side.
WORKER_PREFIX = "worker:"
LEASE_PREFIX = "lease:account:"
ACCOUNT_PREFIX = "account:"
RUN_PREFIX = "run:"
STATS_HOURS_PREFIX = "stats:pages:"
EXPORT_REQUESTED_KEY = "export:requested"


# ----------------------------------------------------------------------
# Template helpers
# ----------------------------------------------------------------------

def _parse_iso(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


def _plural(count: int, unit: str) -> str:
    return f"{count} {unit}" if count == 1 else f"{count} {unit}s"


def _relative_time(value: Any) -> str:
    """Age of a stored ISO timestamp ("3 minutes ago") — same idea as the web
    app's ``relativetime`` filter, kept local so this app never imports the
    github_tool.web package."""
    parsed = _parse_iso(value)
    if parsed is None:
        return str(value or "")
    seconds = (datetime.now(timezone.utc) - parsed).total_seconds()
    if seconds < 0:  # clock skew or a future stamp: show the date, not a guess
        return str(value)[:10]
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{_plural(int(seconds // 60), 'minute')} ago"
    if seconds < 86_400:
        return f"{_plural(int(seconds // 3600), 'hour')} ago"
    if seconds < 7 * 86_400:
        return f"{_plural(int(seconds // 86_400), 'day')} ago"
    return str(value)[:10]


templates = Jinja2Templates(directory=str(TEMPLATE_DIR))
templates.env.filters["relativetime"] = _relative_time


# ----------------------------------------------------------------------
# Collection helpers (each returns data or raises; the dashboard guards them)
# ----------------------------------------------------------------------

def _redis_client(app: FastAPI) -> redis_lib.Redis | None:
    """The Redis connection, created lazily so a down Redis degrades to the
    offline banner instead of failing app startup or every request re-dialing
    a dead socket forever. Tests inject fakeredis via ``app.state.redis``."""
    if app.state.redis is not None:
        return app.state.redis
    if getattr(app.state, "_redis_lazy", None) is None:
        config: BackendConfig = app.state.config
        app.state._redis_lazy = redis_lib.Redis.from_url(
            config.redis_url, decode_responses=True
        )
    return app.state._redis_lazy


def _mgmt_client(app: FastAPI) -> httpx.Client:
    """The RabbitMQ management HTTP client (basic auth guest/guest overridable
    via CRAWLER_RABBIT_MGMT_USER / CRAWLER_RABBIT_MGMT_PASSWORD). Tests inject
    an httpx.Client with a MockTransport via ``app.state.mgmt_client``."""
    if app.state.mgmt_client is not None:
        return app.state.mgmt_client
    if getattr(app.state, "_mgmt_lazy", None) is None:
        config: BackendConfig = app.state.config
        app.state._mgmt_lazy = httpx.Client(
            base_url=config.rabbit_mgmt_url,
            auth=(app.state.mgmt_user, app.state.mgmt_password),
            timeout=3.0,
        )
    return app.state._mgmt_lazy


def _queue_depths(app: FastAPI) -> dict[str, int]:
    """Queue + dead-letter depths via the RabbitMQ management HTTP API.

    A 404 means the queue is not (yet) declared on this vhost; either way
    nothing is waiting on it, so it counts as 0 rather than an outage.
    """
    depths: dict[str, int] = {}
    for name in (*QUEUE_NAMES, *DL_QUEUE_NAMES):
        response = _mgmt_client(app).get(f"/api/queues/%2F/{name}")
        if response.status_code == 404:
            depths[name] = 0
        else:
            response.raise_for_status()
            depths[name] = int(response.json().get("messages") or 0)
    return depths


def _redis_scan(app: FastAPI, pattern: str) -> list[str]:
    client = _redis_client(app)
    if client is None:
        return []
    return sorted(key for key in client.scan_iter(match=pattern))


def _workers(app: FastAPI) -> list[dict[str, Any]]:
    client = _redis_client(app)
    if client is None:
        return []
    out: list[dict[str, Any]] = []
    for key in _redis_scan(app, f"{WORKER_PREFIX}*"):
        info = client.hgetall(key) or {}
        out.append(
            {
                "worker_id": key[len(WORKER_PREFIX):],
                "pid": info.get("pid", ""),
                "started_at": info.get("started_at", ""),
                "current": info.get("current", ""),
                "accounts": info.get("accounts", ""),
                "ttl": client.ttl(key),
            }
        )
    return out


def _account_state(app: FastAPI) -> list[dict[str, Any]]:
    """Accounts from the registry, enriched with lease + Redis probe mirror.

    The SQLite row is the source of truth (Redis is only coordination, per the
    contract); the mirror lets the panel show a probe made by another process
    (a worker's own rotation bookkeeping), and a Redis outage simply leaves the
    DB's last known values in place.
    """
    client = _redis_client(app)
    leases: dict[str, dict[str, Any]] = {}
    mirrors: dict[str, dict[str, str]] = {}
    if client is not None:
        try:
            for key in _redis_scan(app, f"{LEASE_PREFIX}*"):
                tail = key[len(LEASE_PREFIX):]
                leases[tail] = {
                    "worker_id": client.get(key) or "",
                    "ttl": client.ttl(key),
                }
            for key in _redis_scan(app, f"{ACCOUNT_PREFIX}*"):
                tail = key[len(ACCOUNT_PREFIX):]
                mirrors[tail] = client.hgetall(key) or {}
        except Exception:  # noqa: BLE001 - Redis down: the DB rows still render
            leases, mirrors = {}, {}
    rows: list[dict[str, Any]] = []
    for account in app.state.database.list_github_accounts():
        tail = account["token_tail"]
        mirror = mirrors.get(tail, {})
        lease = leases.get(tail)
        rows.append(
            {
                **account,
                "held_by": lease["worker_id"] if lease else None,
                "lease_ttl": lease["ttl"] if lease else None,
                "mirror_status": mirror.get("status") or None,
                "mirror_core_remaining": mirror.get("core_remaining") or None,
                "mirror_core_limit": mirror.get("core_limit") or None,
                "mirror_search_remaining": mirror.get("search_remaining") or None,
                "mirror_search_limit": mirror.get("search_limit") or None,
                "mirror_checked_at": mirror.get("checked_at") or None,
            }
        )
    return rows


def _runs(app: FastAPI) -> list[dict[str, Any]]:
    """Run progress: run:<id> hashes with their done/total page counters.

    The counters live in their own keys (run:<id>:pages_done / pages_total);
    the scan filters them out of the hash list by colon count, since run ids
    are hex without colons of their own.
    """
    client = _redis_client(app)
    if client is None:
        return []
    run_ids: list[str] = []
    for key in _redis_scan(app, f"{RUN_PREFIX}*"):
        rest = key[len(RUN_PREFIX):]
        if ":" not in rest:  # the hash itself, not one of its counters
            run_ids.append(rest)
    if not run_ids:
        return []
    pipe = client.pipeline()
    for run_id in run_ids:
        pipe.hgetall(f"{RUN_PREFIX}{run_id}")
        pipe.get(f"{RUN_PREFIX}{run_id}:pages_done")
        pipe.get(f"{RUN_PREFIX}{run_id}:pages_total")
    results = pipe.execute()
    out: list[dict[str, Any]] = []
    for index, run_id in enumerate(run_ids):
        info = results[index * 3] or {}
        done = results[index * 3 + 1]
        total = results[index * 3 + 2]
        out.append(
            {
                "run_id": run_id,
                "profile": info.get("profile", ""),
                "planned_cells": info.get("planned_cells", ""),
                "created_at": info.get("created_at", ""),
                # Done can transiently exceed total (worker counts before the
                # ack, producer may re-enqueue after a crash): clamp so the
                # dashboard never shows nonsense like 12/10.
                "pages_done": min(int(done or 0), int(total or 0)),
                "pages_total": int(total or 0),
                "active": bool(total) and int(done or 0) < int(total),
            }
        )
    return out


def _throughput(app: FastAPI) -> dict[str, Any]:
    """Lifetime counters plus the recent hourly pages series (chart data)."""
    client = _redis_client(app)
    if client is None:
        return {"repos_seen": 0, "repos_new": 0, "hours": []}
    keys = _redis_scan(app, f"{STATS_HOURS_PREFIX}*")
    pipe = client.pipeline()
    for key in keys:
        pipe.get(key)
    values = pipe.execute() if keys else []
    hours = [
        {"hour": key[len(STATS_HOURS_PREFIX):], "pages": int(value or 0)}
        for key, value in zip(keys, values)
    ]
    return {
        "repos_seen": int(client.get("stats:repos_seen") or 0),
        "repos_new": int(client.get("stats:repos_new") or 0),
        "hours": hours,
    }


def _export_state(app: FastAPI) -> dict[str, Any]:
    """Whether an export is requested, plus the last commit that touched db/."""
    client = _redis_client(app)
    try:
        requested = bool(client and client.get(EXPORT_REQUESTED_KEY))
    except Exception:  # noqa: BLE001 - Redis down: the marker state is unknown
        requested = False
    try:  # cheap and best-effort: a repo without git still shows the panel
        last_commit = subprocess.run(
            ["git", "log", "-1", "--format=%h %s (%cr)", "--", "db/"],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        ).stdout.strip()
    except Exception:  # noqa: BLE001 - informational only
        last_commit = ""
    return {"requested": requested, "last_commit": last_commit}


def _keyword_rows(app: FastAPI) -> list[dict[str, Any]]:
    """Builtin keywords plus custom rows, for the dashboard listing."""
    rows = [
        {"label": k.name, "topic": k.topic or "", "phrases": [], "custom": False}
        for k in get_plan_keywords()
    ]
    try:
        for row in app.state.database.list_custom_keywords():
            rows.append({**row, "custom": True})
    except Exception:  # noqa: BLE001 - a broken local DB must not 500 the page
        pass
    return rows


def _collect_dashboard(app: FastAPI) -> dict[str, Any]:
    """Gather every panel section, degrading each independently.

    Redis and RabbitMQ being down is the NORMAL cold-start case (docker compose
    not up yet), so each collector is guarded: the section renders empty and a
    single friendly banner explains what could not be reached — never a 500.
    """
    offline: list[str] = []
    try:
        queues = _queue_depths(app)
    except Exception:  # noqa: BLE001 - mgmt API unreachable
        queues = {}
        offline.append("RabbitMQ management API")

    redis_ok = False
    client = _redis_client(app)
    if client is not None:
        try:
            client.ping()
            redis_ok = True
        except Exception:  # noqa: BLE001
            # Drop the dead connection so the next refresh dials afresh
            # instead of retrying a closed socket forever.
            app.state._redis_lazy = None
    if not redis_ok:
        offline.append("Redis")

    return {
        "queues": queues,
        "workers": _workers(app) if redis_ok else [],
        "accounts": _account_state(app),
        "runs": _runs(app) if redis_ok else [],
        "throughput": _throughput(app) if redis_ok else {"repos_seen": 0, "repos_new": 0, "hours": []},
        "export": _export_state(app),
        "offline": offline,
        "keywords": _keyword_rows(app),
    }


def _active(queue_depths: dict[str, int], runs: list[dict[str, Any]]) -> bool:
    """Auto-refresh is on while work exists: anything queued, or an unfinished run."""
    return any(depth > 0 for depth in queue_depths.values()) or any(
        run["active"] for run in runs
    )


@contextmanager
def _github_client(app: FastAPI):
    """A short-lived client carrying every stored token, mirroring the web
    app's refresh route (an injected client on app.state wins for tests)."""
    injected = app.state.github_client
    if injected is not None:
        yield injected
        return
    tokens = app.state.database.list_github_account_tokens(include_invalid=True)
    client = GitHubClient(app.state.settings, tokens=tokens if tokens else None)
    try:
        yield client
    finally:
        client.close()


# ----------------------------------------------------------------------
# App factory + routes
# ----------------------------------------------------------------------

def create_admin(config: BackendConfig | None = None) -> FastAPI:
    """Build the admin panel app. Loopback only — no auth layer, exactly like
    the web app's crawl page, so it must never bind a routable interface."""
    config = config or load()
    app = FastAPI(title="crawler-admin", docs_url=None, redoc_url=None)
    app.state.config = config

    # CSRF-lite: a browser page from another origin can POST to loopback
    # blindly (cross-site form forgery), but it CANNOT control the Origin
    # header a browser sets. Same-origin form posts either omit Origin
    # (same-origin navigation forms, curl) or send this panel's own host:port.
    @app.middleware("http")
    async def _same_origin(request: Request, call_next):
        if request.method == "POST":
            origin = request.headers.get("origin")
            if origin:
                from urllib.parse import urlsplit

                host = request.headers.get("host", "")
                if urlsplit(origin).netloc != host:
                    return PlainTextResponse("cross-origin form post refused", 403)
        return await call_next(request)
    # The panel manages the SAME local DB the web app uses (accounts registry,
    # custom keywords); the repo's db/ export DB is the exporter's business.
    app.state.database = Database(config.local_db)
    app.state.database.initialize()
    app.state.settings = Settings()
    # Injection points (tests, embedding hosts): None means "create for real
    # on first use".
    app.state.redis = None
    app.state.mgmt_client = None
    app.state.github_client = None
    # Management credentials: guest/guest is RabbitMQ's default and this panel
    # is loopback-only; the env overrides keep non-default brokers usable
    # without code changes. Never logged, never rendered.
    app.state.mgmt_user = os.environ.get("CRAWLER_RABBIT_MGMT_USER", "").strip() or "guest"
    app.state.mgmt_password = (
        os.environ.get("CRAWLER_RABBIT_MGMT_PASSWORD", "").strip() or "guest"
    )

    def render(
        request: Request, template: str, context: dict[str, Any], status_code: int = 200
    ):
        return templates.TemplateResponse(
            request, template, {**context, "request": request}, status_code=status_code
        )

    def error(request: Request, message: str, status_code: int):
        return render(request, "error.html", {"message": message}, status_code=status_code)

    # ------------------------------------------------------------- dashboard
    @app.get("/")
    def dashboard(request: Request):
        data = _collect_dashboard(app)
        return render(
            request,
            "dashboard.html",
            {
                **data,
                "queue_plan": data["queues"].get("crawl.plan", 0),
                "queue_pages": data["queues"].get("crawl.pages", 0),
                "dl_plan": data["queues"].get("crawl.plan.dl", 0),
                "dl_pages": data["queues"].get("crawl.pages.dl", 0),
                "auto_refresh": _active(data["queues"], data["runs"]),
                "builtin_keywords": [row for row in data["keywords"] if not row["custom"]],
                "custom_keywords": [row for row in data["keywords"] if row["custom"]],
            },
        )

    # -------------------------------------------------------------- accounts
    @app.post("/accounts/add")
    def accounts_add(request: Request, label: str = Form(""), token: str = Form("")):
        label = (label or "").strip()
        token = (token or "").strip()
        # Refused, never coerced: identical semantics to the web app's accounts
        # routes — an empty or oversized field is a 400, a duplicate label or
        # token is a 409 with the DB layer's sentence (tails only, never tokens).
        if not label or not token or len(label) > 64 or len(token) > 255:
            return error(
                request,
                "Could not add account: a label (1-64 characters) and a token "
                "(1-255 characters) are both required.",
                400,
            )
        try:
            app.state.database.add_github_account(label, token)
        except ValueError as exc:
            return error(request, f"Could not add account: {exc}", 409)
        return RedirectResponse("/#accounts", status_code=303)

    @app.post("/accounts/delete")
    def accounts_delete(request: Request, account_id: str = Form("")):
        try:
            parsed = int(account_id)
        except (TypeError, ValueError):
            parsed = None
        # Unknown id (or a non-numeric one) is a 404: the row is gone either
        # way, and a friendly error page beats a traceback for a stale tab.
        if parsed is None or not app.state.database.delete_github_account(parsed):
            return error(request, "No such account to remove.", 404)
        return RedirectResponse("/#accounts", status_code=303)

    @app.post("/accounts/refresh")
    def accounts_refresh(request: Request):
        try:
            with _github_client(app) as client:
                rows = client.refresh_rate_limits()
        except Exception as exc:  # noqa: BLE001 - network failures get a page
            return error(
                request,
                f"Could not check rate limits with GitHub: {exc}. Try again later.",
                502,
            )
        # Persist per account (matched by tail, like the web app) AND mirror
        # the probe into Redis account:<tail> hashes so other processes (the
        # workers, the next dashboard refresh) see the same freshness. A Redis
        # outage degrades to the DB write only — the probe result is never
        # lost because coordination layer is down.
        by_tail = {
            account["token_tail"]: account["id"]
            for account in app.state.database.list_github_accounts()
        }
        now = datetime.now(timezone.utc).isoformat(timespec="seconds").replace(
            "+00:00", "Z"
        )
        mirror: list[tuple[str, dict[str, str]]] = []
        for row in rows:
            account_id = by_tail.get(row.get("token_tail"))
            if account_id is None:
                continue  # env-only token has no registry row
            ok = bool(row.get("ok"))
            app.state.database.update_github_account_status(
                account_id,
                status="ok" if ok else "invalid",
                error=UNSET if ok else (row.get("error") or "Token rejected by GitHub."),
                core_remaining=row.get("core_remaining") if ok else UNSET,
                core_limit=row.get("core_limit") if ok else UNSET,
                core_reset=row.get("core_reset") if ok else UNSET,
                search_remaining=row.get("search_remaining") if ok else UNSET,
                search_limit=row.get("search_limit") if ok else UNSET,
                search_reset=row.get("search_reset") if ok else UNSET,
                checked_at=now,
            )
            if ok:
                # str() over the numbers keeps the hash JSON-free and matches
                # what the store layer writes; None (GitHub omitting a field)
                # becomes "" which renders as "—" in the panel.
                mirror.append(
                    (
                        f"{ACCOUNT_PREFIX}{row['token_tail']}",
                        {
                            "status": "ok",
                            "core_remaining": str(row.get("core_remaining") or ""),
                            "core_limit": str(row.get("core_limit") or ""),
                            "core_reset": str(row.get("core_reset") or ""),
                            "search_remaining": str(row.get("search_remaining") or ""),
                            "search_limit": str(row.get("search_limit") or ""),
                            "search_reset": str(row.get("search_reset") or ""),
                            "checked_at": now,
                        },
                    )
                )
            else:
                mirror.append(
                    (
                        f"{ACCOUNT_PREFIX}{row['token_tail']}",
                        {"status": "invalid", "checked_at": now},
                    )
                )
        client_redis = _redis_client(app)
        if client_redis is not None and mirror:
            try:
                pipe = client_redis.pipeline()
                for key, fields in mirror:
                    pipe.hset(key, mapping=fields)
                pipe.execute()
            except Exception:  # noqa: BLE001 - the mirror is best-effort
                pass
        return RedirectResponse("/#accounts", status_code=303)

    # -------------------------------------------------------------- keywords
    @app.post("/keywords/add")
    def keywords_add(
        request: Request,
        label: str = Form(""),
        topic: str = Form(""),
        phrases: str = Form(""),
    ):
        label = (label or "").strip()
        topic = (topic or "").strip()
        # One phrase per line in the form (a phrase may itself contain commas,
        # so a split-on-comma would corrupt data). Blank lines are a paste
        # artifact, not data, and are dropped.
        cleaned = [line.strip() for line in (phrases or "").splitlines()]
        cleaned = [line for line in cleaned if line]
        # Refused, never coerced: a missing or oversized field is a 400, a
        # duplicate label a 409 with the store's own sentence.
        if not label or not topic or not cleaned or len(label) > 64 or len(topic) > 64:
            return error(
                request,
                "Could not add keyword: a label (1-64), a topic (1-64) and at "
                "least one phrase (one per line) are all required.",
                400,
            )
        try:
            app.state.database.add_custom_keyword(label, topic, cleaned)
        except ValueError as exc:
            return error(request, f"Could not add keyword: {exc}", 409)
        return RedirectResponse("/#keywords", status_code=303)

    @app.post("/keywords/delete")
    def keywords_delete(request: Request, label: str = Form("")):
        if not (label or "").strip() or not app.state.database.delete_custom_keyword(label):
            return error(request, "No such keyword to remove.", 404)
        return RedirectResponse("/#keywords", status_code=303)

    # ---------------------------------------------------------------- export
    @app.post("/export/trigger")
    def export_trigger(request: Request):
        # The contract's marker: the exporter checks export:requested each
        # loop and consumes it after its pass. Nothing here talks to the
        # exporter directly; a down Redis is a friendly error, not a 500.
        client_redis = _redis_client(app)
        try:
            if client_redis is None:
                raise RuntimeError("Redis is not configured.")
            client_redis.set(EXPORT_REQUESTED_KEY, 1)
        except Exception as exc:  # noqa: BLE001
            return error(request, f"Could not request an export: {exc}", 503)
        return RedirectResponse("/#export", status_code=303)

    return app


def main(argv: list[str] | None = None) -> None:
    """Loopback-only uvicorn entry (``python -m backend admin``)."""
    # argv accepted (and ignored) so the role dispatcher can call us
    # uniformly; the panel has no flags beyond the config env overrides.
    config = load()
    app = create_admin(config)
    uvicorn.run(app, host="127.0.0.1", port=config.admin_port, log_level="info")


if __name__ == "__main__":
    main()
