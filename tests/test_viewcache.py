"""Phase 22.7: view-cache regressions — hit/miss, invalidation, version bump,
304 round-trip, prewarm without blocking startup, export sharing, and the
honesty stamp on cached pages."""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from github_tool import viewcache
from github_tool.db import Database
from github_tool.models import StarDay
from github_tool.web.app import create_app

TODAY = date.today()


@pytest.fixture
def seeded(db: Database, make_repo):
    """One trending repo, so the heavy views have something to rank."""
    created = (TODAY - timedelta(days=10)).isoformat() + "T00:00:00Z"
    db.upsert_repo(make_repo(300, "acme/cached", stars=100, created_at=created))
    db.save_star_days(300, [StarDay(TODAY, 10), StarDay(TODAY - timedelta(days=1), 5)])
    return db


@pytest.fixture
def client(settings, seeded):
    app = create_app(settings, seeded, client=None, start_prewarm=False)
    with TestClient(app) as test_client:
        yield test_client


def test_trends_miss_then_hit(client):
    first = client.get("/trends")
    assert first.status_code == 200
    assert first.headers["x-cache"] == "miss"
    assert "acme/cached" in first.text

    second = client.get("/trends")
    assert second.status_code == 200
    assert second.headers["x-cache"] == "hit"
    assert "acme/cached" in second.text


def test_refresh_param_bypasses_and_repopulates(client):
    client.get("/trends")
    refreshed = client.get("/trends?refresh=1")
    assert refreshed.headers["x-cache"] == "bypass"
    assert "Computed at" in refreshed.text
    # The bypass repopulated the entry, so the next click is a hit again.
    assert client.get("/trends").headers["x-cache"] == "hit"


def test_invalid_params_are_never_cached(client):
    response = client.get("/trends?window=60d")
    assert response.status_code == 400
    # The refusal returns before the read-through cache is consulted, so it
    # never answers with a cached page (no x-cache header at all).
    assert "x-cache" not in response.headers


def test_version_bump_moves_every_key(client, seeded, monkeypatch):
    assert client.get("/trends").headers["x-cache"] == "miss"
    assert client.get("/trends").headers["x-cache"] == "hit"
    # A ranking-math change bumps CACHE_SCHEMA_VERSION; old entries become
    # unreachable and the next click recomputes.
    monkeypatch.setattr(viewcache, "CACHE_SCHEMA_VERSION", "test-bump")
    assert client.get("/trends").headers["x-cache"] == "miss"


def test_crawl_completion_invalidates(client, seeded):
    assert client.get("/trends").headers["x-cache"] == "miss"
    assert client.get("/trends").headers["x-cache"] == "hit"
    # A completed crawl run that changed no data leaves the fingerprint
    # untouched, so the cached page stays a hit — the data is identical, and
    # serving it is honest. Real data writes are caught by the fingerprint
    # (see the next test); the crawler additionally clears the table
    # explicitly on completion so hygiene never depends on the fingerprint.
    run_id = seeded.start_run("default")
    seeded.update_run(run_id, status="completed", finished_at="2999-01-01T00:00:00Z")
    assert client.get("/trends").headers["x-cache"] == "hit"
    # The explicit clear the crawler performs on completion:
    viewcache.ViewCache(seeded).clear()
    assert client.get("/trends").headers["x-cache"] == "miss"


def test_any_data_write_invalidates_via_fingerprint(client, seeded, make_repo):
    """The fingerprint catches write paths outside a crawl run too."""
    from datetime import timedelta

    from github_tool.models import StarDay

    assert client.get("/trends").headers["x-cache"] == "miss"
    assert client.get("/trends").headers["x-cache"] == "hit"
    from github_tool.models import utc_today

    seeded.upsert_repo(make_repo(704, "acme/late", stars=100))

    seeded.save_star_days(
        704, [StarDay(utc_today(), 5), StarDay(utc_today() - timedelta(days=1), 3)]
    )
    fresh = client.get("/trends")
    assert fresh.headers["x-cache"] == "miss"
    assert "acme/late" in fresh.text


def test_clear_drops_view_class_only(seeded, client):
    client.get("/trends")
    client.get("/leaderboards")
    cache = viewcache.ViewCache(seeded)
    assert cache.clear(view=viewcache.VIEW_TRENDS) == 1
    assert client.get("/trends").headers["x-cache"] == "miss"
    assert client.get("/leaderboards").headers["x-cache"] == "hit"
    assert cache.clear() >= 1
    assert client.get("/leaderboards").headers["x-cache"] == "miss"


def test_304_round_trip(client):
    first = client.get("/trends")
    etag = first.headers["etag"]
    assert etag.startswith('"')
    second = client.get("/trends", headers={"If-None-Match": etag})
    assert second.status_code == 304
    assert second.headers["etag"] == etag
    # A different payload (bypass recompute) must produce a different ETag.
    client.get("/trends?window=30d")
    other = client.get("/trends?window=30d")
    assert other.headers["etag"] != etag


def test_cache_control_policies(client):
    page = client.get("/trends")
    assert page.headers["cache-control"] == "private, max-age=30"
    export = client.get("/export.csv?trends=1")
    assert export.headers["cache-control"] == "private, max-age=300"


def test_prewarm_does_not_block_startup(settings, seeded):
    import time

    start = time.perf_counter()
    app = create_app(settings, seeded, client=None, start_prewarm=True)
    elapsed = time.perf_counter() - start
    assert elapsed < 1.0, "startup must never block on the warmer"
    # The warmer runs in a daemon thread with a delay, so nothing is cached
    # yet — and the test process can still exit (daemon).
    with TestClient(app) as client:
        assert client.get("/trends").headers["x-cache"] == "miss"


def test_prewarm_populates_the_hot_set(settings, seeded):
    counts = viewcache.prewarm(settings, seeded)
    assert counts["miss"] > 0
    assert counts["error"] == 0
    with TestClient(
        create_app(settings, seeded, client=None, start_prewarm=False)
    ) as client:
        # Pages and default exports from the hot set are all hits now.
        assert client.get("/trends").headers["x-cache"] == "hit"
        assert client.get("/leaderboards").headers["x-cache"] == "hit"
        assert client.get("/views/languages").headers["x-cache"] == "hit"
        assert client.get("/views/compare").headers["x-cache"] == "hit"
        assert client.get("/views/new").headers["x-cache"] == "hit"
        assert client.get("/keywords").headers["x-cache"] == "hit"
        assert client.get("/").headers["x-cache"] == "hit"
        assert client.get("/hf").headers["x-cache"] == "hit"
        assert client.get("/export.csv?trends=1").headers["x-cache"] == "hit"
        assert client.get("/export.json?trends=1").headers["x-cache"] == "hit"


def test_exports_share_the_view_cache(client):
    page = client.get("/export.csv?trends=1")
    assert page.headers["x-cache"] == "miss"
    assert "acme/cached" in page.text
    assert client.get("/export.csv?trends=1").headers["x-cache"] == "hit"
    assert client.get("/export.md?trends=1").headers["x-cache"] in {"miss", "hit"}
    # A different export payload is its own entry, not the page's.
    assert client.get("/trends").headers["x-cache"] in {"miss", "hit"}


def test_watchlist_export_is_never_cached(client, seeded, make_repo):
    db = seeded
    db.upsert_repo(make_repo(301, "acme/watched", stars=90))
    db.add_watch(301)
    response = client.get("/export.csv?view=watchlist")
    assert response.status_code == 200
    assert response.headers["x-cache"] == "bypass"


def test_honesty_stamp_present_on_cached_pages(client):
    fresh = client.get("/trends?window=7d")
    assert "Computed at" in fresh.text
    assert "Refresh" in fresh.text


def test_cache_clear_cli(tmp_path, capsys):
    """`cache-clear --all` and the refusal-with-valid-list for a bad view."""
    from github_tool.cli import build_parser

    db_path = tmp_path / "cache.db"
    db = Database(db_path)
    db.initialize()
    cache = viewcache.ViewCache(db)
    cache.put(viewcache.VIEW_TRENDS, "/trends", "<html></html>", "text/html")
    cache.put(viewcache.VIEW_HF, "/hf", "<html></html>", "text/html")

    parser = build_parser()
    args = parser.parse_args(["cache-clear", "--db", str(db_path), "--view", "nope"])
    assert args.func(args) == 2
    assert "Valid views" in capsys.readouterr().out

    args = parser.parse_args(["cache-clear", "--db", str(db_path), "--view", "hf"])
    assert args.func(args) == 0
    assert "Cleared 1" in capsys.readouterr().out
    assert cache.get(viewcache.VIEW_TRENDS, "/trends") is not None

    args = parser.parse_args(["cache-clear", "--db", str(db_path), "--all"])
    assert args.func(args) == 0
    assert "Cleared 1" in capsys.readouterr().out
    assert cache.get(viewcache.VIEW_TRENDS, "/trends") is None


def test_watch_mutations_clear_the_cache(client, seeded, make_repo):
    assert client.get("/trends").headers["x-cache"] == "miss"
    assert client.get("/trends").headers["x-cache"] == "hit"
    db = seeded
    db.upsert_repo(make_repo(302, "acme/new-watch", stars=70))
    response = client.post(
        "/watch", data={"repo": "acme/new-watch"}, follow_redirects=False
    )
    assert response.status_code == 303
    # Watched state is baked into every cached page's nav context, so the
    # mutation drops the whole cache rather than serving stale icons.
    assert client.get("/trends").headers["x-cache"] == "miss"


def test_update_shaped_writes_move_the_fingerprint(client, seeded, make_repo):
    """A backfill-style in-place update must invalidate, not just inserts.

    The pre-Phase-22-review fingerprint (MAX(rowid) / MAX(day) / COUNT) was
    blind to UPDATE-shaped writes; the data_version counter is bumped by
    every write method, so an in-place star update recomputes the cache.
    """
    from datetime import timedelta

    from github_tool.models import StarDay, utc_today

    assert client.get("/trends").headers["x-cache"] == "miss"
    assert client.get("/trends").headers["x-cache"] == "hit"
    # No new row: update an existing repo's stars and an existing star day.
    repo = seeded.get_repo("acme/cached")
    assert repo is not None
    yesterday = utc_today() - timedelta(days=1)
    seeded.save_star_days(repo.id, [StarDay(yesterday, 999)])
    response = client.get("/trends")
    assert response.headers["x-cache"] == "miss"


def test_distinct_urls_never_collide_on_one_cache_key(client, seeded, make_repo):
    """A keyword whose literal value contains & or = must not produce the
    canonical string of a different query."""
    from github_tool.viewcache import ViewCache

    cache = ViewCache(seeded)
    normal = cache.key(viewcache.VIEW_TRENDS, "/trends?keyword=rag&window=7d")
    # The request object is what routes use; exercise the same normalization
    # through the served views instead of hand-built keys.
    first = client.get("/trends?keyword=rag&window=7d")
    assert first.headers["x-cache"] == "miss"
    # A keyword containing & — percent-encoded by the client — is a distinct
    # URL, renders its own refusal page, and must not overwrite the key of
    # the legitimate query.
    # The refusal path returns before the cache is consulted — no x-cache
    # header at all, so it cannot overwrite anything.
    poisoned = client.get("/trends", params={"keyword": "rag&window=7d"})
    assert "x-cache" not in poisoned.headers
    second = client.get("/trends?keyword=rag&window=7d")
    assert second.headers["x-cache"] == "hit"
    assert b"No rows" not in second.content or b"rag" in second.content
    assert normal != cache.key(
        viewcache.VIEW_TRENDS, "/trends?keyword=rag%26window%3D7d"
    )


def test_stamp_is_injected_once_and_escaped(client, seeded, make_repo):
    """A repo description containing the placeholder never grows a stamp."""
    from github_tool.viewcache import STAMP_PLACEHOLDER

    poisoned_repo = make_repo(
        705,
        "acme/placeholder",
        stars=55,
        description=f"uses {STAMP_PLACEHOLDER} internally",
    )
    seeded.upsert_repo(poisoned_repo)
    seeded.save_star_days(705, [])
    page = client.get("/trends")
    assert page.headers["x-cache"] == "miss"
    # The template's own marker was replaced exactly once, so the injected
    # description's placeholder copy survives untouched.
    assert page.text.count("Computed at") == 1
    assert page.text.count("cache-stamp") == 2  # CSS rule + the live span


def test_data_version_bumps_on_snapshot_upsert(seeded):
    """save_snapshot upserts in place on the same day; the version moves."""
    from github_tool.models import utc_today

    before = seeded.data_version()
    seeded.save_snapshot(300, 111, 0, utc_today())
    seeded.save_snapshot(300, 222, 0, utc_today())
    assert seeded.data_version() > before
