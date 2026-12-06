"""Rising-application trend charts (Phase 23).

"Applications" are Hugging Face Spaces; the category is the Space's ``sdk``;
the rise is the counter's relative delta over the window with the absolute
delta as tiebreaker. The honesty rules under test:

- a rise needs at least two observed days, so a one-day history is an
  empty-but-valid result whose ``available_days`` says exactly what exists;
- a partial window keeps its observed rise, labelled partial, never laundered;
  partial rows rank after complete ones (the Phase 16 invariant);
- a malformed enum param is refused with the valid list, the same sentence on
  the page and on ``series.json``;
- the page and the JSON endpoint rank the same rows in the same order;
- the rendered views go through the Phase 22 view cache and a new ``hf_daily``
  write invalidates them via the data-version fingerprint.

Seeded series are cumulative values ``base + per_day * (days - 1 - offset)``,
so the 7-day window (today .. today-6, baseline = the stored day at or before
today-7) reads: baseline ``base + 2 * per_day``, latest ``base + 9 * per_day``,
gain ``7 * per_day``, relative ``7 * per_day / (base + 2 * per_day)``.
"""

from __future__ import annotations

from datetime import date, timedelta
import html
import json
import re
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from github_tool.hf_rankings import (
    APP_BUCKETS,
    bucket_key,
    bucketize,
    cap_per_category,
    parse_app_filters,
    rising_apps,
)
from github_tool.models import HFDay, HFRepo, utc_today
from github_tool.viewcache import prewarm_urls
from github_tool.web.app import create_app


def _space(
    repo_id: str,
    *,
    sdk: str | None = "gradio",
    likes: int = 10,
) -> HFRepo:
    author, _, _name = repo_id.partition("/")
    return HFRepo(repo_id=repo_id, kind="space", author=author, sdk=sdk, likes=likes)


def _seed(
    db,
    today: date,
    spaces: tuple[tuple[str, str, int, int, int], ...],
) -> None:
    """(repo_id, sdk, baseline value, per-day rise, stored days) spaces."""
    for repo_id, sdk, base, per_day, days in spaces:
        db.upsert_hf_repo(_space(repo_id, sdk=sdk, likes=base))
        for offset in range(days):
            db.save_hf_daily(
                repo_id,
                "space",
                "likes",
                today - timedelta(days=offset),
                base + per_day * (days - 1 - offset),
            )


SPACES: tuple[tuple[str, str, int, int, int], ...] = (
    ("a/rocket", "gradio", 10, 5, 10),
    ("b/pilot", "gradio", 100, 2, 10),
    ("c/docker-app", "docker", 20, 3, 10),
    ("d/flat", "docker", 50, 0, 10),
)


@pytest.fixture
def seeded(db, today):
    """Four Spaces across two SDKs, ten days of history each, anchored to the
    suite's fixed ``today``.

    Over the 7-day window: ``a/rocket`` 20 → 55 (+35, 175%), ``c/docker-app``
    26 → 47 (+21, ~80.8%), ``b/pilot`` 104 → 118 (+14, ~13.5%), ``d/flat`` +0
    and therefore never ranked.
    """
    _seed(db, today, SPACES)
    return db


@pytest.fixture
def web_seeded(db):
    """The same shape anchored to the real today the web routes read."""
    _seed(db, utc_today(), SPACES)
    return db


# --------------------------------------------------------------- bucket math


def test_bucketize_daily_keeps_every_observation():
    series = [HFDay(date(2026, 11, 23 + i), 10 + i) for i in range(3)]
    assert bucketize(series, "daily") == [
        ("2026-11-23", 10),
        ("2026-11-24", 11),
        ("2026-11-25", 12),
    ]


def test_bucketize_weekly_aggregates_by_iso_week():
    # 2026-11-23..29 is ISO week 48; 11-30 opens week 49. A cumulative counter
    # aggregates as the last value observed inside the bucket, never a sum.
    series = [HFDay(date(2026, 11, 23 + i), 10 + i) for i in range(8)]
    assert bucketize(series, "weekly") == [
        ("2026-W48", 16),
        ("2026-W49", 17),
    ]
    assert bucket_key(date(2026, 11, 30), "weekly") == "2026-W49"


def test_bucketize_monthly_aggregates_by_calendar_month():
    series = [
        HFDay(date(2026, 10, 31), 5),
        HFDay(date(2026, 11, 1), 7),
        HFDay(date(2026, 11, 9), 9),
    ]
    assert bucketize(series, "monthly") == [("2026-10", 5), ("2026-11", 9)]


def test_bucketize_same_day_resnapshot_takes_the_later_value():
    series = [HFDay(date(2026, 11, 24), 10), HFDay(date(2026, 11, 24), 12)]
    assert bucketize(series, "daily") == [("2026-11-24", 12)]


def test_bucketize_refuses_an_unknown_bucket():
    with pytest.raises(ValueError):
        bucketize([], "yearly")


# ------------------------------------------------------------- growth + caps


def test_rising_ranks_by_relative_growth(seeded, today):
    result = rising_apps(seeded, counter="likes", window_days=7, today=today)

    ids = [row.repo.repo_id for row in result["rows"]]
    assert ids == ["a/rocket", "c/docker-app", "b/pilot"]
    rocket = result["rows"][0]
    assert (rocket.baseline, rocket.latest, rocket.gain, rocket.relative_pct) == (
        20,
        55,
        35,
        175.0,
    )
    assert rocket.complete is True


def test_absolute_gain_breaks_a_relative_tie(db, today):
    # Two apps rise exactly 70% over the 7-day window with different absolute
    # gains (70 vs 14): the bigger delta wins the tiebreak. A third app rises
    # 210% and outranks both on the relative measure.
    _seed(
        db,
        today,
        (
            ("big/app", "gradio", 90, 10, 9),
            ("small/app", "gradio", 18, 2, 9),
            ("faster/app", "docker", 7, 3, 9),
        ),
    )
    result = rising_apps(db, counter="likes", window_days=7, today=today)
    rows = result["rows"]
    assert [row.repo.repo_id for row in rows] == [
        "faster/app",
        "big/app",
        "small/app",
    ]
    assert rows[1].relative_pct == rows[2].relative_pct == 70.0
    assert rows[1].gain == 70 > rows[2].gain == 14


def test_only_positive_deltas_rank(seeded, today):
    result = rising_apps(seeded, counter="likes", window_days=7, today=today)
    ids = [row.repo.repo_id for row in result["rows"]]
    assert "d/flat" not in ids  # zero delta is not a rise
    assert all(row.gain > 0 for row in result["rows"])


def test_cap_per_category_keeps_the_ranking_order(seeded, today):
    uncapped = rising_apps(
        seeded, counter="likes", window_days=7, top=100, today=today
    )["rows"]
    capped = cap_per_category(uncapped, 1)
    # The gradio leader and the docker leader, in the uncapped ranking's order.
    assert [row.repo.repo_id for row in capped] == ["a/rocket", "c/docker-app"]
    assert len({row.category for row in capped}) == len(capped)
    # A cap of three over three-or-fewer categories keeps everything.
    assert cap_per_category(uncapped, 3) == uncapped


def test_cap_runs_in_one_pass_over_one_pool(seeded, today):
    """The cap is grouped ordering over ranked rows, not one query per sdk."""
    with (
        patch.object(seeded, "list_hf_repos", wraps=seeded.list_hf_repos) as pool,
        patch.object(seeded, "bulk_hf_series", wraps=seeded.bulk_hf_series) as series,
    ):
        rising_apps(
            seeded,
            counter="likes",
            window_days=7,
            top=100,
            per_category_cap=1,
            today=today,
        )
        assert pool.call_count == 1
        assert series.call_count == 1


def test_sdk_filter_narrows_the_pool(seeded, today):
    result = rising_apps(
        seeded, counter="likes", window_days=7, sdk="docker", today=today
    )
    assert [row.repo.repo_id for row in result["rows"]] == ["c/docker-app"]


def test_a_model_series_never_ranks_as_an_app(db, today):
    """The same repo_id indexed as model and space: only the Space's series."""
    db.upsert_hf_repo(_space("duo/both", sdk="gradio", likes=10))
    db.upsert_hf_repo(
        HFRepo(repo_id="duo/both", kind="model", author="duo", likes=5_000)
    )
    for offset in range(10):
        db.save_hf_daily(
            "duo/both",
            "model",
            "likes",
            today - timedelta(days=offset),
            5_000 + offset * 100,
        )
        db.save_hf_daily(
            "duo/both", "space", "likes", today - timedelta(days=offset), 10
        )
    result = rising_apps(db, counter="likes", window_days=7, today=today)
    assert result["rows"] == []  # the Space is flat; the model's series is out of scope


# -------------------------------------------------------- honest window work


def test_single_day_history_is_empty_but_valid(db, today):
    _seed(db, today, (("solo/app", "gradio", 5, 1, 1),))
    result = rising_apps(db, counter="likes", window_days=7, today=today)
    assert result["rows"] == []
    assert result["available_days"] == [today]
    assert result["covered_days"] == [today]


def test_no_snapshots_at_all_is_empty_but_valid(db, today):
    db.upsert_hf_repo(_space("x/y", sdk="gradio", likes=5))
    result = rising_apps(db, counter="likes", window_days=7, today=today)
    assert result["rows"] == []
    assert result["available_days"] == []
    assert result["covered_days"] == []


def test_partial_window_ranks_on_the_observed_span(db, today):
    """Eight stored days against a 30-day window: ranked, flagged partial."""
    _seed(db, today, (("late/app", "gradio", 4, 2, 8),))
    result = rising_apps(db, counter="likes", window_days=30, today=today)
    assert [row.repo.repo_id for row in result["rows"]] == ["late/app"]
    row = result["rows"][0]
    assert row.complete is False
    assert row.gain == 14  # measured across the stored days only


def test_partial_rows_rank_after_complete_ones(db, today):
    """The Phase 16 invariant, mirrored: a partial row's rise is measured over
    a shorter span, so it must not outrank a complete rise by rate alone."""
    # slow/complete: 7d rise 102 → 109 (+7, ~6.9%), snapshots cover the window.
    _seed(db, today, (("slow/complete", "gradio", 100, 1, 10),))
    # burst/partial: only two stored days, +30 on a base of 4 (750%), partial.
    _seed(db, today, (("burst/partial", "docker", 4, 30, 2),))
    result = rising_apps(db, counter="likes", window_days=7, today=today)
    assert [row.repo.repo_id for row in result["rows"]] == [
        "slow/complete",
        "burst/partial",
    ]
    # The partial row's raw rate is higher — demotion, not a rate rewrite.
    assert result["rows"][1].relative_pct > result["rows"][0].relative_pct


def test_a_complete_bracket_needs_only_the_two_endpoint_days(db, today):
    """A snapshot cadence equal to the window (a weekly cron) still measures:
    snapshots exactly at window_start and today bracket the window, so the
    rise is complete even with a single in-window interior point."""
    db.upsert_hf_repo(_space("wk/app", sdk="gradio", likes=10))
    db.save_hf_daily("wk/app", "space", "likes", today - timedelta(days=7), 10)
    db.save_hf_daily("wk/app", "space", "likes", today, 24)
    result = rising_apps(db, counter="likes", window_days=7, today=today)
    assert [row.repo.repo_id for row in result["rows"]] == ["wk/app"]
    row = result["rows"][0]
    assert row.complete is True
    assert (row.baseline, row.latest, row.gain) == (10, 24, 14)


def test_a_bracket_within_the_two_day_grace_is_complete(db, today):
    """Baseline today-8 and latest today-1: both ends sit inside the two-day
    grace, so the pair brackets the window and ranks as complete."""
    db.upsert_hf_repo(_space("gr/app", sdk="docker", likes=10))
    db.save_hf_daily("gr/app", "space", "likes", today - timedelta(days=8), 10)
    db.save_hf_daily("gr/app", "space", "likes", today - timedelta(days=1), 24)
    result = rising_apps(db, counter="likes", window_days=7, today=today)
    assert [row.repo.repo_id for row in result["rows"]] == ["gr/app"]
    assert result["rows"][0].complete is True


def test_one_unbracketed_interior_day_is_still_not_a_rise(db, today):
    """The >=2-observations rule survives: without a baseline bracket, a lone
    in-window day cannot rise and the Space stays out."""
    db.upsert_hf_repo(_space("lone/app", sdk="gradio", likes=10))
    db.save_hf_daily("lone/app", "space", "likes", today - timedelta(days=3), 20)
    result = rising_apps(db, counter="likes", window_days=7, today=today)
    assert result["rows"] == []


def test_rising_apps_refuses_an_unknown_window_or_counter(seeded, today):
    with pytest.raises(ValueError):
        rising_apps(seeded, counter="likes", window_days=60, today=today)
    with pytest.raises(ValueError):
        rising_apps(seeded, counter="downloads", window_days=7, today=today)


# ------------------------------------------------------------- filter parse


def test_parse_app_filters_accepts_the_documented_vocabulary():
    filters, error = parse_app_filters(
        {
            "window": "30d",
            "bucket": "weekly",
            "top": "25",
            "cap": "top3",
            "category": "gradio",
            "counter": "trending_score",
        },
        valid_categories=["gradio", "docker"],
    )
    assert error is None
    assert filters is not None
    assert (filters.window_key, filters.window) == ("30d", 30)
    assert (filters.bucket, filters.top, filters.cap_key, filters.cap) == (
        "weekly",
        25,
        "top3",
        3,
    )
    assert (filters.category, filters.counter) == ("gradio", "trending_score")
    assert filters.scale == "absolute"
    assert filters.query_kwargs()["window_days"] == 30
    assert "scale" not in filters.query_kwargs()  # a display choice, not engine input


@pytest.mark.parametrize(
    "params",
    (
        {"window": "60d"},
        {"window": "forever"},
        {"bucket": "yearly"},
        {"top": "7"},
        {"top": "abc"},
        {"cap": "top2"},
        {"counter": "downloads"},
        {"counter": "stars"},
        {"category": "nope"},
        {"scale": "log"},
    ),
)
def test_parse_app_filters_refuses_malformed_values_with_the_valid_list(params):
    filters, error = parse_app_filters(params, valid_categories=["gradio"])
    assert filters is None
    assert error is not None
    assert "Valid values:" in error


def test_parse_app_filters_defaults_when_params_are_absent():
    filters, error = parse_app_filters({}, valid_categories=[])
    assert error is None
    assert filters is not None
    assert (filters.window_key, filters.bucket, filters.top, filters.cap_key) == (
        "7d",
        "daily",
        10,
        "all",
    )
    assert filters.cap is None and filters.category == ""
    assert filters.scale == "absolute"


# ------------------------------------------------------------------ web view


@pytest.fixture
def client(settings, web_seeded):
    return TestClient(create_app(settings, web_seeded, client=None))


def test_apps_trends_page_renders_chart_table_and_sparklines(client):
    page = client.get("/apps/trends")
    assert page.status_code == 200
    assert "<svg" in page.text and "apps-chart" in page.text
    assert "app-legend" in page.text
    # The no-JS fallback: the ranked table with sparklines is server-rendered.
    assert "sparkline" in page.text
    assert "175.0%" in page.text


def test_apps_trends_page_states_the_available_history(client):
    page = client.get("/apps/trends?window=365d")
    assert page.status_code == 200
    assert "snapshot days available" in page.text
    assert "partial" in page.text  # the 365-day window is not covered


def test_apps_trends_empty_window_is_honest(settings, db):
    client = TestClient(create_app(settings, db, client=None))
    page = client.get("/apps/trends")
    assert page.status_code == 200
    assert "No likes snapshots stored yet" in page.text
    assert "hf-daily" in page.text


def test_empty_state_names_the_requested_counter(settings, web_seeded):
    """Likes history existing is no reason to imply the setup is broken when
    the trending-score view is the one without data: name the counter."""
    client = TestClient(create_app(settings, web_seeded, client=None))
    page = client.get("/apps/trends?counter=trending_score")
    assert page.status_code == 200
    assert "No trending score snapshots stored yet" in page.text


def test_series_json_matches_the_page_rows(client):
    page = client.get("/apps/trends")
    payload = json.loads(client.get("/apps/trends/series.json").text)
    positions = [page.text.find(series["repo_id"]) for series in payload["series"]]
    assert all(position != -1 for position in positions)
    assert positions == sorted(positions)  # same rows, same order
    assert [s["gain"] for s in payload["series"]] == [35, 21, 14]
    assert payload["window"] == "7d" and payload["bucket"] == "daily"
    assert len(payload["available_days"]) == 10
    assert payload["series"][0]["points"][0]["bucket"] == payload["available_days"][0]


def test_series_json_buckets_like_the_chart(client):
    payload = json.loads(client.get("/apps/trends/series.json?bucket=weekly").text)
    points = payload["series"][0]["points"]
    labels = [point["bucket"] for point in points]
    assert labels == sorted(set(labels))  # one point per ISO week, in order
    # ISO-year prefixed, whatever the wall-clock year: a literal year here
    # would be a time bomb on January 1.
    assert all(re.fullmatch(r"\d{4}-W\d{2}", label) for label in labels)


def test_refusal_parity_between_page_and_json(client):
    for query in (
        "window=60d",
        "bucket=yearly",
        "top=7",
        "cap=top2",
        "counter=downloads",
        "category=nope",
        "scale=log",
    ):
        page = client.get(f"/apps/trends?{query}")
        body = client.get(f"/apps/trends/series.json?{query}")
        assert page.status_code == 400, query
        assert body.status_code == 400, query
        message = body.text
        assert "Valid values:" in message, query
        assert html.unescape(message) in html.unescape(page.text), query


def test_category_picker_only_offers_indexed_sdks(client):
    page = client.get("/apps/trends")
    assert ">gradio<" in page.text and ">docker<" in page.text
    payload = json.loads(client.get("/apps/trends/series.json?category=gradio").text)
    assert {s["sdk"] for s in payload["series"]} == {"gradio"}


def test_per_category_cap_on_the_web(client):
    payload = json.loads(client.get("/apps/trends/series.json?cap=top1").text)
    assert [s["sdk"] for s in payload["series"]] == ["gradio", "docker"]
    page = client.get("/apps/trends?cap=top1")
    assert page.status_code == 200


def test_indexed_scale_reexpresses_every_series(client):
    """The honest escape hatch for a shared absolute axis: each series in
    percent of its own window-start baseline (start = 100), labelled."""
    absolute = json.loads(client.get("/apps/trends/series.json").text)
    indexed = json.loads(client.get("/apps/trends/series.json?scale=indexed").text)
    assert indexed["scale"] == "indexed" and absolute["scale"] == "absolute"
    # a/rocket: baseline 20, latest 55 → indexed latest 275.0.
    first = indexed["series"][0]
    assert first["baseline"] == 20  # the absolute facts stay in the payload
    assert first["points"][-1]["value"] == 275.0
    # Every indexed value is exactly the absolute value over the baseline.
    for a_series, i_series in zip(absolute["series"], indexed["series"]):
        assert a_series["repo_id"] == i_series["repo_id"]
        for a_point, i_point in zip(a_series["points"], i_series["points"]):
            assert a_point["bucket"] == i_point["bucket"]
            assert i_point["value"] == round(
                a_point["value"] / max(a_series["baseline"], 1) * 100, 2
            )
    page = client.get("/apps/trends?scale=indexed")
    assert page.status_code == 200
    assert (
        "indexed to each app&#39;s own window-start value" in page.text
        or "indexed to each app's own window-start value" in page.text
    )
    assert "indexed to start = 100" in page.text  # the chart says what it plots


def test_scale_is_a_distinct_cache_key(settings, web_seeded):
    client = TestClient(create_app(settings, web_seeded, client=None))
    assert client.get("/apps/trends").headers["x-cache"] == "miss"
    assert client.get("/apps/trends?scale=indexed").headers["x-cache"] == "miss"
    assert client.get("/apps/trends").headers["x-cache"] == "hit"
    assert client.get("/apps/trends?scale=indexed").headers["x-cache"] == "hit"


def test_partial_rows_are_labelled_accessibly(client):
    """The partial explanation must not live only in a hover title."""
    page = client.get("/apps/trends?window=365d")
    assert page.status_code == 200
    assert "app-partial-note" in page.text
    assert "measured across the days actually stored" in page.text


def test_apps_views_are_cached_and_invalidated_by_new_hf_daily_rows(
    settings, web_seeded
):
    client = TestClient(create_app(settings, web_seeded, client=None))
    first = client.get("/apps/trends")
    assert first.headers["x-cache"] == "miss"
    assert client.get("/apps/trends").headers["x-cache"] == "hit"
    assert client.get("/apps/trends/series.json").headers["x-cache"] == "miss"
    series = client.get("/apps/trends/series.json")
    assert series.headers["x-cache"] == "hit"

    # Any hf_daily write bumps the data version, so the stored fingerprint
    # mismatches and the view recomputes with the new rows.
    today = utc_today()
    web_seeded.save_hf_counters(
        "d/flat", "space", {"likes": 90, "trending_score": 4}, today
    )
    again = client.get("/apps/trends")
    assert again.headers["x-cache"] == "miss"
    payload = json.loads(client.get("/apps/trends/series.json").text)
    assert any(s["repo_id"] == "d/flat" for s in payload["series"])


def test_prewarm_includes_the_default_apps_trends():
    urls = prewarm_urls()
    assert "/apps/trends" in urls
    assert "/apps/trends/series.json" in urls


def test_apps_trends_bucket_option_round_trips(client):
    for bucket in APP_BUCKETS:
        page = client.get(f"/apps/trends?bucket={bucket}")
        assert page.status_code == 200, bucket
        payload = json.loads(
            client.get(f"/apps/trends/series.json?bucket={bucket}").text
        )
        assert payload["bucket"] == bucket
