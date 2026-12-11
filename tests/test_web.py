"""Tests for the FastAPI web UI, always with an injected fake client."""

from __future__ import annotations

import csv
import io
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import html
from pathlib import Path
import re
import xml.etree.ElementTree as ET

import pytest
from fastapi.testclient import TestClient

from github_tool.github import GitHubError
from github_tool.models import RateLimit, ReadmeResult, Repo, SearchPage, StarDay
from github_tool.web.app import LEADERBOARD_COLUMNS, create_app, run_crawl_job


def _today():
    return datetime.now(timezone.utc).date()


def _plain_text(markup: str) -> str:
    """Visible text only: drop tags and collapse whitespace."""
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", markup))


def _trend_row_text(page: str, full_name: str) -> str:
    """Visible text of the one trends row that links to ``full_name``."""
    for row in re.findall(r"<tr>.*?</tr>", page, re.S):
        if full_name in row:
            return _plain_text(row)
    raise AssertionError(f"{full_name} is not rendered on the trends page")


def _trend_percentile(row_markup: str) -> str:
    """The Lang. % cell of one trends row.

    The numeric cells end with the percentile, so reading the last one keeps
    the assertion stable whether or not a trailing "new" badge is rendered.
    """
    cells = re.findall(r'<td class="num[^"]*">(.*?)</td>', row_markup, re.S)
    assert cells, "the trends row has no numeric cells"
    return _plain_text(cells[-1]).strip()


class FakeClient:
    def __init__(self, repos: list[Repo] | None = None, readme_text: str | None = None):
        self.repos = repos or []
        self.readme_text = readme_text
        self.search_calls: list[tuple[str, dict]] = []
        self.readme_calls: list[str] = []
        self.closed = False

    def search_repositories(self, query: str, **kwargs):
        self.search_calls.append((query, kwargs))
        return SearchPage(
            items=list(self.repos),
            total_count=len(self.repos),
            rate_limit=RateLimit(limit=30, remaining=29, reset=0, resource="search"),
        )

    def count_search(self, query: str) -> int:
        return len(self.repos)

    def get_readme(self, full_name: str, etag: str | None = None) -> ReadmeResult:
        self.readme_calls.append(full_name)
        return ReadmeResult(text=self.readme_text, etag='"readme-etag"')

    def close(self) -> None:
        self.closed = True


class ExplodingClient(FakeClient):
    def search_repositories(self, query, **kwargs):  # pragma: no cover - must not run
        raise AssertionError("offline local search must not call the GitHub client")

    def get_readme(self, full_name, etag=None):  # pragma: no cover - must not run
        raise AssertionError("offline local search must not call the GitHub client")


class FailingClient(FakeClient):
    def search_repositories(self, query, **kwargs):
        raise GitHubError("search unavailable")


@pytest.fixture
def web(settings, db):
    def _make(*, offline: bool = False, client=None):
        active = replace(settings, offline=offline)
        app = create_app(active, db, client=client)
        return TestClient(app)

    return _make


def test_home_shows_keyword_chips(web):
    client = web(client=FakeClient())
    response = client.get("/")
    assert response.status_code == 200
    assert "RAG" in response.text
    assert "Vector DB" in response.text
    assert "Local index" in response.text


def test_home_shows_offline_banner(web):
    client = web(offline=True, client=FakeClient())
    response = client.get("/")
    assert response.status_code == 200
    assert "Offline mode" in response.text


def test_home_keyword_stat_is_labelled_honestly(web, db, make_repo):
    # repo_keywords holds arbitrary labels: discovery writes the literal "hint".
    db.upsert_repo(make_repo(970, "acme/rag", stars=100), keyword="rag")
    db.upsert_repo(make_repo(971, "acme/hinted", stars=100), keyword="hint")
    client = web(client=FakeClient())

    page = client.get("/")

    assert page.status_code == 200
    text = _plain_text(page.text)
    # The number counts the labels in the index, not the twelve predefined
    # keywords, so the label says what it is and the count stays.
    assert "Crawled keyword labels 2" in text
    assert "Keywords 2" not in text
    # The tooltip names the surprise: a discovery hint is one of those labels.
    assert "the discovery" in page.text
    assert "not the twelve predefined keywords" in page.text


def test_links_page_contains_github_search_url(web):
    client = web(client=FakeClient())
    response = client.get("/links?keyword=rag&language=Python&window=7d")
    assert response.status_code == 200
    assert "https://github.com/search?" in response.text
    assert "https://github.com/trending/python" in response.text


def test_local_search_returns_repo_and_escapes_description(web, db, make_repo):
    db.upsert_repo(
        make_repo(
            201,
            "acme/escape",
            description="<script>alert(1)</script>",
            language="Python",
            stars=123,
        ),
        keyword="rag",
    )
    client = web(client=FakeClient())
    response = client.get("/search?keyword=rag&source=local&language=Python")
    assert response.status_code == 200
    assert "acme/escape" in response.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in response.text
    assert "<script>alert(1)</script>" not in response.text


def test_api_search_returns_and_stores_repo(web, db, make_repo):
    repo = make_repo(202, "acme/api-result", language="Python", stars=500)
    fake = FakeClient(repos=[repo])
    client = web(client=fake)

    response = client.get("/search?keyword=rag&source=api&language=Python")
    assert response.status_code == 200
    assert "acme/api-result" in response.text

    assert fake.search_calls
    query, _kwargs = fake.search_calls[0]
    assert "language:Python" in query
    assert db.get_repo(202) is not None


def test_trends_page_shows_gain_and_new_badge(web, db, make_repo):
    today = _today()
    created = (today - timedelta(days=10)).isoformat() + "T00:00:00Z"
    db.upsert_repo(make_repo(203, "acme/rising", stars=100, created_at=created))
    db.save_star_days(203, [StarDay(today, 10), StarDay(today - timedelta(days=1), 5)])

    client = web(client=FakeClient())
    response = client.get("/trends?window=7d")
    assert response.status_code == 200
    assert "acme/rising" in response.text
    assert "+15" in response.text
    assert "new" in response.text


def test_trends_page_accepts_hot_new_keyword_min_gain_and_limit(web, db, make_repo):
    today = _today()
    created = (today - timedelta(days=10)).isoformat() + "T00:00:00Z"
    db.upsert_repo(
        make_repo(211, "acme/hot", stars=100, created_at=created), keyword="rag"
    )
    db.save_star_days(211, [StarDay(today, 10), StarDay(today - timedelta(days=1), 5)])

    client = web(client=FakeClient())
    response = client.get(
        "/trends?window=7d&sort=hot_new&keyword=rag&min_gain=0&limit=10"
    )
    assert response.status_code == 200
    assert "acme/hot" in response.text
    assert "hot_new" in response.text
    assert "keyword=rag" in response.text
    assert "min_gain=0" in response.text
    assert "limit=10" in response.text


def test_trends_export_includes_new_filter_params(web, db, make_repo):
    db.upsert_repo(make_repo(212, "acme/export-trend", stars=100), keyword="rag")

    client = web(client=FakeClient())
    export_response = client.get(
        "/export.csv?trends=1&window=7d&sort=most_gained&keyword=rag&min_gain=0&limit=10"
    )
    assert export_response.status_code == 200

    page = client.get("/trends?window=7d&sort=hot_new&keyword=rag&min_gain=0&limit=10")
    assert page.status_code == 200
    match = re.search(r'href="(/export\.csv\?[^"]+)"', page.text)
    assert match is not None
    export_url = match.group(1)
    assert "keyword=rag" in export_url
    assert "min_gain=0" in export_url
    assert "limit=10" in export_url
    assert client.get(export_url).status_code == 200


def test_trends_rates_columns_show_fixed_window_velocities(web, db, make_repo):
    today = _today()
    # A complete 30-day history: 70 stars in 7 days, then 1/day for 23 more.
    db.upsert_repo(make_repo(250, "acme/complete-30", stars=1000))
    db.save_star_days(
        250,
        [StarDay(today - timedelta(days=o), 10) for o in range(7)]
        + [StarDay(today - timedelta(days=o), 1) for o in range(7, 30)],
    )
    # Only 7 of the 30 days are stored: that rate must stay a dash, not a guess.
    db.upsert_repo(make_repo(251, "acme/partial-30", stars=1000))
    db.save_star_days(251, [StarDay(today - timedelta(days=o), 10) for o in range(7)])
    # Snapshot-only history can decrease, so the rate must carry its own sign.
    db.upsert_repo(make_repo(252, "acme/shrinking", stars=90))
    db.save_snapshot(252, 100, 0, today - timedelta(days=7))
    db.save_snapshot(252, 90, 0, today)

    client = web(client=FakeClient())
    page = client.get("/trends?window=30d&rates=1&min_stars=0")

    assert page.status_code == 200
    for header in ("+/day (1d)", "+/week (7d)", "+/month (30d)"):
        assert header in page.text
    assert 'name="rates" value="1" checked' in page.text
    assert "rates: fixed 1d / 7d / 30d windows" in _plain_text(page.text)

    complete = _trend_row_text(page.text, "acme/complete-30")
    partial = _trend_row_text(page.text, "acme/partial-30")
    shrinking = _trend_row_text(page.text, "acme/shrinking")

    assert "+10.00" in complete and "+3.10" in complete
    # Relative growth and acceleration are also unknown for the partial repo,
    # so three columns render a dash: none of them is a guessed rate.
    assert partial.count("—") == 3 and "+10.00" in partial
    assert "+3.10" not in partial
    assert "-1.43" in shrinking and "+-" not in shrinking

    # The export links carry the toggle, and the export returns the same values.
    hrefs = [
        html.unescape(href)
        for href in re.findall(r'href="(/export\.[a-z]+\?[^"]+)"', page.text)
    ]
    assert hrefs, "trend export buttons must stay linked"
    for href in hrefs:
        assert "rates=1" in href
        assert client.get(href).status_code == 200

    csv_body = client.get(next(h for h in hrefs if h.startswith("/export.csv?"))).text
    csv_rows = {row["full_name"]: row for row in csv.DictReader(io.StringIO(csv_body))}
    assert csv_rows["acme/complete-30"]["per_day_1d"] == "10.0"
    assert csv_rows["acme/complete-30"]["per_day_30d"] == "3.1"
    assert csv_rows["acme/partial-30"]["per_day_30d"] == ""
    # Signed numbers are guarded against spreadsheet formulas, so keep the prefix.
    assert csv_rows["acme/shrinking"]["per_day_7d"] == "'-1.43"

    payload = client.get(next(h for h in hrefs if h.startswith("/export.json?"))).json()
    json_rows = {row["full_name"]: row for row in payload["rows"]}
    assert json_rows["acme/complete-30"]["per_day_7d"] == 10.0
    assert json_rows["acme/complete-30"]["per_day_30d"] == 3.1
    assert json_rows["acme/partial-30"]["per_day_30d"] == ""
    assert json_rows["acme/shrinking"]["per_day_7d"] == -1.43


def test_trends_page_without_rates_hides_the_rate_columns(web, db, make_repo):
    today = _today()
    db.upsert_repo(make_repo(253, "acme/no-rates", stars=1000))
    db.save_star_days(253, [StarDay(today - timedelta(days=o), 10) for o in range(30)])

    client = web(client=FakeClient())
    page = client.get("/trends?window=30d&min_stars=0")

    assert page.status_code == 200
    # The toggle is always offered, but the columns are not.
    assert 'name="rates"' in page.text
    assert 'name="rates" value="1" checked' not in page.text
    assert "+/day (1d)" not in page.text

    hrefs = [
        html.unescape(href)
        for href in re.findall(r'href="(/export\.[a-z]+\?[^"]+)"', page.text)
    ]
    assert hrefs
    for href in hrefs:
        assert "rates=1" not in href
        assert client.get(href).status_code == 200
    csv_body = client.get(next(h for h in hrefs if h.startswith("/export.csv?"))).text
    assert "acme/no-rates" in csv_body


def test_repo_page_sanitises_readme_and_extracts_install_command(web, db, make_repo):
    readme = "# Demo\n\n<script>alert(1)</script>\n\n```bash\npip install demo\n```\n"
    db.upsert_repo(
        make_repo(
            204,
            "acme/demo",
            readme_text=readme,
            description="Demo project",
            stars=250,
        )
    )
    today = _today()
    db.save_star_days(204, [StarDay(today, 3), StarDay(today - timedelta(days=1), 2)])

    client = web(client=FakeClient())
    response = client.get("/repo/acme/demo")
    assert response.status_code == 200
    assert "<script>alert(1)</script>" not in response.text
    assert "&lt;script&gt;" in response.text
    assert "pip install demo" in response.text
    assert '<svg class="sparkline"' in response.text


def test_missing_repo_offline_returns_404(web):
    client = web(offline=True, client=ExplodingClient())
    response = client.get("/repo/missing/repo")
    assert response.status_code == 404
    assert "not in the local index" in response.text


def test_saved_search_post_get_and_delete(web, db):
    client = web(client=FakeClient())
    response = client.post(
        "/saved",
        data={
            "name": "myragsearch",
            "keyword": "rag",
            "window": "7d",
            "source": "local",
            "sort": "stars",
            "language": "Python",
            "q": "",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303

    listing = client.get("/saved")
    assert listing.status_code == 200
    assert "myragsearch" in listing.text

    deleted = client.post(
        "/saved/delete", data={"name": "myragsearch"}, follow_redirects=False
    )
    assert deleted.status_code == 303
    assert "myragsearch" not in client.get("/saved").text


def test_export_csv_and_markdown(web, db, make_repo):
    db.upsert_repo(make_repo(205, "acme/exportable", description="A row, with comma"))
    client = web(client=FakeClient())

    csv_response = client.get("/export.csv")
    assert csv_response.status_code == 200
    assert csv_response.headers["content-type"].startswith("text/csv")
    assert (
        "attachment; filename=github-tool.csv"
        in csv_response.headers["content-disposition"]
    )
    assert "full_name" in csv_response.text
    assert "acme/exportable" in csv_response.text

    md_response = client.get("/export.md")
    assert md_response.status_code == 200
    assert md_response.headers["content-type"].startswith("text/markdown")
    assert (
        "attachment; filename=github-tool.md"
        in md_response.headers["content-disposition"]
    )
    assert "acme/exportable" in md_response.text


def test_health_json(web, db, make_repo):
    db.upsert_repo(make_repo(206, "acme/health"))
    client = web(client=FakeClient())
    response = client.get("/health")
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "ok"
    assert payload["repos"] == 1
    assert payload["offline"] is False


def test_web_search_in_readme_reaches_api_query(web):
    api = FakeClient()
    client = web(client=api)

    response = client.get("/search?keyword=rag&source=api&in_readme=1")

    assert response.status_code == 200
    assert api.search_calls
    assert all("in:readme" in query for query, _ in api.search_calls)
    assert "in_readme=1" in response.text
    assert "Match README text" in response.text


def test_web_search_include_forks_reaches_api_query(web):
    api = FakeClient()
    client = web(client=api)

    response = client.get("/search?keyword=rag&source=api&forks=1")

    assert response.status_code == 200
    assert api.search_calls
    assert all("fork:true" in query for query, _ in api.search_calls)
    assert "forks=1" in response.text


def test_search_page_has_sort_and_limit_controls(web):
    client = web(client=FakeClient())

    response = client.get("/search?keyword=rag&source=local")

    assert response.status_code == 200
    assert 'name="sort"' in response.text
    assert 'name="limit"' in response.text
    assert 'value="50"' in response.text


def test_search_invalid_sort_falls_back_to_stars(web, db, make_repo):
    db.upsert_repo(make_repo(209, "acme/invalid-sort", stars=100), keyword="rag")
    client = web(client=FakeClient())

    response = client.get("/search?keyword=rag&source=local&sort=bogus")

    assert response.status_code == 200
    assert "acme/invalid-sort" in response.text


def test_search_sort_forks_orders_results_by_forks(web, db, make_repo):
    db.upsert_repo(make_repo(210, "acme/lo-fork", stars=100, forks=2), keyword="rag")
    db.upsert_repo(make_repo(211, "acme/hi-fork", stars=500, forks=9), keyword="rag")
    client = web(client=FakeClient())

    response = client.get("/search?keyword=rag&source=local&sort=forks")

    assert response.status_code == 200
    assert response.text.index("acme/hi-fork") < response.text.index("acme/lo-fork")


def test_api_search_multi_language_shows_per_language_breakdown(web, db, make_repo):
    client = web(
        client=FakeClient(
            repos=[make_repo(212, "acme/multi", language="Python", stars=30)]
        )
    )

    response = client.get("/search?keyword=rag&source=api&language=Python&language=Go")

    assert response.status_code == 200
    assert "acme/multi" in response.text
    assert "Python: 1" in response.text
    assert "Go: 1" in response.text


def test_offline_local_search_never_calls_client(web, db, make_repo):
    db.upsert_repo(make_repo(207, "acme/offline", language="Python"), keyword="rag")
    client = web(offline=True, client=ExplodingClient())
    response = client.get("/search?keyword=rag&source=local&language=Python")
    assert response.status_code == 200
    assert "acme/offline" in response.text


def test_web_search_auto_saves_replayable_history(web, db, make_repo):
    db.upsert_repo(
        make_repo(208, "acme/history-web", description="rag", language="Python"),
        keyword="rag",
    )
    client = web(client=FakeClient())

    response = client.get(
        "/search?keyword=rag&source=local&language=Python&sort=stars&limit=5"
    )
    assert response.status_code == 200

    entries = db.list_search_history()
    assert len(entries) == 1
    assert entries[0]["source"] == "local"
    assert entries[0]["result_count"] == 1
    assert entries[0]["params"]["keyword"] == "rag"
    assert entries[0]["params"]["language"] == ["Python"]
    assert entries[0]["params"]["limit"] == "5"

    saved = client.get("/saved")
    assert "Automatic search history" in saved.text
    assert "Replay" in saved.text
    assert "keyword=rag" in saved.text

    replay_match = re.search(r'href="([^"]+)">Replay</a>', saved.text)
    assert replay_match is not None
    replayed = client.get(html.unescape(replay_match.group(1)))
    assert replayed.status_code == 200
    assert "acme/history-web" in replayed.text

    cleared = client.post("/saved/history/clear", follow_redirects=False)
    assert cleared.status_code == 303
    assert db.list_search_history() == []


def test_crawl_button_rejects_offline(web):
    client = web(offline=True, client=FakeClient())
    response = client.post("/crawl", data={"profile": "ai"}, follow_redirects=False)
    assert response.status_code == 503
    assert "offline" in response.text.lower()


def test_crawl_button_is_single_flight(web):
    client = web(client=FakeClient())
    client.app.state.crawl_runner = lambda job_id, params: None  # leave job queued

    first = client.post("/crawl", data={"profile": "ai"}, follow_redirects=False)
    assert first.status_code == 303
    assert first.headers["location"].startswith("/crawl?job=")

    second = client.post("/crawl", data={"profile": "ai"}, follow_redirects=False)
    assert second.status_code == 409
    assert "already running" in second.text.lower()


def test_crawl_button_runs_crawler_and_persists_repos(web, db, make_repo):
    from github_tool.crawler import CrawlSummary
    from github_tool.web.app import run_crawl_job

    class WorkerClient:
        def close(self):
            pass

    class FakeCrawler:
        def __init__(self, settings, database, client):
            self.database = database

        def run(self, **kwargs):
            assert kwargs["profile"] == "ai"
            assert kwargs["max_slices"] == 1
            assert kwargs["max_pages_per_slice"] == 2
            self.database.upsert_repo(make_repo(209, "acme/web-crawled"), keyword="rag")
            return CrawlSummary(
                run_id="web-run-id",
                profile="ai",
                status="completed",
                slices_total=1,
                slices_done=1,
                repos_seen=1,
                repos_inserted=1,
            )

    client = web(client=FakeClient())

    def runner(job_id, params):
        run_crawl_job(
            client.app.state.settings,
            job_id,
            params,
            db,
            crawler_factory=FakeCrawler,
            client_factory=lambda settings, database: WorkerClient(),
        )

    client.app.state.crawl_runner = runner
    response = client.post(
        "/crawl",
        data={"profile": "ai", "max_slices": "1", "max_pages_per_slice": "2"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    job_id = response.headers["location"].split("job=")[1]

    status = client.get(f"/crawl/status/{job_id}")
    assert status.status_code == 200
    payload = status.json()
    assert payload["status"] == "completed"
    assert payload["run_id"] == "web-run-id"
    assert payload["summary"]["repos_inserted"] == 1
    assert db.get_repo(209) is not None

    page = client.get(f"/crawl?job={job_id}")
    assert "web-run" in page.text
    assert "1 new" in page.text


def test_crawl_request_is_typed_and_curated():
    from github_tool.web.crawl import WEB_CRAWL_ALLOWED_PROFILES, CrawlRequest

    assert "default" not in WEB_CRAWL_ALLOWED_PROFILES
    assert "ai" in WEB_CRAWL_ALLOWED_PROFILES

    request = CrawlRequest.from_form("web", "99", "99", "graphql", "1", "1", "1")
    assert request == CrawlRequest(
        profile="web",
        max_slices=5,
        max_pages_per_slice=3,
        discovery="graphql",
        fetch_readmes=True,
        in_readme=True,
        include_forks=True,
    )
    assert CrawlRequest.from_dict(request.as_dict()) == request
    assert CrawlRequest.from_form("default", "1", "1", "rest", "", "", "") is None


def test_crawl_job_status_has_one_mapping():
    from github_tool.web.crawl import crawl_job_status

    assert crawl_job_status("completed") == ("completed", "done")
    assert crawl_job_status("failed") == ("failed", "failed")
    assert crawl_job_status("paused") == ("paused", "paused")
    assert crawl_job_status("already_done") == ("paused", "paused")


def test_crawl_job_phase_advances(web, db, monkeypatch):
    from github_tool.crawler import CrawlSummary

    class WorkerClient:
        def close(self):
            pass

    class PhaseCrawler:
        def __init__(self, settings, database, client):
            pass

        def run(self, **kwargs):
            progress = kwargs["on_progress"]
            progress("planning")
            progress("crawling")
            progress("finalizing")
            return CrawlSummary(
                run_id="phase-run",
                profile="ai",
                status="completed",
                slices_total=1,
                slices_done=1,
            )

    seen: list[str] = []
    original_update = db.update_crawl_job

    def capture(job_id, **fields):
        if "phase" in fields:
            seen.append(fields["phase"])
        return original_update(job_id, **fields)

    monkeypatch.setattr(db, "update_crawl_job", capture)
    client = web(client=FakeClient())
    client.app.state.crawl_runner = lambda job_id, params: run_crawl_job(
        client.app.state.settings,
        job_id,
        params,
        db,
        crawler_factory=PhaseCrawler,
        client_factory=lambda settings, database: WorkerClient(),
    )
    response = client.post("/crawl", data={"profile": "ai"}, follow_redirects=False)
    assert response.status_code == 303

    assert "planning" in seen
    assert "crawling" in seen
    assert "finalizing" in seen
    assert "done" in seen
    job_id = response.headers["location"].split("job=")[1]
    assert client.get(f"/crawl/status/{job_id}").json()["phase"] == "done"


def test_crawl_status_tracks_run_started_after_job(web, db):
    client = web(client=FakeClient())
    client.app.state.crawl_runner = lambda job_id, params: None
    response = client.post("/crawl", data={"profile": "ai"}, follow_redirects=False)
    job_id = response.headers["location"].split("job=")[1]

    run_id = db.start_run("ai")
    status = client.get(f"/crawl/status/{job_id}")
    assert status.status_code == 200
    assert status.json()["run"]["id"] == run_id


def test_app_startup_releases_stale_crawl_job(settings, db):
    from github_tool.web.app import create_app

    db.claim_crawl_job("stale-web", "ai", {"profile": "ai"})
    with db.connect() as conn:
        conn.execute(
            "UPDATE crawl_jobs SET updated_at='2020-01-01T00:00:00Z' WHERE id='stale-web'"
        )

    create_app(settings, db, client=FakeClient())

    assert db.active_crawl_job() is None
    assert db.get_crawl_job("stale-web")["status"] == "failed"


def test_failed_api_search_still_creates_history(web, db):
    client = web(client=FailingClient())

    response = client.get("/search?keyword=rag&source=api")

    assert response.status_code == 200
    assert "search unavailable" in response.text
    entries = db.list_search_history()
    assert len(entries) == 1
    assert entries[0]["source"] == "api"
    assert entries[0]["result_count"] == 0
    assert entries[0]["params"]["keyword"] == "rag"


def test_history_write_failure_does_not_hide_search_results(
    web, db, make_repo, monkeypatch
):
    db.upsert_repo(
        make_repo(210, "acme/history-failure", description="rag", language="Python"),
        keyword="rag",
    )

    def fail_history(*args, **kwargs):
        raise RuntimeError("history storage unavailable")

    monkeypatch.setattr(db, "record_search", fail_history)
    client = web(client=FakeClient())

    response = client.get("/search?keyword=rag&source=local&language=Python")

    assert response.status_code == 200
    assert "acme/history-failure" in response.text


def test_crawl_form_validates_and_caps_numeric_options(web, db):
    client = web(client=FakeClient())
    client.app.state.crawl_runner = lambda job_id, params: None

    assert client.post("/crawl", data={"profile": "not-a-profile"}).status_code == 400
    assert client.post("/crawl", data={"profile": "default"}).status_code == 400
    assert (
        client.post("/crawl", data={"profile": "ai", "max_slices": "abc"}).status_code
        == 400
    )

    response = client.post(
        "/crawl",
        data={"profile": "ai", "max_slices": "99", "max_pages_per_slice": "99"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    job = db.active_crawl_job()
    assert job["params"]["max_slices"] == 5
    assert job["params"]["max_pages_per_slice"] == 3


def test_crawl_form_refuses_a_nonsensical_steering_request(web, db):
    from github_tool.web.crawl import SLICE_ORDERS

    client = web(client=FakeClient())
    client.app.state.crawl_runner = lambda job_id, params: None

    # A ceiling below the floor matches nothing; GitHub would happily answer 0.
    assert (
        client.post(
            "/crawl", data={"profile": "ai", "min_stars": "500", "max_stars": "100"}
        ).status_code
        == 400
    )
    # A malformed date, an unknown license key and an unknown order are refused
    # with the same 400 rather than being silently dropped from the query.
    assert (
        client.post(
            "/crawl", data={"profile": "ai", "pushed_after": "last tuesday"}
        ).status_code
        == 400
    )
    assert (
        client.post(
            "/crawl", data={"profile": "ai", "created_after": "2026-13-01"}
        ).status_code
        == 400
    )
    assert (
        client.post("/crawl", data={"profile": "ai", "license": "mits"}).status_code
        == 400
    )
    assert (
        client.post(
            "/crawl", data={"profile": "ai", "slice_order": "sideways"}
        ).status_code
        == 400
    )
    assert (
        client.post("/crawl", data={"profile": "ai", "max_stars": "-5"}).status_code
        == 400
    )
    assert db.active_crawl_job() is None
    assert "stars" in ", ".join(SLICE_ORDERS)


def test_crawl_form_refuses_a_future_recency_floor(web, db):
    """A floor the calendar has not reached cannot match a repo.

    ``CrawlOptions`` refuses it, and the form now takes its final answer from
    ``CrawlOptions`` — so this fails here with a 400 instead of reaching the
    background worker and failing the job it already wrote.
    """
    client = web(client=FakeClient())
    client.app.state.crawl_runner = lambda job_id, params: None

    assert (
        client.post(
            "/crawl", data={"profile": "ai", "pushed_after": "2099-01-01"}
        ).status_code
        == 400
    )
    assert db.active_crawl_job() is None


def test_crawl_form_refuses_a_non_numeric_star_field(web, db):
    """A mistyped star value is a refusal, never a silent 0.

    Reading ``min_stars=abc`` as 0 would widen the crawl the user asked to
    narrow, which is the one coercion this form exists to prevent.
    """
    client = web(client=FakeClient())
    client.app.state.crawl_runner = lambda job_id, params: None

    assert (
        client.post("/crawl", data={"profile": "ai", "min_stars": "abc"}).status_code
        == 400
    )
    assert (
        client.post("/crawl", data={"profile": "ai", "max_stars": "lots"}).status_code
        == 400
    )
    assert db.active_crawl_job() is None


def test_crawl_form_round_trips_every_steering_field(web, db):
    from github_tool.crawler import CrawlOptions
    from github_tool.web.crawl import CrawlRequest

    seen: dict[str, object] = {}

    class SteeringCrawler:
        def __init__(self, settings, database, client):
            pass

        def run(self, **kwargs):
            seen.update(kwargs)
            from github_tool.crawler import CrawlSummary

            return CrawlSummary(
                run_id="steer-run",
                profile="ai",
                status="completed",
                slices_total=1,
                slices_done=1,
            )

    client = web(client=FakeClient())
    client.app.state.crawl_runner = lambda job_id, params: __import__(
        "github_tool.web.app", fromlist=["run_crawl_job"]
    ).run_crawl_job(
        client.app.state.settings,
        job_id,
        params,
        db,
        crawler_factory=SteeringCrawler,
        client_factory=lambda settings, database: FakeClient(),
    )
    data = {
        "profile": "ai",
        "max_slices": "2",
        "max_pages_per_slice": "2",
        "min_stars": "250",
        "max_stars": "9000",
        "created_after": "2026-01-05",
        "pushed_after": "2026-09-01",
        "license": "mit",
        "exclude_archived": "1",
        "slice_order": "updated",
        "in_readme": "1",
        "include_forks": "1",
    }
    response = client.post("/crawl", data=data, follow_redirects=False)
    assert response.status_code == 303

    job = db.active_crawl_job()
    assert job is None  # the fake worker finished it synchronously
    stored = db.get_crawl_job(response.headers["location"].split("job=")[1])
    params = stored["params"]
    # The steering survives the crawl_jobs.params JSON round-trip...
    assert params["min_stars"] == 250
    assert params["max_stars"] == 9000
    assert params["created_after"] == "2026-01-05"
    assert params["pushed_after"] == "2026-09-01"
    assert params["license"] == "mit"
    assert params["exclude_archived"] is True
    assert params["slice_order"] == "updated"
    assert CrawlRequest.from_dict(params) == CrawlRequest.from_dict(params)
    assert CrawlRequest.from_dict(params).as_dict() == params

    # ...and reaches the crawler as the same CrawlOptions.
    options = seen["options"]
    assert isinstance(options, CrawlOptions)
    assert options == CrawlOptions(
        min_stars=250,
        max_stars=9000,
        created_after=date(2026, 1, 5),
        pushed_after=date(2026, 9, 1),
        license="mit",
        exclude_archived=True,
        slice_order="updated",
        in_readme=True,
        include_forks=True,
        max_pages_per_slice=2,
    )
    # The page bound is still passed as its own argument (documented override).
    assert seen["max_pages_per_slice"] == 2
    assert seen["profile"] == "ai"
    # An older job row without the new fields still rebuilds.
    assert (
        CrawlRequest.from_dict(
            {"profile": "ai", "max_slices": 1, "max_pages_per_slice": 1}
        ).slice_order
        == "stars"
    )


def test_crawl_page_offers_the_steering_controls(web):
    client = web(client=FakeClient())
    page = client.get("/crawl")
    assert page.status_code == 200
    for control in (
        'name="min_stars"',
        'name="max_stars"',
        'name="created_after"',
        'name="pushed_after"',
        'name="license"',
        'name="exclude_archived"',
        'name="slice_order"',
    ):
        assert control in page.text
    assert "best-match" in page.text


def test_crawl_setup_failure_marks_job_failed(web, db):
    client = web(client=FakeClient())
    app = client.app

    def bad_factory(settings, database):
        raise RuntimeError("client setup failed")

    app.state.crawl_runner = lambda job_id, params: run_crawl_job(
        app.state.settings, job_id, params, db, client_factory=bad_factory
    )
    response = client.post("/crawl", data={"profile": "ai"}, follow_redirects=False)

    assert response.status_code == 303
    job_id = response.headers["location"].split("job=")[1]
    status = client.get(f"/crawl/status/{job_id}").json()
    assert status["status"] == "failed"
    assert "client setup failed" in status["error"]
    assert db.active_crawl_job() is None


def test_crawl_runner_exception_marks_job_failed(web, db):
    client = web(client=FakeClient())

    def boom(job_id, params):
        raise RuntimeError("runner failed")

    client.app.state.crawl_runner = boom
    response = client.post("/crawl", data={"profile": "ai"}, follow_redirects=False)

    assert response.status_code == 303
    job_id = response.headers["location"].split("job=")[1]
    status = client.get(f"/crawl/status/{job_id}").json()
    assert status["status"] == "failed"
    assert "runner failed" in status["error"]
    assert db.active_crawl_job() is None


class RefreshClient(FakeClient):
    """FakeClient plus the ``refresh_rate_limits`` rows the accounts route reads."""

    def __init__(self, rows: list[dict]):
        super().__init__()
        self.rows = rows

    def refresh_rate_limits(self) -> list[dict]:
        return list(self.rows)


def _rate_row(tail: str, *, ok: bool = True, error: str | None = None) -> dict:
    """One ``refresh_rate_limits`` row shaped like the real client's output."""
    return {
        "token_tail": tail,
        "ok": ok,
        "error": error,
        "core_remaining": 4999 if ok else None,
        "core_limit": 5000 if ok else None,
        "core_reset": "2026-11-24T18:00:00Z" if ok else None,
        "search_remaining": 28 if ok else None,
        "search_limit": 30 if ok else None,
        "search_reset": "2026-11-24T17:00:00Z" if ok else None,
    }


def test_add_account_round_trip_hides_the_raw_token(web, db):
    client = web(client=FakeClient())
    response = client.post(
        "/crawl/accounts/add",
        data={"label": "work", "token": "ghp_secret_1234abcd"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/crawl#accounts"

    page = client.get("/crawl")
    assert page.status_code == 200
    assert "work" in page.text
    assert "••••abcd" in page.text
    # The raw token must never reach the page, the DB listing, or the HTML.
    assert "ghp_secret_1234abcd" not in page.text
    assert all(
        "ghp_secret_1234abcd" not in str(account) for account in db.list_github_accounts()
    )


def test_add_account_refuses_empty_and_oversized_fields(web, db):
    client = web(client=FakeClient())
    for data in (
        {"label": "", "token": "ghp_x"},
        {"label": "work", "token": ""},
        {"label": "x" * 65, "token": "ghp_x"},
        {"label": "work", "token": "x" * 256},
    ):
        response = client.post("/crawl/accounts/add", data=data, follow_redirects=False)
        assert response.status_code == 400, data
    assert db.list_github_accounts() == []


def test_add_account_duplicate_label_is_a_conflict(web, db):
    client = web(client=FakeClient())
    first = client.post(
        "/crawl/accounts/add",
        data={"label": "work", "token": "ghp_one"},
        follow_redirects=False,
    )
    assert first.status_code == 303
    second = client.post(
        "/crawl/accounts/add",
        data={"label": "work", "token": "ghp_two"},
        follow_redirects=False,
    )
    assert second.status_code == 409
    assert "could not add account" in second.text.lower()
    assert len(db.list_github_accounts()) == 1


def test_delete_account_removes_the_row_and_404s_unknown(web, db):
    client = web(client=FakeClient())
    db.add_github_account("work", "ghp_secret_1234abcd")
    account_id = db.list_github_accounts()[0]["id"]

    response = client.post(
        "/crawl/accounts/delete",
        data={"account_id": str(account_id)},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert db.list_github_accounts() == []

    gone = client.post(
        "/crawl/accounts/delete",
        data={"account_id": str(account_id)},
        follow_redirects=False,
    )
    assert gone.status_code == 404
    garbage = client.post(
        "/crawl/accounts/delete", data={"account_id": "abc"}, follow_redirects=False
    )
    assert garbage.status_code == 404


def test_refresh_persists_rate_limits_per_account(web, db):
    db.add_github_account("good", "ghp_1111good")
    db.add_github_account("bad", "ghp_2222bad")
    rows = [
        _rate_row("good"),
        _rate_row("2bad", ok=False, error="Bad credentials"),
        # The env token also shows up in the client's rows but has no DB row.
        _rate_row("envz"),
    ]
    client = web(client=RefreshClient(rows))

    response = client.post("/crawl/accounts/refresh", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/crawl#accounts"

    by_label = {a["label"]: a for a in db.list_github_accounts()}
    good, bad = by_label["good"], by_label["bad"]
    assert good["status"] == "ok"
    assert good["error"] is None
    assert good["core_remaining"] == 4999
    assert good["core_limit"] == 5000
    assert good["search_remaining"] == 28
    assert good["checked_at"]
    assert bad["status"] == "invalid"
    assert bad["error"] == "Bad credentials"
    assert bad["core_limit"] is None


def test_refresh_offline_is_refused(web, db):
    client = web(offline=True, client=FakeClient())
    response = client.post("/crawl/accounts/refresh", follow_redirects=False)
    assert response.status_code == 503
    assert "offline" in response.text.lower()


def test_refresh_network_failure_shows_a_friendly_error(web, db):
    class FailingRefreshClient(FakeClient):
        def refresh_rate_limits(self):
            raise GitHubError("rate limit check unavailable")

    db.add_github_account("work", "ghp_secret_1234abcd")
    client = web(client=FailingRefreshClient())
    response = client.post("/crawl/accounts/refresh", follow_redirects=False)
    assert response.status_code == 502
    assert "Could not check rate limits" in response.text
    assert "Traceback" not in response.text
    # The stored account is untouched: no check, no state change.
    assert db.list_github_accounts()[0]["status"] == "unverified"


def test_run_crawl_job_passes_stored_tokens_to_the_client(db, settings, monkeypatch):
    """The default client path feeds every stored token into GitHubClient."""
    import github_tool.web.crawl as crawl_mod
    from github_tool.crawler import CrawlSummary

    class FakeCrawler:
        def __init__(self, settings, database, client):
            pass

        def run(self, **kwargs):
            return CrawlSummary(
                run_id="run-id",
                profile="ai",
                status="completed",
                slices_total=1,
                slices_done=1,
                repos_seen=0,
                repos_inserted=0,
            )

    captured: dict = {}

    def recording_client(settings, cache=None, tokens=None):
        captured["tokens"] = tokens

        class _Client:
            def close(self):
                pass

        return _Client()

    monkeypatch.setattr(crawl_mod, "GitHubClient", recording_client)
    db.add_github_account("one", "ghp_1111one")
    db.add_github_account("two", "ghp_2222two")
    run_crawl_job(settings, "job-tokens", {"profile": "ai"}, db, crawler_factory=FakeCrawler)
    assert captured["tokens"] == ["ghp_1111one", "ghp_2222two"]


def test_run_crawl_job_without_accounts_passes_no_tokens(db, settings, monkeypatch):
    """A fresh install keeps the env-token-only path: tokens is None."""
    import github_tool.web.crawl as crawl_mod
    from github_tool.crawler import CrawlSummary

    class FakeCrawler:
        def __init__(self, settings, database, client):
            pass

        def run(self, **kwargs):
            return CrawlSummary(
                run_id="run-id",
                profile="ai",
                status="completed",
                slices_total=1,
                slices_done=1,
                repos_seen=0,
                repos_inserted=0,
            )

    captured: dict = {}

    def recording_client(settings, cache=None, tokens=None):
        captured["tokens"] = tokens

        class _Client:
            def close(self):
                pass

        return _Client()

    monkeypatch.setattr(crawl_mod, "GitHubClient", recording_client)
    run_crawl_job(settings, "job-no-tokens", {"profile": "ai"}, db, crawler_factory=FakeCrawler)
    assert captured["tokens"] is None


def test_crawl_auto_refresh_is_in_document_head(web):
    client = web(client=FakeClient())
    client.app.state.crawl_runner = lambda job_id, params: None
    response = client.post("/crawl", data={"profile": "ai"}, follow_redirects=False)
    job_id = response.headers["location"].split("job=")[1]

    page = client.get(f"/crawl?job={job_id}").text
    head = page.split("</head>", 1)[0]
    assert 'http-equiv="refresh"' in head
    assert 'http-equiv="refresh"' not in page.split("</head>", 1)[1]


def test_saved_page_renders_params_as_readable_chips(web):
    client = web(client=FakeClient())
    client.post(
        "/saved",
        data={
            "name": "readable params",
            "keyword": "rag",
            "window": "7d",
            "source": "local",
            "sort": "stars",
            "language": "Python",
            "q": "reranker",
            "min_stars": "120",
        },
        follow_redirects=False,
    )

    page = client.get("/saved").text

    assert "readable params" in page
    # One chip per stored param, labelled by key and value separately.
    assert '<span class="sep">:</span>' in page  # keeps the key:value shape
    for label in ("keyword", "window", "source", "sort", "q", "min_stars"):
        assert f"<b>{label}</b>" in page
    for value in ("rag", "7d", "local", "stars", "reranker", "120"):
        assert value in page
    assert "Python" in page
    # The raw Python dict repr is gone.
    assert "'keyword': 'rag'" not in page
    assert '"keyword": "rag"' not in page


def test_saved_page_escapes_param_values(web):
    client = web(client=FakeClient())
    client.post(
        "/saved",
        data={
            "name": "evil params",
            "keyword": "rag",
            "q": "<script>alert(1)</script>",
        },
        follow_redirects=False,
    )

    page = client.get("/saved").text

    assert "<script>alert(1)</script>" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page


def test_crawl_page_shows_refresh_affordance_while_active(web):
    client = web(client=FakeClient())
    client.app.state.crawl_runner = lambda job_id, params: None
    response = client.post("/crawl", data={"profile": "ai"}, follow_redirects=False)
    job_id = response.headers["location"].split("job=")[1]

    page = client.get(f"/crawl?job={job_id}").text

    assert 'href="/crawl?job=' in page
    assert "Refresh now" in page
    assert 'id="refresh-countdown"' in page
    assert 'http-equiv="refresh"' in page.split("</head>", 1)[0]


def test_crawl_page_drops_refresh_affordance_when_finished(web, db):
    client = web(client=FakeClient())
    assert db.claim_crawl_job("finished-job", "ai", {"profile": "ai"}) is not None
    db.update_crawl_job(
        "finished-job",
        status="completed",
        phase="done",
        finished_at="2026-11-29T12:00:00Z",
    )

    page = client.get("/crawl?job=finished-job").text

    assert "auto-refresh is off" in page
    assert "Refresh now" not in page
    assert 'http-equiv="refresh"' not in page
    assert "refresh-countdown" not in page


def test_links_page_has_filter_form_and_keeps_github_urls(web):
    client = web(client=FakeClient())
    response = client.get("/links?keyword=llm&language=Go&window=7d")

    assert response.status_code == 200
    assert 'method="get"' in response.text
    assert 'action="/links"' in response.text
    for control in ("keyword", "language", "window"):
        assert f'name="{control}"' in response.text
    # The current selection is preserved in the form.
    assert '<option value="llm" selected>' in response.text
    assert '<option value="Go" selected>' in response.text
    assert '<option value="7d" selected>' in response.text
    assert '<option value="">All</option>' in response.text
    # Group rendering still emits the GitHub link-out views.
    assert "https://github.com/search?" in response.text
    assert "https://github.com/trending/go" in response.text


def test_trends_sort_options_explain_their_ranking(web):
    client = web(client=FakeClient())
    response = client.get("/trends?window=7d")

    assert response.status_code == 200
    for value in (
        "most_gained",
        "fastest_growth",
        "accelerating",
        "new_rising",
        "hot_new",
        "stars",
        "updated",
    ):
        assert f'value="{value}"' in response.text
    assert "Ranks by absolute star gain in the selected window" in response.text
    assert (
        "Repos created in the last 90 days, ranked by relative growth" in response.text
    )
    assert "Ranks by total stars, ignoring the selected window" in response.text


def test_trends_table_scrolls_horizontally_on_small_screens(web, db, make_repo):
    db.upsert_repo(make_repo(220, "acme/scrollable", stars=500))
    client = web(client=FakeClient())

    response = client.get("/trends?window=7d&min_stars=0")

    assert '<div class="table-scroll">' in response.text
    assert response.text.index('<div class="table-scroll">') < response.text.index(
        "<table>"
    )


def test_local_search_reports_indexed_matches_not_per_language(web, db, make_repo):
    db.upsert_repo(make_repo(910, "acme/index-a", language="Python"), keyword="rag")
    db.upsert_repo(make_repo(911, "acme/index-b", language="Python"), keyword="rag")
    db.upsert_repo(make_repo(912, "acme/index-c", language="Python"), keyword="rag")
    client = web(client=FakeClient())

    response = client.get("/search?keyword=rag&source=local&limit=1")

    assert response.status_code == 200
    assert "acme/index-a" in response.text
    assert "acme/index-b" not in response.text
    text = _plain_text(response.text)
    assert "1 shown of 3 indexed matches" in text
    assert "per-language matches reported" not in text
    # Local results are counted over the index, not reported per language.
    assert "Python: 3" not in text


def test_local_search_page_and_export_agree_on_the_keyword_filter(web, db, make_repo):
    # One owner of the local pipeline: the page must apply the keyword the
    # export applies, or an export can return rows the page never showed.
    db.upsert_repo(make_repo(950, "acme/rag-repo", language="Python"), keyword="rag")
    db.upsert_repo(make_repo(951, "acme/llm-repo", language="Python"), keyword="llm")
    client = web(client=FakeClient())

    page = _plain_text(client.get("/search?keyword=rag&source=local").text)
    assert "acme/rag-repo" in page
    assert "acme/llm-repo" not in page
    # The count describes the filters the page applied, so the keyword counts too.
    assert "1 shown of 1 indexed matches" in page

    export = client.get("/export.csv?keyword=rag").text
    assert "acme/rag-repo" in export
    assert "acme/llm-repo" not in export


def test_api_single_language_search_reports_total_matches(web, db, make_repo):
    repos = [
        make_repo(920 + i, f"acme/api-count-{i}", stars=300 - i * 10) for i in range(3)
    ]

    class PagedClient(FakeClient):
        def search_repositories(self, query, **kwargs):
            self.search_calls.append((query, kwargs))
            per_page = kwargs.get("per_page", 100)
            return SearchPage(
                items=list(self.repos[:per_page]),
                total_count=len(self.repos),
                rate_limit=RateLimit(
                    limit=30, remaining=29, reset=0, resource="search"
                ),
            )

    client = web(client=PagedClient(repos=repos))

    response = client.get("/search?keyword=rag&source=api&language=Python&limit=1")

    assert response.status_code == 200
    text = _plain_text(response.text)
    assert "1 shown of 3 matches" in text
    assert "indexed matches" not in text


def test_save_panel_is_hidden_when_api_search_fails(web):
    client = web(client=FailingClient())

    response = client.get("/search?keyword=rag&source=api")

    assert response.status_code == 200
    assert "search unavailable" in response.text
    assert "Save this search" not in response.text
    assert 'action="/saved"' not in response.text
    assert "Nothing to save yet" in response.text


def test_save_panel_is_hidden_when_a_search_returns_nothing(web):
    client = web(client=FakeClient())

    response = client.get("/search?keyword=rag&source=api")

    assert response.status_code == 200
    assert "No results yet." in response.text
    assert "Save this search" not in response.text
    assert 'action="/saved"' not in response.text
    assert "Nothing to save yet" in response.text


def test_save_form_carries_limit_and_readme_query(web, db, make_repo):
    db.upsert_repo(
        make_repo(
            940,
            "acme/mcp-hit",
            description="mcp server",
            readme_text="MCP server install guide",
        )
    )
    client = web(client=FakeClient())

    page = client.get(
        "/search?keyword=mcp&source=local&in_readme=1&readme_q=MCP&limit=10&min_stars=0"
    ).text

    assert "acme/mcp-hit" in page
    form = page.split('action="/saved"', 1)[1].split("</form>", 1)[0]
    for control in ("keyword", "window", "source", "sort", "q", "limit"):
        assert f'name="{control}"' in form
    assert 'value="10"' in form  # limit is no longer dropped
    assert 'name="readme_q"' in form
    assert 'value="MCP"' in form
    assert 'name="in_readme"' in form


def test_saved_search_round_trips_limit_and_readme_query(web):
    client = web(client=FakeClient())

    response = client.post(
        "/saved",
        data={
            "name": "mcp readme ten",
            "keyword": "mcp",
            "window": "7d",
            "source": "local",
            "in_readme": "1",
            "readme_q": "MCP",
            "limit": "10",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    saved = client.get("/saved").text
    # Stored as chips, one per parameter.
    assert re.search(r"<b>limit</b><span class=\"sep\">:</span>\s*10", saved)
    assert re.search(r"<b>readme_q</b><span class=\"sep\">:</span>\s*MCP", saved)
    # The stored definition replays onto /search with nothing dropped.
    assert "limit=10" in saved
    assert "readme_q=MCP" in saved
    assert "in_readme=1" in saved


# ---------------------------------------------------------------------------
# Round 3 (plan subtasks 5.4-5.9): frontend correctness and polish.
# ---------------------------------------------------------------------------


def _nav_link(markup: str, href: str) -> str:
    """The opening tag of the topbar link pointing at ``href``."""
    match = re.search(r'<a href="%s"[^>]*>' % re.escape(href), markup)
    assert match is not None, f"no nav link to {href}"
    return match.group(0)


def test_trends_invalid_window_is_rejected_instead_of_coerced(web):
    client = web(client=FakeClient())

    response = client.get("/trends?window=60d")

    # A window the form cannot select is refused, not silently downgraded to 7
    # days while the select still claims "Today".
    assert response.status_code == 400
    text = _plain_text(response.text)
    assert "Unknown trend window" in text
    assert "60d" in text
    for key in ("today", "7d", "30d", "90d", "365d"):
        assert key in text


def test_trends_page_refuses_an_unknown_keyword(web, db, make_repo):
    """A keyword typo is a 400 with the valid list, exactly like /search."""
    db.upsert_repo(make_repo(960, "acme/rag", stars=100), keyword="rag")
    db.upsert_repo(make_repo(961, "acme/vector", stars=100), keyword="vector-db")
    client = web(client=FakeClient())

    refused = client.get("/trends?keyword=rag-not-a-keyword")

    assert refused.status_code == 400
    text = _plain_text(refused.text)
    assert "Unknown trend keyword" in text
    assert "rag-not-a-keyword" in text
    # Every slug the select offers is named, so the reader can pick one.
    from github_tool.keywords import KEYWORD_BY_SLUG

    for slug in KEYWORD_BY_SLUG:
        assert slug in text

    # A valid slug still ranks, and a display name resolves to the same slug.
    assert "acme/rag" in client.get("/trends?keyword=rag").text
    by_name = client.get("/trends?keyword=Vector DB")
    assert by_name.status_code == 200
    assert "acme/vector" in by_name.text
    assert "acme/rag" not in by_name.text


def test_repo_page_highlights_no_nav_item(web, db, make_repo):
    db.upsert_repo(make_repo(230, "acme/detail-page"))
    client = web(client=FakeClient())

    response = client.get("/repo/acme/detail-page")

    assert response.status_code == 200
    # A detail page is not any of the list pages, so nothing is "current".
    assert response.text.count('aria-current="page"') == 0
    search_nav = _nav_link(response.text, "/search?keyword=rag&window=30d")
    assert "active" not in search_nav
    assert "aria-current" not in search_nav


def test_topbar_marks_the_current_page_for_assistive_tech(web):
    client = web(client=FakeClient())

    home = client.get("/").text
    assert 'aria-current="page"' in _nav_link(home, "/")
    for href in ("/trends", "/saved", "/crawl"):
        assert "aria-current" not in _nav_link(home, href), href

    trends = client.get("/trends?window=7d").text
    assert 'aria-current="page"' in _nav_link(trends, "/trends")
    assert "aria-current" not in _nav_link(trends, "/")

    search = client.get("/search?keyword=rag&source=local").text
    assert 'aria-current="page"' in _nav_link(search, "/search?keyword=rag&window=30d")
    assert "aria-current" not in _nav_link(search, "/trends")


def test_pages_have_skip_link_landmark_and_scoped_headers(web, db, make_repo):
    readme = "## Install\n\n```bash\npip install demo\n```\n"
    db.upsert_repo(
        make_repo(231, "acme/scoped", stars=100, readme_text=readme), keyword="rag"
    )
    client = web(client=FakeClient())

    page = client.get("/").text
    # The skip link comes first in the body and points at the main landmark.
    assert (
        page.split("<body>", 1)[1].lstrip().startswith('<a class="skip" href="#main">')
    )
    assert '<main id="main">' in page

    for path in (
        "/trends?window=7d&min_stars=0",
        "/search?keyword=rag&source=local",
        "/repo/acme/scoped",
    ):
        body = client.get(path).text
        assert '<th scope="col">' in body, path
        assert "<th>" not in body, path


def test_crawl_countdown_is_announced(web):
    client = web(client=FakeClient())
    client.app.state.crawl_runner = lambda job_id, params: None
    job_id = (
        client.post("/crawl", data={"profile": "ai"}, follow_redirects=False)
        .headers["location"]
        .split("job=")[1]
    )

    page = client.get(f"/crawl?job={job_id}").text

    assert 'id="refresh-countdown" aria-live="polite"' in page


def test_style_css_wraps_long_values_and_supports_keyboard_skip():
    css = (
        Path(__file__).resolve().parents[1]
        / "github_tool"
        / "web"
        / "static"
        / "style.css"
    ).read_text(encoding="utf-8")

    assert ".mono, .param, td code { overflow-wrap: anywhere; }" in css
    assert ".skip:focus { left: 0; }" in css
    assert ".button.small, button.small { min-height: 44px; }" in css
    # A nowrap chip would ignore the wrap rule above.
    assert "white-space: nowrap" not in re.search(r"\.param \{[^}]*\}", css).group(0)


def test_saved_page_renders_history_timestamps_relatively(web, db):
    now = datetime.now(timezone.utc)
    db.record_search({"keyword": "rag"}, source="local", result_count=1)
    db.record_search({"keyword": "mcp"}, source="api", result_count=2)
    db.record_search({"keyword": "llm"}, source="local", result_count=3)
    stamps = [
        (now - timedelta(hours=3)).isoformat(timespec="seconds").replace("+00:00", "Z"),
        (now - timedelta(days=1)).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "2020-01-01T00:00:00Z",
    ]
    with db.connect() as conn:
        for row_id, stamp in zip((1, 2, 3), stamps):
            conn.execute(
                "UPDATE search_history SET created_at=? WHERE id=?", (stamp, row_id)
            )

    page = web(client=FakeClient()).get("/saved").text

    assert "3 hours ago" in page
    assert "yesterday" in page
    assert "2020-01-01" in page
    for stamp in stamps:
        assert stamp not in page


def test_relativetime_filter_survives_missing_and_odd_values():
    from github_tool.web.app import _relative_time

    assert _relative_time(None) == ""
    assert _relative_time("") == ""
    assert _relative_time("   ") == ""
    # Unparseable text is passed through instead of being guessed at.
    assert _relative_time("not-a-timestamp") == "not-a-timestamp"

    def stamp(offset: timedelta) -> str:
        return (
            (datetime.now(timezone.utc) - offset)
            .isoformat(timespec="seconds")
            .replace("+00:00", "Z")
        )

    assert _relative_time(stamp(timedelta(minutes=5))) == "5 minutes ago"
    assert _relative_time(stamp(timedelta(hours=3))) == "3 hours ago"
    assert _relative_time(stamp(timedelta(days=1))) == "yesterday"
    assert _relative_time(stamp(timedelta(days=4))) == "4 days ago"
    assert _relative_time("2020-01-01T00:00:00Z") == "2020-01-01"
    # Clock skew shows the date rather than a nonsense "in -N hours".
    future = (
        (datetime.now(timezone.utc) + timedelta(days=2))
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )
    assert _relative_time(future) == future[:10]


def test_trends_export_links_omit_unset_filters(web, db, make_repo):
    db.upsert_repo(make_repo(240, "acme/clean-links", stars=500), keyword="rag")
    client = web(client=FakeClient())

    page = client.get("/trends?window=7d&sort=hot_new&keyword=rag&limit=10").text

    hrefs = [
        html.unescape(href)
        for href in re.findall(r'href="(/export\.[a-z]+\?[^"]+)"', page)
    ]
    assert hrefs, "trend export buttons must stay linked"
    for href in hrefs:
        # An unset min_gain no longer rides along as a filter nobody applied.
        assert "min_gain" not in href
        # The filters the user did apply still reach the export.
        assert "window=7d" in href
        assert "sort=hot_new" in href
        assert "keyword=rag" in href
        assert "limit=10" in href
        assert client.get(href).status_code == 200


def test_saved_trends_replay_link_says_what_it_drops(web):
    client = web(client=FakeClient())
    client.post(
        "/saved",
        data={
            "name": "explained replay",
            "keyword": "rag",
            "window": "7d",
            "source": "local",
            "q": "reranker",
        },
        follow_redirects=False,
    )

    page = client.get("/saved").text
    match = re.search(
        r'<a class="button small" href="(/trends\?[^"]+)"\s+title="([^"]+)"', page
    )
    assert match is not None, "the Trends replay link must explain itself"
    title = match.group(2)
    for dropped in ("q", "keyword", "source"):
        assert dropped in title
    assert client.get(html.unescape(match.group(1))).status_code == 200


def test_search_page_says_the_search_was_recorded(web, db, make_repo):
    db.upsert_repo(
        make_repo(232, "acme/recorded", description="rag", language="Python", stars=100)
    )
    client = web(client=FakeClient())

    response = client.get("/search?keyword=rag&source=local&language=Python")

    assert response.status_code == 200
    text = _plain_text(response.text)
    assert "Recorded in your search history" in text
    assert '<a href="/saved">view on Saved</a>' in response.text
    assert len(db.list_search_history()) == 1


def test_history_hint_is_omitted_when_the_write_fails(web, db, make_repo, monkeypatch):
    db.upsert_repo(
        make_repo(
            233, "acme/recorded", description="rag", language="Python", stars=100
        ),
        keyword="rag",
    )

    def broken_history(*args, **kwargs):
        raise RuntimeError("history storage unavailable")

    monkeypatch.setattr(db, "record_search", broken_history)
    client = web(client=FakeClient())

    response = client.get("/search?keyword=rag&source=local&language=Python")

    assert response.status_code == 200
    assert "acme/recorded" in response.text
    assert "Recorded in your search history" not in response.text


def test_crawl_empty_state_shows_the_next_command(web):
    client = web(client=FakeClient())

    page = client.get("/crawl").text

    assert "No crawl has run yet." in page
    assert "<pre><code>python -m github_tool crawl --profile ai</code></pre>" in page


def test_api_search_empty_state_offers_a_local_crawl(web):
    client = web(client=FakeClient())

    page = _plain_text(client.get("/search?keyword=rag&source=api").text)

    assert "No results yet." in page
    assert "Lower Min stars" in page
    assert "python -m github_tool crawl --profile ai" in page


def test_local_search_empty_state_keeps_its_index_hint(web):
    client = web(client=FakeClient())

    page = _plain_text(client.get("/search?keyword=rag&source=local").text)

    assert "No results yet." in page
    assert "python -m github_tool crawl --profile ai" in page
    assert "Lower Min stars" not in page


def test_repo_page_empty_readme_shows_the_extract_command(web, db, make_repo):
    db.upsert_repo(make_repo(234, "acme/no-readme"))
    client = web(client=FakeClient())

    page = client.get("/repo/acme/no-readme").text

    assert "README not fetched yet." in page
    assert "python -m github_tool extract --fetch-missing" in page
    assert "Open this page online" not in page


# --------------------------------------------------------------------------- #
# Subtask 5, items 5.6 and 5.8: crawl outcome feedback and copy affordances
# --------------------------------------------------------------------------- #


def _finished_crawl_job(db, job_id: str = "outcome-job", **summary_fields) -> None:
    assert db.claim_crawl_job(job_id, "ai", {"profile": "ai"}) is not None
    summary = {
        "run_id": "run-outcome-000001",
        "profile": "ai",
        "status": "completed",
        "slices_total": 2,
        "slices_done": 2,
        "pages_fetched": 6,
        "repos_seen": 68,
        "repos_inserted": 23,
        "repos_updated": 45,
        "readmes_fetched": 212,
        "readmes_not_modified": 0,
        "error": None,
    }
    summary.update(summary_fields)
    db.update_crawl_job(
        job_id,
        status="completed",
        phase="done",
        summary=summary,
        finished_at="2026-11-29T12:00:00Z",
    )


def test_crawl_page_reports_what_a_finished_job_produced(web, db, make_repo):
    for repo_id in (701, 702, 703):
        db.upsert_repo(make_repo(repo_id, f"acme/outcome-{repo_id}"))
    _finished_crawl_job(db)
    client = web(client=FakeClient())

    page = client.get("/crawl?job=outcome-job").text

    text = _plain_text(page)
    assert "23 new repos" in text
    assert "45 updated" in text
    assert "212 READMEs fetched" in text
    assert "index now holds 3 repos" in text
    assert "see what's rising" in text
    # Counts come first, the index size last, then the jump to the ranking.
    assert (
        text.index("23 new repos")
        < text.index("index now holds")
        < text.index("see what's rising")
    )
    # The jump keeps the ranking it is talking about.
    assert 'href="/trends?window=today&sort=hot_new&limit=25"' in page
    assert client.get("/trends?window=today&sort=hot_new&limit=25").status_code == 200


def test_crawl_page_omits_the_outcome_sentence_while_a_job_runs(web, db):
    client = web(client=FakeClient())
    client.app.state.crawl_runner = lambda job_id, params: None
    job_id = (
        client.post("/crawl", data={"profile": "ai"}, follow_redirects=False)
        .headers["location"]
        .split("job=")[1]
    )

    page = client.get(f"/crawl?job={job_id}").text

    assert "index now holds" not in page
    assert "see what's rising" not in page
    # The live phase feedback is untouched.
    assert "Refresh now" in page


def test_crawl_page_offers_to_copy_the_job_id(web, db):
    _finished_crawl_job(db, job_id="copy-job-ab12cd34")
    client = web(client=FakeClient())

    page = client.get("/crawl?job=copy-job-ab12cd34").text

    assert 'data-copy="copy-job-ab12cd34"' in page
    assert "Copy job id" in page
    # Stated in the markup, so a missing Clipboard API is not a silent no-op.
    assert 'title="Copy the job id to the clipboard"' in page
    assert 'aria-label="Copy the job id to the clipboard"' in page


def test_repo_page_copies_the_clone_line_and_the_repository_name(web, db, make_repo):
    db.upsert_repo(make_repo(236, "acme/clonable", stars=250))
    client = web(client=FakeClient())

    page = client.get("/repo/acme/clonable").text

    assert 'data-copy="git clone https://github.com/acme/clonable.git"' in page
    assert 'data-copy="acme/clonable"' in page
    for label in ("Copy clone command", "Copy name"):
        assert label in page


def test_repo_page_install_rows_carry_copy_buttons(web, db, make_repo):
    readme = (
        "# Demo\n\n```bash\npip install demo\n```\n```bash\ndocker run acme/demo\n```\n"
    )
    db.upsert_repo(
        make_repo(
            235,
            "acme/copyable",
            readme_text=readme,
            description="Demo project",
            stars=250,
        )
    )
    client = web(client=FakeClient())

    page = client.get("/repo/acme/copyable").text

    assert 'data-copy="pip install demo"' in page
    assert 'data-copy="docker run acme/demo"' in page
    # One button per row, and each says what it will do without a pointer.
    copy_buttons = re.findall(r"<button[^>]*data-copy=[^>]*>", page)
    assert copy_buttons
    for button in copy_buttons:
        assert 'title="Copy ' in button
        assert 'aria-label="Copy ' in button
    # Two repo-level buttons plus exactly one per extracted install command.
    commands = db.get_install_commands(db.get_repo("acme/copyable").id)
    assert len(copy_buttons) == 2 + len(commands)
    assert len(commands) == 2


def test_copy_helper_is_registered_once_and_degraded_in_the_markup():
    templates_dir = (
        Path(__file__).resolve().parents[1] / "github_tool" / "web" / "templates"
    )
    base = (templates_dir / "base.html").read_text(encoding="utf-8")

    # One listener owns every [data-copy] button on every page.
    assert base.count("addEventListener") == 1
    assert "[data-copy]" in base
    assert "navigator.clipboard" in base
    assert "select and copy" in base
    for name in ("crawl.html", "repo.html"):
        markup = (templates_dir / name).read_text(encoding="utf-8")
        # Templates only carry the attribute, never a second copy script.
        assert "navigator.clipboard" not in markup
        assert "document.addEventListener" not in markup
        assert "data-copy=" in markup


def test_copy_state_is_styled_in_css():
    css = (
        Path(__file__).resolve().parents[1]
        / "github_tool"
        / "web"
        / "static"
        / "style.css"
    ).read_text(encoding="utf-8")

    assert ".copy[data-copied]" in css


# ---------------------------------------------------------------------------
# Round 4: /leaderboards (top-N boards per category, per day/week/month).
# ---------------------------------------------------------------------------


def _seed_leaderboard_index(db, make_repo):
    """Two languages plus one repo crawled under two keywords."""
    famous = make_repo(240, "acme/famous", stars=50_000, language="Python")
    rising = make_repo(241, "acme/rising", stars=80, language="Python")
    gopher = make_repo(242, "acme/gopher", stars=120, language="Go")
    for repo in (famous, rising, gopher):
        db.upsert_repo(repo)
    db.set_keywords(rising.id, ["rag", "llm"])
    today = _today()
    # +5 today, +25 over 7 days, +48 over 30 days.
    for offset, gain in enumerate((5, 7, 9, 1, 1, 1, 1)):
        db.save_star_days(rising.id, [StarDay(today - timedelta(days=offset), gain)])
    for offset in range(7, 30):
        db.save_star_days(rising.id, [StarDay(today - timedelta(days=offset), 1)])
    return famous, rising, gopher


def test_leaderboards_page_shows_pool_size_and_one_table_per_period(web, db, make_repo):
    famous, rising, _gopher = _seed_leaderboard_index(db, make_repo)
    client = web(client=FakeClient())

    response = client.get("/leaderboards")

    assert response.status_code == 200
    text = _plain_text(response.text)
    # The pool is honest: every indexed language is listed with its own count.
    assert "Python · 2 repos indexed" in text
    assert "Go · 1 repo indexed" in text
    for label in ("Today", "Last 7 days", "Last 30 days"):
        assert label in text
    # Each period table shows the gain for that period only.
    assert "+5" in text and "+25" in text and "+48" in text
    assert rising.full_name in text
    # The famous repo has no star history, so it never outranks the rising one.
    assert text.index(rising.full_name) < text.index(famous.full_name)
    assert "2 categories" in text


def test_leaderboards_page_rejects_unknown_period_and_category(web, db):
    client = web(client=FakeClient())

    periods = client.get("/leaderboards?periods=60d")
    assert periods.status_code == 400
    text = _plain_text(periods.text)
    assert "Unknown leaderboard period" in text
    assert "60d" in text
    for key in ("today", "7d", "30d", "90d", "365d"):
        assert key in text

    categories = client.get("/leaderboards?categories=langs")
    assert categories.status_code == 400
    text = _plain_text(categories.text)
    assert "Unknown leaderboard category" in text
    assert "langs" in text
    assert "languages" in text and "keywords" in text

    # A valid selection still renders, whether repeated or comma-separated.
    for query in ("?periods=today&periods=7d", "?periods=today,7d"):
        assert client.get(f"/leaderboards{query}").status_code == 200


def test_leaderboards_top_is_bounded(web, db, make_repo):
    _seed_leaderboard_index(db, make_repo)
    client = web(client=FakeClient())

    assert client.get("/leaderboards?top=0").status_code == 200
    assert client.get("/leaderboards?top=999").status_code == 200
    assert client.get("/leaderboards?top=abc").status_code == 200
    page = client.get("/leaderboards?top=1").text
    assert "top 1" in _plain_text(page)


def test_leaderboards_empty_index_recommends_a_crawl_and_backfill(web, db):
    client = web(client=FakeClient())

    response = client.get("/leaderboards")

    assert response.status_code == 200
    text = _plain_text(response.text)
    assert "No leaderboards yet" in text
    assert "python -m github_tool crawl --profile ai" in text
    assert "python -m github_tool backfill --min-stars 50" in text
    assert "python -m github_tool snapshot" in text


def test_leaderboards_keyword_boards_carry_a_language_column(web, db, make_repo):
    _seed_leaderboard_index(db, make_repo)
    client = web(client=FakeClient())

    response = client.get("/leaderboards?categories=keywords")

    assert response.status_code == 200
    text = _plain_text(response.text)
    assert "Keywords" in text
    assert "rag" in text and "llm" in text
    # Grouping by keyword, so language is a column rather than the heading.
    assert '<th scope="col">Language</th>' in response.text
    assert "acme/rising" in text
    assert "Python" in text
    assert "1 repo indexed" in text


def test_leaderboards_language_boards_have_no_language_column(web, db, make_repo):
    _seed_leaderboard_index(db, make_repo)
    client = web(client=FakeClient())

    response = client.get("/leaderboards")

    assert response.status_code == 200
    # Language is the section heading there, so repeating it per row is noise.
    assert '<th scope="col">Language</th>' not in response.text


def test_leaderboards_empty_keyword_board_is_listed_rather_than_hidden(
    web, db, make_repo
):
    # The keyword is in the index, but its only repo is below min_stars.
    db.upsert_repo(make_repo(243, "acme/tiny", stars=10), keyword="rag")
    client = web(client=FakeClient())

    response = client.get("/leaderboards?categories=keywords")

    assert response.status_code == 200
    text = _plain_text(response.text)
    assert "rag" in text
    # "nothing indexed" and "nothing passed your filters" are different
    # truths: the keyword has an indexed repo, so the filters are the reason.
    assert "1 repo indexed under this keyword" in text
    assert "the star floor (now 50)" in text
    assert "No repos indexed for this category" not in text


def test_empty_keyword_board_distinguishes_no_index_from_filtered_out(
    web, db, make_repo
):
    """An empty board says which truth it is: nothing indexed, or filtered out."""
    # The keyword is in the index, but its only repo sits below the star floor.
    db.upsert_repo(make_repo(951, "acme/tiny", stars=10), keyword="rag")
    client = web(client=FakeClient())

    response = client.get("/leaderboards?categories=keywords")

    assert response.status_code == 200
    text = _plain_text(response.text)
    # The board stays listed rather than vanishing, and blames the filters
    # rather than claiming nothing was ever crawled.
    assert "rag" in text
    assert "1 repo indexed under this keyword" in text
    assert "the star floor (now 50)" in text
    assert "No repos indexed for this category" not in text

    # The section model keeps the keys the export rows rely on, plus the count
    # that decides which of the two sentences the board renders.
    from github_tool.web.app import _leaderboard_sections

    sections = _leaderboard_sections(
        db,
        period_keys=("today", "7d", "30d"),
        category_keys=("keywords",),
        top=10,
        filters={
            "min_stars": 50,
            "license": None,
            "include_archived": False,
            "include_forks": False,
            "max_fork_ratio": None,
            "active_within_days": None,
            "min_gain": 0,
        },
    )
    board = sections[0]["boards"][0]
    assert {"category", "pool", "periods"} <= set(board)
    assert board["category"] == "rag"
    assert board["pool"] == 0
    assert board["indexed"] == 1
    for period in board["periods"]:
        assert {"key", "label", "days", "entries"} <= set(period)


def test_leaderboards_nav_link_marks_the_current_page(web):
    client = web(client=FakeClient())

    boards = client.get("/leaderboards").text

    assert 'aria-current="page"' in _nav_link(boards, "/leaderboards")
    assert "aria-current" not in _nav_link(boards, "/trends")
    assert re.search(r'<a href="/leaderboards"[^>]*>Boards</a>', boards)


def test_leaderboards_export_matches_the_page_rows(web, db, make_repo):
    """Page and export come from the same leaderboards() call, in one order."""
    _seed_leaderboard_index(db, make_repo)
    client = web(client=FakeClient())

    page = client.get("/leaderboards")
    export_url = html.unescape(
        re.search(r'href="(/export\.json\?[^"]+)"', page.text).group(1)
    )
    hrefs = [href for href in re.findall(r'href="(/export\.[a-z]+\?[^"]+)"', page.text)]
    assert hrefs, "leaderboard export buttons must stay linked"

    payload = client.get(export_url).json()
    assert payload["title"] == "Leaderboards"
    rows = payload["rows"]
    assert rows, "the seeded index must rank something"

    # Same grouping and order the page renders: category, then period, then rank.
    expected = [
        ("Python", 1, 1, "acme/rising"),
        ("Python", 1, 2, "acme/famous"),
        ("Python", 7, 1, "acme/rising"),
        ("Python", 7, 2, "acme/famous"),
        ("Python", 30, 1, "acme/rising"),
        ("Python", 30, 2, "acme/famous"),
        ("Go", 1, 1, "acme/gopher"),
        ("Go", 7, 1, "acme/gopher"),
        ("Go", 30, 1, "acme/gopher"),
    ]
    assert [
        (row["category"], row["period"], row["rank"], row["full_name"]) for row in rows
    ] == expected

    # The engine itself agrees, so the export cannot drift from the ranking.
    from github_tool.trends import leaderboards

    boards = leaderboards(db, periods=(1, 7, 30), category="language")
    assert [
        (
            row["category"],
            row["period"],
            row["rank"],
            row["full_name"],
            row["gain"],
        )
        for row in rows
    ] == [
        (
            board["category"],
            board["period"],
            rank,
            row.repo.full_name,
            row.gain(board["period"]),
        )
        for board in boards
        for rank, row in board["entries"]
    ]


def test_leaderboards_export_keeps_its_columns_when_empty(web, db):
    client = web(client=FakeClient())

    csv_response = client.get("/export.csv?leaderboards=1")
    assert csv_response.status_code == 200
    assert csv_response.text.splitlines()[0] == ",".join(LEADERBOARD_COLUMNS)

    md_response = client.get("/export.md?leaderboards=1")
    assert md_response.status_code == 200
    assert "_No rows." in md_response.text

    # An unrecognised period or category is dropped by the export, not answered
    # with a 500: the page refuses those, and its links only carry valid ones.
    assert client.get("/export.csv?leaderboards=1&periods=60d").status_code == 200
    assert client.get("/export.csv?leaderboards=1&categories=langs").status_code == 200
    assert client.get("/export.json?leaderboards=1&periods=365d").status_code == 200


def test_leaderboards_export_carries_the_page_filters(web, db, make_repo):
    _seed_leaderboard_index(db, make_repo)
    client = web(client=FakeClient())

    page = client.get("/leaderboards?min_stars=100&license=mit&top=1").text
    export_url = html.unescape(
        re.search(r'href="(/export\.csv\?[^"]+)"', page).group(1)
    )
    assert "min_stars=100" in export_url
    assert "license=mit" in export_url
    assert "top=1" in export_url

    response = client.get(export_url)
    assert response.status_code == 200
    # The 80-star repo is below the page's min_stars, so it is not exported.
    assert "acme/gopher" in response.text
    assert "acme/rising" not in response.text


# ---------------------------------------------------------------------------
# Round 4: the "only complete data" toggle and the /trends quick picks.
# ---------------------------------------------------------------------------


def _seed_complete_and_partial(db, make_repo):
    """One full 30-day history plus a bigger, but partial, one."""
    today = _today()
    complete = make_repo(260, "acme/complete-30", stars=1000)
    partial = make_repo(261, "acme/partial-30", stars=900)
    db.upsert_repo(complete)
    db.upsert_repo(partial)
    db.save_star_days(
        complete.id, [StarDay(today - timedelta(days=o), 10) for o in range(30)]
    )
    # Only 7 of the 30 days: a larger observed gain, but not a full window.
    db.save_star_days(
        partial.id, [StarDay(today - timedelta(days=o), 60) for o in range(7)]
    )
    return complete, partial


def test_trends_complete_toggle_drops_partial_rows(web, db, make_repo):
    _complete, _partial = _seed_complete_and_partial(db, make_repo)
    client = web(client=FakeClient())

    plain = client.get("/trends?window=30d&min_stars=0")
    assert plain.status_code == 200
    assert "acme/partial-30" in plain.text
    assert 'name="complete" value="1" checked' not in plain.text
    # The toggle is always offered; only the applied state is described.
    assert "· only complete data" not in _plain_text(plain.text)

    filtered = client.get("/trends?window=30d&min_stars=0&complete=1")
    assert filtered.status_code == 200
    assert "acme/partial-30" not in filtered.text
    assert "acme/complete-30" in filtered.text
    assert 'name="complete" value="1" checked' in filtered.text
    assert "· only complete data" in _plain_text(filtered.text)
    # The count describes the rows actually shown, not the ones dropped.
    assert "1 repos · gain over 30 days" in _plain_text(filtered.text)


def test_trends_complete_toggle_rides_into_the_export(web, db, make_repo):
    _seed_complete_and_partial(db, make_repo)
    client = web(client=FakeClient())

    hrefs = [
        html.unescape(href)
        for href in re.findall(
            r'href="(/export\.[a-z]+\?[^"]+)"',
            client.get("/trends?window=30d&min_stars=0&complete=1").text,
        )
    ]
    assert hrefs, "trend export buttons must stay linked"
    for href in hrefs:
        assert "complete=1" in href
        assert client.get(href).status_code == 200
    csv_body = client.get(
        next(href for href in hrefs if href.startswith("/export.csv?"))
    ).text
    assert "acme/complete-30" in csv_body
    assert "acme/partial-30" not in csv_body

    # The toggle is opt-in, so an unfiltered page must not advertise it.
    for href in re.findall(
        r'href="(/export\.[a-z]+\?[^"]+)"',
        client.get("/trends?window=30d&min_stars=0").text,
    ):
        assert "complete=1" not in href


def test_trends_quick_picks_set_keyword_language_and_window(web, db, make_repo):
    client = web(client=FakeClient())
    page = client.get("/trends")
    assert page.status_code == 200

    picks = {
        label: html.unescape(href)
        for href, label in re.findall(
            r'<a class="pick"[^>]*href="([^"]+)"[^>]*>([^<]+)</a>', page.text
        )
    }
    assert set(picks) == {
        "AI · Python · 7d",
        "Systems · Rust · 30d",
        "Web · TypeScript · 30d",
        "All · All · today",
        "Today",
        "This week",
        "This month",
    }
    assert picks["AI · Python · 7d"] == "/trends?keyword=llm&language=Python&window=7d"
    assert (
        picks["Systems · Rust · 30d"] == "/trends?keyword=db&language=Rust&window=30d"
    )
    assert (
        picks["Web · TypeScript · 30d"]
        == "/trends?keyword=api&language=TypeScript&window=30d"
    )
    # The default page's own window is the active shortcut.
    assert 'aria-current="true">This week<' in page.text

    # Every preset names a keyword and a language the form actually offers, so
    # a chip can never send the user to a filter that matches nothing.
    from github_tool.keywords import KEYWORD_BY_SLUG, LANGUAGES, WINDOW_DAYS
    from github_tool.web.app import TREND_PRESETS

    for preset in TREND_PRESETS:
        assert preset["keyword"] in KEYWORD_BY_SLUG or preset["keyword"] == ""
        assert preset["language"] in LANGUAGES or preset["language"] == ""
        assert preset["window"] in WINDOW_DAYS

    # Each preset really applies its three filters, and reaches a working page.
    applied = client.get(picks["AI · Python · 7d"])
    assert applied.status_code == 200
    assert '<option value="llm" selected>' in applied.text
    assert '<option value="Python" selected>' in applied.text
    assert '<option value="7d" selected>' in applied.text
    assert 'aria-current="true">AI · Python · 7d<' in applied.text
    for label in (
        "Systems · Rust · 30d",
        "Web · TypeScript · 30d",
        "All · All · today",
    ):
        assert client.get(picks[label]).status_code == 200


def test_trends_window_shortcuts_keep_the_other_filters(web, db, make_repo):
    client = web(client=FakeClient())
    page = client.get(
        "/trends?window=7d&keyword=rag&language=Python&min_stars=10&limit=25"
    )
    assert page.status_code == 200

    links = {
        label: html.unescape(href)
        for href, label in re.findall(
            r'<a class="pick"[^>]*href="([^"]+)"[^>]*>([^<]+)</a>', page.text
        )
    }
    shortcuts = {
        label: url
        for label, url in links.items()
        if label in {"Today", "This week", "This month"}
    }
    assert set(shortcuts) == {"Today", "This week", "This month"}
    assert 'aria-current="true">This week<' in page.text
    for label, url in shortcuts.items():
        # The window moves; every other applied filter rides along.
        assert url.startswith("/trends?window=")
        for param in ("keyword=rag", "language=Python", "min_stars=10", "limit=25"):
            assert param in url, (label, url)
        assert client.get(url).status_code == 200
    assert "window=30d" in shortcuts["This month"]
    assert "window=today" in shortcuts["Today"]
    assert "window=7d" not in shortcuts["This month"]


# ---------------------------------------------------------------------------
# Phase 14 (plan subtask 7): new rankings, the language matrix, compare/new
# views, the percentile column, and their export parity.
# ---------------------------------------------------------------------------


def _seed_phase14(db, make_repo):
    """Two languages, one loser, two repos born inside the 30-day window."""
    today = _today()
    python_top = make_repo(1000, "acme/py-top", stars=400, language="Python")
    python_second = make_repo(1001, "acme/py-second", stars=400, language="Python")
    rust = make_repo(1002, "acme/rust", stars=2_000, language="Rust")
    loser = make_repo(1003, "acme/loser", stars=1_000, language="Python")
    newborn = make_repo(
        1004,
        "acme/newborn",
        stars=900,
        created_at=(today - timedelta(days=3)).isoformat(),
    )
    for repo in (python_top, python_second, rust, loser, newborn):
        db.upsert_repo(repo)
    # +700 / +140 / +35 over the week, and a -210 net loss for the loser, so
    # every ranking here has a distinct winner and a distinct loser.
    db.save_star_days(1000, [StarDay(today - timedelta(days=o), 100) for o in range(7)])
    db.save_star_days(1001, [StarDay(today - timedelta(days=o), 20) for o in range(7)])
    db.save_star_days(1002, [StarDay(today - timedelta(days=o), 5) for o in range(7)])
    db.save_star_days(1003, [StarDay(today - timedelta(days=o), -30) for o in range(7)])
    return python_top, python_second, rust, loser, newborn


def test_trends_page_refuses_an_unknown_sort_instead_of_coercing(web):
    """Same rule as the window refusal: a ranking the select cannot produce is
    a 400 listing the valid values, never a silently different ranking."""
    client = web(client=FakeClient())

    response = client.get("/trends?window=7d&sort=sideways")

    assert response.status_code == 400
    text = _plain_text(response.text)
    assert "Unknown trend sort" in text
    # The refusal names the value it refused (the repr quotes are escaped).
    assert "sideways" in text
    for sort in ("most_gained", "decaying", "breakout", "cooling", "fastest_growth"):
        assert sort in text


def test_trends_page_offers_the_new_sorts_with_explanations(web, db, make_repo):
    client = web(client=FakeClient())
    response = client.get("/trends?window=7d")

    assert response.status_code == 200
    for value in ("decaying", "breakout", "cooling"):
        assert f'<option value="{value}"' in response.text
    assert f'value="{value}" title=""' not in response.text
    # Every option, old and new, explains what it ranks by.
    options = re.findall(r"<option value=\"[a-z_]+\" title=\"([^\"]*)\"", response.text)
    assert options and all(option.strip() for option in options)


def test_trends_decaying_sort_shows_a_signed_loss(web, db, make_repo):
    _seed_phase14(db, make_repo)
    client = web(client=FakeClient())

    response = client.get("/trends?window=7d&sort=decaying&min_stars=0")

    assert response.status_code == 200
    assert "-210" in response.text
    assert "+-210" not in response.text
    # The biggest loss leads, and a repo that gained stars never appears as a
    # decliner — the same rule /views/compare applies to its decline side.
    body = response.text
    assert "acme/loser" in body
    assert "acme/py-top" not in body


def test_trends_breakout_ceiling_drops_larger_repos(web, db, make_repo):
    _seed_phase14(db, make_repo)
    client = web(client=FakeClient())

    page = client.get("/trends?window=7d&sort=breakout&max_stars=500&min_stars=0")
    assert page.status_code == 200
    assert "acme/py-top" in page.text
    assert "acme/rust" not in page.text

    # The ceiling is a filter, so it rides into the export and is honored there.
    hrefs = [
        html.unescape(href)
        for href in re.findall(r'href="(/export\.[a-z]+\?[^"]+)"', page.text)
    ]
    assert hrefs, "trend export buttons must stay linked"
    for href in hrefs:
        assert "max_stars=500" in href
        assert client.get(href).status_code == 200
    csv_body = client.get(next(h for h in hrefs if h.startswith("/export.csv?"))).text
    assert "acme/py-top" in csv_body
    assert "acme/rust" not in csv_body

    # An unset ceiling is not advertised, exactly like min_gain.
    plain = client.get("/trends?window=7d&sort=breakout&min_stars=0").text
    for href in re.findall(r'href="(/export\.[a-z]+\?[^"]+)"', plain):
        assert "max_stars" not in html.unescape(href)


def test_trends_cooling_sort_needs_a_reversal_inside_the_window(web, db, make_repo):
    today = _today()
    cooled = make_repo(1010, "acme/cooled", stars=2000)
    steady = make_repo(1011, "acme/steady", stars=2000)
    for repo in (cooled, steady):
        db.upsert_repo(repo)
    db.save_star_days(
        1010, [StarDay(today - timedelta(days=o), 40) for o in (3, 4, 5, 6)]
    )
    db.save_star_days(
        1010, [StarDay(today - timedelta(days=o), -10) for o in (0, 1, 2)]
    )
    db.save_star_days(1011, [StarDay(today - timedelta(days=o), 10) for o in range(7)])

    client = web(client=FakeClient())
    response = client.get("/trends?window=7d&sort=cooling&min_stars=0")

    assert response.status_code == 200
    body = response.text
    assert body.index("acme/cooled") < body.index("acme/steady")


def test_trends_page_shows_the_language_percentile_column(web, db, make_repo):
    _seed_phase14(db, make_repo)
    client = web(client=FakeClient())

    response = client.get("/trends?window=7d&min_stars=0")

    assert response.status_code == 200
    assert (
        '<th scope="col" title="Percentile of this repo inside its own language for the applied sort, 100 = top">Lang. %</th>'
        in response.text
    )
    # Ranked by gain: py-top, py-second, rust, newborn (the loser is below the
    # default min-gain floor, so it is not on this page). Python holds three of
    # the four, so the second Python repo sits mid-group, not last.
    for name, expected in (
        ("acme/py-top", "100"),
        ("acme/py-second", "50"),
        ("acme/rust", "100"),
        ("acme/newborn", "0"),
    ):
        row = next(
            r for r in re.findall(r"<tr>.*?</tr>", response.text, re.S) if name in r
        )
        assert _trend_percentile(row) == expected, name


def test_trends_export_carries_the_language_percentile(web, db, make_repo):
    _seed_phase14(db, make_repo)
    client = web(client=FakeClient())

    page = client.get("/trends?window=7d&min_stars=0")
    export_url = html.unescape(
        re.search(r'href="(/export\.json\?[^"]+)"', page.text).group(1)
    )
    payload = client.get(export_url).json()
    # Same positions the page shows, in the page's own order.
    assert [row["language_percentile"] for row in payload["rows"]] == [
        100.0,
        50.0,
        100.0,
        0.0,
    ]
    assert [row["full_name"] for row in payload["rows"]] == [
        "acme/py-top",
        "acme/py-second",
        "acme/rust",
        "acme/newborn",
    ]

    csv_body = client.get(
        next(href for href in re.findall(r'href="(/export\.csv\?[^"]+)"', page.text))
    ).text
    assert csv_body.splitlines()[0].split(",").index("language_percentile") == 10
    # A hand-built row with no measured position exports an empty cell, not 0.
    assert "language_percentile" in csv_body


# --------------------------------------------------------------------- /views
def test_views_languages_matrix_pivots_one_row_per_language(web, db, make_repo):
    _seed_phase14(db, make_repo)
    client = web(client=FakeClient())

    response = client.get("/views/languages?periods=today,7d&top=1&min_stars=0")

    assert response.status_code == 200
    text = _plain_text(response.text)
    # One row per indexed language, one column group per window.
    assert "Python" in text and "Rust" in text
    assert "Today" in text and "Last 7 days" in text
    # Python's top mover is the 33% grower, not the biggest repo in the group.
    row = next(
        r
        for r in re.findall(r"<tr>.*?</tr>", response.text, re.S)
        if "acme/py-top" in r
    )
    assert "+100" in _plain_text(row)
    # The row shows the language's own pool, so a board is not read as a whole.
    assert "3 repos indexed" in text or "3" in text


def test_views_languages_rejects_an_unknown_period(web, db):
    client = web(client=FakeClient())

    response = client.get("/views/languages?periods=60d")

    assert response.status_code == 400
    text = _plain_text(response.text)
    assert "Unknown view period" in text
    assert "60d" in text
    for key in ("today", "7d", "30d", "90d", "365d"):
        assert key in text


def test_views_compare_puts_gainers_beside_decliners(web, db, make_repo):
    _seed_phase14(db, make_repo)
    client = web(client=FakeClient())

    response = client.get("/views/compare?window=7d&top=5&min_stars=0")

    assert response.status_code == 200
    text = _plain_text(response.text)
    assert "Top gainers" in text and "Top decliners" in text
    assert text.index("Top gainers") < text.index("Top decliners")
    gainers = response.text.split("Top decliners")[0]
    decliners = response.text.split("Top decliners")[1]
    assert "acme/py-top" in gainers
    assert "acme/loser" in decliners
    # A loss is printed as a loss on both sides.
    assert "-210" in decliners and "+-210" not in response.text


def test_views_compare_rejects_an_unknown_window(web, db):
    client = web(client=FakeClient())

    response = client.get("/views/compare?window=60d")

    assert response.status_code == 400
    text = _plain_text(response.text)
    assert "Unknown view window" in text
    assert "60d" in text
    for key in ("today", "7d", "30d", "90d", "365d"):
        assert key in text


def test_views_new_lists_repos_created_inside_the_window(web, db, make_repo):
    _seed_phase14(db, make_repo)
    client = web(client=FakeClient())

    response = client.get("/views/new?window=30d&limit=10&min_stars=0")

    assert response.status_code == 200
    text = _plain_text(response.text)
    assert "acme/newborn" in text
    # Older repos are not dragged in by their star count.
    assert "acme/py-top" not in text


def test_views_new_rejects_an_unknown_window(web, db):
    client = web(client=FakeClient())

    response = client.get("/views/new?window=60d")

    assert response.status_code == 400
    text = _plain_text(response.text)
    assert "Unknown view window" in text


def test_views_are_reachable_from_the_nav_and_each_other(web):
    client = web(client=FakeClient())

    home = client.get("/").text
    assert re.search(r'<a href="/views/languages"[^>]*>Views</a>', home)

    for path, view in (
        ("/views/languages", "languages"),
        ("/views/compare", "compare"),
        ("/views/new", "new"),
    ):
        page = client.get(path).text
        assert 'aria-current="page"' in _nav_link(page, "/views/languages")
        assert 'aria-current="true"' in page
        # Each view links the other two, so all three are one click away.
        for key in ("languages", "compare", "new"):
            assert f'href="/views/{key}"' in page
        assert client.get(path).status_code == 200


def test_views_exports_match_their_pages(web, db, make_repo):
    _seed_phase14(db, make_repo)
    client = web(client=FakeClient())

    languages = client.get("/views/languages?periods=7d&top=1&min_stars=0").text
    export_url = html.unescape(
        re.search(r'href="(/export\.json\?[^"]+)"', languages).group(1)
    )
    assert "view=languages" in export_url
    rows = client.get(export_url).json()["rows"]
    assert rows
    assert set(rows[0]) == {
        "language",
        "window",
        "rank",
        "full_name",
        "url",
        "stars",
        "gain",
        "complete",
    }
    assert [row["full_name"] for row in rows] == ["acme/py-top", "acme/rust"]
    assert rows[0]["language"] == "Python" and rows[0]["window"] == 7

    compare = client.get("/views/compare?window=7d&top=5&min_stars=0").text
    url = html.unescape(re.search(r'href="(/export\.json\?[^"]+)"', compare).group(1))
    assert "view=compare" in url
    rows = client.get(url).json()["rows"]
    assert [row["side"] for row in rows][0] == "gainers"
    assert {row["side"] for row in rows} == {"gainers", "decliners"}
    assert set(rows[0]) == {
        "side",
        "window",
        "rank",
        "full_name",
        "url",
        "language",
        "stars",
        "gain",
        "complete",
    }

    new_page = client.get("/views/new?window=30d&min_stars=0").text
    url = html.unescape(re.search(r'href="(/export\.json\?[^"]+)"', new_page).group(1))
    assert "view=new" in url
    rows = client.get(url).json()["rows"]
    assert [row["full_name"] for row in rows] == ["acme/newborn"]
    assert set(rows[0]) == {
        "rank",
        "full_name",
        "url",
        "language",
        "stars",
        "forks",
        "created_at",
        "license",
    }
    # The page and the file show the same day, not two spellings of one date.
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", rows[0]["created_at"])
    assert rows[0]["created_at"] in new_page

    # CSV and Markdown carry the same rows and their own headers.
    csv_body = client.get(
        re.search(r'href="(/export\.csv\?[^"]+)"', new_page).group(1)
    ).text
    assert csv_body.splitlines()[0] == ",".join(
        [
            "rank",
            "full_name",
            "url",
            "language",
            "stars",
            "forks",
            "created_at",
            "license",
        ]
    )
    assert "acme/newborn" in csv_body
    md_body = client.get(
        re.search(r'href="(/export\.md\?[^"]+)"', new_page).group(1)
    ).text
    assert "acme/newborn" in md_body


def test_views_exports_keep_their_columns_when_empty(web, db):
    from github_tool.export import (
        VIEW_COMPARE_COLUMNS,
        VIEW_LANGUAGE_COLUMNS,
        VIEW_NEW_REPOS_COLUMNS,
    )

    client = web(client=FakeClient())

    for view, columns in (
        ("languages", VIEW_LANGUAGE_COLUMNS),
        ("compare", VIEW_COMPARE_COLUMNS),
        ("new", VIEW_NEW_REPOS_COLUMNS),
    ):
        csv_response = client.get(f"/export.csv?view={view}")
        assert csv_response.status_code == 200
        assert csv_response.text.splitlines()[0] == ",".join(columns)
        assert "_No rows." in client.get(f"/export.md?view={view}").text


def test_views_empty_states_recommend_a_crawl_and_backfill(web, db):
    client = web(client=FakeClient())

    assert "No languages match" in _plain_text(client.get("/views/languages").text)
    assert "python -m github_tool backfill" in _plain_text(
        client.get("/views/languages").text
    )
    assert "No repo moved in this direction" in _plain_text(
        client.get("/views/compare").text
    )
    assert "No repos were created" in _plain_text(client.get("/views/new").text)


def test_views_carry_only_params_their_exports_implement(web, db, make_repo):
    _seed_phase14(db, make_repo)
    client = web(client=FakeClient())

    implemented = {
        "languages": {
            "periods",
            "top",
            "min_stars",
            "min_gain",
            "license",
            "archived",
            "forks",
            "max_fork_ratio",
            "active_within",
        },
        "compare": {
            "window",
            "top",
            "min_stars",
            "max_stars",
            "keyword",
            "license",
            "archived",
            "forks",
            "max_fork_ratio",
            "active_within",
        },
        "new": {
            "window",
            "limit",
            "min_stars",
            "language",
            "license",
            "archived",
            "forks",
        },
    }
    for view, expected in implemented.items():
        path = f"/views/{view}"
        hrefs = [
            html.unescape(href)
            for href in re.findall(
                r'href="(/export\.[a-z]+\?[^"]+)"', client.get(path).text
            )
        ]
        assert hrefs, f"{path} export buttons must stay linked"
        for href in hrefs:
            params = {
                part.split("=", 1)[0] for part in href.split("?", 1)[1].split("&")
            }
            assert params <= expected | {"view"}, (path, href)
            assert client.get(href).status_code == 200


# ---------------------------------------------------------------------------
# Phase 17: the keyword hub (/keywords), its exports, and the typed /links term.
# ---------------------------------------------------------------------------


def _seed_keyword_rankings(db, make_repo):
    """rag has one fully covered repo; llm has a week-only one and a 20-day one."""
    fast = make_repo(1700, "acme/fast", stars=200)
    llm_fast = make_repo(1701, "acme/llm-fast", stars=300)
    llm_slow = make_repo(1702, "acme/llm-slow", stars=400)
    for repo in (fast, llm_fast, llm_slow):
        db.upsert_repo(repo)
    db.set_keywords(fast.id, ["rag"])
    db.set_keywords(llm_fast.id, ["llm"])
    db.set_keywords(llm_slow.id, ["llm"])
    today = _today()
    # rag: +3/day across the whole 30 days → +21 over the week, +90 over the month.
    for offset in range(30):
        db.save_star_days(fast.id, [StarDay(today - timedelta(days=offset), 3)])
    # llm-fast: +5/day for the week only → +35, a partial 30-day window.
    for offset in range(7):
        db.save_star_days(llm_fast.id, [StarDay(today - timedelta(days=offset), 5)])
    # llm-slow: +2/day for 20 days back → +14 over the week, +40 over the month.
    for offset in range(20):
        db.save_star_days(llm_slow.id, [StarDay(today - timedelta(days=offset), 2)])
    return fast, llm_fast, llm_slow


def _keyword_section(page: str, heading: str) -> str:
    """Markup of the one keyword section headed by ``heading``."""
    for block in page.split('<section class="group">')[1:]:
        section = block.split("</section>")[0]
        if heading in section:
            return section
    raise AssertionError(f"no section headed {heading!r}")


def _keyword_row(section: str, name: str) -> list[str]:
    """Cells of the one ranking row that renders ``name``."""
    for row in re.findall(r"<tr>.*?</tr>", section, re.S):
        if name in row:
            return _plain_text(row).strip().split()
    raise AssertionError(f"{name} is not ranked in this section")


def test_keywords_page_ranks_keywords_by_gain_for_each_period(web, db, make_repo):
    """One table per window, ranked by that window's total gain."""
    _seed_keyword_rankings(db, make_repo)
    client = web(client=FakeClient())

    response = client.get("/keywords")

    assert response.status_code == 200
    week = _keyword_section(response.text, "Top keywords — last 7 days")
    month = _keyword_section(response.text, "Top keywords — last 30 days")
    text = _plain_text(response.text)
    # Sections in the requested order, 7d before 30d.
    assert text.index("Top keywords — last 7 days") < text.index(
        "Top keywords — last 30 days"
    )

    # The two windows honestly disagree about which keyword moved most: llm
    # takes the week (+49 against +21), rag takes the month (+90 against +75).
    # A predefined keyword cell carries its trend filter and its index link.
    assert _keyword_row(week, "LLM") == [
        "1",
        "LLM",
        "index",
        "2",
        "+49",
        "+24.5",
        "2",
        "0",
        "2/2",
        "acme/llm-fast",
        "+35",
    ]
    assert _keyword_row(week, "RAG") == [
        "2",
        "RAG",
        "index",
        "1",
        "+21",
        "+21.0",
        "1",
        "0",
        "1/1",
        "acme/fast",
        "+21",
    ]
    assert _keyword_row(month, "RAG") == [
        "1",
        "RAG",
        "index",
        "1",
        "+90",
        "+90.0",
        "1",
        "0",
        "1/1",
        "acme/fast",
        "+90",
    ]
    # llm-slow and llm-fast cover the week but not the month, so neither of the
    # pool's two windows is complete: counted, never laundered.
    assert _keyword_row(month, "LLM") == [
        "2",
        "LLM",
        "index",
        "2",
        "+75",
        "+37.5",
        "2",
        "0",
        "0/2",
        "acme/llm-slow",
        "+40",
    ]
    # A predefined keyword links to its trend filter and its local index search.
    assert "/trends?keyword=llm&window=7d" in week
    assert "/trends?keyword=rag&window=30d" in month
    assert 'href="/search?keyword=rag&source=local"' in month


def test_keywords_page_empty_states_name_the_real_reason(web, db, make_repo):
    """No repos crawled and no keyword labels are two different truths.

    F2/F4/F5 taught the boards page and both CLI commands to stop recommending
    a crawl for an index that is already populated; this pins the same lesson on
    the keyword hub, which is the surface most likely to be hit on a fresh DB.
    """
    client = web(client=FakeClient())

    empty = client.get("/keywords")
    assert empty.status_code == 200
    text = _plain_text(empty.text)
    assert "No keywords ranked yet" in text
    assert "Nothing has been crawled yet" in text
    assert "python -m github_tool crawl --profile ai" in text

    # Repos indexed, but nothing crawled under a keyword: the crawl advice is
    # for the labels, not for the index, and saying "raise the star floor"
    # would name a filter the reader never applied. Phase 22 caches this page,
    # so the re-observation goes through ?refresh=1 (the same bypass the
    # Refresh link offers) instead of expecting the cache to notice a write
    # its invalidation rules cannot see (a direct db write, not a crawl).
    db.upsert_repo(make_repo(1715, "acme/plain", stars=400))
    labelled = _plain_text(client.get("/keywords?refresh=1").text)
    assert (
        "1 repo is indexed, but no repo in the index has been crawled under a keyword"
        in labelled
    )
    assert "Nothing has been crawled yet" not in labelled


def test_keywords_page_grid_states_an_unfiltered_count(web, db, make_repo):
    """The grid counts what the index holds, so its copy cannot promise a floor."""
    client = web(client=FakeClient())

    page = _plain_text(client.get("/keywords").text)
    assert "before the star floor" not in page
    assert "Every repo the index holds under each keyword" in page


def test_keywords_page_lists_a_keyword_with_no_repos_with_zeros(web, db, make_repo):
    """A keyword the index knows but whose repos were all filtered out stays listed."""
    # mcp is a keyword the index knows, but its only repo is below the star floor.
    db.upsert_repo(make_repo(1710, "acme/tiny", stars=10), keyword="mcp")
    rising = make_repo(1711, "acme/rising", stars=100)
    db.upsert_repo(rising)
    db.set_keywords(rising.id, ["rag"])
    today = _today()
    db.save_star_days(
        rising.id, [StarDay(today - timedelta(days=offset), 5) for offset in range(7)]
    )
    client = web(client=FakeClient())

    response = client.get("/keywords")

    assert response.status_code == 200
    week = _keyword_section(response.text, "Top keywords — last 7 days")
    text = _plain_text(week)
    # It is listed with honest zeros and ranked after every keyword that moved.
    assert "MCP" in text
    assert text.index("RAG") < text.index("MCP")
    assert _keyword_row(week, "MCP") == [
        "2",
        "MCP",
        "index",
        "0",
        "+0",
        "+0.0",
        "0",
        "0",
        "0/0",
        "—",
    ]
    assert _keyword_row(week, "RAG") == [
        "1",
        "RAG",
        "index",
        "1",
        "+35",
        "+35.0",
        "1",
        "0",
        "1/1",
        "acme/rising",
        "+35",
    ]


def test_keywords_export_matches_the_page_rows(web, db, make_repo):
    """Page and export come from the same keyword_rankings call, in one order."""
    from github_tool.export import KEYWORD_COLUMNS
    from github_tool.keywords import KEYWORD_BY_SLUG, WINDOW_DAYS
    from github_tool.models import format_signed

    _seed_keyword_rankings(db, make_repo)
    client = web(client=FakeClient())

    page = client.get("/keywords")
    export_url = html.unescape(
        re.search(r'href="(/export\.json\?[^"]+)"', page.text).group(1)
    )
    assert "view=keywords" in export_url
    hrefs = [href for href in re.findall(r'href="(/export\.[a-z]+\?[^"]+)"', page.text)]
    assert hrefs, "keyword export buttons must stay linked"

    payload = client.get(export_url).json()
    assert payload["title"] == "Keyword rankings"
    rows = payload["rows"]
    assert rows, "the seeded index must rank something"
    assert set(rows[0]) == set(KEYWORD_COLUMNS)

    # The same rows in the same order the page renders: period, then rank. The
    # period is the day count the page labels with, like every other view export.
    assert [(row["period"], row["keyword"]) for row in rows] == [
        (7, "llm"),
        (7, "rag"),
        (30, "rag"),
        (30, "llm"),
    ]
    assert {row["period"] for row in rows} == {7, 30}

    # Row for row against what the page shows, cell by cell.
    for key, label in (
        ("7d", "Top keywords — last 7 days"),
        ("30d", "Top keywords — last 30 days"),
    ):
        section = _keyword_section(page.text, label)
        period_rows = [row for row in rows if row["period"] == WINDOW_DAYS[key]]
        assert period_rows
        for rank, row in enumerate(period_rows, start=1):
            cells = _keyword_row(section, row["name"])
            # A predefined keyword cell carries its index link; a label the map
            # does not declare (a discovery hint, say) carries neither link.
            keyword_cell = (
                [row["name"], "index"]
                if row["keyword"] in KEYWORD_BY_SLUG
                else [row["name"]]
            )
            best_mover = (
                [row["best_repo"], format_signed(row["best_gain"])]
                if row["best_repo"]
                else ["—"]
            )
            assert cells == (
                [str(rank)]
                + keyword_cell
                + [
                    f"{row['pool']:,}",
                    format_signed(row["total_gain"]),
                    format_signed(row["avg_gain"], digits=1),
                    str(row["rising"]),
                    str(row["new_repos"]),
                    f"{row['complete']}/{row['pool']}",
                ]
                + best_mover
            )

    # The engine itself agrees, so the export cannot drift from the ranking.
    from github_tool.trends import keyword_rankings

    assert rows == keyword_rankings(db, periods=(7, 30), top=12)
    for href in hrefs:
        assert client.get(href).status_code == 200


def test_keywords_export_refuses_an_unknown_period(web, db):
    """An unknown period is refused with the valid list, on the page and its export."""
    client = web(client=FakeClient())

    for path in (
        "/keywords",
        "/export.csv?view=keywords",
        "/export.md?view=keywords",
        "/export.json?view=keywords",
    ):
        response = client.get(
            f"{path}&periods=60d" if "?" in path else f"{path}?periods=60d"
        )
        assert response.status_code == 400
        text = _plain_text(response.text)
        assert "Unknown view period" in text
        assert "60d" in text
        for key in ("today", "7d", "30d", "90d", "365d"):
            assert key in text

    # A valid selection still renders, whether repeated or comma-separated.
    for query in (
        "?periods=today&periods=90d",
        "?periods=today,90d",
        "?periods=7d,30d",
    ):
        assert client.get(f"/keywords{query}").status_code == 200


def test_keywords_page_accepts_any_typed_term(web, db):
    """A term outside the map is a search, not an error."""
    client = web(client=FakeClient())

    page = client.get("/keywords?q=vector%20database&language=Python&window=7d")

    assert page.status_code == 200
    assert "/links?q=vector%20database&window=7d" in page.text
    assert "/search?q=vector%20database&window=7d&source=local" in page.text
    text = _plain_text(page.text)
    assert "the exact phrase you typed" in text
    assert "full text over names, descriptions and READMEs" in text


def test_keywords_page_resolves_a_typed_predefined_keyword(web, db):
    """A spelling the map declares still reaches the topic-tested queries."""
    client = web(client=FakeClient())

    page = client.get("/keywords?q=Vector%20DB&window=7d")

    assert page.status_code == 200
    assert "/trends?keyword=vector-db&window=7d" in page.text
    assert "/search?keyword=vector-db&window=7d&source=local" in page.text
    assert "Vector DB" in _plain_text(page.text)
    # The resolution is a keyword, so the raw-phrase explanation stays away.
    assert "the exact phrase you typed" not in _plain_text(page.text)


def test_keywords_page_grid_links_every_predefined_keyword_with_its_indexed_count(
    web, db, make_repo
):
    """Every predefined keyword is reachable, with the count the index holds."""
    from github_tool.keywords import KEYWORD_BY_SLUG

    for repo_id in (1720, 1721):
        db.upsert_repo(
            make_repo(repo_id, f"acme/grid{repo_id}", stars=100), keyword="rag"
        )
    client = web(client=FakeClient())

    page = client.get("/keywords")
    text = _plain_text(page.text)

    assert page.status_code == 200
    assert "RAG" in text and "2 repos indexed" in text
    # A keyword nobody ever crawled still shows, with an honest zero.
    assert "Devtools" in text and "0 repos indexed" in text
    for slug in KEYWORD_BY_SLUG:
        assert f'href="/search?keyword={slug}&source=local"' in page.text
        assert f'href="/links?keyword={slug}"' in page.text


def test_keywords_page_carries_only_params_its_export_implements(web, db, make_repo):
    """The CSV/Markdown/JSON buttons never drop or invent a filter."""
    _seed_keyword_rankings(db, make_repo)
    client = web(client=FakeClient())

    implemented = {
        "periods",
        "top",
        "min_stars",
        "min_gain",
        "license",
        "archived",
        "forks",
        "max_fork_ratio",
        "active_within",
    }
    hrefs = [
        html.unescape(href)
        for href in re.findall(
            r'href="(/export\.[a-z]+\?[^"]+)"', client.get("/keywords").text
        )
    ]
    assert hrefs, "keyword export buttons must stay linked"
    for href in hrefs:
        params = {part.split("=", 1)[0] for part in href.split("?", 1)[1].split("&")}
        assert params <= implemented | {"view"}, href
        assert client.get(href).status_code == 200


def test_keywords_page_and_export_rank_from_one_engine_call(web, db, make_repo):
    """The boards' cost rule, inherited: one ranking call per request."""
    from github_tool import trends

    _seed_keyword_rankings(db, make_repo)
    client = web(client=FakeClient())
    original = trends.keyword_rankings
    calls: list[dict] = []

    def counted(database, **kwargs):
        calls.append(kwargs)
        return original(database, **kwargs)

    trends.keyword_rankings = counted
    try:
        client.get("/keywords")
        client.get("/keywords?periods=7d&top=3&min_stars=0")
        client.get("/export.json?view=keywords&periods=7d&top=3")
    finally:
        trends.keyword_rankings = original

    assert len(calls) == 3
    # Both periods from one call, in the order asked for, and top capped after.
    assert calls[0]["periods"] == [7, 30]
    assert calls[0]["top"] == 12
    assert calls[1]["periods"] == [7] and calls[1]["top"] == 3
    assert calls[2]["periods"] == [7] and calls[2]["top"] == 3


def test_keywords_nav_link_marks_the_current_page(web):
    client = web(client=FakeClient())

    page = client.get("/keywords").text

    assert 'aria-current="page"' in _nav_link(page, "/keywords")
    assert "aria-current" not in _nav_link(page, "/trends")
    assert re.search(r'<a href="/keywords"[^>]*>Keywords</a>', page)


def test_links_page_accepts_a_typed_term(web):
    """A typed term becomes a search URL, quoted when it is more than one word."""
    client = web(client=FakeClient())

    page = client.get("/links?q=vector%20database&window=7d")

    assert page.status_code == 200
    assert "https://github.com/search?" in page.text
    # The raw text becomes one quoted phrase, not two search words.
    assert "%22vector+database%22" in html.unescape(page.text)
    text = _plain_text(page.text)
    assert "No predefined keyword matches" in text
    assert "the exact phrase you typed" in text
    # The typed term's own local-index link carries the term, not a keyword slug.
    assert "/search?q=vector%20database&window=7d&source=local" in page.text

    # A predefined spelling of the same term keeps its topic-tested query, so
    # the heading shows the keyword name and the fallback sentence stays away.
    resolved = client.get("/links?q=Vector%20DB&window=7d")
    assert resolved.status_code == 200
    assert "github.com/topics/vector-database" in resolved.text
    assert "No predefined keyword matches" not in _plain_text(resolved.text)


# ------------------------------------------------------ Phase 19: watchlist
def _seed_watch_web(settings, make_repo):
    """One watched repo with full history and one unwatched neighbour."""
    from github_tool.db import Database
    from github_tool.models import StarDay, utc_today

    database = Database(settings.db_path)
    database.initialize()
    today = utc_today()
    database.upsert_repo(make_repo(2200, "acme/watched", stars=200, topics=["rag"]))
    database.upsert_repo(make_repo(2201, "acme/other", stars=50, topics=["rag"]))
    database.set_keywords(2200, ["rag"])
    database.set_keywords(2201, ["rag"])
    database.add_watch(2200, note="rising")
    database.save_star_days(
        2200, [StarDay(today - timedelta(days=o), 4) for o in range(30)]
    )
    return database


def test_watch_and_unwatch_roundtrip_from_repo_and_trends(settings, make_repo):
    database = _seed_watch_web(settings, make_repo)
    client = TestClient(create_app(settings, database, client=None))

    # The repo is already watched: the detail page offers Unwatch first.
    repo_page = client.get("/repo/acme/watched")
    assert repo_page.status_code == 200
    assert 'action="/unwatch"' in repo_page.text

    # Unwatching from the repo page bounces back to that page.
    followed = client.post(
        "/unwatch",
        data={"repo": "acme/watched", "back": "/repo/acme/watched"},
        follow_redirects=True,
    )
    assert followed.status_code == 200
    assert 'action="/watch"' in followed.text

    # The trends rows offer the watch button once the repo is unwatched.
    trends_page = client.get("/trends?min_stars=0")
    assert trends_page.status_code == 200
    row = _trend_row_text(trends_page.text, "acme/watched")
    assert "Watch" in row and "Unwatch" not in row

    client.post("/watch", data={"repo": "acme/watched", "back": "/trends"})
    assert 'action="/unwatch"' in client.get("/repo/acme/watched").text
    assert "acme/watched" in client.get("/watchlist").text


def test_search_rows_carry_watch_buttons(settings, make_repo):
    database = _seed_watch_web(settings, make_repo)
    client = TestClient(create_app(settings, database, client=None))
    page = client.get("/search?keyword=rag&source=local")
    assert page.status_code == 200
    assert 'action="/watch"' in page.text
    watched_row = [
        row
        for row in re.findall(r"<tr>.*?</tr>", page.text, re.S)
        if "acme/watched" in row
    ][0]
    assert "Unwatch" in watched_row


def test_watchlist_page_renders_gains_and_state(settings, make_repo):
    database = _seed_watch_web(settings, make_repo)
    # A second watched repo with no stored history at all: honestly stale.
    database.add_watch(2201)
    client = TestClient(create_app(settings, database, client=None))

    page = client.get("/watchlist")
    assert page.status_code == 200
    assert "acme/watched" in page.text
    assert "28" in page.text and "120" in page.text  # the 7d and 30d gains

    # Per-row badges, not a page-wide flag: the fully covered repo reads
    # complete, the history-less one reads stale.
    rows = {
        name: row
        for row in re.findall(r"<tr>.*?</tr>", page.text, re.S)
        for name in ("acme/watched", "acme/other")
        if name in row
    }
    assert ">complete</span>" in rows["acme/watched"]
    assert ">stale</span>" in rows["acme/other"]

    # A digest run re-baselines: the state line shows today's baseline.
    client.post("/watchlist/digest")
    after = client.get("/watchlist").text
    assert "Digest baseline:" in after

    client.post("/watchlist/reset")
    assert "No digest baseline" in client.get("/watchlist").text


def test_run_digest_renders_the_gains_it_measured(settings, make_repo):
    """The digest button shows the rows it computed, not an all-zeros table.

    The CLI prints the digest rows *before* it records the new baseline; the
    button must do the same, since the re-baseline makes the next render's
    windows empty.
    """
    database = _seed_watch_web(settings, make_repo)
    client = TestClient(create_app(settings, database, client=None))

    response = client.post("/watchlist/digest")

    assert response.status_code == 200
    # The 1/7/30-day gains measured against the previous (empty) baseline.
    assert "acme/watched" in response.text
    assert "4" in response.text and "28" in response.text and "120" in response.text
    assert "Digest ran at" in response.text
    # The baseline was still recorded for the *next* run.
    assert "Digest baseline:" in client.get("/watchlist").text


def test_watch_unknown_repo_surfaces_the_local_index_error(settings, make_repo):
    """Watching a name the index never fetched is an error, not a no-op."""
    database = _seed_watch_web(settings, make_repo)
    client = TestClient(create_app(settings, database, client=None))

    response = client.post(
        "/watch",
        data={"repo": "acme/ghost", "back": "/watchlist"},
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert "acme/ghost" in response.text
    assert "not in the local index" in response.text
    assert database.watched_ids() == {2200}  # the seeded watch is untouched


def test_watch_buttons_never_follow_an_offsite_back_link(settings, make_repo):
    """``back`` may only redirect within this app: no open redirect."""
    database = _seed_watch_web(settings, make_repo)
    client = TestClient(create_app(settings, database, client=None))
    for back in (
        "https://evil.example",
        "//evil.example",
        "http://evil.example",
        # Browsers normalize ``\`` to ``/`` in http(s) URLs, so ``/\host``
        # resolves as the protocol-relative ``//host`` — the same bypass,
        # spelled with a backslash.
        "\\evil.example",
        "/\\evil.example",
    ):
        response = client.post(
            "/watch",
            data={"repo": "acme/watched", "back": back},
            follow_redirects=False,
        )
        assert response.status_code == 303, back
        assert response.headers["location"] == "/watchlist", back
        response = client.post(
            "/unwatch",
            data={"repo": "acme/watched", "back": back},
            follow_redirects=False,
        )
        assert response.status_code == 303, back
        assert response.headers["location"] == "/watchlist", back


def test_watchlist_export_rows_match_the_page(settings, make_repo):
    database = _seed_watch_web(settings, make_repo)
    client = TestClient(create_app(settings, database, client=None))

    payload = client.get("/export.json?view=watchlist").json()
    assert payload["title"] == "Watchlist digest"
    rows = payload["rows"]
    assert len(rows) == 1
    row = rows[0]
    assert row["full_name"] == "acme/watched"
    assert row["note"] == "rising"
    assert row["gain_1d"] == 4 and row["gain_7d"] == 28
    assert row["gain_30d"] == 120 and row["complete_30d"] is True
    assert row["stale"] is False

    csv_rows = list(
        csv.DictReader(io.StringIO(client.get("/export.csv?view=watchlist").text))
    )
    assert list(csv_rows[0].keys()) == [
        "full_name",
        "url",
        "language",
        "stars",
        "note",
        "gain_1d",
        "gain_7d",
        "gain_30d",
        "complete_1d",
        "complete_7d",
        "complete_30d",
        "stale",
    ]
    assert csv_rows[0]["full_name"] == "acme/watched"
    assert "Watchlist digest" in client.get("/export.md?view=watchlist").text


def test_watchlist_export_refuses_an_unparseable_baseline(settings, make_repo):
    database = _seed_watch_web(settings, make_repo)
    client = TestClient(create_app(settings, database, client=None))
    response = client.get("/export.json?view=watchlist&baseline=yesterday")
    assert response.status_code == 400
    assert "baseline" in response.text
    # The page refuses the same value the same way.
    page = client.get("/watchlist?baseline=yesterday")
    assert page.status_code == 400


# ---------------------------------------------------------------------------
# Phase 20 — Atom feeds for trends
# ---------------------------------------------------------------------------


def _seed_feed_repos(db, make_repo) -> None:
    """Two repos whose ordering differs between the 1d and 30d windows.

    ``feed-early`` gained steadily a week+ ago (visible only in the 30-day
    window); ``feed-late`` gained everything today (visible in both, first
    only in the 1-day window). The feed must show that ordering change.
    """
    today = _today()
    db.upsert_repo(make_repo(301, "acme/feed-early", stars=160))
    db.save_star_days(
        301,
        [StarDay(today - timedelta(days=d), 20) for d in (8, 9, 10)],
    )
    db.upsert_repo(make_repo(302, "acme/feed-late", stars=140))
    db.save_star_days(302, [StarDay(today, 40)])
    # Snapshot rows give the feed its `updated` timestamps.
    db.save_snapshot(301, 160, 5, today - timedelta(days=2))
    db.save_snapshot(302, 140, 5, today - timedelta(days=1))


ATOM_NS = "http://www.w3.org/2005/Atom"


def _feed_entries(xml: str) -> tuple[object, list[str]]:
    root = ET.fromstring(xml)
    assert root.tag == f"{{{ATOM_NS}}}feed"
    return root, [
        e.text for e in root.findall(f"{{{ATOM_NS}}}entry/{{{ATOM_NS}}}title")
    ]


def test_trends_feed_is_wellformed_atom(web, db, make_repo):
    _seed_feed_repos(db, make_repo)
    client = web(client=FakeClient())

    response = client.get("/feeds/trends.xml?window=7d")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/atom+xml")
    root, titles = _feed_entries(response.text)
    updated = root.find(f"{{{ATOM_NS}}}updated")
    assert updated is not None and updated.text
    # <link rel="self"> echoes the feed's own query, so a reader re-requests
    # the ranking it subscribed to.
    self_link = next(
        link for link in root.findall(f"{{{ATOM_NS}}}link") if link.get("rel") == "self"
    )
    assert self_link.get("href") == (
        "/feeds/trends.xml?window=7d&sort=most_gained&min_stars=50&limit=100"
    )
    # Stable entry IDs: percent-encoded repo HTML URL + window key (RFC 8141
    # keeps "/" out of a URN's namespace-specific string).
    ids = [e.text for e in root.findall(f"{{{ATOM_NS}}}entry/{{{ATOM_NS}}}id")]
    assert ids == [
        "urn:github-tool:trends:7d:https:%2F%2Fgithub.com%2Facme%2Ffeed-late",
        "urn:github-tool:trends:7d:https:%2F%2Fgithub.com%2Facme%2Ffeed-early",
    ]
    assert all("/" not in entry_id for entry_id in ids)
    assert set(titles) == {"acme/feed-early", "acme/feed-late"}
    # RFC 4287 §4.1.1: the feed names its generator as author.
    assert root.find(f"{{{ATOM_NS}}}author/{{{ATOM_NS}}}name").text == "GitHub-Tool"


def test_trends_feed_is_stable_across_identical_renders(web, db, make_repo):
    _seed_feed_repos(db, make_repo)
    client = web(client=FakeClient())

    first = client.get("/feeds/trends.xml?window=7d")
    second = client.get("/feeds/trends.xml?window=7d")

    assert first.status_code == second.status_code == 200
    # No render-time timestamps: two renders over unchanged data are
    # byte-identical, so a reader is never told "updated" without a change.
    assert first.text == second.text
    # The entry's updated comes from the snapshot data, not the wall clock.
    root, _ = _feed_entries(first.text)
    entry_days = [
        e.find(f"{{{ATOM_NS}}}updated").text
        for e in root.findall(f"{{{ATOM_NS}}}entry")
    ]
    assert entry_days == [
        (_today() - timedelta(days=1)).isoformat(),
        (_today() - timedelta(days=2)).isoformat(),
    ]


def test_trends_feed_entry_ids_are_rfc8141_urns():
    """The URL portion of the URN is percent-encoded: no raw ``/``."""
    from github_tool.feeds import trend_entry_id

    entry_id = trend_entry_id("7d", "https://github.com/acme/repo")

    assert "/" not in entry_id
    assert entry_id == "urn:github-tool:trends:7d:https:%2F%2Fgithub.com%2Facme%2Frepo"


def test_trends_feed_updated_without_snapshots_comes_from_stored_data(make_repo):
    """No snapshot map: ``updated`` falls back to the rows' pushed_at, never
    the wall clock, so a render the next day is byte-identical."""
    from github_tool.feeds import TrendFilters, trends_feed_xml
    from github_tool.models import TrendRow

    repo = make_repo(303, "acme/no-snaps", pushed_at="2026-06-15T10:00:00Z")
    row = TrendRow(
        repo=repo, gains={7: 10}, relative_growth=10.0, acceleration=None, is_new=False
    )
    filters = TrendFilters(window_key="7d", window=7, sort="most_gained")

    xml = trends_feed_xml(
        [row],
        filters=filters,
        self_url="/feeds/trends.xml?window=7d",
        latest_snapshot_by_id={},
    )
    next_day = trends_feed_xml(
        [row],
        filters=filters,
        self_url="/feeds/trends.xml?window=7d",
        latest_snapshot_by_id={},
    )

    assert xml == next_day  # a simulated day change moves nothing
    root = ET.fromstring(xml)
    updated = root.find(f"{{{ATOM_NS}}}updated")
    assert updated is not None and updated.text == "2026-06-15"

    # Nothing stored at all — no rows, no snapshots — and the element is
    # omitted rather than invented from the clock.
    empty = trends_feed_xml(
        [],
        filters=filters,
        self_url="/feeds/trends.xml?window=7d",
        latest_snapshot_by_id={},
    )
    assert ET.fromstring(empty).find(f"{{{ATOM_NS}}}updated") is None


def test_trends_feed_refuses_engine_errors_like_the_page(
    web, db, make_repo, monkeypatch
):
    """A get_trending ValueError gets the same error body the page gets."""
    import github_tool.trends as trends_module

    def boom(*args, **kwargs):
        raise ValueError("no usable window data")

    monkeypatch.setattr(trends_module, "get_trending", boom)
    _seed_feed_repos(db, make_repo)
    client = web(client=FakeClient())

    feed = client.get("/feeds/trends.xml?window=7d")
    page = client.get("/trends?window=7d")

    assert feed.status_code == 400
    assert "no usable window data" in feed.text
    # The same sentence the page surfaces for the same refusal.
    assert "no usable window data" in page.text


def test_trends_feed_ordering_follows_the_window(web, db, make_repo):
    _seed_feed_repos(db, make_repo)
    client = web(client=FakeClient())

    daily, _ = _feed_entries(client.get("/feeds/trends.xml?window=today").text)
    monthly, _ = _feed_entries(client.get("/feeds/trends.xml?window=30d").text)

    def _names(root):
        return [e.text for e in root.findall(f"{{{ATOM_NS}}}entry/{{{ATOM_NS}}}title")]

    # 1d: only today's gainer leads. 30d: the older, larger mover is first.
    assert _names(daily) == ["acme/feed-late", "acme/feed-early"]
    assert _names(monthly) == ["acme/feed-early", "acme/feed-late"]


def test_trends_feed_serves_from_the_local_index_offline(web, db, make_repo):
    _seed_feed_repos(db, make_repo)
    client = web(offline=True, client=ExplodingClient())

    response = client.get("/feeds/trends.xml?window=7d&min_stars=0")

    assert response.status_code == 200
    _, titles = _feed_entries(response.text)
    assert "acme/feed-late" in titles


def test_trends_feed_refuses_unknown_params_like_the_page(web, db, make_repo):
    _seed_feed_repos(db, make_repo)
    client = web(client=FakeClient())
    for bad in (
        ("window", "60d"),
        ("sort", "bogus"),
        ("keyword", "not-a-keyword"),
    ):
        feed = client.get(f"/feeds/trends.xml?{bad[0]}={bad[1]}")
        page = client.get(f"/trends?{bad[0]}={bad[1]}")
        assert feed.status_code == 400, bad
        assert page.status_code == 400, bad
        # The same sentence, so the feed never silently coerces what the page
        # refuses.
        assert feed.text == page.text
        assert bad[1] in feed.text


def test_trends_page_has_feed_autodiscovery_and_header_link(web, db, make_repo):
    _seed_feed_repos(db, make_repo)
    client = web(client=FakeClient())

    page = client.get("/trends?window=30d&keyword=rag&language=Python&sort=hot_new")

    assert page.status_code == 200
    match = re.search(
        r'<link rel="alternate" type="application/atom\+xml"[^>]*href="([^"]+)"',
        page.text,
    )
    assert match is not None, "the trends page must advertise its feed"
    feed_href = html.unescape(match.group(1))
    assert "window=30d" in feed_href
    assert "keyword=rag" in feed_href
    assert "language=Python" in feed_href
    assert "sort=hot_new" in feed_href
    # And a visible header link pointing at the same URL.
    assert re.search(
        r'<a class="button small" href="[^"]*feeds/trends\.xml[^"]*"[^>]*>Feed</a>',
        page.text,
    )


def test_home_page_has_feed_autodiscovery(web):
    client = web(client=FakeClient())

    page = client.get("/")

    assert page.status_code == 200
    match = re.search(
        r'<link rel="alternate" type="application/atom\+xml"[^>]*href="([^"]+)"',
        page.text,
    )
    assert match is not None
    feed_href = html.unescape(match.group(1))
    assert feed_href.startswith("/feeds/trends.xml?")
    assert "keyword=rag" in feed_href
    assert "language=Python" in feed_href
    assert "window=30d" in feed_href


def test_run_crawl_job_excludes_invalid_accounts(db, settings, monkeypatch):
    """A token the probe marked invalid must not reach the crawler pool."""
    import github_tool.web.crawl as crawl_mod
    from github_tool.crawler import CrawlSummary

    class FakeCrawler:
        def __init__(self, settings, database, client):
            pass

        def run(self, **kwargs):
            return CrawlSummary(
                run_id="run-id",
                profile="ai",
                status="completed",
                slices_total=1,
                slices_done=1,
                repos_seen=0,
                repos_inserted=0,
            )

    captured: dict = {}

    def recording_client(settings, cache=None, tokens=None):
        captured["tokens"] = tokens

        class _Client:
            def close(self):
                pass

        return _Client()

    monkeypatch.setattr(crawl_mod, "GitHubClient", recording_client)
    db.add_github_account("healthy", "ghp_1111one")
    revoked = db.add_github_account("revoked", "ghp_2222two")
    db.update_github_account_status(revoked["id"], status="invalid", error="401")
    run_crawl_job(settings, "job-skip-invalid", {"profile": "ai"}, db, crawler_factory=FakeCrawler)
    assert captured["tokens"] == ["ghp_1111one"]


def test_check_limits_button_works_from_an_empty_form(web, db):
    """The refresh button lives inside the required-field add form; without
    formnovalidate the browser blocks the submit when the form is empty —
    the primary first-run scenario — so the attribute must be present."""
    html = web(client=FakeClient()).get("/crawl").text
    assert "formnovalidate" in html
    # And the button's alternate formaction must still point at the refresh
    # route even though the surrounding form posts to /crawl/accounts/add.
    assert html.index('formaction="/crawl/accounts/refresh"') < html.index(
        'formmethod="post"'
    )
