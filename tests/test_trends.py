"""Tests for the trend engine (no live network)."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from github_tool import trends
from github_tool.db import Database
from github_tool.github import GitHubError, OssInsightResult
from github_tool.models import Repo, StarDay, TrendRow


TODAY = date(2026, 11, 24)


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "trends.db")
    database.initialize()
    return database


def make_repo(
    repo_id: int,
    name: str,
    *,
    stars: int = 100,
    forks: int = 10,
    created_at: str | None = "2025-01-01T00:00:00Z",
    pushed_at: str | None = "2026-11-01T00:00:00Z",
    archived: bool = False,
    fork: bool = False,
    language: str | None = "Python",
    license: str | None = "MIT",
) -> Repo:
    return Repo(
        id=repo_id,
        full_name=name,
        url=f"https://github.com/{name}",
        created_at=created_at,
        pushed_at=pushed_at,
        archived=archived,
        fork=fork,
        stars=stars,
        forks=forks,
        language=language,
        license=license,
    )


def seed_daily(db, repo_id: int, offsets: dict[int, int], today: date = TODAY) -> None:
    db.save_star_days(
        repo_id,
        [
            StarDay(today - timedelta(days=offset), gain)
            for offset, gain in offsets.items()
        ],
    )


def seed_week(db, repo_id: int, per_day: int, today: date = TODAY) -> int:
    """Seed the last 7 days (offsets 0..6); return the 7-day total."""
    seed_daily(db, repo_id, {offset: per_day for offset in range(7)}, today)
    return per_day * 7


# ---------------------------------------------------------------- star_gain
def test_star_gain_prefers_daily_data(db):
    repo = make_repo(1, "acme/daily", stars=100)
    db.upsert_repo(repo)
    seed_week(db, repo.id, 10)

    assert trends.star_gain(db, repo.id, 7, today=TODAY) == (70, True)


def test_star_gain_falls_back_to_snapshots(db):
    repo = make_repo(2, "acme/snapshot", stars=100)
    db.upsert_repo(repo)
    db.save_snapshot(repo.id, 80, 0, TODAY - timedelta(days=7))
    db.save_snapshot(repo.id, 100, 0, TODAY)

    assert trends.star_gain(db, repo.id, 7, today=TODAY) == (20, True)


def test_star_gain_without_data(db):
    repo = make_repo(3, "acme/empty", stars=100)
    db.upsert_repo(repo)

    assert trends.star_gain(db, repo.id, 7, today=TODAY) == (0, False)


# ----------------------------------------------------------- compute_trend_row
def test_compute_trend_row_metrics(db):
    repo = make_repo(
        10,
        "acme/trending",
        stars=1000,
        created_at=(TODAY - timedelta(days=30)).isoformat() + "T00:00:00Z",
    )
    db.upsert_repo(repo)
    # 70 stars in the last 7 days, 23 more across days 7..29 => 93 in 30 days.
    seed_daily(db, repo.id, {offset: 10 for offset in range(7)})
    seed_daily(db, repo.id, {offset: 1 for offset in range(7, 30)})

    row = trends.compute_trend_row(db, repo, today=TODAY)

    assert row.gains[1] == 10
    assert row.gains[7] == 70
    assert row.gains[30] == 93
    assert row.relative_growth == pytest.approx(7.53)
    assert row.acceleration == pytest.approx(3.226)
    assert row.is_new is True


def test_compute_trend_row_without_data_has_no_derived_metrics(db):
    repo = make_repo(11, "acme/quiet", stars=1000)
    db.upsert_repo(repo)

    row = trends.compute_trend_row(db, repo, today=TODAY)

    assert row.gains == {1: 0, 7: 0, 30: 0, 90: 0, 365: 0}
    assert row.relative_growth is None
    assert row.acceleration is None
    assert row.is_new is False


# ------------------------------------------------------------------- velocity
def test_velocity_for_tracks_complete_windows(db):
    repo = make_repo(1400, "acme/velocity", stars=1000)
    db.upsert_repo(repo)
    # Only 7 of the 30 days are stored, so the 30-day rate has no honest value.
    seed_week(db, repo.id, 10)

    row = trends.compute_trend_row(db, repo, today=TODAY)

    assert row.velocity_for(1) == 10.0
    assert row.velocity_for(7) == 10.0
    assert row.velocity_for(30) is None
    assert row.velocity_for(90) is None
    assert row.velocity_for(0) is None
    assert row.velocity_for(-7) is None


def test_velocity_for_divides_the_window_gain_by_the_window(db):
    repo = make_repo(1401, "acme/velocity-full", stars=1000)
    db.upsert_repo(repo)
    seed_daily(db, repo.id, {offset: 10 for offset in range(7)})
    seed_daily(db, repo.id, {offset: 1 for offset in range(7, 30)})

    row = trends.compute_trend_row(db, repo, today=TODAY)

    assert row.gain(30) == 93
    assert row.velocity_for(30) == round(93 / 30, 2)
    assert row.velocity_for(7) == 10.0
    assert row.velocity_for(1) == 10.0


def test_velocity_for_counts_repos_created_inside_the_window(db):
    # The engine treats a repo born inside the window as fully covered, and the
    # new badge on the row is unaffected by the velocity columns.
    created = (TODAY - timedelta(days=5)).isoformat() + "T00:00:00Z"
    repo = make_repo(1402, "acme/born-inside", stars=100, created_at=created)
    db.upsert_repo(repo)
    seed_daily(db, repo.id, {offset: 4 for offset in range(5)})

    row = trends.compute_trend_row(db, repo, today=TODAY)

    assert row.is_new is True
    assert row.velocity_for(30) == round(20 / 30, 2)


def test_velocity_for_handles_hand_built_rows_and_negative_gains():
    repo = Repo(
        id=1410,
        full_name="acme/shrinking",
        url="https://github.com/acme/shrinking",
        stars=2000,
    )
    row = TrendRow(
        repo=repo,
        gains={1: -12, 7: -70, 30: 1390},
        relative_growth=53.85,
        acceleration=2.158,
        is_new=False,
    )

    assert row.velocity_for(1) == -12.0
    assert row.velocity_for(7) == -10.0
    assert row.velocity_for(30) == round(1390 / 30, 2)
    # A window the caller never measured has no rate, even with has_data=None.
    assert row.velocity_for(90) is None


# --------------------------------------------------------------------- sorts
def test_get_trending_most_gained_and_stars(db):
    slow = make_repo(20, "acme/slow", stars=9000)
    fast = make_repo(21, "acme/fast", stars=1000)
    starful = make_repo(22, "acme/starful", stars=20000)
    for repo in (slow, fast, starful):
        db.upsert_repo(repo)
    seed_week(db, slow.id, 10)
    seed_week(db, fast.id, 70)

    gained = trends.get_trending(db, window=7, sort="most_gained", today=TODAY)
    assert [r.repo.id for r in gained] == [fast.id, slow.id, starful.id]

    by_stars = trends.get_trending(db, window=7, sort="stars", today=TODAY)
    assert [r.repo.id for r in by_stars] == [starful.id, slow.id, fast.id]


def test_get_trending_fastest_growth_puts_none_last(db):
    small = make_repo(30, "acme/small", stars=100)
    big = make_repo(31, "acme/big", stars=10000)
    nodata = make_repo(32, "acme/nodata", stars=500)
    for repo in (small, big, nodata):
        db.upsert_repo(repo)
    seed_week(db, small.id, 10)  # 10 / 90  => 11.11%
    seed_week(db, big.id, 100)  # 100 / 9900 => 1.01%

    rows = trends.get_trending(db, window=7, sort="fastest_growth", today=TODAY)
    assert [r.repo.id for r in rows] == [small.id, big.id, nodata.id]
    assert rows[-1].relative_growth is None


def test_get_trending_accelerating(db):
    accel = make_repo(40, "acme/accel", stars=1000)
    steady = make_repo(41, "acme/steady", stars=1000)
    nodata = make_repo(42, "acme/nodata", stars=1000)
    for repo in (accel, steady, nodata):
        db.upsert_repo(repo)

    seed_daily(db, accel.id, {offset: 10 for offset in range(7)})
    seed_daily(db, accel.id, {offset: 1 for offset in range(7, 30)})
    seed_daily(db, steady.id, {offset: 1 for offset in range(30)})

    rows = trends.get_trending(db, window=7, sort="accelerating", today=TODAY)
    assert [r.repo.id for r in rows] == [accel.id, steady.id, nodata.id]
    assert rows[0].acceleration == pytest.approx(3.226)
    assert rows[1].acceleration == pytest.approx(1.0)


def test_get_trending_new_rising(db):
    new = make_repo(
        50, "acme/new", stars=100, created_at=(TODAY - timedelta(days=20)).isoformat()
    )
    newer = make_repo(
        51, "acme/newer", stars=100, created_at=(TODAY - timedelta(days=5)).isoformat()
    )
    old = make_repo(
        52, "acme/old", stars=100, created_at=(TODAY - timedelta(days=200)).isoformat()
    )
    for repo in (new, newer, old):
        db.upsert_repo(repo)
    seed_week(db, new.id, 20)
    seed_week(db, newer.id, 5)
    seed_week(db, old.id, 100)

    rows = trends.get_trending(db, window=7, sort="new_rising", today=TODAY)
    assert [r.repo.id for r in rows] == [new.id, newer.id]


def test_get_trending_updated(db):
    older = make_repo(60, "acme/older", stars=100, pushed_at="2026-01-01T00:00:00Z")
    newer = make_repo(61, "acme/newer", stars=100, pushed_at="2026-11-20T00:00:00Z")
    never = make_repo(62, "acme/never", stars=100, pushed_at=None)
    for repo in (older, newer, never):
        db.upsert_repo(repo)

    rows = trends.get_trending(db, window=7, sort="updated", today=TODAY)
    assert [r.repo.id for r in rows] == [newer.id, older.id, never.id]


def test_get_trending_rejects_bad_sort_and_window(db):
    with pytest.raises(ValueError):
        trends.get_trending(db, sort="sideways", today=TODAY)
    with pytest.raises(ValueError):
        trends.get_trending(db, window=3, today=TODAY)


def test_get_trending_hot_new_ranks_relative_growth_and_last_incomplete(db):
    hot = make_repo(
        80,
        "acme/hot",
        stars=100,
        created_at=(TODAY - timedelta(days=10)).isoformat() + "T00:00:00Z",
    )
    hotter = make_repo(
        81,
        "acme/hotter",
        stars=1000,
        created_at=(TODAY - timedelta(days=5)).isoformat() + "T00:00:00Z",
    )
    quiet = make_repo(
        82,
        "acme/quiet-hot",
        stars=100,
        created_at=(TODAY - timedelta(days=3)).isoformat() + "T00:00:00Z",
    )
    for repo in (hot, hotter, quiet):
        db.upsert_repo(repo)
    seed_week(db, hot.id, 10)  # 10 / 90  => 11.11% relative growth
    seed_week(db, hotter.id, 50)  # 50 / 950 => 5.26% relative growth

    rows = trends.get_trending(db, window=7, sort="hot_new", today=TODAY)
    assert [r.repo.id for r in rows] == [hot.id, hotter.id, quiet.id]
    assert rows[0].is_new is True
    assert rows[-1].relative_growth is None


def test_get_trending_keyword_narrows_candidates(db):
    rag = make_repo(90, "acme/rag-app", stars=100)
    llm = make_repo(91, "acme/llm-app", stars=100)
    plain = make_repo(92, "acme/plain-app", stars=100)
    for repo in (rag, llm, plain):
        db.upsert_repo(
            repo, keyword="rag" if repo is rag else ("llm" if repo is llm else None)
        )

    assert [
        r.repo.id
        for r in trends.get_trending(db, keyword="rag", min_stars=0, today=TODAY)
    ] == [rag.id]
    assert [
        r.repo.id
        for r in trends.get_trending(db, keyword="llm", min_stars=0, today=TODAY)
    ] == [llm.id]
    assert {r.repo.id for r in trends.get_trending(db, min_stars=0, today=TODAY)} == {
        rag.id,
        llm.id,
        plain.id,
    }


def test_get_trending_min_gain_filters_low_gain_rows(db):
    strong = make_repo(95, "acme/strong", stars=100)
    weak = make_repo(96, "acme/weak", stars=100)
    db.upsert_repo(strong)
    db.upsert_repo(weak)
    seed_week(db, strong.id, 10)  # 70 stars gained
    seed_week(db, weak.id, 1)  # 7 stars gained

    rows = trends.get_trending(db, min_stars=0, min_gain=10, today=TODAY)
    assert [r.repo.id for r in rows] == [strong.id]

    rows_default = trends.get_trending(db, min_stars=0, today=TODAY)
    assert [r.repo.id for r in rows_default] == [strong.id, weak.id]

    with pytest.raises(ValueError):
        trends.get_trending(db, min_stars=0, min_gain=-1, today=TODAY)


def test_get_trending_limit_is_honored(db):
    repos = [make_repo(97 + i, f"acme/limit{i}", stars=100) for i in range(3)]
    for repo in repos:
        db.upsert_repo(repo)
        seed_week(db, repo.id, 5)  # 35 stars gained each

    rows = trends.get_trending(db, min_stars=0, limit=2, today=TODAY)
    assert len(rows) == 2
    assert {r.repo.id for r in rows} == {repos[0].id, repos[1].id}


def test_get_trending_limit_is_applied_after_ranking(db):
    """The cap must not pre-filter candidates, or a big repo wins on stars."""
    famous = make_repo(170, "acme/famous", stars=50_000)
    rising = make_repo(171, "acme/rising", stars=80)
    for repo in (famous, rising):
        db.upsert_repo(repo)
    seed_week(db, rising.id, 10)  # 70 gained; famous gains nothing

    rows = trends.get_trending(
        db, window=7, sort="most_gained", min_stars=0, limit=1, today=TODAY
    )

    assert [r.repo.id for r in rows] == [rising.id]


def test_complete_only_drops_partial_rows_before_min_gain_and_limit(db):
    """The toggle filters, it does not re-rank, and the caps still count what
    the user sees rather than what was dropped."""
    complete = make_repo(180, "acme/complete-30", stars=1000)
    weak = make_repo(182, "acme/weak-30", stars=500)
    partial = make_repo(181, "acme/partial-30", stars=900)
    for repo in (complete, weak, partial):
        db.upsert_repo(repo)
    seed_daily(db, complete.id, {offset: 10 for offset in range(30)})  # +300
    seed_daily(db, weak.id, {offset: 5 for offset in range(30)})  # +150
    # Only 7 of the 30 days: the biggest observed gain, but not a full window.
    seed_daily(db, partial.id, {offset: 60 for offset in range(7)})  # +420 observed

    full = trends.get_trending(db, window=30, min_stars=0, today=TODAY)
    assert [r.repo.id for r in full] == [partial.id, complete.id, weak.id]

    rows = trends.get_trending(
        db, window=30, min_stars=0, complete_only=True, today=TODAY
    )

    # The survivors keep the order they already had: the filter drops, it does
    # not re-rank.
    assert [r.repo.id for r in rows] == [complete.id, weak.id]
    # Applied before the caps, so the counted rows are the ones actually shown.
    capped = trends.get_trending(
        db, window=30, min_stars=0, complete_only=True, limit=1, today=TODAY
    )
    assert [r.repo.id for r in capped] == [complete.id]
    floored = trends.get_trending(
        db, window=30, min_stars=0, complete_only=True, min_gain=200, today=TODAY
    )
    assert [r.repo.id for r in floored] == [complete.id]
    assert (
        trends.get_trending(
            db, window=30, min_stars=0, complete_only=True, min_gain=400, today=TODAY
        )
        == []
    )


# ------------------------------------------------------------------ filtering
def test_candidate_and_trending_filters(db):
    normal = make_repo(70, "acme/normal", stars=100)
    archived = make_repo(71, "acme/archived", stars=100, archived=True)
    fork = make_repo(72, "acme/fork", stars=100, fork=True)
    tiny = make_repo(73, "acme/tiny", stars=5)
    gopher = make_repo(
        74, "acme/gopher", stars=100, language="Go", license="Apache-2.0"
    )
    for repo in (normal, archived, fork, tiny, gopher):
        db.upsert_repo(repo)

    candidates = trends.candidate_repos(db, min_stars=50)
    assert {r.id for r in candidates} == {normal.id, gopher.id}

    python = trends.get_trending(db, language="Python", min_stars=50, today=TODAY)
    assert {r.repo.id for r in python} == {normal.id}

    mit = trends.get_trending(db, min_stars=50, license="mit", today=TODAY)
    assert {r.repo.id for r in mit} == {normal.id}

    with_archived = trends.candidate_repos(db, min_stars=50, include_archived=True)
    assert archived.id in {r.id for r in with_archived}

    with_forks = trends.candidate_repos(db, min_stars=50, include_forks=True)
    assert fork.id in {r.id for r in with_forks}


# ------------------------------------------------------- backfill / snapshots
class FakeBackfillClient:
    def __init__(self, *, fail_ids: set[int] | None = None):
        self.fail_ids = fail_ids or set()
        self.calls: list[tuple[int, int, date]] = []

    def star_history(self, repo_id: int, *, weeks_back: int = 53, today=None):
        self.calls.append((repo_id, weeks_back, today))
        if repo_id in self.fail_ids:
            raise RuntimeError("boom")
        return [
            StarDay(today - timedelta(days=1), 3),
            StarDay(today, 5),
        ]


def test_backfill_skips_ineligible_and_reports_progress(db):
    good = make_repo(80, "acme/good", stars=100)
    tiny = make_repo(81, "acme/tiny", stars=10)
    archived = make_repo(82, "acme/archived", stars=100, archived=True)
    fork = make_repo(83, "acme/fork", stars=100, fork=True)
    for repo in (good, tiny, archived, fork):
        db.upsert_repo(repo)

    client = FakeBackfillClient()
    progress_calls: list[tuple[int, int]] = []

    result = trends.backfill_star_history(
        db,
        client,
        [good.id, tiny.id, archived.id, fork.id, 9999],
        min_stars=50,
        today=TODAY,
        progress=lambda done, total: progress_calls.append((done, total)),
    )

    assert result == {
        "requested": 5,
        "fetched": 1,
        "skipped": 4,
        "days_stored": 2,
        "errors": 0,
    }
    assert [call[0] for call in client.calls] == [good.id]
    assert progress_calls == [(1, 1)]
    assert db.sum_star_days(good.id, 7, TODAY) == (2, 8)


def test_backfill_counts_errors_and_keeps_going(db):
    first = make_repo(84, "acme/first", stars=100)
    second = make_repo(85, "acme/second", stars=100)
    db.upsert_repo(first)
    db.upsert_repo(second)

    client = FakeBackfillClient(fail_ids={first.id})
    progress_calls: list[tuple[int, int]] = []

    result = trends.backfill_star_history(
        db,
        client,
        [first.id, second.id],
        today=TODAY,
        progress=lambda done, total: progress_calls.append((done, total)),
    )

    assert result["requested"] == 2
    assert result["fetched"] == 1
    assert result["errors"] == 1
    assert result["days_stored"] == 2
    assert progress_calls == [(1, 2), (2, 2)]


class FakeSnapshotClient:
    def __init__(self, repos: dict[str, Repo]):
        self.repos = repos
        self.chunks: list[list[str]] = []

    def repo_stats(self, full_names):
        names = list(full_names)
        self.chunks.append(names)
        return [self.repos[name] for name in names if name in self.repos]


def test_take_snapshots_batches_and_stores(db):
    repos: dict[str, Repo] = {}
    for index in range(105):
        repo = make_repo(1000 + index, f"acme/repo{index}", stars=100 + index)
        db.upsert_repo(repo)
        repos[repo.full_name] = Repo(
            id=repo.id,
            full_name=repo.full_name,
            url=repo.url,
            stars=repo.stars + 1,
            forks=repo.forks + 2,
        )

    client = FakeSnapshotClient(repos)
    stored = trends.take_snapshots(db, client, today=TODAY)

    assert stored == 105
    assert [len(chunk) for chunk in client.chunks] == [100, 5]
    assert db.snapshot_count(1000) == 1
    assert db.snapshot_gain(1000, 0, TODAY) is not None
    with db.connect() as conn:
        row = conn.execute(
            "SELECT stars, forks FROM snapshots WHERE repo_id=?", (1000,)
        ).fetchone()
    assert (row["stars"], row["forks"]) == (101, 12)


def test_take_snapshots_ignores_missing_repos_and_duplicates(db):
    repo = make_repo(1100, "acme/dupe", stars=100)
    db.upsert_repo(repo)

    # Client knows the repo but not the missing id, which simply returns nothing.
    client = FakeSnapshotClient({repo.full_name: repo})
    stored = trends.take_snapshots(db, client, [repo.id, repo.id, 424242], today=TODAY)

    assert stored == 1
    assert client.chunks == [[repo.full_name]]


class VanishingRepoClient(FakeSnapshotClient):
    """One name no longer resolves, so GitHub fails the whole GraphQL batch."""

    def __init__(self, repos: dict[str, Repo], missing: str):
        super().__init__(repos)
        self.missing = missing

    def repo_stats(self, full_names):
        names = list(full_names)
        if self.missing in names:
            message = (
                "GraphQL error: [{'type': 'NOT_FOUND', 'path': ['r0'], "
                "'message': \"Could not resolve to a Repository with the name '"
                + self.missing
                + "'.\"}]"
            )
            raise GitHubError(message)
        return [self.repos[name] for name in names if name in self.repos]


def test_take_snapshots_drops_repos_github_can_no_longer_resolve(db):
    repos = {}
    for index in range(5):
        repo = make_repo(1200 + index, f"acme/gone{index}", stars=100)
        db.upsert_repo(repo)
        repos[repo.full_name] = repo

    client = VanishingRepoClient(repos, missing="acme/gone2")
    stored = trends.take_snapshots(
        db, client, [1200, 1201, 1202, 1203, 1204], today=TODAY, batch_size=100
    )

    # Four repos are snapshotted; the vanished one is skipped, not fatal.
    assert stored == 4
    assert db.snapshot_count(1200) == 1
    assert db.snapshot_count(1202) == 0


def test_take_snapshots_still_propagates_other_graphql_errors(db):
    repo = make_repo(1300, "acme/batch", stars=100)
    db.upsert_repo(repo)

    class RateLimitedClient(FakeSnapshotClient):
        def repo_stats(self, full_names):
            raise GitHubError("GraphQL error: rate limit exceeded", status=403)

    with pytest.raises(GitHubError):
        trends.take_snapshots(
            db, RateLimitedClient({repo.full_name: repo}), today=TODAY
        )


# ---------------------------------------------------------------- discovery
class FakeHintsClient:
    def __init__(
        self, result, repos: dict[str, Repo] | None = None, *, raises: bool = False
    ):
        self.result = result
        self.repos = repos or {}
        self.raises = raises
        self.requested: list[list[str]] = []
        self.period = None
        self.language = None

    def oss_insight_trends(self, period="past_week", language=None):
        if self.raises:
            raise RuntimeError("oss insight down")
        self.period = period
        self.language = language
        return self.result

    def repo_stats(self, full_names):
        names = list(full_names)
        self.requested.append(names)
        return [self.repos[name] for name in names if name in self.repos]


def test_discover_hints_returns_empty_when_unavailable(db):
    client = FakeHintsClient(OssInsightResult(rows=[], available=False))
    assert trends.discover_hints(client, db, today=TODAY) == []
    assert client.requested == []


def test_discover_hints_catches_network_errors(db):
    client = FakeHintsClient(OssInsightResult(), raises=True)
    assert trends.discover_hints(client, db, today=TODAY) == []


def test_discover_hints_parses_names_and_tags_hint(db):
    repos = {
        "acme/one": make_repo(1200, "acme/one", stars=500),
        "acme/two": make_repo(1201, "acme/two", stars=600),
        "acme/three": make_repo(1202, "acme/three", stars=700),
    }
    result = OssInsightResult(
        available=True,
        rows=[
            {"repo_name": "acme/one"},
            {"full_name": "acme/two"},
            {"name": "acme/three"},
            {"name": "not-a-full-name"},
            {"repo_name": "acme/one"},
        ],
    )
    client = FakeHintsClient(result, repos)

    hints = trends.discover_hints(client, db, language="Python", today=TODAY)

    assert client.period == "past_week"
    assert client.language == "Python"
    assert client.requested == [["acme/one", "acme/two", "acme/three"]]
    assert {repo.id for repo in hints} == {1200, 1201, 1202}
    for name in repos:
        stored = db.get_repo(name)
        assert stored is not None
        with db.connect() as conn:
            keywords = {
                row["keyword"]
                for row in conn.execute(
                    "SELECT keyword FROM repo_keywords WHERE repo_id=?", (stored.id,)
                )
            }
        assert "hint" in keywords


# --------------------------------------------------------------- star_series
def test_star_series_cumulative_math(db):
    repo = make_repo(1300, "acme/series", stars=1000)
    db.upsert_repo(repo)
    seed_daily(db, repo.id, {2: 5, 1: 7, 0: 8})

    series = trends.star_series(db, repo.id, days=3, today=TODAY)

    assert series == [
        ((TODAY - timedelta(days=2)).isoformat(), 985),
        ((TODAY - timedelta(days=1)).isoformat(), 992),
        (TODAY.isoformat(), 1000),
    ]


def test_star_series_empty_falls_back_to_current_stars(db):
    repo = make_repo(1301, "acme/plain", stars=500)
    db.upsert_repo(repo)

    assert trends.star_series(db, repo.id, days=90, today=TODAY) == [
        (TODAY.isoformat(), 500)
    ]
    assert trends.star_series(db, 999999, days=90, today=TODAY) == []


def test_star_series_fills_gaps_and_clamps_at_zero(db):
    repo = make_repo(1302, "acme/clamp", stars=10)
    db.upsert_repo(repo)
    seed_daily(db, repo.id, {0: 50})

    series = trends.star_series(db, repo.id, days=3, today=TODAY)

    assert len(series) == 3
    assert all(value >= 0 for _day, value in series)
    assert series[-1] == (TODAY.isoformat(), 10)


# --------------------------------------------------------------- leaderboards
def test_leaderboards_top_n_includes_a_fast_growing_small_repo(db):
    """The cap is applied after ranking, not to the candidate pool."""
    famous = make_repo(180, "acme/famous", stars=50_000)
    rising = make_repo(181, "acme/rising", stars=80)
    db.upsert_repo(famous)
    db.upsert_repo(rising)
    seed_week(db, rising.id, 10)  # 70 stars gained; famous gains nothing
    # Enough equal-gain repos that the top-10 cap actually bites.
    for i in range(12):
        filler = make_repo(200 + i, f"acme/filler{i}", stars=100)
        db.upsert_repo(filler)
        seed_week(db, filler.id, 5)

    boards = trends.leaderboards(db, periods=(7,), top=10, today=TODAY)

    assert [board["category"] for board in boards] == ["Python"]
    python = boards[0]
    assert python["pool"] == 14
    names = [row.repo.full_name for _, row in python["entries"]]
    assert "acme/rising" in names
    assert "acme/famous" not in names
    assert len(names) == 10
    assert [rank for rank, _ in python["entries"]] == list(range(1, 11))


def test_leaderboards_returns_one_board_per_period_and_ranks_by_gain(db):
    rising = make_repo(182, "acme/rising", stars=200)
    steady = make_repo(183, "acme/steady", stars=200)
    db.upsert_repo(rising)
    db.upsert_repo(steady)
    seed_daily(db, rising.id, {0: 12})
    seed_daily(db, steady.id, {0: 3, 1: 3, 2: 3, 3: 3, 4: 3, 5: 3, 6: 3})

    boards = trends.leaderboards(db, periods=(1, 7), today=TODAY)

    assert [(board["category"], board["period"]) for board in boards] == [
        ("Python", 1),
        ("Python", 7),
    ]
    assert [row.repo.full_name for _, row in boards[0]["entries"]] == [
        "acme/rising",
        "acme/steady",
    ]


def test_leaderboards_groups_by_language_and_reports_the_pool(db):
    python = make_repo(184, "acme/py", stars=100)
    gopher = make_repo(185, "acme/go", stars=100, language="Go")
    gopher2 = make_repo(186, "acme/go2", stars=100, language="Go")
    for repo in (python, gopher, gopher2):
        db.upsert_repo(repo)
    seed_week(db, python.id, 5)

    boards = trends.leaderboards(db, periods=(7,), today=TODAY)

    # Biggest pool first, then alphabetical, so the order is deterministic.
    assert [board["category"] for board in boards] == ["Go", "Python"]
    assert [board["pool"] for board in boards] == [2, 1]


def test_leaderboards_puts_repos_without_a_language_in_their_own_group(db):
    unlabelled = make_repo(187, "acme/plain", stars=100, language=None)
    db.upsert_repo(unlabelled)

    boards = trends.leaderboards(db, periods=(7,), min_stars=50, today=TODAY)

    assert [board["category"] for board in boards] == ["(none)"]
    assert boards[0]["pool"] == 1


def test_leaderboards_keyword_groups_let_one_repo_appear_twice(db):
    shared = make_repo(188, "acme/shared", stars=100)
    rag_only = make_repo(189, "acme/rag", stars=100)
    db.upsert_repo(shared)
    db.upsert_repo(rag_only)
    db.set_keywords(shared.id, ["rag", "llm"])
    db.set_keywords(rag_only.id, ["rag"])
    seed_week(db, shared.id, 10)

    boards = trends.leaderboards(db, category="keyword", periods=(7,), today=TODAY)

    by_category = {board["category"]: board for board in boards}
    assert by_category["rag"]["pool"] == 2
    assert by_category["llm"]["pool"] == 1
    assert [row.repo.full_name for _, row in by_category["rag"]["entries"]] == [
        "acme/shared",
        "acme/rag",
    ]
    assert [row.repo.full_name for _, row in by_category["llm"]["entries"]] == [
        "acme/shared",
    ]
    # The same row is ranked in several keyword boards.
    assert by_category["rag"]["entries"][0][1] is by_category["llm"]["entries"][0][1]


def test_leaderboards_applies_the_shared_trend_filters(db):
    small = make_repo(190, "acme/small", stars=10)
    licensed = make_repo(191, "acme/apache", stars=100, license="Apache-2.0")
    stale = make_repo(192, "acme/stale", stars=100, pushed_at="2026-01-01T00:00:00Z")
    for repo in (small, licensed, stale):
        db.upsert_repo(repo)
    seed_week(db, small.id, 50)
    seed_week(db, licensed.id, 20)
    seed_week(db, stale.id, 20)

    boards = trends.leaderboards(
        db, periods=(7,), min_stars=50, license="mit", today=TODAY
    )
    assert [board["pool"] for board in boards] == [1]

    active = trends.leaderboards(
        db, periods=(7,), min_stars=50, active_within_days=30, today=TODAY
    )
    assert {row.repo.full_name for _, row in active[0]["entries"]} == {"acme/apache"}


def test_leaderboards_min_gain_drops_rows_below_the_floor(db):
    strong = make_repo(193, "acme/strong", stars=100)
    weak = make_repo(194, "acme/weak", stars=100)
    db.upsert_repo(strong)
    db.upsert_repo(weak)
    seed_week(db, strong.id, 10)
    seed_week(db, weak.id, 1)

    boards = trends.leaderboards(
        db, periods=(7,), min_gain=10, min_stars=0, today=TODAY
    )

    assert [row.repo.full_name for _, row in boards[0]["entries"]] == ["acme/strong"]


def test_leaderboards_rejects_unknown_periods_and_categories(db):
    with pytest.raises(ValueError):
        trends.leaderboards(db, periods=(3,), today=TODAY)
    with pytest.raises(ValueError):
        trends.leaderboards(db, periods=(), today=TODAY)
    with pytest.raises(ValueError):
        trends.leaderboards(db, category="topic", today=TODAY)
    with pytest.raises(ValueError):
        trends.leaderboards(db, top=0, today=TODAY)
    with pytest.raises(ValueError):
        trends.leaderboards(db, min_gain=-1, today=TODAY)


def test_leaderboards_reads_all_windows_in_one_bulk_query(db):
    for i in range(4):
        repo = make_repo(1500 + i, f"acme/bulk{i}", stars=100)
        db.upsert_repo(repo)
    original = db.bulk_trend_windows
    calls: list[list[int]] = []

    def counted(repo_ids, *args, **kwargs):
        calls.append(list(repo_ids))
        return original(repo_ids, *args, **kwargs)

    db.bulk_trend_windows = counted
    try:
        boards = trends.leaderboards(db, periods=(1, 7, 30), min_stars=0, today=TODAY)
    finally:
        db.bulk_trend_windows = original

    # One bulk read feeds every category board and every period table.
    assert len(calls) == 1
    assert len(calls[0]) == 4
    assert len(boards) == 3


def test_leaderboards_does_not_open_a_connection_per_repo(db):
    for i in range(5):
        repo = make_repo(1510 + i, f"acme/conn{i}", stars=100)
        db.upsert_repo(repo)
        db.set_keywords(repo.id, ["rag"])
    original = db.connect
    calls: list[int] = []

    def counted():
        calls.append(1)
        return original()

    db.connect = counted
    try:
        trends.leaderboards(
            db, category="keyword", periods=(1, 7), min_stars=0, today=TODAY
        )
    finally:
        db.connect = original

    # Candidates, keyword membership, one bulk window read: no per-repo work.
    assert len(calls) <= 3


def test_leaderboards_accepts_an_injected_keyword_membership_map(db):
    repo = make_repo(1520, "acme/injected", stars=100)
    db.upsert_repo(repo)
    seed_week(db, repo.id, 10)

    boards = trends.leaderboards(
        db,
        category="keyword",
        periods=(7,),
        min_stars=0,
        today=TODAY,
        keyword_members={repo.id: ["hint"]},
    )

    assert [board["category"] for board in boards] == ["hint"]
    assert boards[0]["entries"][0][1].repo.full_name == "acme/injected"


# --------------------------------------------------- Phase 17: keyword rankings
# 17.1: one pool, one bulk read, one keyword_membership() read for every period
# and every keyword, so a keyword row and a keyword board cannot disagree about
# which repos were eligible.
def _seed_keyword_rankings(db):
    """Two keywords: rag with two repos, llm with one old and one newborn."""
    fast = make_repo(1600, "acme/fast", stars=200)
    slow = make_repo(1601, "acme/slow", stars=300)
    quiet = make_repo(1602, "acme/quiet", stars=400)
    newborn = make_repo(
        1603,
        "acme/newborn",
        stars=150,
        created_at=(TODAY - timedelta(days=3)).isoformat() + "T00:00:00Z",
    )
    for repo in (fast, slow, quiet, newborn):
        db.upsert_repo(repo)
    db.set_keywords(fast.id, ["rag"])
    db.set_keywords(slow.id, ["rag"])
    db.set_keywords(quiet.id, ["llm"])
    db.set_keywords(newborn.id, ["llm"])
    # +34 over the week, +57 over 30 days.
    seed_daily(db, fast.id, {offset: 10 for offset in range(3)})
    seed_daily(db, fast.id, {offset: 1 for offset in range(3, 30)})
    # +7 over the week, +30 over 30 days.
    seed_daily(db, slow.id, {offset: 1 for offset in range(30)})
    # +2 over the week, +7 over 30 days.
    seed_daily(db, quiet.id, {0: 2, 20: 5})
    # +28 over the week, born inside the window.
    seed_daily(db, newborn.id, {offset: 4 for offset in range(7)})


def test_keyword_rankings_aggregates_gain_per_keyword_and_period(db):
    _seed_keyword_rankings(db)

    rankings = trends.keyword_rankings(db, periods=(7, 30), today=TODAY)

    # One row per (period, keyword), periods in the requested order and, inside
    # a period, ranked by total gain.
    assert [(row["period"], row["keyword"]) for row in rankings] == [
        (7, "rag"),
        (7, "llm"),
        (30, "rag"),
        (30, "llm"),
    ]
    week_rag, week_llm, month_rag, month_llm = rankings
    assert week_rag == {
        "period": 7,
        "keyword": "rag",
        # The predefined keyword shows its display name.
        "name": "RAG",
        "pool": 2,
        "total_gain": 41,
        "avg_gain": 20.5,
        "rising": 2,
        "new_repos": 0,
        "complete": 2,
        "best_repo": "acme/fast",
        "best_gain": 34,
    }
    assert week_llm == {
        "period": 7,
        "keyword": "llm",
        "name": "LLM",
        "pool": 2,
        "total_gain": 30,
        "avg_gain": 15.0,
        "rising": 2,
        # Created inside the 7-day window, same rule as new_repos().
        "new_repos": 1,
        # quiet has one stored day inside the week, so its window is partial:
        # counted, never laundered into a plausible number.
        "complete": 1,
        "best_repo": "acme/newborn",
        "best_gain": 28,
    }
    assert (month_rag["total_gain"], month_rag["avg_gain"]) == (87, 43.5)
    assert (month_rag["best_repo"], month_rag["best_gain"]) == ("acme/fast", 57)
    assert (month_llm["total_gain"], month_llm["avg_gain"]) == (35, 17.5)
    assert (month_llm["best_repo"], month_llm["best_gain"]) == ("acme/newborn", 28)
    assert month_llm["new_repos"] == 1
    # Over 30 days quiet's history starts 20 days back, so it is still partial;
    # the newborn's fits because it was created inside the window.
    assert month_llm["complete"] == 1


def test_keyword_rankings_averages_the_repos_the_floor_kept(db):
    """``avg_gain`` is the average of what contributed, never of the pool.

    Under a floor the survivors' total is no longer spread over every repo in
    the group: dividing ``rag``'s ``+34`` over a 2-repo pool where only one repo
    cleared a floor of 20 would print ``17.0`` — the average of nothing that
    exists, on a page whose whole point is honest numbers.
    """
    _seed_keyword_rankings(db)

    rankings = trends.keyword_rankings(db, periods=(7,), today=TODAY, min_gain=20)

    assert [row["keyword"] for row in rankings] == ["rag", "llm"]
    rag, llm = rankings
    # fast (+34) cleared the floor and slow (+7) did not, so the gain columns
    # describe the one repo that contributed...
    assert (rag["pool"], rag["total_gain"], rag["avg_gain"]) == (2, 34, 34.0)
    assert rag["rising"] == 1
    assert (rag["best_repo"], rag["best_gain"]) == ("acme/fast", 34)
    # ...while ``pool`` and ``complete`` still describe the whole group: the
    # floor moved the averages, not the honest count of what the keyword holds.
    assert rag["complete"] == 2
    assert (llm["pool"], llm["total_gain"], llm["avg_gain"]) == (2, 28, 28.0)


def test_keyword_rankings_lists_a_keyword_with_no_repos_with_honest_zeros(db):
    # mcp is a keyword the index knows, but its only repo is below min_stars.
    tiny = make_repo(1610, "acme/tiny", stars=10)
    rising = make_repo(1611, "acme/rising", stars=100)
    db.upsert_repo(tiny)
    db.upsert_repo(rising)
    db.set_keywords(tiny.id, ["mcp"])
    db.set_keywords(rising.id, ["rag"])
    seed_week(db, rising.id, 10)

    rankings = trends.keyword_rankings(db, periods=(7,), today=TODAY)

    # It is listed, with zeros, and ranks after every keyword that moved.
    assert [row["keyword"] for row in rankings] == ["rag", "mcp"]
    rag, mcp = rankings
    assert rag["total_gain"] == 70 and rag["pool"] == 1
    assert mcp == {
        "period": 7,
        "keyword": "mcp",
        "name": "MCP",
        "pool": 0,
        "total_gain": 0,
        "avg_gain": 0.0,
        "rising": 0,
        "new_repos": 0,
        "complete": 0,
        "best_repo": None,
        "best_gain": 0,
    }


def test_keyword_rankings_costs_one_pool_and_one_bulk_read(db):
    for index in range(4):
        repo = make_repo(1620 + index, f"acme/pool{index}", stars=100)
        db.upsert_repo(repo)
        db.set_keywords(repo.id, ["rag"])
        seed_week(db, repo.id, 10)
    original_bulk = db.bulk_trend_windows
    original_members = db.keyword_membership
    bulk_calls: list[list[int]] = []
    member_calls: list[int] = []

    def counted_bulk(repo_ids, *args, **kwargs):
        bulk_calls.append(list(repo_ids))
        return original_bulk(repo_ids, *args, **kwargs)

    def counted_members():
        member_calls.append(1)
        return original_members()

    db.bulk_trend_windows = counted_bulk
    db.keyword_membership = counted_members
    try:
        rankings = trends.keyword_rankings(db, periods=(1, 7, 30), today=TODAY)
        # An injected map is the caller's own read, so it costs nothing here.
        injected = trends.keyword_rankings(
            db, periods=(7,), today=TODAY, keyword_members={1620: ["rag"]}
        )
    finally:
        db.bulk_trend_windows = original_bulk
        db.keyword_membership = original_members

    # One bulk window read and one membership read feed every period: the
    # leaderboards() cost rule, reused rather than re-derived.
    assert len(bulk_calls) == 2
    assert len(member_calls) == 1
    assert len(rankings) == 3
    assert [row["keyword"] for row in injected] == ["rag"]
    # The injected map is the whole membership, so only its repo is in the group.
    assert injected[0]["pool"] == 1
    assert injected[0]["total_gain"] == 70


def test_keyword_rankings_rejects_bad_params(db):
    with pytest.raises(ValueError):
        trends.keyword_rankings(db, periods=(3,), today=TODAY)
    with pytest.raises(ValueError):
        trends.keyword_rankings(db, periods=(), today=TODAY)
    with pytest.raises(ValueError):
        trends.keyword_rankings(db, top=0, today=TODAY)
    with pytest.raises(ValueError):
        trends.keyword_rankings(db, min_gain=-1, today=TODAY)
    with pytest.raises(ValueError):
        trends.keyword_rankings(db, max_fork_ratio=float("inf"), today=TODAY)
    with pytest.raises(ValueError):
        trends.keyword_rankings(db, max_fork_ratio=float("nan"), today=TODAY)
    with pytest.raises(ValueError):
        trends.keyword_rankings(db, active_within_days=-1, today=TODAY)


def test_keyword_rankings_counts_a_repo_in_every_keyword_it_belonged_to(db):
    shared = make_repo(1630, "acme/shared", stars=100)
    db.upsert_repo(shared)
    db.set_keywords(shared.id, ["rag", "llm"])
    seed_week(db, shared.id, 10)

    rankings = trends.keyword_rankings(db, periods=(7,), today=TODAY)

    by_keyword = {row["keyword"]: row for row in rankings}
    assert set(by_keyword) == {"rag", "llm"}
    # The same row is counted in both groups: the keyword is the grouping
    # dimension, not a filter, and the docstring is the one that says so.
    assert "contributes to each of them" in trends.keyword_rankings.__doc__
    for row in by_keyword.values():
        assert row["pool"] == 1
        assert row["total_gain"] == 70
        assert row["best_repo"] == "acme/shared"


# ------------------------------------------------------- Phase 14: new sorts
# 7.1 decaying: the exact mirror of most_gained, because star_daily can be
# negative (unstarrers and repo migrations are real signal).
def test_get_trending_decaying_ranks_the_largest_net_loss_first(db):
    loser = make_repo(400, "acme/losing", stars=2000)
    gainer = make_repo(401, "acme/gaining", stars=2000)
    flat = make_repo(402, "acme/flat", stars=2000)
    for repo in (loser, gainer, flat):
        db.upsert_repo(repo)
    seed_daily(db, loser.id, {offset: -50 for offset in range(7)})  # -350
    seed_week(db, gainer.id, 20)  # +140
    seed_week(db, flat.id, 0)  # 0

    rows = trends.get_trending(db, window=7, sort="decaying", min_stars=0, today=TODAY)

    # Only repos that lost stars are ranked: a repo that gained one, and a repo
    # that held flat, have not "lost the most stars".
    assert [r.repo.id for r in rows] == [loser.id]


def test_decaying_sorts_incomplete_data_last(db):
    observed = make_repo(410, "acme/observed-loss", stars=2000)
    known = make_repo(411, "acme/known-loss", stars=2000)
    for repo in (observed, known):
        db.upsert_repo(repo)
    # One stored day only: the biggest observed loss, but not a full window.
    seed_daily(db, observed.id, {2: -400})
    seed_week(db, known.id, -10)  # -70 across a complete window

    rows = trends.get_trending(db, window=7, sort="decaying", min_stars=0, today=TODAY)

    assert [r.repo.id for r in rows] == [known.id, observed.id]
    assert rows[-1].gain(7) == -400


def test_get_trending_breakout_ranks_a_small_fast_grower_first(db):
    small = make_repo(420, "acme/small-fast", stars=400)
    huge = make_repo(421, "acme/huge-slow", stars=60_000)
    for repo in (small, huge):
        db.upsert_repo(repo)
    # +100 of 400 (33%) versus +600 of 60,000 (1%).
    for repo, total in ((small, 100), (huge, 600)):
        seed_daily(db, repo.id, {offset: 0 for offset in range(7)} | {0: total})

    rows = trends.get_trending(
        db, window=7, sort="breakout", max_stars=5000, min_stars=0, today=TODAY
    )

    # The ceiling drops the huge repo from the pool, whatever it gained.
    assert [r.repo.id for r in rows] == [small.id]

    # Without a ceiling the ranking is fastest_growth's: same winner, but the
    # huge repo is still in the table. That is the documented difference.
    wide = trends.get_trending(db, window=7, sort="breakout", min_stars=0, today=TODAY)
    assert [r.repo.id for r in wide] == [small.id, huge.id]


def test_max_stars_ceiling_is_a_candidate_filter(db):
    big = make_repo(430, "acme/big", stars=10_000)
    small = make_repo(431, "acme/small", stars=100)
    for repo in (big, small):
        db.upsert_repo(repo)
    seed_week(db, big.id, 100)  # +700: far more than the small repo's +70

    rows = trends.get_trending(db, max_stars=500, min_stars=0, today=TODAY)

    assert {r.repo.full_name for r in rows} == {"acme/small"}
    with pytest.raises(ValueError):
        trends.get_trending(db, min_stars=0, max_stars=-1, today=TODAY)


def test_get_trending_cooling_ranks_reversed_momentum_first(db):
    cooled = make_repo(440, "acme/cooled", stars=2000)
    steady = make_repo(441, "acme/steady", stars=2000)
    for repo in (cooled, steady):
        db.upsert_repo(repo)
    # +40/day in the first half of the window, -10/day since it peaked.
    seed_daily(db, cooled.id, {offset: 40 for offset in (3, 4, 5, 6)})
    seed_daily(db, cooled.id, {offset: -10 for offset in (0, 1, 2)})
    seed_week(db, steady.id, 10)

    rows = trends.get_trending(db, window=7, sort="cooling", min_stars=0, today=TODAY)

    assert [r.repo.id for r in rows] == [cooled.id, steady.id]
    assert rows[0].cooling_for(7) == pytest.approx(50.0)
    # A repo that never turned negative is merely calm, so it has no cooling.
    assert rows[1].cooling_for(7) is None


def test_cooling_never_launders_a_partial_window(db):
    spiky = make_repo(450, "acme/two-day-spike", stars=2000)
    cooled = make_repo(451, "acme/cooled", stars=2000)
    for repo in (spiky, cooled):
        db.upsert_repo(repo)
    # Two stored days, both inside the 2-day tolerance: the bigger apparent
    # reversal, but not a full window's worth of shape.
    seed_daily(db, spiky.id, {2: -400, 3: 40})
    seed_daily(db, cooled.id, {offset: 40 for offset in (3, 4, 5, 6)})
    seed_daily(db, cooled.id, {offset: -10 for offset in (0, 1, 2)})

    rows = trends.get_trending(db, window=7, sort="cooling", min_stars=0, today=TODAY)

    assert [r.repo.id for r in rows] == [cooled.id, spiky.id]
    assert rows[1].cooling_for(7) is None
    assert rows[1].gain(7) == -360


def test_cooling_for_needs_a_peak_a_reversal_and_a_full_window():
    def row(daily: dict[int, int], *, complete: bool = True) -> trends.TrendRow:
        return TrendRow(
            repo=Repo(1, "acme/shape", "https://github.com/acme/shape", stars=5000),
            gains={1: 0, 7: 0, 30: 0, 90: 0, 365: 0},
            relative_growth=None,
            acceleration=None,
            is_new=False,
            has_data={1: True, 7: True, 30: True, 90: True, 365: True}
            if complete
            else {1: False, 7: False, 30: False, 90: False, 365: False},
            daily_gains=daily,
        )

    reversed_momentum = {3: 40, 4: 40, 5: 40, 6: 40, 2: -10, 1: -10, 0: -10}
    assert row(reversed_momentum).cooling_for(7) == pytest.approx(50.0)
    assert row(reversed_momentum).cooling_for(1) is None  # a single day has no shape
    # No daily rows at all: nothing to measure, so no number.
    assert row({}).cooling_for(7) is None
    # Still rising, never rose, or flat: cooling is not "low gain".
    assert row({offset: 10 for offset in range(7)}).cooling_for(7) is None
    assert row({offset: -10 for offset in range(7)}).cooling_for(7) is None
    assert row({offset: 0 for offset in range(7)}).cooling_for(7) is None
    # A missing day is a zero-gain day, exactly as star_series treats it.
    assert row({3: 40, 4: 40, 5: 40, 6: 40, 2: -10, 1: -10, 0: -10}).cooling_for(
        7
    ) == pytest.approx(50.0)
    # A partial window never produces a plausible-looking number.
    assert row({2: -400, 3: 40}, complete=False).cooling_for(7) is None


# 7.4 percentile: a row's position inside its own language for the applied sort.
def test_language_percentile_ranks_inside_the_language(db):
    python_top = make_repo(460, "acme/py-top", stars=1000, language="Python")
    python_second = make_repo(461, "acme/py-second", stars=1000, language="Python")
    only_rust = make_repo(462, "acme/rust-only", stars=1000, language="Rust")
    unlabelled = make_repo(463, "acme/unlabelled", stars=1000, language=None)
    for repo in (python_top, python_second, only_rust, unlabelled):
        db.upsert_repo(repo)
    seed_week(db, python_top.id, 20)  # +140
    seed_week(db, python_second.id, 10)  # +70
    seed_week(db, unlabelled.id, 1)  # +7

    rows = trends.get_trending(
        db, window=7, sort="most_gained", min_stars=0, today=TODAY
    )
    by_name = {r.repo.full_name: r for r in rows}

    assert by_name["acme/py-top"].language_percentile == 100.0
    assert by_name["acme/py-second"].language_percentile == 0.0
    # A language of one repo is its own top repo, not an error.
    assert by_name["acme/rust-only"].language_percentile == 100.0
    assert by_name["acme/unlabelled"].language_percentile == 100.0

    # Computed over the whole ranked pool, so a smaller page keeps the number.
    capped = trends.get_trending(db, window=7, limit=1, min_stars=0, today=TODAY)
    assert [r.repo.full_name for r in capped] == ["acme/py-top"]
    assert capped[0].language_percentile == 100.0


# ------------------------------------------------- Phase 14: new view engines
def test_language_matrix_pivots_one_bulk_read_per_language(db):
    python = make_repo(470, "acme/py", stars=100, language="Python")
    gopher = make_repo(471, "acme/go", stars=100, language="Go")
    for repo in (python, gopher):
        db.upsert_repo(repo)
    seed_daily(db, python.id, {0: 12})
    seed_daily(db, python.id, {offset: 2 for offset in range(1, 7)})
    original = db.bulk_trend_windows
    calls: list[list[int]] = []

    def counted(repo_ids, *args, **kwargs):
        calls.append(list(repo_ids))
        return original(repo_ids, *args, **kwargs)

    db.bulk_trend_windows = counted
    try:
        matrix = trends.language_matrix(
            db, periods=(1, 7), top=1, min_stars=0, today=TODAY
        )
    finally:
        db.bulk_trend_windows = original

    # One pool, one bulk read, then in-memory slicing per (language, period).
    assert len(calls) == 1
    assert [row["language"] for row in matrix] == ["Go", "Python"]  # alphabetical tie
    assert [cell["days"] for cell in matrix[1]["cells"]] == [1, 7]
    today_cell, week_cell = matrix[1]["cells"]
    assert [(rank, row.repo.full_name) for rank, row in today_cell["entries"]] == [
        (1, "acme/py")
    ]
    assert [(rank, row.repo.full_name) for rank, row in week_cell["entries"]] == [
        (1, "acme/py")
    ]
    assert week_cell["entries"][0][1].gain(7) == 24


def test_language_matrix_reuses_the_leaderboards_ranking(db):
    python = make_repo(480, "acme/py", stars=100, language="Python")
    for repo in (python,):
        db.upsert_repo(repo)
    seed_week(db, python.id, 5)

    matrix = trends.language_matrix(db, periods=(7,), top=3, min_stars=0, today=TODAY)
    boards = trends.leaderboards(
        db, periods=(7,), category="language", top=3, min_stars=0, today=TODAY
    )

    # The same rows in the same order as the Boards page, so the two views
    # cannot disagree about who the top mover is.
    assert [(row["language"], row["pool"]) for row in matrix] == [
        (board["category"], board["pool"]) for board in boards
    ]
    assert [
        [(rank, row.repo.full_name) for rank, row in cell["entries"]]
        for row in matrix
        for cell in row["cells"]
    ] == [
        [(rank, row.repo.full_name) for rank, row in board["entries"]]
        for board in boards
    ]


def test_compare_window_ranks_both_sides_from_one_pass(db):
    gainer = make_repo(490, "acme/gainer", stars=1000)
    loser = make_repo(491, "acme/loser", stars=1000)
    for repo in (gainer, loser):
        db.upsert_repo(repo)
    seed_week(db, gainer.id, 30)  # +210
    seed_daily(db, loser.id, {offset: -20 for offset in range(7)})  # -140
    original = db.bulk_trend_windows
    calls: list[list[int]] = []

    def counted(repo_ids, *args, **kwargs):
        calls.append(list(repo_ids))
        return original(repo_ids, *args, **kwargs)

    db.bulk_trend_windows = counted
    try:
        sides = trends.compare_window(db, window=7, top=5, min_stars=0, today=TODAY)
    finally:
        db.bulk_trend_windows = original

    assert len(calls) == 1
    assert set(sides) == {"gainers", "decliners"}
    assert [r.repo.full_name for r in sides["gainers"]] == ["acme/gainer"]
    assert [r.repo.full_name for r in sides["decliners"]] == ["acme/loser"]


def test_compare_window_does_not_apply_min_gain_to_the_decliners(db):
    loser = make_repo(495, "acme/loser", stars=1000)
    db.upsert_repo(loser)
    seed_daily(db, loser.id, {offset: -20 for offset in range(7)})

    sides = trends.compare_window(db, window=7, top=5, min_stars=0, today=TODAY)

    assert sides["gainers"] == []
    assert [r.repo.full_name for r in sides["decliners"]] == ["acme/loser"]


def test_new_repos_lists_repos_created_inside_the_window_by_stars(db):
    fresh = make_repo(
        500,
        "acme/fresh",
        stars=50,
        created_at=(TODAY - timedelta(days=3)).isoformat() + "T00:00:00Z",
    )
    fresher = make_repo(
        501,
        "acme/fresher",
        stars=900,
        created_at=(TODAY - timedelta(days=1)).isoformat() + "T00:00:00Z",
    )
    old = make_repo(
        502,
        "acme/old",
        stars=5000,
        created_at=(TODAY - timedelta(days=400)).isoformat() + "T00:00:00Z",
    )
    undated = make_repo(503, "acme/undated", stars=7000, created_at=None)
    for repo in (fresh, fresher, old, undated):
        db.upsert_repo(repo)

    rows = trends.new_repos(db, window=30, limit=10, min_stars=0, today=TODAY)

    # Ranked by stars, and a repo GitHub never dated is not guessed into the
    # window: it is simply absent.
    assert [repo.full_name for repo in rows] == ["acme/fresher", "acme/fresh"]

    with pytest.raises(ValueError):
        trends.new_repos(db, window=0, today=TODAY)


# ------------------------------------------------- Phase 19: watchlist digest
def _watched(db, repo_id, name, *, stars=100):
    repo = make_repo(repo_id, name, stars=stars)
    db.upsert_repo(repo)
    db.add_watch(repo_id)
    return repo


def test_watchlist_digest_windows_from_daily_history(db):
    from github_tool.models import utc_today

    today = utc_today()
    _watched(db, 1, "acme/watched")
    db.save_star_days(1, [StarDay(today - timedelta(days=o), 5) for o in range(7)])

    rows = trends.watchlist_digest(db, today=today)
    assert len(rows) == 1
    row = rows[0]
    assert row["full_name"] == "acme/watched"
    assert row["gain_1d"] == 5 and row["complete_1d"] is True
    assert row["gain_7d"] == 35 and row["complete_7d"] is True
    # Only seven days of history: the 30-day figure is the observed change,
    # flagged instead of laundered into a complete window.
    assert row["gain_30d"] == 35 and row["complete_30d"] is False
    assert row["stale"] is True


def test_watchlist_digest_snapshots_bracket_the_window(db):
    from github_tool.models import utc_today

    today = utc_today()
    _watched(db, 1, "acme/snapshots", stars=160)
    db.save_snapshot(1, 100, 0, today - timedelta(days=31))
    db.save_snapshot(1, 120, 0, today - timedelta(days=8))
    db.save_snapshot(1, 160, 0, today)

    rows = trends.watchlist_digest(db, today=today)
    row = rows[0]
    # No daily rows at all: every gain is a snapshot difference, complete
    # when a stored snapshot sits within two days of both ends.
    assert row["gain_7d"] == 40 and row["complete_7d"] is True
    assert row["gain_30d"] == 60 and row["complete_30d"] is True
    # The last day has no snapshot closer than today-8, so it stays honest.
    assert row["gain_1d"] == 40 and row["complete_1d"] is False
    assert row["stale"] is True


def test_watchlist_digest_baseline_reports_only_new_gains(db):
    from github_tool.models import utc_today

    today = utc_today()
    _watched(db, 1, "acme/watched")
    db.save_star_days(1, [StarDay(today - timedelta(days=o), 5) for o in range(30)])

    # First digest: ordinary full windows.
    rows = trends.watchlist_digest(db, today=today)
    assert rows[0]["gain_7d"] == 35

    # Consecutive digests report only the gains since the baseline (today-3):
    # 7d and 30d clamp to the same three days, so all report +15.
    rows = trends.watchlist_digest(db, baseline=today - timedelta(days=3), today=today)
    assert rows[0]["gain_1d"] == 5
    assert rows[0]["gain_7d"] == 15 and rows[0]["complete_7d"] is True
    assert rows[0]["gain_30d"] == 15 and rows[0]["complete_30d"] is True


def test_watchlist_digest_same_day_rerun_reports_zero_complete(db):
    """A digest re-run the same day honestly reports +0, not a stale flag."""
    from github_tool.models import utc_today

    today = utc_today()
    _watched(db, 1, "acme/watched")
    db.save_star_days(1, [StarDay(today - timedelta(days=o), 5) for o in range(7)])
    trends.watchlist_digest(db, today=today)
    rows = trends.watchlist_digest(db, baseline=today, today=today)
    assert rows[0]["gain_7d"] == 0 and rows[0]["complete_7d"] is True
    assert rows[0]["stale"] is False


def test_watchlist_digest_new_repo_is_exempt_like_the_trend_windows(db, make_repo):
    """A repo created inside a window cannot have missing earlier data.

    The same exemption ``_windows_from_rows`` grants the trend windows —
    ``created >= since`` means the stored history covers the repo's whole
    lifetime — so a two-day-old repo is not flagged stale for a 30-day
    window it has not lived long enough to miss.
    """
    from github_tool.models import utc_today

    today = utc_today()
    repo = make_repo(
        1, "acme/newborn", stars=40, created_at=today.isoformat() + "T00:00:00Z"
    )
    db.upsert_repo(repo)
    db.add_watch(1)
    db.save_snapshot(1, 40, 0, today)

    rows = trends.watchlist_digest(db, today=today)

    row = rows[0]
    assert row["complete_30d"] is True and row["stale"] is False
    assert row["complete_1d"] is True and row["complete_7d"] is True


def test_watchlist_digest_exemption_boundary_created_on_window_start(db, make_repo):
    """The digest's exemption is one day looser than the trend windows at the
    exact boundary, and that is deliberate.

    The digest window is ``(since, today]`` while ``_windows_from_rows`` uses
    ``[start, today]`` with ``start = since + 1`` — the same day set — but the
    exemption thresholds differ: a repo created exactly ``since`` has nothing
    missing from the digest's covered days, so it reads complete there even
    though ``_windows_from_rows`` (whose ``start`` is one day later) would
    call its trend window incomplete.
    """
    from github_tool.models import utc_today

    today = utc_today()
    since = today - timedelta(days=30)
    repo = make_repo(
        1, "acme/boundary", stars=90, created_at=since.isoformat() + "T00:00:00Z"
    )
    db.upsert_repo(repo)
    db.add_watch(1)
    db.save_snapshot(1, 50, 0, since)
    db.save_snapshot(1, 90, 0, today)

    row = trends.watchlist_digest(db, today=today)[0]
    # The digest window is (since, today]: nothing earlier can be missing,
    # so the created == since boundary reads complete — the same day span
    # _windows_from_rows covers as [since+1, today], but its created >= start
    # threshold would refuse. The shorter windows stay honestly incomplete
    # here: the two stored snapshots do not bracket them.
    assert row["gain_30d"] == 40 and row["complete_30d"] is True


def test_watchlist_digest_lagging_repo_is_flagged_never_zeroed(db):
    """A repo whose snapshots and daily rows both lag is stale, not zero."""
    from github_tool.models import utc_today

    today = utc_today()
    _watched(db, 1, "acme/lagging")
    # Data stops five days ago: nothing covers the last day.
    db.save_star_days(1, [StarDay(today - timedelta(days=o), 5) for o in range(2, 9)])

    rows = trends.watchlist_digest(db, today=today)
    row = rows[0]
    # The last day has no stored row: that window is the honest observed
    # zero, flagged — never a complete-looking 0.
    assert row["gain_1d"] == 0 and row["complete_1d"] is False
    # The 7-day window's stored days reach within two days of both ends, so
    # its gain is the observed change across the days actually stored (25).
    assert row["gain_7d"] == 25 and row["complete_7d"] is True
    assert row["stale"] is True


def test_watchlist_digest_accepts_injected_series(db):
    from github_tool.models import utc_today

    today = utc_today()
    _watched(db, 1, "acme/injected")
    daily = [(today - timedelta(days=o), 2) for o in range(7)]
    rows = trends.watchlist_digest(
        db,
        today=today,
        series_by_id={1: (daily, [(today - timedelta(days=30), 86), (today, 100)])},
    )
    row = rows[0]
    assert row["gain_7d"] == 14 and row["complete_7d"] is True
    assert row["gain_30d"] == 14 and row["complete_30d"] is True


def test_watchlist_digest_orders_by_weekly_gain_and_handles_empty(db):
    from github_tool.models import utc_today

    today = utc_today()
    assert trends.watchlist_digest(db, today=today) == []
    _watched(db, 1, "acme/slow")
    _watched(db, 2, "acme/fast")
    db.save_star_days(1, [StarDay(today - timedelta(days=o), 1) for o in range(7)])
    db.save_star_days(2, [StarDay(today - timedelta(days=o), 9) for o in range(7)])

    rows = trends.watchlist_digest(db, today=today)
    assert [row["full_name"] for row in rows] == ["acme/fast", "acme/slow"]
