"""Tests for the Hugging Face rankings engine (Phase 16, subtask 9.4)."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from github_tool.hf_rankings import (
    BOARD_CATEGORIES,
    HF_WINDOWS,
    HF_COUNTERS,
    SORTS,
    compute_hf_row,
    hf_boards,
    hf_trends,
)
from github_tool.models import HFTrendRow, HFRepo


TODAY = date(2026, 11, 24)


def make_repo(
    repo_id: str, *, kind: str = "model", likes: int = 100, **kwargs
) -> HFRepo:
    defaults = dict(
        author="acme",
        likes=likes,
        downloads=0,
        pipeline_tag="text-generation",
        library_name="transformers",
        tags=["customcode"],
        created_at="2026-01-05T00:00:00Z",
        last_modified="2026-11-20T00:00:00Z",
    )
    defaults.update(kwargs)
    return HFRepo(repo_id=repo_id, kind=kind, **defaults)


def seed(
    db, repo: HFRepo, series: dict[str, dict[int, int]] | None = None, *, keyword=None
):
    """Store a repo plus per-counter *daily gains*, as the cumulative values the
    Hub would report on each day.

    ``series`` is keyed by counter then days-ago (0 is today) and holds that
    day's gain, which is the everyday mental model — the same one ``star_daily``
    uses. Each stored value is the counter the Hub would have shown that day:
    today's value minus the gains that happened since.

    Note the +1: ``hf_daily`` stores cumulative values, so a *complete* N-day
    window needs a stored baseline from N days ago as well as the N days
    themselves. Seed ``range(days + 1)`` for a full window.
    """
    db.upsert_hf_repo(repo, keyword=keyword)
    for counter, gains in (series or {}).items():
        base = repo.likes if counter == "likes" else repo.downloads
        for offset in range(max(gains) + 1 if gains else 0):
            before = sum(gains.get(day, 0) for day in range(offset))
            db.save_hf_daily(
                repo.repo_id,
                repo.kind,
                counter,
                TODAY - timedelta(days=offset),
                base - before,
            )


def daily(gain: int, days: int) -> dict[int, int]:
    """A ``daily``-gain-per-day series long enough to bracket a ``days`` window."""
    return {offset: gain for offset in range(days + 1)}


# ------------------------------------------------------------------- validation
def test_enum_parameters_are_refused_with_the_valid_lists(db):
    seed(db, make_repo("acme/a"))
    with pytest.raises(ValueError) as window:
        hf_trends(db, window=3, today=TODAY)
    assert str(HF_WINDOWS) in str(window.value)
    with pytest.raises(ValueError) as sort:
        hf_trends(db, sort="stars", today=TODAY)
    assert "most_gained" in str(sort.value)
    with pytest.raises(ValueError) as gain:
        hf_trends(db, min_gain=-1, today=TODAY)
    assert "non-negative" in str(gain.value)
    with pytest.raises(ValueError) as ceiling:
        hf_trends(db, max_value=-5, today=TODAY)
    assert "non-negative" in str(ceiling.value)


def test_a_counter_a_kind_does_not_have_is_refused(db):
    """Spaces report likes only: a downloads ranking over them is a fabricated 0."""
    seed(db, make_repo("acme/space", kind="space", sdk="gradio", pipeline_tag=None))
    with pytest.raises(ValueError) as excinfo:
        hf_trends(db, counter="downloads", kind="space", today=TODAY)
    assert "likes" in str(excinfo.value)
    assert "downloads" in str(excinfo.value)
    # The valid counters for a model still include it.
    assert hf_trends(db, counter="downloads", kind="model", today=TODAY) == []


def test_an_unknown_kind_is_refused(db):
    with pytest.raises(ValueError) as excinfo:
        hf_trends(db, kind="lora", today=TODAY)
    assert "model" in str(excinfo.value) and "space" in str(excinfo.value)


# ------------------------------------------------------ the window/incomplete rule
def test_a_partial_window_never_shows_a_plausible_gain(db):
    """Mirror of test_partial_daily_data_is_not_a_complete_window for stars."""
    complete = make_repo("acme/complete", likes=1000)
    partial = make_repo("acme/partial", likes=900)
    # Ten likes a day for eight days: a completely bracketed 7-day window of 70.
    seed(db, complete, {"likes": daily(10, 7)})
    # Three stored days only — no baseline from a week ago exists at all.
    seed(db, partial, {"likes": {0: 20, 1: 20, 2: 20}})

    rows = hf_trends(db, counter="likes", window=7, today=TODAY, limit=10)
    assert [r.repo.repo_id for r in rows] == ["acme/complete", "acme/partial"]
    assert rows[0].gain("likes", 7) == 70
    assert rows[0].is_complete("likes", 7) is True
    # The partial row reports the change across the days it actually has (40
    # across two day-steps), never a seven-day number.
    assert rows[1].gain("likes", 7) == 40
    assert rows[1].is_complete("likes", 7) is False


def test_an_incomplete_window_sorts_below_a_complete_one(db):
    """The incomplete-data-last invariant, the same one /trends pins."""
    weak = make_repo("acme/weak", likes=100)
    strong = make_repo("acme/strong", likes=100)
    seed(db, strong, {"likes": daily(5, 7)})
    seed(db, weak, {"likes": {0: 50, 1: 50}})

    rows = hf_trends(db, counter="likes", window=7, today=TODAY, limit=10)
    # most_gained ranks by the observed gain, so the partial row (100) leads while
    # its window is flagged incomplete: the flag, not the order, is the honesty.
    assert [r.repo.repo_id for r in rows] == ["acme/weak", "acme/strong"]
    assert rows[0].is_complete("likes", 7) is False
    assert rows[1].is_complete("likes", 7) is True
    # complete=1 keeps the covered window and drops the other, in the same order.
    only = hf_trends(db, counter="likes", window=7, complete_only=True, today=TODAY)
    assert [r.repo.repo_id for r in only] == ["acme/strong"]


def test_complete_only_drops_the_partial_rows_without_reordering(db):
    strong = make_repo("acme/strong", likes=100)
    partial = make_repo("acme/partial", likes=90)
    seed(db, strong, {"likes": daily(5, 7)})
    seed(db, partial, {"likes": {0: 40, 1: 40}})

    rows = hf_trends(db, counter="likes", window=7, complete_only=True, today=TODAY)
    assert [r.repo.repo_id for r in rows] == ["acme/strong"]


def test_a_repo_created_inside_the_window_is_complete(db):
    baby = make_repo("acme/baby", created_at=TODAY.isoformat() + "T00:00:00Z")
    seed(db, baby, {"likes": {0: 8, 1: 4}})
    rows = hf_trends(db, counter="likes", window=7, today=TODAY)
    assert rows[0].gain("likes", 7) == 8
    assert rows[0].is_complete("likes", 7) is True


def test_a_repo_with_no_stored_days_has_no_gain(db):
    seed(db, make_repo("acme/lonely", likes=500))
    rows = hf_trends(db, counter="likes", window=7, today=TODAY)
    assert rows[0].gain("likes", 7) == 0
    assert rows[0].is_complete("likes", 7) is False


def test_each_counter_is_its_own_series(db):
    """A repo can have complete like history and no download history at all."""
    repo = make_repo("acme/mixed", likes=200)
    seed(db, repo, {"likes": daily(5, 7)})
    row = compute_hf_row(db, repo, counter="likes", today=TODAY)
    assert row.is_complete("likes", 7) is True
    assert row.is_complete("downloads", 7) is False
    assert row.gain("downloads", 7) == 0
    assert row.velocity_for("downloads", 7) is None


# ------------------------------------------------------------------- rates/sorts
def test_velocity_is_a_per_day_rate_over_a_complete_window(db):
    repo = make_repo("acme/rate")
    seed(db, repo, {"likes": daily(7, 7)})
    rows = hf_trends(db, counter="likes", window=7, today=TODAY)
    assert rows[0].velocity_for("likes", 7) == 7.0
    # 30 days of history but only 7 stored: the 30-day rate refuses to guess.
    assert rows[0].velocity_for("likes", 30) is None


def test_the_decaying_sort_only_ranks_real_losses(db):
    """The Hub reports removals as a counter that goes down, so a loss is real."""
    loser = make_repo("acme/loser")
    flat = make_repo("acme/flat")
    winner = make_repo("acme/winner")
    seed(db, loser, {"likes": daily(-5, 7)})
    seed(db, flat, {"likes": daily(0, 7)})
    seed(db, winner, {"likes": daily(3, 7)})

    rows = hf_trends(db, counter="likes", window=7, sort="decaying", today=TODAY)
    assert [r.repo.repo_id for r in rows] == ["acme/loser"]
    assert rows[0].gain("likes", 7) == -35
    # The default min_gain floor of 0 is exempt for the momentum ranking.
    assert hf_trends(db, counter="likes", window=7, sort="decaying", today=TODAY)
    assert hf_trends(
        db, counter="likes", window=7, sort="decaying", min_gain=0, today=TODAY
    )


def test_breakout_ranks_relative_growth_below_a_ceiling(db):
    small = make_repo("acme/small", likes=400)
    large = make_repo("acme/large", likes=60_000)
    # +90 over the week: ~29% for the 400-like repo, 0.15% for the 60,000 one.
    seed(db, small, {"likes": daily(90, 7)})
    seed(db, large, {"likes": daily(90, 7)})

    rows = hf_trends(
        db, counter="likes", window=7, sort="breakout", max_value=5_000, today=TODAY
    )
    assert [r.repo.repo_id for r in rows] == ["acme/small"]
    # Both grow by the same 630 likes, so the smaller repo's relative growth is
    # what ranks it first; without the ceiling both are in the same ranking.
    both = hf_trends(db, counter="likes", window=7, sort="breakout", today=TODAY)
    assert [r.repo.repo_id for r in both] == ["acme/small", "acme/large"]


def test_new_rising_and_hot_new_only_rank_new_repos(db):
    old = make_repo("acme/old", likes=1000)
    new = make_repo("acme/new", likes=10, created_at="2026-11-10T00:00:00Z")
    seed(db, old, {"likes": daily(5, 7)})
    seed(db, new, {"likes": daily(5, 7)})

    for sort in ("new_rising", "hot_new"):
        rows = hf_trends(db, counter="likes", window=7, sort=sort, today=TODAY)
        assert [r.repo.repo_id for r in rows] == ["acme/new"]


def test_the_value_sort_ranks_the_current_counter(db):
    seed(db, make_repo("acme/a", likes=10))
    seed(db, make_repo("acme/b", likes=900))
    rows = hf_trends(db, counter="likes", sort="value", today=TODAY)
    assert [r.repo.repo_id for r in rows] == ["acme/b", "acme/a"]


def test_the_updated_sort_ranks_by_last_modified(db):
    seed(db, make_repo("acme/a", likes=10, last_modified="2026-11-01T00:00:00Z"))
    seed(db, make_repo("acme/b", likes=10, last_modified="2026-11-20T00:00:00Z"))
    rows = hf_trends(db, counter="likes", sort="updated", today=TODAY)
    assert [r.repo.repo_id for r in rows] == ["acme/b", "acme/a"]


def test_acceleration_needs_a_longer_complete_window(db):
    repo = make_repo("acme/acc")
    seed(db, repo, {"likes": daily(10, 30)})
    row = compute_hf_row(db, repo, counter="likes", today=TODAY)
    assert row.acceleration_for("likes", 7) == 1.0
    # 90 days have no longer baseline, so there is no acceleration to report.
    assert row.acceleration_for("likes", 90) is None


def test_min_gain_filters_after_ranking(db):
    seed(db, make_repo("acme/big", likes=100), {"likes": daily(10, 7)})
    seed(db, make_repo("acme/small", likes=100), {"likes": daily(1, 7)})
    rows = hf_trends(db, counter="likes", window=7, min_gain=20, today=TODAY)
    assert [r.repo.repo_id for r in rows] == ["acme/big"]


def test_limit_caps_after_ranking_not_the_pool(db):
    for index in range(5):
        seed(
            db,
            make_repo(f"acme/r{index}", likes=100 - index),
            {"likes": daily(10, 7)},
        )
    rows = hf_trends(db, counter="likes", window=7, limit=2, today=TODAY)
    assert len(rows) == 2
    assert rows[0].repo.likes == 100


# ----------------------------------------------------------------------- boards
def test_boards_group_by_pipeline_tag_and_rank_per_period(db):
    seed(
        db,
        make_repo("acme/tg", likes=160, pipeline_tag="text-generation"),
        {"likes": daily(10, 7)},
    )
    seed(
        db,
        make_repo("acme/cls", likes=85, pipeline_tag="text-classification"),
        {"likes": daily(5, 7)},
    )

    boards = hf_boards(
        db, counter="likes", periods=(7,), category="pipeline_tag", top=1, today=TODAY
    )
    # Equal pools, so the boards come back ordered by name.
    assert [board["category"] for board in boards] == [
        "text-classification",
        "text-generation",
    ]
    tg = boards[1]
    assert tg["pool"] == 1
    assert tg["entries"][0][1].repo.repo_id == "acme/tg"
    # The 7-day gain of 70 likes is the same window the ranking used.
    assert tg["entries"][0][1].gain("likes", 7) == 70


def test_boards_group_by_library_sdk_and_kind(db):
    db.upsert_hf_repo(make_repo("acme/m", library_name="peft"))
    db.upsert_hf_repo(
        make_repo("acme/d", kind="dataset", pipeline_tag=None, library_name="datasets")
    )
    db.upsert_hf_repo(
        make_repo("acme/s", kind="space", sdk="gradio", pipeline_tag=None)
    )

    assert [
        b["category"]
        for b in hf_boards(db, periods=(1,), category="library", today=TODAY)
    ] == [
        "datasets",
        "peft",
        "transformers",
    ]
    assert [
        b["category"] for b in hf_boards(db, periods=(1,), category="sdk", today=TODAY)
    ] == [
        "(none)",
        "gradio",
    ]
    # Boards are ordered by pool then name, so an unlabelled repo is still a
    # position rather than a dropped row.
    assert [
        b["category"] for b in hf_boards(db, periods=(1,), category="kind", today=TODAY)
    ] == [
        "dataset",
        "model",
        "space",
    ]
    assert BOARD_CATEGORIES == ("pipeline_tag", "library", "sdk", "kind")


def test_boards_refuse_an_unknown_category_or_period(db):
    db.upsert_hf_repo(make_repo("acme/a"))
    with pytest.raises(ValueError) as category:
        hf_boards(db, category="language", today=TODAY)
    assert "pipeline_tag" in str(category.value)
    with pytest.raises(ValueError) as period:
        hf_boards(db, periods=(3,), today=TODAY)
    assert "30" in str(period.value)
    with pytest.raises(ValueError) as empty:
        hf_boards(db, periods=(), today=TODAY)
    assert "at least one" in str(empty.value)
    with pytest.raises(ValueError) as top:
        hf_boards(db, top=0, today=TODAY)
    assert "at least 1" in str(top.value)


def test_boards_cap_entries_after_ranking(db):
    for index in range(3):
        seed(
            db,
            make_repo(f"acme/b{index}", pipeline_tag="text-generation"),
            {"likes": daily(10 * (index + 1), 7)},
        )
    boards = hf_boards(
        db, counter="likes", periods=(7,), category="pipeline_tag", top=2, today=TODAY
    )
    assert len(boards) == 1
    assert len(boards[0]["entries"]) == 2
    assert boards[0]["pool"] == 3
    # Ranked by 7-day gain, not by the pool's like counts.
    assert [row.repo.repo_id for _rank, row in boards[0]["entries"]] == [
        "acme/b2",
        "acme/b1",
    ]


def test_boards_honour_min_gain(db):
    seed(db, make_repo("acme/flat"), {"likes": daily(0, 7)})
    boards = hf_boards(
        db, counter="likes", periods=(7,), category="pipeline_tag", top=5, today=TODAY
    )
    assert boards[0]["entries"]
    empty = hf_boards(
        db,
        counter="likes",
        periods=(7,),
        category="pipeline_tag",
        top=5,
        min_gain=1,
        today=TODAY,
    )
    assert empty[0]["entries"] == []


# --------------------------------------------------------------- one DB pass
def test_a_trend_request_reads_hf_daily_once(db, monkeypatch):
    """The one-pass-per-request rule, mirroring test_get_trending_does_not_open_a
    connection_per_repo."""
    seed(db, make_repo("acme/a"))
    seed(db, make_repo("acme/b"))
    calls = {"n": 0}
    original = db.bulk_hf_windows

    def counting(*args, **kwargs):
        calls["n"] += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(db, "bulk_hf_windows", counting)
    hf_trends(db, counter="likes", window=7, today=TODAY, limit=10)
    assert calls["n"] == 1


def test_every_sort_and_counter_is_offered_by_the_engine(db):
    assert set(SORTS) >= {
        "most_gained",
        "decaying",
        "breakout",
        "fastest_growth",
        "accelerating",
        "new_rising",
        "hot_new",
        "value",
        "updated",
    }
    assert set(HF_COUNTERS) == {"likes", "downloads", "trending_score"}
    assert HF_WINDOWS == (1, 7, 30, 90, 365)
    for sort in SORTS:
        assert hf_trends(db, sort=sort, today=TODAY) == []


def test_a_hand_built_row_reports_its_own_completeness():
    row = HFTrendRow(
        repo=make_repo("acme/hand", likes=100),
        gains={"likes": {7: 30}},
        complete={"likes": {7: True}},
    )
    assert row.is_complete("likes", 7) is True
    assert row.is_complete("likes", 30) is False
    assert row.gain("likes", 30) == 0
    assert row.value("likes") == 100
    assert row.velocity_for("likes", 7) == 4.29
    assert row.velocity_for("likes", 30) is None
