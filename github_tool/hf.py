"""Hugging Face Hub client: token auth, backoff, ETag cache, listings, counters.

Phase 16. The skeleton is deliberately ``GitHubClient``'s (see
``github_tool/github.py``): an injectable transport/sleep/clock/cache, the
offline gate *before* any transport call, the same bounded retry/backoff, and
ETag revalidation through the shared ``http_cache`` table. Copying the skeleton
is not a style preference — it keeps one place that knows how to be polite to a
host with a fixed rate-limit window.

Verified against the live Hub on 2026-11-30:

* ``GET /api/models``, ``/api/datasets``, ``/api/spaces`` return a bare JSON
  array (no total count). ``sort`` takes ``downloads|likes|trendingScore|
  createdAt|lastModified``, ``direction`` ``-1|1``, ``limit`` at most 100, and
  ``search=TEXT`` narrows by name. ``full=true`` adds the description and tags.
* ``GET /api/models/{owner/name}?expand[]=downloads&expand[]=likes&
  expand[]=trendingScore`` returns exactly those three counters — the only way
  to read ``trendingScore`` for one repo, because a ``sort=likes`` listing does
  not carry it. ``expand[]=likesRecent`` and ``expand[]=downloadsAllTime`` are
  invalid and answered with HTTP 400, so they are never sent.
* ``GET /{repo}/raw/main/README.md`` serves the model card for public repos.
* The anonymous budget is 500 API requests per 5 minutes per IP (1,000
  authenticated); resolvers share a 3,000-per-5-minutes bucket. On a 429 the Hub
  returns the IETF draft-9 ``RateLimit``/``RateLimit-Policy`` headers rather
  than GitHub's ``X-RateLimit-*`` triplet, so that is what this module parses.

Every read used here is public; ``HF_TOKEN`` only raises the limit.
"""

from __future__ import annotations

import json
import time
from typing import Any, Callable, Sequence
from urllib.parse import quote, urlencode

import httpx

from .config import Settings
from .github import OfflineError, RateLimit
from .models import HFCounters, HFListPage, HFRepo


# The three Hub kinds this phase covers. ``kind`` is a parameter everywhere
# (URL segment, storage column, board dimension), so one tuple owns the valid
# values for the client, the CLI, and the web form.
HF_KINDS: tuple[str, ...] = ("model", "dataset", "space")

# Singular kind to the plural URL segment the Hub actually serves: the endpoint
# is ``/api/models``, not ``/api/model``. One owner, so the client, the CLI
# help text, and the web form cannot disagree about the spelling.
HF_PATHS: dict[str, str] = {
    "model": "models",
    "dataset": "datasets",
    "space": "spaces",
}

# Listing orders the Hub accepts. Verified: an unknown ``sort`` is not an error
# response, it silently falls back to the default ordering, which is exactly why
# the client refuses one instead of passing it through.
HF_SORTS: tuple[str, ...] = (
    "downloads",
    "likes",
    "trendingScore",
    "createdAt",
    "lastModified",
)
HF_DIRECTIONS: tuple[str, ...] = ("-1", "1")
HF_MAX_LIMIT = 100

# Our counter name to the Hub's ``expand[]`` spelling, so a detail read asks for
# exactly the counters this kind has (see ``repo_detail``).
HF_EXPAND_BY_COUNTER: dict[str, str] = {
    "likes": "likes",
    "downloads": "downloads",
    "trending_score": "trendingScore",
}


class HuggingFaceError(RuntimeError):
    def __init__(self, message: str, status: int | None = None, url: str | None = None):
        super().__init__(message)
        self.status = status
        self.url = url


class HuggingFaceNotFound(HuggingFaceError):
    pass


def _rate_limit_from_headers(
    headers: Any, clock: Callable[[], float] = time.time
) -> RateLimit:
    """Parse the IETF draft-9 ``RateLimit`` header (``"api";r=498;t=287``).

    ``q`` is the quota, ``r`` the requests remaining, and ``t`` the *seconds*
    until the window resets. ``reset`` is converted to the absolute epoch the
    shared ``RateLimit`` dataclass carries, using the injectable clock so a test
    can drive the backoff deterministically instead of sleeping for real.
    """
    limit = remaining = None
    reset = None
    for key in ("RateLimit", "RateLimit-Policy"):
        raw = headers.get(key) if headers else None
        if not raw:
            continue
        for part in str(raw).split(","):
            fields: dict[str, str] = {}
            for chunk in part.strip().split(";"):
                if "=" in chunk:
                    name, _, value = chunk.partition("=")
                    fields[name.strip()] = value.strip().strip('"')
            if "q" in fields and limit is None:
                try:
                    limit = int(fields["q"])
                except ValueError:
                    limit = None
            if "r" in fields:
                try:
                    remaining = int(fields["r"])
                except ValueError:
                    remaining = None
            if "t" in fields:
                try:
                    reset = int(fields["t"]) + int(clock())
                except ValueError:
                    reset = None
    return RateLimit(limit=limit, remaining=remaining, reset=reset, resource="api")


def validate_kind(kind: str) -> str:
    if kind not in HF_KINDS:
        raise ValueError(f"kind must be one of {HF_KINDS}, got {kind!r}")
    return kind


def validate_repo_id(repo_id: str) -> str:
    """An ``owner/name`` pair, or a ValueError listing what was wrong."""
    cleaned = str(repo_id).strip().strip("/")
    if not cleaned or "/" not in cleaned:
        raise ValueError(
            f"repo_id must be an owner/name pair such as 'owner/name', got {repo_id!r}"
        )
    owner, _, name = cleaned.partition("/")
    if not owner or not name:
        raise ValueError(
            f"repo_id must be an owner/name pair such as 'owner/name', got {repo_id!r}"
        )
    return cleaned


class HuggingFaceClient:
    def __init__(
        self,
        settings: Settings,
        *,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time,
        cache: Any | None = None,
    ):
        self.settings = settings
        self.cache = cache
        self._sleep = sleep
        self._clock = clock
        self.rate_limits: dict[str, RateLimit] = {}
        self._client = httpx.Client(
            transport=transport,
            timeout=settings.request_timeout,
            follow_redirects=True,
        )

    # -------------------------------------------------------------- plumbing
    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "HuggingFaceClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            "User-Agent": self.settings.user_agent,
        }
        if self.settings.hf_token:
            headers["Authorization"] = f"Bearer {self.settings.hf_token}"
        if extra:
            headers.update(extra)
        return headers

    def _track_rate_limit(self, response: httpx.Response) -> RateLimit:
        rl = _rate_limit_from_headers(response.headers, self._clock)
        if rl.limit is not None or rl.remaining is not None:
            self.rate_limits[rl.resource or "api"] = rl
        return rl

    def _raw_request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | Sequence[tuple[str, Any]] | None = None,
        headers: dict[str, str] | None = None,
        allow_304: bool = False,
        allow_404: bool = False,
        max_wait: float = 300.0,
    ) -> httpx.Response:
        # The offline gate is the first statement, so an offline run can never
        # even queue a request — the same rule GitHubClient enforces.
        try:
            self.settings.require_online()
        except RuntimeError as exc:
            raise OfflineError(str(exc)) from exc
        attempt = 0
        while True:
            response = self._client.request(
                method, url, params=params, headers=headers or self._headers()
            )
            rl = self._track_rate_limit(response)
            if response.status_code == 304 and allow_304:
                return response
            if response.status_code == 404 and allow_404:
                return response
            if 200 <= response.status_code < 300:
                return response
            attempt += 1
            if attempt > self.settings.max_retries:
                raise HuggingFaceError(
                    f"Hugging Face request failed with {response.status_code}",
                    status=response.status_code,
                    url=str(response.request.url),
                )
            if response.status_code in (401, 403, 429):
                retry_after = response.headers.get("Retry-After")
                if retry_after:
                    try:
                        wait = max(float(retry_after), 0.0)
                    except ValueError:
                        wait = 2.0**attempt
                elif rl.remaining == 0 and rl.reset:
                    wait = rl.reset - self._clock() + 1
                    if wait > max_wait:
                        raise HuggingFaceError(
                            f"Hugging Face rate limit resets in {int(wait)}s; retry later",
                            status=response.status_code,
                            url=str(response.request.url),
                        )
                else:
                    wait = 2.0**attempt
                self._sleep(min(wait, max_wait))
                continue
            if response.status_code >= 500:
                self._sleep(min(2.0**attempt, 30.0))
                continue
            raise HuggingFaceError(
                f"Hugging Face request failed with {response.status_code}: {response.text[:300]}",
                status=response.status_code,
                url=str(response.request.url),
            )

    def _get_json_cached(
        self,
        url: str,
        params: dict[str, Any] | Sequence[tuple[str, Any]] | None = None,
        accept: str = "application/json",
    ) -> tuple[Any, str | None, bool, RateLimit]:
        cache_key = url
        if params:
            pairs = (
                sorted(params.items())
                if isinstance(params, dict)
                else sorted((str(k), str(v)) for k, v in params)
            )
            cache_key = f"{url}?{urlencode(pairs)}"
        cached = (
            self.cache.get_http_cache(cache_key) if self.cache is not None else None
        )
        headers = self._headers({"Accept": accept})
        if cached and cached[0]:
            headers["If-None-Match"] = cached[0]
        response = self._raw_request(
            "GET", url, params=params, headers=headers, allow_304=bool(cached)
        )
        rl = _rate_limit_from_headers(response.headers, self._clock)
        if response.status_code == 304 and cached:
            return json.loads(cached[1]), cached[0], True, rl
        data = response.json()
        etag = response.headers.get("ETag")
        if self.cache is not None and etag:
            self.cache.put_http_cache(cache_key, etag, response.text)
        return data, etag, False, rl

    def _get_json(
        self, url: str, params: dict[str, Any] | Sequence[tuple[str, Any]] | None = None
    ) -> Any:
        data, _etag, _cached, _rl = self._get_json_cached(url, params)
        return data

    # ---------------------------------------------------------------- listing
    def list(
        self,
        kind: str = "model",
        *,
        search: str | None = None,
        sort: str = "likes",
        direction: str = "-1",
        limit: int = 30,
        full: bool = False,
        pipeline_tag: str | None = None,
        library: str | None = None,
        author: str | None = None,
    ) -> HFListPage:
        """One page of ``/api/{kind}``, mapped to ``HFRepo`` objects.

        Every enum-ish parameter is validated here rather than passed through:
        the Hub silently falls back to its default ordering for an unknown
        ``sort`` and returns an empty array for an unknown ``kind`` path, so a
        typo would otherwise come back as a plausible-looking empty result.
        """
        validate_kind(kind)
        if sort not in HF_SORTS:
            raise ValueError(f"sort must be one of {HF_SORTS}, got {sort!r}")
        if str(direction) not in HF_DIRECTIONS:
            raise ValueError(
                f"direction must be one of {HF_DIRECTIONS}, got {direction!r}"
            )
        try:
            wanted = int(limit)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"limit must be an integer, got {limit!r}") from exc
        if wanted < 1:
            raise ValueError(f"limit must be at least 1, got {wanted!r}")

        params: dict[str, Any] = {
            "sort": sort,
            "direction": str(direction),
            "limit": wanted,
        }
        if search:
            params["search"] = search
        if full:
            params["full"] = "true"
        if pipeline_tag:
            params["pipeline_tag"] = pipeline_tag
        if library:
            params["library"] = library
        if author:
            params["author"] = author
        data, etag, cached, rl = self._get_json_cached(
            f"{self.settings.hf_url}/api/{HF_PATHS[kind]}", params
        )
        items = data if isinstance(data, list) else []
        return HFListPage(
            items=[
                HFRepo.from_api(item, kind) for item in items if isinstance(item, dict)
            ],
            rate_limit=rl,
            etag=etag,
            from_cache=cached,
        )

    def find_repo(self, kind: str, repo_id: str, *, full: bool = True) -> HFRepo | None:
        """The one repo with exactly this id from ``/api/{kind}?search=``.

        Used to describe a repo the local index does not have yet. An *exact*
        id comparison only: ``search`` is a Hub-side substring match, so a
        ``search=owner/name`` listing also returns neighbours, and picking one
        of those would be the fuzzy match this phase refuses to make.
        """
        validate_kind(kind)
        wanted = str(repo_id).strip().lower()
        page = self.list(
            kind, search=str(repo_id).strip(), limit=HF_MAX_LIMIT, full=full
        )
        for item in page.items:
            if item.repo_id.lower() == wanted:
                return item
        return None

    # -------------------------------------------------------------- counters
    def repo_detail(self, kind: str, repo_id: str) -> HFCounters:
        """Likes, downloads, and trendingScore for exactly one repo.

        ``expand[]`` is repeated, which a plain dict cannot express. Only the
        counters this kind actually has are requested: the Hub answers an
        unrecognised option with HTTP 400 rather than ignoring it, so asking a
        space for ``downloads`` fails the whole read.
        """
        validate_kind(kind)
        repo_id = validate_repo_id(repo_id)
        from .hf_rankings import valid_counters

        params = [
            ("expand[]", HF_EXPAND_BY_COUNTER[counter])
            for counter in valid_counters(kind)
        ]
        data, _etag, _cached, _rl = self._get_json_cached(
            f"{self.settings.hf_url}/api/{HF_PATHS[kind]}/{quote(repo_id, safe='/')}",
            params,
        )
        if not isinstance(data, dict):
            raise HuggingFaceError(f"Unexpected HF detail payload for {repo_id}")
        return HFCounters.from_api(data)

    # ------------------------------------------------------------ model card
    def model_card(self, repo_id: str, revision: str = "main") -> str | None:
        """The raw card for a public repo, or ``None`` when it has none.

        Cards are served from the resolver bucket, which is a different and much
        larger allowance than the API one; only public repos answer here.
        """
        repo_id = validate_repo_id(repo_id)
        path = "/".join(
            quote(part, safe="") for part in (repo_id, "raw", revision, "README.md")
        )
        response = self._raw_request(
            "GET",
            f"{self.settings.hf_url}/{path}",
            headers=self._headers({"Accept": "text/plain"}),
            allow_404=True,
        )
        if response.status_code == 404:
            return None
        return response.text

    def rate_limit(self) -> dict[str, Any]:
        """The tracked buckets, for diagnostics (never a token)."""
        return {
            resource: {
                "limit": rl.limit,
                "remaining": rl.remaining,
                "reset": rl.reset,
            }
            for resource, rl in self.rate_limits.items()
        }
