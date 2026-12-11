"""Tests for the GitHub API client using an in-process MockTransport."""

from __future__ import annotations

from dataclasses import replace
from datetime import date
import json
from pathlib import Path

import httpx
import pytest

from github_tool.config import API_VERSION, Settings
from github_tool.github import (
    GitHubClient,
    GitHubError,
    OfflineError,
)
from github_tool.models import RateLimit


FIXTURES = Path(__file__).parent / "fixtures"
SEARCH_URL = "https://api.github.com/search/repositories"


def load_fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def build_client(settings: Settings, handler, db=None):
    sleeps: list[float] = []
    client = GitHubClient(
        settings,
        transport=httpx.MockTransport(handler),
        cache=db,
        sleep=lambda seconds: sleeps.append(seconds),
        clock=lambda: 1_000.0,
    )
    return client, sleeps


RATE_HEADERS = {
    "X-RateLimit-Limit": "30",
    "X-RateLimit-Remaining": "29",
    "X-RateLimit-Reset": "1234567890",
    "X-RateLimit-Resource": "search",
}


def test_search_parses_fields_headers_auth_and_params(settings):
    search = load_fixture("search_repositories.json")
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["request"] = request
        return httpx.Response(
            200, json=search, headers={**RATE_HEADERS, "ETag": 'W/"search-1"'}
        )

    client, _ = build_client(settings, handler)
    try:
        page = client.search_repositories(
            "topic:rag language:Python", sort="stars", order="desc", page=2
        )
    finally:
        client.close()

    assert page.total_count == 2
    assert len(page.items) == 2
    first = page.items[0]
    assert first.id == 101
    assert first.full_name == "acme/ragkit"
    assert first.url == "https://github.com/acme/ragkit"
    assert first.language == "Python"
    assert first.stars == 1234 and first.forks == 56
    assert first.topics == ["rag", "llm"]
    assert first.license == "MIT"
    assert first.created_at == "2025-01-01T00:00:00Z"
    assert page.rate_limit == RateLimit(
        limit=30, remaining=29, reset=1234567890, resource="search"
    )
    assert client.rate_limits["search"].remaining == 29
    assert page.etag == 'W/"search-1"'
    assert page.from_cache is False

    request = seen["request"]
    assert request.headers["Authorization"] == "Bearer test-token"
    assert request.headers["X-GitHub-Api-Version"] == API_VERSION
    assert request.url.params["q"] == "topic:rag language:Python"
    assert request.url.params["sort"] == "stars"
    assert request.url.params["order"] == "desc"
    assert request.url.params["per_page"] == str(settings.search_per_page)
    assert request.url.params["page"] == "2"


def test_etag_cache_304_returns_cached_items(settings, db):
    search = load_fixture("search_repositories.json")
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.headers.get("If-None-Match") == 'W/"search-1"':
            return httpx.Response(304, headers=RATE_HEADERS)
        return httpx.Response(
            200, json=search, headers={**RATE_HEADERS, "ETag": 'W/"search-1"'}
        )

    client, _ = build_client(settings, handler, db=db)
    try:
        first = client.search_repositories("rag")
        second = client.search_repositories("rag")
    finally:
        client.close()

    assert first.from_cache is False
    assert first.etag == 'W/"search-1"'
    assert second.from_cache is True
    assert [r.full_name for r in second.items] == [r.full_name for r in first.items]
    assert second.etag == 'W/"search-1"'
    assert "If-None-Match" not in calls[0].headers
    assert calls[1].headers["If-None-Match"] == 'W/"search-1"'
    # Cache key includes the sorted query parameters; at minimum the URL is cached.
    with db.connect() as conn:
        rows = conn.execute("SELECT url, etag FROM http_cache").fetchall()
    assert rows and rows[0]["etag"] == 'W/"search-1"'


def test_retry_after_429_is_honoured(settings):
    search = load_fixture("search_repositories.json")
    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        if attempts["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "1"})
        return httpx.Response(200, json=search, headers=RATE_HEADERS)

    client, sleeps = build_client(settings, handler)
    try:
        page = client.search_repositories("rag")
    finally:
        client.close()

    assert page.total_count == 2
    assert sleeps == [1.0]
    assert attempts["n"] == 2


def test_retries_are_bounded_then_raise(settings):
    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        return httpx.Response(500, text="server error")

    client, sleeps = build_client(settings, handler)
    try:
        with pytest.raises(GitHubError) as excinfo:
            client.search_repositories("rag")
    finally:
        client.close()

    assert excinfo.value.status == 500
    assert attempts["n"] == settings.max_retries + 1
    assert len(sleeps) == settings.max_retries


def test_transport_errors_are_retried_then_succeed(settings):
    """A dropped connection is retried like a 5xx, not fatal to a long crawl."""
    search = load_fixture("search_repositories.json")
    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise httpx.RemoteProtocolError(
                "Server disconnected without sending a response."
            )
        return httpx.Response(200, json=search, headers=RATE_HEADERS)

    client, sleeps = build_client(settings, handler)
    try:
        page = client.search_repositories("rag")
    finally:
        client.close()

    assert page.total_count == 2
    assert attempts["n"] == 2
    assert sleeps == [2.0]


def test_transport_errors_are_bounded_then_raise(settings):
    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        raise httpx.ReadTimeout("timed out")

    client, sleeps = build_client(settings, handler)
    try:
        with pytest.raises(GitHubError) as excinfo:
            client.search_repositories("rag")
    finally:
        client.close()

    assert attempts["n"] == settings.max_retries + 1
    assert len(sleeps) == settings.max_retries
    assert "timed out" in str(excinfo.value)


def test_readme_raw_etag_304_404_and_truncation(settings):
    readme_calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        readme_calls.append(request)
        etag = request.headers.get("If-None-Match")
        if request.url.path.endswith("/readme"):
            if etag == '"r1"':
                return httpx.Response(304, headers=RATE_HEADERS)
            if request.url.path.startswith("/repos/missing/"):
                return httpx.Response(404, headers=RATE_HEADERS)
            return httpx.Response(
                200, text="# Demo\n", headers={**RATE_HEADERS, "ETag": '"r1"'}
            )
        return httpx.Response(404)

    client, _ = build_client(settings, handler)
    try:
        raw = client.get_readme("acme/ragkit")
        unchanged = client.get_readme("acme/ragkit", etag=raw.etag)
        missing = client.get_readme("missing/repo")
    finally:
        client.close()

    assert raw.text == "# Demo\n"
    assert raw.etag == '"r1"'
    assert raw.not_modified is False
    assert unchanged.text is None
    assert unchanged.not_modified is True
    assert missing.text is None
    assert missing.not_modified is False
    assert readme_calls[0].headers["Accept"] == "application/vnd.github.raw+json"

    small = replace(settings, readme_max_bytes=5)
    client, _ = build_client(
        small,
        lambda request: httpx.Response(
            200, text="0123456789", headers={"ETag": '"r2"'}
        ),
    )
    try:
        truncated = client.get_readme("acme/ragkit")
    finally:
        client.close()
    assert truncated.text == "01234"


def test_star_history_filters_and_stops_pagination(settings):
    history = load_fixture("star_history.json")
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=history, headers=RATE_HEADERS)

    client, _ = build_client(settings, handler)
    try:
        days = client.star_history(101, weeks_back=2, today=date(2026, 11, 24))
    finally:
        client.close()

    by_day = {d.day: d.gained for d in days}
    assert len(by_day) == 8
    # Week starting 2026-11-09: the 9th is older than the 2-week cutoff.
    assert date(2026, 11, 9) not in by_day
    assert by_day[date(2026, 11, 10)] == 2
    assert by_day[date(2026, 11, 15)] == 7
    # Week starting 2026-11-23: days after "today" are filtered out.
    assert by_day[date(2026, 11, 23)] == 20
    assert by_day[date(2026, 11, 24)] == 21
    assert max(by_day) == date(2026, 11, 24)
    assert len(requests) == 1
    assert requests[0].url.params["page"] == "1"
    assert requests[0].url.params["per_page"] == "30"


def test_graphql_repo_stats_batches_and_parses(settings):
    payload = load_fixture("graphql_repo_stats.json")
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=payload)

    client, _ = build_client(settings, handler)
    try:
        repos = client.repo_stats(["acme/ragkit", "acme/ragflow"])
    finally:
        client.close()

    assert len(requests) == 1
    assert requests[0].method == "POST"
    body = json.loads(requests[0].content)
    assert body["variables"]["o0"] == "acme"
    assert body["variables"]["n1"] == "ragflow"
    assert [r.id for r in repos] == [101, 102]
    assert repos[0].full_name == "acme/ragkit"
    assert repos[0].topics == ["rag", "llm"]
    assert repos[0].language == "Python"
    assert repos[1].archived is True


def test_graphql_errors_raise(settings):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"errors": [{"message": "bad query"}]})

    client, _ = build_client(settings, handler)
    try:
        with pytest.raises(GitHubError):
            client.repo_stats(["acme/ragkit"])
    finally:
        client.close()


def test_oss_insight_unavailable_fixture(settings):
    payload = load_fixture("oss_insight_unavailable.json")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.ossinsight.io"
        return httpx.Response(200, json=payload)

    client, _ = build_client(settings, handler)
    try:
        result = client.oss_insight_trends(period="past_week", language="Python")
    finally:
        client.close()

    assert result.available is False
    assert "unavailable since 2026-03-01" in result.note
    assert result.rows and result.rows[0]["repo_name"] == "acme/ragkit"


def test_offline_settings_never_touch_transport(db):
    calls = {"n": 0}

    def handler(
        request: httpx.Request,
    ) -> httpx.Response:  # pragma: no cover - must not run
        calls["n"] += 1
        raise AssertionError("transport must not be called in offline mode")

    offline = Settings(
        db_path=db.path,
        token="test-token",
        search_min_interval=0.0,
        offline=True,
    )
    client, _ = build_client(offline, handler, db=db)
    try:
        with pytest.raises(RuntimeError) as excinfo:
            client.search_repositories("rag")
    finally:
        client.close()
    assert calls["n"] == 0
    # OfflineError is a RuntimeError subtype raised before the transport runs.
    assert isinstance(excinfo.value, RuntimeError)
    assert isinstance(excinfo.value, OfflineError)


def test_offline_settings_raise_offline_error_before_transport(db):
    def handler(
        request: httpx.Request,
    ) -> httpx.Response:  # pragma: no cover - must not run
        raise AssertionError("transport must not be called in offline mode")

    offline = Settings(
        db_path=db.path,
        token="test-token",
        search_min_interval=0.0,
        offline=True,
    )
    client, _ = build_client(offline, handler, db=db)
    try:
        with pytest.raises(OfflineError):
            client.search_repositories("rag")
    finally:
        client.close()


def test_search_omits_sort_when_the_caller_has_no_preference(settings):
    """`sort=None` must not be sent as an empty `sort=` parameter.

    GitHub's default ordering (best match) is the *absence* of the parameter, so
    `crawl --order-by best-match` maps to no sort at all. Sending `sort=` is a
    value the API happens to tolerate and stricter builds reject, and it also
    desynchronises the ETag cache key from the request URL.
    """
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(
            200, json={"total_count": 1, "items": []}, headers=RATE_HEADERS
        )

    client, _ = build_client(settings, handler)
    client.search_repositories("topic:rag", sort=None, order=None)
    client.search_repositories("topic:rag", sort="stars", order="desc")
    client.search_repositories("topic:rag", sort="updated", order="desc")

    assert "sort=" not in seen[0]
    assert "order=" not in seen[0]
    assert "per_page=100" in seen[0]
    assert "sort=stars&order=desc" in seen[1]
    assert "sort=updated&order=desc" in seen[2]


# ------------------------------------------------------- multi-account pool
def build_token_client(settings: Settings, handler, tokens):
    """Like build_client, but with an explicit extra-token rotation pool."""
    sleeps: list[float] = []
    client = GitHubClient(
        settings,
        transport=httpx.MockTransport(handler),
        sleep=lambda seconds: sleeps.append(seconds),
        clock=lambda: 1_000.0,
        tokens=tokens,
    )
    return client, sleeps


def test_token_rotation_switches_to_next_token_without_sleep(settings):
    """First token exhausted -> the second one serves the request immediately.

    The whole point of the pool: a spent account must not cost a crawl its
    reset window. Rotation is not a retry, so it neither sleeps nor charges the
    retry budget.
    """
    search = load_fixture("search_repositories.json")
    auths: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        auths.append(request.headers.get("Authorization"))
        if len(auths) == 1:
            return httpx.Response(
                403,
                headers={
                    "X-RateLimit-Limit": "30",
                    "X-RateLimit-Remaining": "0",
                    "X-RateLimit-Reset": "1234567890",
                    "X-RateLimit-Resource": "search",
                },
                text="API rate limit exceeded",
            )
        return httpx.Response(200, json=search, headers=RATE_HEADERS)

    tuned = replace(settings, token="token-aaaa1111")
    client, sleeps = build_token_client(tuned, handler, tokens=["token-bbbb2222"])
    try:
        page = client.search_repositories("rag")
    finally:
        client.close()

    assert page.total_count == 2
    assert sleeps == []  # no long sleep: the second token had quota
    assert auths[0] == "Bearer token-aaaa1111"
    assert auths[1] == "Bearer token-bbbb2222"
    # Per-token bookkeeping is separate from the backward-compatible global one.
    assert client.account_rate_limits["1111"]["search"].remaining == 0
    assert client.account_rate_limits["2222"]["search"].remaining == 29
    assert client.rate_limits["search"].remaining == 29
    assert client.token_tails() == ["1111", "2222"]


def test_secondary_rate_limit_rotates_too(settings):
    """A secondary-limit 403 (Retry-After with quota remaining) also rotates."""
    search = load_fixture("search_repositories.json")
    auths: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        auths.append(request.headers.get("Authorization"))
        if len(auths) == 1:
            return httpx.Response(
                403,
                headers={
                    **RATE_HEADERS,
                    "Retry-After": "60",
                },
                text="You have exceeded a secondary rate limit",
            )
        return httpx.Response(200, json=search, headers=RATE_HEADERS)

    tuned = replace(settings, token="token-aaaa1111")
    client, sleeps = build_token_client(tuned, handler, tokens=["token-bbbb2222"])
    try:
        page = client.search_repositories("rag")
    finally:
        client.close()

    assert page.total_count == 2
    assert sleeps == []
    assert auths[0] == "Bearer token-aaaa1111"
    assert auths[1] == "Bearer token-bbbb2222"


def test_all_tokens_spent_falls_back_to_soonest_reset_wait(settings):
    """Every token spent -> the pool waits out the SOONEST known reset.

    The wait is keyed to the account that recovers first, not to whichever
    token happened to trip the limit; after the wait the request is retried on
    the token the cursor stopped at.
    """
    search = load_fixture("search_repositories.json")
    auths: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        auths.append(request.headers.get("Authorization"))
        if len(auths) <= 2:
            reset = "1234567890" if len(auths) == 1 else "1050"
            return httpx.Response(
                403,
                headers={
                    "X-RateLimit-Limit": "30",
                    "X-RateLimit-Remaining": "0",
                    "X-RateLimit-Reset": reset,
                    "X-RateLimit-Resource": "search",
                },
                text="API rate limit exceeded",
            )
        return httpx.Response(200, json=search, headers=RATE_HEADERS)

    tuned = replace(settings, token="token-aaaa1111")
    client, sleeps = build_token_client(tuned, handler, tokens=["token-bbbb2222"])
    try:
        page = client.search_repositories("rag")
    finally:
        client.close()

    assert page.total_count == 2
    # Clock is fixed at 1000.0; the soonest reset (1050) means a 51s wait —
    # NOT the first token's year-2009 reset, and NOT the 60s Retry-After of a
    # secondary limit.
    assert sleeps == [51.0]
    assert auths == [
        "Bearer token-aaaa1111",
        "Bearer token-bbbb2222",
        "Bearer token-bbbb2222",
    ]


def test_plain_forbidden_403_never_rotates(settings):
    """A 403 that is not about rate limits must not burn through the pool.

    A missing scope or a read-only token fails identically on every account;
    rotating would just fail five times as fast and look like progress.
    """
    auths: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        auths.append(request.headers.get("Authorization"))
        return httpx.Response(
            403, headers=RATE_HEADERS, text="Resource not accessible by integration"
        )

    tuned = replace(settings, token="token-aaaa1111")
    client, sleeps = build_token_client(tuned, handler, tokens=["token-bbbb2222"])
    try:
        with pytest.raises(GitHubError) as excinfo:
            client.search_repositories("rag")
    finally:
        client.close()

    assert excinfo.value.status == 403
    assert len(auths) == settings.max_retries + 1
    assert set(auths) == {"Bearer token-aaaa1111"}
    assert sleeps == [2.0, 4.0, 8.0]  # ordinary bounded backoff, no rotation


def test_token_pool_is_deduplicated_preserving_order_and_anon_has_no_auth(settings):
    """settings.token wins the head slot; duplicates are dropped; an empty
    pool degrades to exactly today's anonymous behaviour."""
    tuned = replace(settings, token="test-token")
    client, _ = build_token_client(
        tuned, lambda request: httpx.Response(200), tokens=["ghp_bbbb2222", "test-token"]
    )
    try:
        assert client.token_tails() == ["oken", "2222"]
    finally:
        client.close()

    anonymous = replace(settings, token=None)
    anon_auths: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        anon_auths.append(request.headers.get("Authorization"))
        return httpx.Response(
            200, json={"total_count": 0, "items": []}, headers=RATE_HEADERS
        )

    anon_client, _ = build_client(anonymous, handler)
    try:
        anon_client.search_repositories("rag")
    finally:
        anon_client.close()
    assert anon_client.token_tails() == ["anon"]
    assert anon_auths == [None]


def test_refresh_rate_limits_probes_each_token_and_flags_401(settings):
    """One /rate_limit GET per token, each attributable, 401 -> ok=False."""
    payloads: dict[str | None, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("Authorization")
        if auth == "Bearer token-bbbb2222":
            return httpx.Response(401, json={"message": "Bad credentials"})
        payloads[auth] = True
        return httpx.Response(
            200,
            json={
                "resources": {
                    "core": {"limit": 5000, "remaining": 4999, "reset": 1234567890},
                    "search": {"limit": 30, "remaining": 29, "reset": 1234567890},
                }
            },
        )

    tuned = replace(settings, token="token-aaaa1111")
    client, _ = build_token_client(tuned, handler, tokens=["token-bbbb2222"])
    try:
        rows = client.refresh_rate_limits()
    finally:
        client.close()

    assert len(rows) == 2
    good, bad = rows
    assert good == {
        "token_tail": "1111",
        "ok": True,
        "error": None,
        "core_remaining": 4999,
        "core_limit": 5000,
        # 1234567890 epoch, as the accounts table stores it.
        "core_reset": "2009-02-13T23:31:30Z",
        "search_remaining": 29,
        "search_limit": 30,
        "search_reset": "2009-02-13T23:31:30Z",
    }
    assert bad["token_tail"] == "2222"
    assert bad["ok"] is False
    assert "401" in bad["error"]
    assert bad["core_remaining"] is None and bad["core_reset"] is None
    # No token ever appeared outside an Authorization header.
    assert not any("token-" in json.dumps(row) for row in rows)
    assert payloads == {"Bearer token-aaaa1111": True}


def test_revoked_401_rotates_to_next_token_and_stays_dead(settings):
    """A revoked token (401 Bad credentials) leaves the pool permanently.

    Unlike an exhausted quota a revocation never recovers, so the client must
    not wedge every request on it: the first call rotates to the healthy
    token, and later calls start there without ever touching the dead one.
    """
    search = load_fixture("search_repositories.json")
    auths: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        auths.append(request.headers.get("Authorization"))
        if auths[-1] == "Bearer token-dead0000":
            return httpx.Response(401, json={"message": "Bad credentials"})
        return httpx.Response(200, json=search, headers=RATE_HEADERS)

    tuned = replace(settings, token="token-dead0000")
    client, sleeps = build_token_client(tuned, handler, tokens=["token-good1234"])
    try:
        first = client.search_repositories("rag")
        second = client.search_repositories("rag")
    finally:
        client.close()

    assert first.total_count == 2 and second.total_count == 2
    assert sleeps == []  # rotation on revocation is immediate, like exhaustion
    # Call 1 hits the dead token then succeeds on the good one; call 2 starts
    # (and stays) on the good token — the dead one is out of the pool.
    assert auths == [
        "Bearer token-dead0000",
        "Bearer token-good1234",
        "Bearer token-good1234",
    ]


def test_revoked_single_token_401_raises_immediately(settings):
    """No fallback token: a 401 raises at once instead of retrying a token
    GitHub has rejected — retrying a revocation is never useful."""
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(401, json={"message": "Bad credentials"})

    tuned = replace(settings, token="token-dead0000")
    client, sleeps = build_token_client(tuned, handler, tokens=[])
    try:
        with pytest.raises(GitHubError) as excinfo:
            client.search_repositories("rag")
    finally:
        client.close()

    assert excinfo.value.status == 401
    assert "0000" in str(excinfo.value)  # tail only, never the full token
    assert "token-dead0000" not in str(excinfo.value)
    assert calls == [1]  # a rejected credential is not retried
    assert sleeps == []


def test_search_throttle_spreads_across_accounts(settings):
    """The 30 searches/minute budget is per account, so the throttle must be.

    With two tokens the pool serves alternating searches on each credential:
    the first two requests go out immediately (one per account), and only when
    both accounts' budgets are warm does a request sleep — half of what a
    single account would have waited by the fourth request.
    """
    search = load_fixture("search_repositories.json")
    auths: list[str | None] = []
    clock = {"now": 1_000.0}

    def handler(request: httpx.Request) -> httpx.Response:
        auths.append(request.headers.get("Authorization"))
        return httpx.Response(200, json=search, headers=RATE_HEADERS)

    def advancing_sleep(seconds: float) -> None:
        clock["now"] += seconds  # a real sleep lets the budget recover

    sleeps: list[float] = []
    tuned = replace(settings, search_min_interval=2.0)
    client = GitHubClient(
        tuned,
        transport=httpx.MockTransport(handler),
        sleep=lambda seconds: (sleeps.append(seconds), advancing_sleep(seconds)),
        clock=lambda: clock["now"],
        tokens=["token-bbbb2222"],
    )
    try:
        for _ in range(4):
            client.search_repositories("rag")
    finally:
        client.close()

    # The settings token and the stored account alternate — the pool spreads
    # the load instead of stacking every request on one credential.
    assert auths == [
        "Bearer test-token",
        "Bearer token-bbbb2222",
        "Bearer test-token",
        "Bearer token-bbbb2222",
    ]
    # Third call: both budgets warm, the soonest-ready account is 2s away.
    # Fourth call: the other account's budget recovered during that sleep.
    assert sleeps == [2.0]
    # Per-account bookkeeping, not a single global stamp.
    assert client._token_last_search == {"oken": 1002.0, "2222": 1002.0}


def test_search_throttle_single_token_matches_legacy_behaviour(settings):
    """One account: the throttle is the old global sleep, exactly."""
    search = load_fixture("search_repositories.json")
    clock = {"now": 1_000.0}
    auths: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        auths.append(request.headers.get("Authorization"))
        return httpx.Response(200, json=search, headers=RATE_HEADERS)

    sleeps: list[float] = []
    tuned = replace(settings, search_min_interval=2.0)
    client = GitHubClient(
        tuned,
        transport=httpx.MockTransport(handler),
        sleep=lambda seconds: (sleeps.append(seconds), clock.__setitem__("now", clock["now"] + seconds)),
        clock=lambda: clock["now"],
    )
    try:
        client.search_repositories("rag")
        client.search_repositories("rag")
    finally:
        client.close()

    assert auths == ["Bearer test-token", "Bearer test-token"]
    assert sleeps == [2.0]  # first request free, second waits the interval
