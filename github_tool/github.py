"""GitHub API client: token auth, backoff, ETag cache, search, READMEs,
star-history, GraphQL batching, and the OSS Insight adapter.

The client is deliberately synchronous (httpx.Client) so it is easy to drive
from a CLI crawler and from FastAPI handlers without an event loop.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import json
import re
import time
from typing import Any, Callable, Sequence
from urllib.parse import quote, urlencode

import httpx

from .config import Settings
from .models import RateLimit, ReadmeResult, Repo, SearchPage, StarDay, utc_today


class GitHubError(RuntimeError):
    def __init__(self, message: str, status: int | None = None, url: str | None = None):
        super().__init__(message)
        self.status = status
        self.url = url


class GitHubNotFound(GitHubError):
    pass


class OfflineError(GitHubError):
    pass


def _epoch_to_iso_z(value: Any) -> str | None:
    """A /rate_limit epoch reset to the ``...Z`` ISO string the accounts UI
    stores; None passes through so a missing field stays missing."""
    if value is None:
        return None
    try:
        when = datetime.fromtimestamp(int(value), tz=timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


def _retry_after_seconds(value: str, now: float) -> float:
    """Retry-After is either delta-seconds or an HTTP-date (RFC 9110)."""
    try:
        return max(float(value), 0.0)
    except (TypeError, ValueError):
        pass
    try:
        when = parsedate_to_datetime(value)
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return max(when.timestamp() - now, 0.0)
    except (TypeError, ValueError, OverflowError):
        return 1.0


@dataclass
class OssInsightResult:
    rows: list[dict[str, Any]] = field(default_factory=list)
    available: bool = False
    note: str = ""


def build_search_query(
    base: str,
    language: str | None = None,
    min_stars: int = 0,
    created_after: date | None = None,
    pushed_after: date | None = None,
    stars_range: tuple[int, int | None] | None = None,
) -> str:
    parts = [base]
    if language:
        parts.append(f"language:{language}")
    if min_stars:
        parts.append(f"stars:>={min_stars}")
    if stars_range:
        lo, hi = stars_range
        if hi is None:
            parts.append(f"stars:>={lo}")
        else:
            parts.append(f"stars:{lo}..{hi}")
    if created_after:
        parts.append(f"created:>={created_after.isoformat()}")
    if pushed_after:
        parts.append(f"pushed:>={pushed_after.isoformat()}")
    return " ".join(parts)


class GitHubClient:
    def __init__(
        self,
        settings: Settings,
        *,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time,
        cache: Any | None = None,
        tokens: Sequence[str] | None = None,
    ):
        self.settings = settings
        self.cache = cache
        self._sleep = sleep
        self._clock = clock
        self._last_search = 0.0
        # Per-ACCOUNT search budgets: GitHub's 30 searches/minute is per
        # account, so the throttle tracks when each token last searched and
        # spreads requests across the pool (interval/N effective rate).
        self._token_last_search: dict[str, float] = {}
        self.rate_limits: dict[str, RateLimit] = {}
        self._tokens = self._effective_tokens(settings, tokens)
        self._token_index = 0
        # Per-token, per-resource limit bookkeeping, keyed by token tail (the
        # token's last four characters, "anon" for the no-token entry). This is
        # what rotation reads to know which accounts still have quota; keys can
        # collide in principle (two tokens sharing a 4-char tail) but the tails
        # are the shared identity with the accounts UI, so they win over an
        # opaque per-instance key. ``rate_limits`` above stays the untracked,
        # whatever-token-was-current view for backward compatibility.
        self.account_rate_limits: dict[str, dict[str, RateLimit]] = {}
        # Tokens GitHub has rejected outright (401 Bad credentials — revoked
        # or deleted), keyed by the full token string: two accounts can share
        # a four-character tail, and keying by tail would then block a healthy
        # token too. The keys never leave the process or enter a message.
        self._revoked: set[str] = set()
        self._client = httpx.Client(
            transport=transport,
            timeout=settings.request_timeout,
            follow_redirects=True,
        )

    @staticmethod
    def _effective_tokens(
        settings: Settings, tokens: Sequence[str] | None
    ) -> tuple[str | None, ...]:
        """The rotation pool: settings.token first, then the extra tokens.

        Deduplication preserves order (a dict, not a set) so the first — the
        settings token — stays first and the UI's registration order is kept.
        An empty pool collapses to a single anonymous entry (``None``): exactly
        today's unauthenticated behaviour, down to the absent Authorization
        header, so every existing caller and test holds.
        """
        ordered: list[str | None] = []
        if settings.token:
            ordered.append(settings.token)
        for token in tokens or ():
            token = (token or "").strip()
            if token and token not in ordered:
                ordered.append(token)
        if not ordered:
            ordered.append(None)  # the anonymous entry; never rotates past itself
        return tuple(ordered)

    @staticmethod
    def _token_tail(token: str | None) -> str:
        """The identity used everywhere a token must be named without leaking:
        its last four characters, or "anon" for the no-token entry."""
        return "anon" if token is None else token[-4:]

    @property
    def _current_token(self) -> str | None:
        """The token the next request will authenticate with."""
        return self._tokens[self._token_index]

    def token_tails(self) -> list[str]:
        """Identity of every effective token, no secrets — the rotation pool
        as the accounts UI can safely show it."""
        return [self._token_tail(token) for token in self._tokens]

    def _token_has_quota(self, token: str | None, resource: str) -> bool:
        """Whether the tracked limit says this token can still make progress.

        Unknown counts as having quota: a token we have never seen a rate-limit
        header from is worth a try before any wait. Only a *tracked* exhausted
        pool (remaining is exactly 0) counts as spent.
        """
        if token in self._revoked:
            return False  # rejected by GitHub: dead for this client's lifetime
        limits = self.account_rate_limits.get(self._token_tail(token))
        if not limits:
            return True
        rl = limits.get(resource) or limits.get("core")
        if rl is None or rl.remaining is None:
            return True
        return rl.remaining > 0

    def _rotate_token(self, resource: str) -> bool:
        """Advance the pool cursor to the next token that still has quota.

        Walks forward once around the pool, skipping spent tokens. Returns False
        (cursor untouched) when there is nowhere to go: a single-entry pool, or
        every other token tracked as exhausted — the caller then falls back to
        the ordinary Retry-After / reset-wait logic on the current token.
        Unknown quota counts as quota, so a fresh account is always rotated to.
        """
        if len(self._tokens) <= 1:
            return False
        original = self._token_index
        for _ in range(len(self._tokens) - 1):
            self._token_index = (self._token_index + 1) % len(self._tokens)
            if self._token_has_quota(self._tokens[self._token_index], resource):
                return True
        self._token_index = original  # all spent: stay put and wait it out
        return False

    def _is_secondary_limit(self, response: httpx.Response) -> bool:
        """Detect GitHub's *secondary* rate limits (abuse detection).

        These ride on 403/429 with quota visibly remaining, always carry a
        Retry-After, and their body names the limit. A 403 that is merely
        "forbidden" (missing scope, SAML enforcement, read-only token) has none
        of these signatures and must not trigger rotation — rotating to another
        token would fail the same way and silently burn the pool.
        """
        if "secondary rate limit" in response.text[:500].lower():
            return True
        if response.headers.get("Retry-After"):
            rl = RateLimit.from_headers(response.headers)
            # remaining == 0 is the primary limit (handled elsewhere); a
            # Retry-After with quota remaining — or with the header absent
            # entirely — is GitHub throttling for a non-quota reason.
            return rl.remaining != 0
        return False

    # -------------------------------------------------------------- plumbing
    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "GitHubClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _headers(
        self,
        accept: str = "application/vnd.github+json",
        extra: dict[str, str] | None = None,
    ) -> dict[str, str]:
        headers = {
            "Accept": accept,
            "X-GitHub-Api-Version": self.settings.api_version,
            "User-Agent": self.settings.user_agent,
        }
        # The CURRENT token authenticates the request — the pool cursor, not
        # the settings token, because rotation may have moved on mid-crawl.
        if self._current_token is not None:
            headers["Authorization"] = f"Bearer {self._current_token}"
        if extra:
            headers.update(extra)
        return headers

    def _track_rate_limit(self, response: httpx.Response) -> RateLimit:
        """Record the response's limit twice: globally (as before) and per
        token, which is the copy rotation consults."""
        rl = RateLimit.from_headers(response.headers)
        resource = rl.resource or "core"
        self.rate_limits[resource] = rl
        self.account_rate_limits.setdefault(self._token_tail(self._current_token), {})[
            resource
        ] = rl
        return rl

    def _raw_request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        json_body: Any | None = None,
        allow_304: bool = False,
        allow_404: bool = False,
        max_wait: float = 300.0,
    ) -> httpx.Response:
        try:
            self.settings.require_online()
        except RuntimeError as exc:
            raise OfflineError(str(exc)) from exc
        attempt = 0
        while True:
            # The caller's headers were built by ``_headers`` for whichever
            # token was current then; re-stamp Authorization every iteration so
            # a rotation mid-request switches credential without leaking the
            # previous one. Copy the dict: never mutate the caller's headers.
            send_headers = dict(headers or {})
            if self._current_token is not None:
                send_headers["Authorization"] = f"Bearer {self._current_token}"
            else:
                send_headers.pop("Authorization", None)  # anonymous entry
            try:
                response = self._client.request(
                    method, url, params=params, headers=send_headers, json=json_body
                )
            except httpx.TransportError as exc:
                # A dropped connection or a read timeout is a transport
                # failure, not a GitHub answer: without this branch one flaky
                # read aborts an hours-long crawl mid-slice. Retried with the
                # same bounded backoff a 5xx gets, then raised as GitHubError.
                attempt += 1
                if attempt > self.settings.max_retries:
                    raise GitHubError(
                        f"GitHub request failed after {attempt} attempts: {exc}",
                        url=str(url),
                    ) from exc
                self._sleep(min(2.0**attempt, 30.0))
                continue
            rl = self._track_rate_limit(response)
            if response.status_code == 304 and allow_304:
                return response
            if response.status_code == 404 and allow_404:
                return response
            if 200 <= response.status_code < 300:
                return response
            if response.status_code == 401 and self._current_token is not None:
                # 401 Bad credentials means the token itself is revoked or
                # deleted — unlike an exhausted quota this never recovers, so
                # the only useful move is to drop this token from the pool and
                # continue on the next credential. Gated on the message body
                # so a plain 401 (e.g. an anonymous endpoint that needs auth)
                # behaves exactly as it did before multi-account support.
                if "bad credentials" in response.text[:200].lower():
                    self._revoked.add(self._current_token)
                    if self._rotate_token("core"):
                        continue  # immediate retry on the next token, no sleep
                # No healthy token to fall back to (single-token pool, or the
                # rest already revoked): raise, as a 401 always did.
                raise GitHubError(
                    f"GitHub rejected the current credentials (401): token …{self._token_tail(self._current_token)} is invalid.",
                    status=401,
                    url=str(response.request.url),
                )
            if response.status_code in (403, 429):
                # Rate-limit rotation runs BEFORE the retry budget is touched:
                # rotating to the next token is not a "retry" of a failed call,
                # it is the same call succeeding on a different credential. A
                # single-token (or anonymous) pool never rotates, so existing
                # behaviour — including the injected-sleep tests — is exact.
                resource = rl.resource or "core"
                exhausted = rl.remaining == 0 or self._is_secondary_limit(response)
                if exhausted and self._rotate_token(resource):
                    continue  # immediate retry on the next token, no sleep
                attempt += 1
                if attempt > self.settings.max_retries:
                    raise GitHubError(
                        f"GitHub request failed with {response.status_code}",
                        status=response.status_code,
                        url=str(response.request.url),
                    )
                # The whole pool is spent (or the 403 is not rate-limit
                # related): the pre-multi-account wait logic, unchanged. With
                # several accounts the reset to wait for is the SOONEST known
                # across the pool, not this response's token — any account
                # recovering first unblocks the crawl.
                resets = [
                    limits[resource].reset
                    for tail, limits in self.account_rate_limits.items()
                    if resource in limits and limits[resource].reset is not None
                ]
                soonest_reset = min(resets) if resets else rl.reset
                retry_after = response.headers.get("Retry-After")
                if retry_after:
                    wait = _retry_after_seconds(retry_after, self._clock())
                elif rl.remaining == 0 and soonest_reset:
                    wait = max(soonest_reset - self._clock() + 1, 1)
                    if wait > max_wait:
                        raise GitHubError(
                            f"GitHub rate limit resets in {int(wait)}s; retry later",
                            status=response.status_code,
                            url=str(response.request.url),
                        )
                else:
                    wait = 2.0**attempt
                self._sleep(min(wait, max_wait))
                continue
            attempt += 1
            if attempt > self.settings.max_retries:
                raise GitHubError(
                    f"GitHub request failed with {response.status_code}",
                    status=response.status_code,
                    url=str(response.request.url),
                )
            if response.status_code >= 500:
                self._sleep(min(2.0**attempt, 30.0))
                continue
            raise GitHubError(
                f"GitHub request failed with {response.status_code}: {response.text[:300]}",
                status=response.status_code,
                url=str(response.request.url),
            )

    def _get_json_cached(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        accept: str = "application/vnd.github+json",
    ) -> tuple[Any, str | None, bool, RateLimit]:
        cache_key = url
        if params:
            cache_key = f"{url}?{urlencode(sorted(params.items()))}"
        cached = (
            self.cache.get_http_cache(cache_key) if self.cache is not None else None
        )
        headers = self._headers(accept)
        if cached and cached[0]:
            headers["If-None-Match"] = cached[0]
        response = self._raw_request(
            "GET", url, params=params, headers=headers, allow_304=bool(cached)
        )
        rl = RateLimit.from_headers(response.headers)
        if response.status_code == 304 and cached:
            return json.loads(cached[1]), cached[0], True, rl
        data = response.json()
        etag = response.headers.get("ETag")
        if self.cache is not None and etag:
            self.cache.put_http_cache(cache_key, etag, response.text)
        return data, etag, False, rl

    def _get_json(self, url: str, params: dict[str, Any] | None = None) -> Any:
        data, _etag, _cached, _rl = self._get_json_cached(url, params)
        return data

    def _throttle_search(self) -> None:
        """Space search requests per ACCOUNT, not per client.

        GitHub's 30 searches/minute is a per-account budget, so with N tokens
        the pool can honestly serve a search every interval/N: pick whichever
        account's own budget recovers soonest, sleep only until it is ready,
        and let the throttled request ride that credential (the pool index is
        set here, and rotation on top of it still works — it advances FROM
        whatever token was chosen). With a single token — or the anonymous
        entry, which is one candidate like any other — this is exactly the old
        global sleep: one candidate, same interval, same token.
        """
        interval = self.settings.search_min_interval
        if interval <= 0:
            self._last_search = self._clock()
            return
        now = self._clock()
        candidates = []
        for index, token in enumerate(self._tokens):
            tail = self._token_tail(token)
            ready_at = self._token_last_search.get(tail, 0.0) + interval
            candidates.append((max(ready_at - now, 0.0), index))
        candidates.sort()
        wait, index = candidates[0]
        if wait > 0:
            self._sleep(wait)
        self._token_last_search[self._token_tail(self._tokens[index])] = self._clock()
        self._token_index = index
        self._last_search = self._clock()

    # ---------------------------------------------------------------- search
    def search_repositories(
        self,
        query: str,
        *,
        sort: str = "stars",
        order: str = "desc",
        per_page: int | None = None,
        page: int = 1,
    ) -> SearchPage:
        self._throttle_search()
        params: dict[str, Any] = {
            "q": query,
            "per_page": per_page or self.settings.search_per_page,
            "page": page,
        }
        # ``sort``/``order`` are *omitted* when the caller has no preference,
        # never sent as empty values: GitHub's default (best match) is the
        # absence of the parameters, and ``sort=`` is a value the API only
        # happens to tolerate. `--order-by best-match` maps to that absence.
        if sort is not None:
            params["sort"] = sort
        if order is not None:
            params["order"] = order
        data, etag, cached, rl = self._get_json_cached(
            f"{self.settings.api_url}/search/repositories", params
        )
        items = [Repo.from_rest(item) for item in data.get("items", [])]
        return SearchPage(
            items=items,
            total_count=int(data.get("total_count") or 0),
            rate_limit=rl,
            etag=etag,
            from_cache=cached,
        )

    def count_search(self, query: str) -> int:
        return self.search_repositories(query, per_page=1).total_count

    # ---------------------------------------------------------------- readmes
    def get_readme(self, full_name: str, etag: str | None = None) -> ReadmeResult:
        headers = self._headers("application/vnd.github.raw+json")
        if etag:
            headers["If-None-Match"] = etag
        response = self._raw_request(
            "GET",
            f"{self.settings.api_url}/repos/{full_name}/readme",
            headers=headers,
            allow_304=True,
            allow_404=True,
        )
        rl = RateLimit.from_headers(response.headers)
        if response.status_code == 304:
            return ReadmeResult(None, etag, not_modified=True, rate_limit=rl)
        if response.status_code == 404:
            return ReadmeResult(None, etag, rate_limit=rl)
        text = response.text
        if len(text) > self.settings.readme_max_bytes:
            text = text[: self.settings.readme_max_bytes]
        return ReadmeResult(text, response.headers.get("ETag"), rate_limit=rl)

    def get_file(self, full_name: str, path: str) -> str | None:
        response = self._raw_request(
            "GET",
            f"{self.settings.api_url}/repos/{full_name}/contents/{path}",
            headers=self._headers("application/vnd.github.raw+json"),
            allow_404=True,
        )
        if response.status_code == 404:
            return None
        return response.text

    def repo_root_files(self, full_name: str) -> list[str]:
        """Names of regular files in a repository root (404 → empty list)."""
        response = self._raw_request(
            "GET",
            f"{self.settings.api_url}/repos/{full_name}/contents/",
            headers=self._headers("application/vnd.github+json"),
            allow_404=True,
        )
        if response.status_code == 404:
            return []
        try:
            entries = response.json()
        except ValueError:
            return []
        if not isinstance(entries, list):
            return []
        return [
            str(entry["name"])
            for entry in entries
            if isinstance(entry, dict)
            and entry.get("type") == "file"
            and entry.get("name")
        ]

    # ----------------------------------------------------------- star history
    def star_history(
        self,
        repo_id: int,
        *,
        weeks_back: int = 53,
        today: date | None = None,
        max_pages: int = 8,
    ) -> list[StarDay]:
        """Fetch daily star gains from the star-history endpoint.

        The endpoint returns weekly buckets (a Unix week start plus seven daily
        counts), newest first, 30 weeks per page. A year needs two pages.
        """
        today = today or utc_today()
        cutoff = today - timedelta(weeks=weeks_back)
        by_day: dict[date, int] = {}
        for page in range(1, max_pages + 1):
            data = self._get_json(
                f"{self.settings.api_url}/repositories/{repo_id}/stargazers/history",
                {"per_page": 30, "page": page},
            )
            # Live responses are a bare JSON array; older captures wrapped the
            # same array in {"value": [...], "Count": N}. Support both.
            if isinstance(data, dict):
                weeks = data.get("value") or data.get("items") or []
            else:
                weeks = data or []
            if not weeks:
                break
            oldest: date | None = None
            for week in weeks:
                start_ts = week.get("week")
                if start_ts is None:
                    continue
                start = datetime.fromtimestamp(int(start_ts), tz=timezone.utc).date()
                oldest = start if oldest is None or start < oldest else oldest
                for offset, gained in enumerate(week.get("days") or []):
                    day = start + timedelta(days=offset)
                    if day > today or day < cutoff:
                        continue
                    by_day[day] = int(gained or 0)
            if oldest is not None and oldest < cutoff:
                break
            if len(weeks) < 30:
                break
        return [StarDay(day=d, gained=by_day[d]) for d in sorted(by_day)]

    # ---------------------------------------------------------------- graphql
    def graphql(
        self, query: str, variables: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        response = self._raw_request(
            "POST",
            self.settings.graphql_url,
            headers=self._headers(),
            json_body={"query": query, "variables": variables or {}},
        )
        payload = response.json()
        if payload.get("errors"):
            raise GitHubError(f"GraphQL error: {payload['errors'][:2]}")
        return payload.get("data") or {}

    def repo_stats(self, full_names: Sequence[str]) -> list[Repo]:
        """Batched GraphQL stats for up to 100 repos (one rate-limit point)."""
        out: list[Repo] = []
        names = list(dict.fromkeys(full_names))
        for i in range(0, len(names), 100):
            chunk = names[i : i + 100]
            var_defs, fields, variables = [], [], {}
            for idx, full_name in enumerate(chunk):
                owner, _, name = full_name.partition("/")
                variables[f"o{idx}"] = owner
                variables[f"n{idx}"] = name
                var_defs.append(f"$o{idx}: String!, $n{idx}: String!")
                fields.append(
                    f"r{idx}: repository(owner: $o{idx}, name: $n{idx}) {{ "
                    "databaseId nameWithOwner url stargazerCount forkCount "
                    "description primaryLanguage { name } createdAt pushedAt updatedAt "
                    "isArchived isFork licenseInfo { spdxId name } homepageUrl "
                    "defaultBranchRef { name } repositoryTopics(first: 20) { nodes { topic { name } } } }"
                )
            query = "query(" + ", ".join(var_defs) + ") {\n" + "\n".join(fields) + "\n}"
            data = self.graphql(query, variables)
            for idx in range(len(chunk)):
                node = data.get(f"r{idx}")
                if node:
                    out.append(Repo.from_graphql(node))
        return out

    def search_graphql(
        self, query: str, *, per_page: int = 100, cursor: str | None = None
    ) -> tuple[list[Repo], int, str | None]:
        gql = """
        query($q: String!, $n: Int!, $cursor: String) {
          search(query: $q, type: REPOSITORY, first: $n, after: $cursor) {
            repositoryCount
            pageInfo { hasNextPage endCursor }
            nodes {
              __typename
              ... on Repository {
                databaseId nameWithOwner url description stargazerCount forkCount
                primaryLanguage { name } createdAt pushedAt updatedAt isArchived isFork
                licenseInfo { spdxId name } homepageUrl defaultBranchRef { name }
                repositoryTopics(first: 20) { nodes { topic { name } } }
              }
            }
          }
        }
        """
        data = self.graphql(
            gql, {"q": query, "n": min(per_page, 100), "cursor": cursor}
        )
        search = data.get("search") or {}
        nodes = search.get("nodes") or []
        repos = [Repo.from_graphql(n) for n in nodes if n]
        page_info = search.get("pageInfo") or {}
        next_cursor = (
            page_info.get("endCursor") if page_info.get("hasNextPage") else None
        )
        return repos, int(search.get("repositoryCount") or 0), next_cursor

    # ---------------------------------------------------- GitHub Trending hints
    @staticmethod
    def parse_trending_html(html: str) -> list[str]:
        """Extract ``owner/repo`` links from a GitHub Trending HTML page."""
        pattern = re.compile(r'<h2 class="h3 lh-condensed">\s*<a\b[^>]*href="/([^"]+)"')
        names: list[str] = []
        seen: set[str] = set()
        for match in pattern.finditer(html or ""):
            name = match.group(1).split("?", 1)[0].split("#", 1)[0].strip("/")
            if "/" not in name or name in seen:
                continue
            seen.add(name)
            names.append(name)
        return names

    def github_trending_repos(
        self, language: str | None = None, period: str = "weekly"
    ) -> list[str]:
        """Read GitHub Trending as a discovery hint (no stable public API)."""
        if self.settings.offline:
            raise OfflineError("Offline mode is enabled")
        if period not in {"daily", "weekly", "monthly"}:
            raise ValueError(f"Unknown trending period: {period!r}")
        url = "https://github.com/trending"
        if language:
            url += f"/{quote(language, safe='')}"
        response = self._client.get(
            url,
            params={"since": period},
            headers={
                "User-Agent": self.settings.user_agent,
                "Accept": "text/html",
            },
        )
        if response.status_code != 200:
            raise GitHubError(
                f"GitHub Trending returned {response.status_code}",
                status=response.status_code,
                url=str(response.request.url),
            )
        return self.parse_trending_html(response.text)

    # ------------------------------------------------------- OSS Insight hints
    def oss_insight_trends(
        self, period: str = "past_week", language: str | None = None
    ) -> OssInsightResult:
        if self.settings.offline:
            raise OfflineError("Offline mode is enabled")
        params = {"period": period}
        if language:
            params["language"] = language
        response = self._client.get(
            "https://api.ossinsight.io/v1/trends/repos/",
            params=params,
            headers={"User-Agent": self.settings.user_agent},
        )
        if response.status_code != 200:
            raise GitHubError(
                f"OSS Insight returned {response.status_code}",
                status=response.status_code,
            )
        payload = response.json()
        quality = payload.get("data_quality") or {}
        data = payload.get("data") or {}
        rows = data.get("rows") or []
        note = quality.get("reason") or ""
        available = bool(rows) and quality.get("status") != "unavailable"
        return OssInsightResult(rows=rows, available=available, note=note)

    def rate_limit(self) -> dict[str, Any]:
        return self._get_json(f"{self.settings.api_url}/rate_limit")

    def refresh_rate_limits(self) -> list[dict[str, Any]]:
        """Probe /rate_limit once per effective token; return one row each.

        Deliberately NOT built on ``_raw_request``: a probe that rotated or
        slept would measure the wrong token and take minutes. Each row is one
        unconditional GET with exactly that token's Authorization header (or
        none, for the anonymous entry), so the result is attributable and fast.
        The rows feed ``Database.update_github_account_status`` — keyed by
        ``token_tail``, the same identity the accounts table shows — and a 401
        is reported as ``ok=False`` with the reason spelled out, which the
        caller persists as status='invalid' (the client itself never writes to
        the database).

        A transport error or unparseable body is a per-token failure row, not an
        exception: one dead account must not hide the state of the others.
        """
        try:
            self.settings.require_online()  # same gate every network path uses
        except RuntimeError as exc:
            raise OfflineError(str(exc)) from exc
        rows: list[dict[str, Any]] = []
        for token in self._tokens:
            tail = self._token_tail(token)
            headers = {
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": self.settings.api_version,
                "User-Agent": self.settings.user_agent,
            }
            if token is not None:
                headers["Authorization"] = f"Bearer {token}"
            row: dict[str, Any] = {
                "token_tail": tail,
                "ok": False,
                "error": None,
                "core_remaining": None,
                "core_limit": None,
                "core_reset": None,
                "search_remaining": None,
                "search_limit": None,
                "search_reset": None,
            }
            try:
                response = self._client.get(
                    f"{self.settings.api_url}/rate_limit", headers=headers
                )
            except httpx.TransportError as exc:
                row["error"] = f"transport error: {exc}"
                rows.append(row)
                continue
            if response.status_code == 401:
                row["error"] = (
                    "Token rejected by GitHub (401): bad credentials or revoked."
                )
                rows.append(row)
                continue
            if not 200 <= response.status_code < 300:
                row["error"] = (
                    f"GitHub returned {response.status_code} for /rate_limit."
                )
                rows.append(row)
                continue
            try:
                payload = response.json()
            except ValueError:
                row["error"] = "GitHub returned a non-JSON /rate_limit body."
                rows.append(row)
                continue
            resources = payload.get("resources") or {}
            core = resources.get("core") or {}
            search = resources.get("search") or {}
            row.update(
                {
                    "ok": True,
                    "core_remaining": core.get("remaining"),
                    "core_limit": core.get("limit"),
                    "core_reset": _epoch_to_iso_z(core.get("reset")),
                    "search_remaining": search.get("remaining"),
                    "search_limit": search.get("limit"),
                    "search_reset": _epoch_to_iso_z(search.get("reset")),
                }
            )
            rows.append(row)
        return rows
