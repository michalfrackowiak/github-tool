"""Tests for the Phase 3 crawler. No live network is used."""

from __future__ import annotations

from datetime import date, datetime
import hashlib
import re

import pytest

from github_tool import keywords
from github_tool.config import Settings
from github_tool.crawler import (
    DEFAULT_COUNT_CALLS_PER_CELL,
    Crawler,
    CrawlOptions,
    keyword_variants,
    parse_iso_date,
    projected_count_calls,
)
from github_tool.db import Database
from github_tool.github import OfflineError
from github_tool.keywords import CrawlProfile
from github_tool.models import ReadmeResult, Repo, SearchPage


def make_repo(repo_id: int, *, stars: int = 100, name: str | None = None) -> Repo:
    full_name = name or f"owner{repo_id}/repo{repo_id}"
    return Repo(
        id=repo_id,
        full_name=full_name,
        url=f"https://github.com/{full_name}",
        stars=stars,
        forks=1,
        language="Python",
    )


class FakeClient:
    """A configurable stand-in for GitHubClient."""

    def __init__(
        self,
        *,
        search_results: dict[tuple[str, int], list[Repo]] | None = None,
        total_counts: dict[str, int] | None = None,
        readme_results: dict[str, object] | None = None,
        search_error: Exception | None = None,
    ):
        self.search_results = search_results or {}
        self.total_counts = total_counts or {}
        self.readme_results = readme_results or {}
        self.search_calls: list[tuple[str, int]] = []
        # (sort, order) as the crawler passed them, so a steering change is
        # visible instead of assumed.
        self.sort_calls: list[tuple[str | None, str | None]] = []
        self.readme_calls: list[tuple[str, str | None]] = []
        self.graphql_calls: list[tuple[str, str | None]] = []
        self.count_calls: list[str] = []
        self.fail_page: tuple[str, int] | None = None
        self.search_error: Exception | None = search_error
        self.graphql_pages: list[tuple[list[Repo], int, str | None]] = []

    def search_repositories(
        self,
        query: str,
        *,
        sort: str | None = "stars",
        order: str = "desc",
        per_page: int | None = None,
        page: int = 1,
    ) -> SearchPage:
        self.search_calls.append((query, page))
        self.sort_calls.append((sort, order))
        if self.search_error is not None:
            raise self.search_error
        if self.fail_page == (query, page):
            raise KeyboardInterrupt
        items = list(self.search_results.get((query, page), []))
        total = int(self.total_counts.get(query, 0))
        if total == 0 and items:
            total = len(items)
        return SearchPage(items=items, total_count=total)

    def count_search(self, query: str) -> int:
        self.count_calls.append(query)
        return int(self.total_counts.get(query, 0))

    def get_readme(self, full_name: str, etag: str | None = None) -> ReadmeResult:
        self.readme_calls.append((full_name, etag))
        value = self.readme_results.get(full_name)
        if callable(value):
            return value(etag)
        if value is None:
            return ReadmeResult(None, None)
        return value  # type: ignore[return-value]

    def search_graphql(
        self,
        query: str,
        *,
        per_page: int = 100,
        cursor: str | None = None,
    ) -> tuple[list[Repo], int, str | None]:
        idx = len(self.graphql_calls)
        self.graphql_calls.append((query, cursor))
        if idx < len(self.graphql_pages):
            return self.graphql_pages[idx]
        return [], 0, None


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "t.db")
    database.initialize()
    return database


@pytest.fixture
def settings(tmp_path):
    return Settings(db_path=tmp_path / "t.db", search_min_interval=0.0, offline=False)


def seed_run(db: Database, slices: list[dict], profile: str = "tiny") -> str:
    run_id = db.start_run(profile)
    db.add_slices(run_id, slices)
    return run_id


def one_slice(query: str, keyword: str, total_count: int = 0) -> dict:
    return {
        "query": query,
        "keyword": keyword,
        "language": "Python",
        "total_count": total_count,
        "estimated_count": total_count,
        "overflow": False,
    }


def test_resume_switching_discovery_restarts_pagination(db, settings):
    query = "rag language:Python"
    run_id = seed_run(db, [one_slice(query, "rag", total_count=1000)])
    slice_id = db.pending_slices(run_id)[0]["id"]
    db.update_slice(slice_id, pages_done=2, status="running")
    client = FakeClient()
    client.graphql_pages = [
        ([make_repo(i + 1)], 1000, f"cursor-{i + 1}") for i in range(10)
    ]

    summary = Crawler(settings, db, client).run(
        resume=run_id,
        discovery="graphql",
        fetch_readmes=False,
        max_pages_per_slice=10,
    )

    assert summary.status == "completed"
    assert client.graphql_calls[0] == (query, None)
    assert len(client.graphql_calls) == 10
    assert db.slice_counts(run_id) == {"done": 1}


def test_successful_resume_clears_previous_error(db, settings):
    query = "rag language:Python"
    run_id = seed_run(db, [one_slice(query, "rag", total_count=1)])
    db.update_run(run_id, status="failed", error="boom")
    client = FakeClient(
        search_results={(query, 1): [make_repo(1)]}, total_counts={query: 1}
    )

    summary = Crawler(settings, db, client).run(resume=run_id, fetch_readmes=False)

    assert summary.status == "completed"
    assert db.get_run(run_id)["error"] is None


# --------------------------------------------------------------- planning
def test_plan_profile_creates_and_persists_slices(monkeypatch, db, settings):
    monkeypatch.setitem(
        keywords.PROFILES,
        "tiny",
        CrawlProfile("tiny", ("rag",), ("Python",), min_stars=20, fetch_readmes=False),
    )
    client = FakeClient()
    crawler = Crawler(settings, db, client)

    slices = crawler.plan_profile("tiny")

    # 2 variants; each count is under the 1,000 cap, so one slice per variant.
    assert len(slices) == 2
    assert all(s.keyword == "rag" and s.language == "Python" for s in slices)
    assert len({s.query for s in slices}) == len(slices)

    started: list[str] = []
    phases: list[str] = []
    summary = crawler.run(
        profile="tiny",
        fetch_readmes=False,
        max_slices=1,
        on_run_start=started.append,
        on_progress=phases.append,
    )
    assert started == [summary.run_id]
    assert phases[:2] == ["planning", "crawling"]
    assert "finalizing" in phases
    assert summary.slices_total == 2
    assert summary.status == "paused"  # max_slices left work behind
    assert sum(db.slice_counts(summary.run_id).values()) == 2


def test_plan_profile_forwards_every_steering_option(monkeypatch, db, settings):
    monkeypatch.setitem(
        keywords.PROFILES,
        "tiny",
        CrawlProfile("tiny", ("rag",), ("Python",), min_stars=20, fetch_readmes=False),
    )
    options = CrawlOptions(
        min_stars=50,
        max_stars=5000,
        created_after=date(2025, 1, 1),
        pushed_after=date(2026, 1, 1),
        license="mit",
        exclude_archived=True,
        in_readme=True,
        include_forks=True,
    )
    slices = Crawler(settings, db, FakeClient()).plan_profile("tiny", options=options)

    assert slices
    for sl in slices:
        assert "in:readme" in sl.query and "fork:true" in sl.query
        assert "pushed:>=2026-01-01" in sl.query
        assert "license:mit" in sl.query
        assert "archived:false" in sl.query
        assert sl.query.count("stars:") == 1
        ceiling = re.search(r"stars:(\d+)\.\.(\d+)|stars:<=(\d+)", sl.query)
        assert ceiling is not None
        assert int(ceiling.group(2) or ceiling.group(3)) <= 5000
        made = re.search(r"created:(\d{4}-\d{2}-\d{2})", sl.query)
        if made:
            assert date.fromisoformat(made.group(1)) >= date(2025, 1, 1)


def test_a_resumed_run_keeps_the_steering_it_started_with(db, settings, monkeypatch):
    # The composed query is what the slices persist, so the query *is* the
    # steering: a resume must not re-plan and must not lose a qualifier.
    monkeypatch.setitem(
        keywords.PROFILES,
        "tiny",
        CrawlProfile("tiny", ("rag",), ("Python",), min_stars=20, fetch_readmes=False),
    )
    client = FakeClient()
    crawler = Crawler(settings, db, client)
    summary = crawler.run(
        profile="tiny",
        fetch_readmes=False,
        max_slices=1,
        options=CrawlOptions(min_stars=100, license="mit", exclude_archived=True),
    )
    assert summary.status == "paused"

    stored = db.pending_slices(summary.run_id)
    assert stored
    for sl in stored:
        assert "license:mit" in sl["query"]
        assert "archived:false" in sl["query"]
        assert "stars:>=100" in sl["query"]

    # Resume with different steering: the stored queries win, and nothing is
    # re-planned, so no further count call is made either.
    calls_before_resume = len(client.count_calls)
    resumed = crawler.run(
        profile="tiny",
        resume=summary.run_id,
        fetch_readmes=False,
        options=CrawlOptions(min_stars=9999, license="apache-2.0"),
    )
    assert resumed.status == "completed"
    assert len(client.count_calls) == calls_before_resume
    assert all("license:mit" in query for query, _page in client.search_calls)
    assert all("archived:false" in query for query, _page in client.search_calls)
    assert all(
        "license:apache-2.0" not in query for query, _page in client.search_calls
    )


def test_crawl_options_refuse_nonsense_steering():
    with pytest.raises(ValueError):
        CrawlOptions(min_stars=-1)
    with pytest.raises(ValueError):
        CrawlOptions(max_stars=-1)
    with pytest.raises(ValueError):
        CrawlOptions(min_stars=100, max_stars=50)
    with pytest.raises(ValueError):
        CrawlOptions(max_pages_per_slice=0)
    with pytest.raises(ValueError):
        CrawlOptions(slice_order="sideways")
    with pytest.raises(ValueError):
        CrawlOptions(license="mits")  # a typo is a search word, not a filter
    with pytest.raises(ValueError):
        CrawlOptions(created_after=date(2099, 1, 1))
    with pytest.raises(ValueError):
        CrawlOptions(pushed_after=datetime(2026, 9, 1))  # a timestamp, not a date


def test_parse_iso_date_rejects_a_malformed_date():
    assert parse_iso_date("2026-09-01") == date(2026, 9, 1)
    assert parse_iso_date("") is None
    assert parse_iso_date(None) is None
    for bad in ("09/01/2026", "2026-13-01", "last tuesday", "2026-09-01T00:00:00"):
        with pytest.raises(ValueError):
            parse_iso_date(bad)


def test_a_run_level_count_budget_bounds_the_planning_calls(monkeypatch, db, settings):
    monkeypatch.setitem(
        keywords.PROFILES,
        "tiny",
        CrawlProfile(
            "tiny",
            ("rag", "llm"),
            ("Python", "TypeScript"),
            min_stars=20,
            fetch_readmes=False,
            keyword_weights={"rag": 3, "llm": 1},
            count_call_budget=8,
        ),
    )

    class OverCapClient(FakeClient):
        """Every count is over the 1,000 cap, so the planner wants to split."""

        def count_search(self, query: str) -> int:
            self.count_calls.append(query)
            return 50_000

    crawler = Crawler(settings, db, OverCapClient())
    slices = crawler.plan_profile("tiny")

    profile = keywords.PROFILES["tiny"]
    projection = projected_count_calls(profile)
    queries = sum(
        len(profile.languages) * len(keyword_variants(slug))
        for slug in profile.keywords
    )
    # The budget is respected: without it this same profile would spend
    # DEFAULT_COUNT_CALLS_PER_CELL calls per keyword x language x variant. The
    # only thing a budget can never remove is the single count each query needs
    # to be planned at all, hence the max() below.
    assert len(crawler.client.count_calls) == projection
    assert projection == max(profile.count_call_budget, queries)
    assert projection < DEFAULT_COUNT_CALLS_PER_CELL * queries
    # Every query is still represented, just flagged instead of counted further.
    assert slices
    assert all(sl.query for sl in slices)


def test_unknown_profile_raises(db, settings):
    crawler = Crawler(settings, db, FakeClient())
    with pytest.raises(ValueError):
        crawler.plan_profile("does-not-exist")
    with pytest.raises(ValueError):
        crawler.run(profile="does-not-exist")


def test_invalid_discovery_raises(db, settings):
    crawler = Crawler(settings, db, FakeClient())
    with pytest.raises(ValueError):
        crawler.run(profile="default", discovery="bogus")


# ------------------------------------------------------------ slice ordering
def test_each_order_maps_to_one_rest_sort_pair():
    assert CrawlOptions(slice_order="stars").rest_sort == ("stars", "desc")
    assert CrawlOptions(slice_order="updated").rest_sort == ("updated", "desc")
    # best-match is GitHub's default: no sort parameter at all.
    assert CrawlOptions(slice_order="best-match").rest_sort == (None, None)


def test_rest_slice_order_steers_the_sort_parameter(db, settings):
    q = "topic:rag language:Python stars:>=20"
    client = FakeClient(search_results={(q, 1): [make_repo(1)]}, total_counts={q: 1})
    crawler = Crawler(settings, db, client)

    crawler.run(
        resume=seed_run(db, [one_slice(q, "rag", total_count=1)]),
        fetch_readmes=False,
        options=CrawlOptions(slice_order="stars"),
    )
    assert client.sort_calls == [("stars", "desc")]

    client.sort_calls.clear()
    crawler.run(
        resume=seed_run(db, [one_slice(q, "rag", total_count=1)]),
        fetch_readmes=False,
        options=CrawlOptions(slice_order="updated"),
    )
    assert client.sort_calls == [("updated", "desc")]


def test_best_match_order_omits_the_sort_parameter(db, settings):
    q = "topic:rag language:Python stars:>=20"
    run_id = seed_run(db, [one_slice(q, "rag", total_count=1)])
    client = FakeClient(search_results={(q, 1): [make_repo(1)]}, total_counts={q: 1})
    crawler = Crawler(settings, db, client)

    crawler.run(
        resume=run_id,
        fetch_readmes=False,
        options=CrawlOptions(slice_order="best-match"),
    )
    # GitHub's own default: no sort parameter at all, which is a different
    # request from sorting by stars.
    assert client.sort_calls == [(None, None)]


def test_graphql_discovery_has_no_sort_knob_and_ignores_the_order(db, settings):
    q = "topic:rag language:Python stars:>=20"

    def graphql_run(order_by: str):
        database = Database(settings.db_path)
        database.initialize()
        run = database.start_run("tiny")
        database.add_slices(run, [one_slice(q, "rag", total_count=5000)])
        client = FakeClient()
        client.graphql_pages = [([make_repo(1)], 5000, None)]
        summary = Crawler(settings, database, client).run(
            resume=run,
            fetch_readmes=False,
            discovery="graphql",
            options=CrawlOptions(slice_order=order_by),
        )
        assert summary.status == "completed"
        return client

    stars = graphql_run("stars")
    updated = graphql_run("updated")
    best = graphql_run("best-match")
    # The GraphQL path documents that it cannot sort: the same queries in the
    # same order, never a silently different ranking.
    assert [q for q, _cursor in updated.graphql_calls] == [
        q for q, _cursor in stars.graphql_calls
    ]
    assert [q for q, _cursor in best.graphql_calls] == [
        q for q, _cursor in stars.graphql_calls
    ]
    assert updated.graphql_calls == stars.graphql_calls


# ------------------------------------------------------------------- REST
def test_one_page_crawl_inserts_repo_and_completes(db, settings):
    repo = make_repo(1, stars=123)
    query = "topic:rag language:Python stars:>=20"
    run_id = seed_run(db, [one_slice(query, "rag", total_count=1)])
    client = FakeClient(
        search_results={(query, 1): [repo]},
        total_counts={query: 1},
        readme_results={repo.full_name: ReadmeResult("hello readme", "etag-1")},
    )
    crawler = Crawler(settings, db, client)

    summary = crawler.run(resume=run_id, fetch_readmes=True)

    assert summary.status == "completed"
    assert summary.slices_done == 1
    assert summary.pages_fetched == 1
    assert summary.repos_seen == 1
    assert summary.repos_inserted == 1
    assert summary.readmes_fetched == 1

    stored = db.get_repo(1)
    assert stored is not None
    assert stored.stars == 123
    assert stored.readme_text == "hello readme"
    assert stored.readme_etag == "etag-1"
    assert stored.readme_hash == hashlib.sha256(b"hello readme").hexdigest()
    assert db.keyword_counts() == {"rag": 1}

    run = db.get_run(run_id)
    assert run["status"] == "completed"
    assert run["finished_at"] is not None


def test_duplicate_repo_across_slices_stored_once_with_both_keywords(db, settings):
    repo = make_repo(7)
    q1 = "topic:rag language:Python stars:>=20"
    q2 = "topic:llm language:Python stars:>=20"
    run_id = seed_run(
        db,
        [one_slice(q1, "rag", total_count=1), one_slice(q2, "llm", total_count=1)],
    )
    client = FakeClient(
        search_results={(q1, 1): [repo], (q2, 1): [repo]},
        total_counts={q1: 1, q2: 1},
    )
    crawler = Crawler(settings, db, client)

    summary = crawler.run(resume=run_id, fetch_readmes=False)

    assert summary.status == "completed"
    assert summary.repos_seen == 2
    assert summary.repos_inserted == 1
    assert summary.repos_updated == 1
    assert db.count_repos() == 1
    assert db.keyword_counts() == {"rag": 1, "llm": 1}


def test_readme_conditional_etag_and_304_preserves_text(db, settings):
    repo = make_repo(3)
    query = "topic:rag language:Python stars:>=20"

    # First pass: fetch without a conditional ETag and store the text.
    run_id = seed_run(db, [one_slice(query, "rag", total_count=1)])
    client = FakeClient(
        search_results={(query, 1): [repo]},
        total_counts={query: 1},
        readme_results={repo.full_name: ReadmeResult("original", "etag-1")},
    )
    Crawler(settings, db, client).run(resume=run_id, fetch_readmes=True)
    assert client.readme_calls == [(repo.full_name, None)]
    assert db.get_repo(3).readme_text == "original"

    # Second pass: the client answers 304; the stored text must survive.
    run_id2 = seed_run(db, [one_slice(query, "rag", total_count=1)])
    client2 = FakeClient(
        search_results={(query, 1): [repo]},
        total_counts={query: 1},
        readme_results={
            repo.full_name: lambda etag: ReadmeResult(None, etag, not_modified=True)
        },
    )
    summary = Crawler(settings, db, client2).run(resume=run_id2, fetch_readmes=True)

    assert client2.readme_calls == [(repo.full_name, "etag-1")]
    assert summary.readmes_not_modified == 1
    assert summary.readmes_fetched == 0
    assert db.get_repo(3).readme_text == "original"


def test_resume_after_interruption_skips_completed_pages(db, settings):
    q = "topic:rag language:Python stars:>=20"
    run_id = seed_run(db, [one_slice(q, "rag", total_count=300)])
    repos = {page: make_repo(page, stars=page * 10) for page in (1, 2, 3)}
    client = FakeClient(
        search_results={(q, page): [repo] for page, repo in repos.items()},
        total_counts={q: 300},
    )
    client.fail_page = (q, 2)

    first = Crawler(settings, db, client).run(resume=run_id, fetch_readmes=False)

    assert first.status == "paused"
    assert first.repos_inserted == 1
    run = db.get_run(run_id)
    assert run["status"] == "paused"
    assert run["finished_at"] is None
    pending = db.pending_slices(run_id)
    assert len(pending) == 1
    assert pending[0]["pages_done"] == 1
    assert pending[0]["status"] == "running"

    client.fail_page = None
    client.search_calls.clear()
    second = Crawler(settings, db, client).run(resume=run_id, fetch_readmes=False)

    assert second.status == "completed"
    assert second.slices_done == 1
    assert second.repos_inserted == 2
    assert [page for _, page in client.search_calls] == [2, 3]
    assert db.count_repos() == 3
    assert db.get_run(run_id)["status"] == "completed"


def test_web_worker_uses_real_crawler_and_dedupes_by_repo_id(monkeypatch, db, settings):
    from github_tool.web.app import run_crawl_job

    monkeypatch.setitem(
        keywords.PROFILES,
        "tiny",
        CrawlProfile("tiny", ("rag",), ("Python",), min_stars=20, fetch_readmes=False),
    )
    planned = Crawler(settings, db, FakeClient()).plan_profile("tiny")
    repo = make_repo(77, name="acme/dedupe")
    client = FakeClient(
        total_counts={sl.query: 1 for sl in planned},
        search_results={(sl.query, 1): [repo] for sl in planned},
    )
    params = {
        "profile": "tiny",
        "max_slices": 2,
        "max_pages_per_slice": 1,
        "discovery": "rest",
        "fetch_readmes": False,
        "in_readme": False,
        "include_forks": False,
    }
    assert db.claim_crawl_job("web-real", "tiny", params) is not None

    run_crawl_job(
        settings,
        "web-real",
        params,
        db,
        client_factory=lambda _settings, _database: client,
    )

    job = db.get_crawl_job("web-real")
    assert job["status"] == "completed"
    summary = job["summary"]
    assert summary["repos_seen"] == 2
    assert summary["repos_inserted"] == 1
    assert summary["repos_updated"] == 1
    assert db.count_repos() == 1
    assert db.get_repo(77) is not None
    assert db.keyword_counts() == {"rag": 1}
    assert db.active_crawl_job() is None


def test_resume_completed_run_returns_already_done(db, settings):
    q = "topic:rag language:Python stars:>=20"
    run_id = seed_run(db, [one_slice(q, "rag", total_count=1)])
    client = FakeClient(
        search_results={(q, 1): [make_repo(1)]},
        total_counts={q: 1},
    )
    crawler = Crawler(settings, db, client)
    crawler.run(resume=run_id, fetch_readmes=False)

    again = crawler.run(resume=run_id, fetch_readmes=False)
    assert again.status == "already_done"
    assert again.slices_total == 1
    assert again.slices_done == 1
    # No additional network calls were made.
    assert len(client.search_calls) == 1


def test_empty_page_stops_cleanly(db, settings):
    q = "topic:rag language:Python stars:>=20"
    run_id = seed_run(db, [one_slice(q, "rag", total_count=500)])
    client = FakeClient(
        search_results={(q, 1): [make_repo(1)], (q, 2): []},
        total_counts={q: 500},
    )
    summary = Crawler(settings, db, client).run(resume=run_id, fetch_readmes=False)

    assert summary.status == "completed"
    assert summary.pages_fetched == 2
    assert client.search_calls == [(q, 1), (q, 2)]
    assert db.pending_slices(run_id) == []


# ---------------------------------------------------------------- GraphQL
def test_graphql_discovery_stores_repos_and_respects_cap(db, settings):
    q = "topic:rag language:Python stars:>=20"
    run_id = seed_run(db, [one_slice(q, "rag", total_count=5000)])
    client = FakeClient()
    client.graphql_pages = [
        (
            [
                make_repo(page * 100 + i + 1, stars=page * 100 + i + 1)
                for i in range(100)
            ],
            5000,
            f"cursor-{page}",
        )
        for page in range(10)
    ]
    crawler = Crawler(settings, db, client)

    summary = crawler.run(resume=run_id, fetch_readmes=False, discovery="graphql")

    assert summary.status == "completed"
    assert summary.pages_fetched == 10
    assert summary.repos_seen == 1000
    assert summary.repos_inserted == 1000
    assert len(client.graphql_calls) == 10
    assert db.count_repos() == 1000
    assert db.get_repo(1).stars == 1


# ----------------------------------------------------------------- offline
def test_offline_error_marks_run_failed_and_reraises(db, settings):
    q = "topic:rag language:Python stars:>=20"
    run_id = seed_run(db, [one_slice(q, "rag", total_count=1)])
    client = FakeClient(search_error=OfflineError("offline mode"))
    crawler = Crawler(settings, db, client)

    with pytest.raises(OfflineError):
        crawler.run(resume=run_id, fetch_readmes=False)

    run = db.get_run(run_id)
    assert run["status"] == "failed"
    assert "offline" in (run["error"] or "")
    failed = db.pending_slices(run_id)
    assert len(failed) == 1
    assert failed[0]["status"] == "failed"
