"""Web surface for the Hugging Face routes (Phase 16)."""

from __future__ import annotations

from datetime import timedelta
import html

import pytest
from fastapi.testclient import TestClient

from github_tool.models import HFRepo, utc_today
from github_tool.web.app import create_app


def _seed(db) -> None:
    today = utc_today()
    for repo_id, likes, per_day, pipeline in (
        ("acme/small", 400, 20, "text-generation"),
        ("acme/big", 60_000, 5, "text-classification"),
    ):
        repo = HFRepo(
            repo_id=repo_id,
            kind="model",
            author="acme",
            likes=likes,
            downloads=likes * 10,
            trending_score=likes // 100,
            pipeline_tag=pipeline,
            library_name="transformers",
        )
        db.upsert_hf_repo(repo)
        # Cumulative values rising per_day/day for 45 days, so the 1/7/30-day
        # windows are all covered and only 90/365 are partial.
        for offset in range(45):
            db.save_hf_daily(
                repo_id,
                "model",
                "likes",
                today - timedelta(days=offset),
                per_day * (45 - offset),
            )


@pytest.fixture
def hf(settings, db, make_repo):
    _seed(db)
    return TestClient(create_app(settings, db, client=None))


def test_hf_index_lists_the_indexed_kinds(hf):
    response = hf.get("/hf")

    assert response.status_code == 200
    assert "Models" in response.text
    assert "acme/big" in response.text
    # The coverage sentence must say what the snapshots actually cover.
    assert "45" in response.text


def test_hf_index_empty_recommends_a_fetch(settings, db):
    client = TestClient(create_app(settings, db, client=None))

    page = client.get("/hf")

    assert page.status_code == 200
    assert "hf-models --fetch" in page.text
    assert "Nothing indexed yet" in page.text


def test_hf_index_without_snapshots_says_so(settings, db, make_repo):
    """Indexed repos but no counter history: no window can be complete."""
    from github_tool.models import HFRepo

    db.upsert_hf_repo(
        HFRepo(repo_id="acme/nodata", kind="model", author="acme", likes=10)
    )
    client = TestClient(create_app(settings, db, client=None))

    page = client.get("/hf")

    assert page.status_code == 200
    assert "No counter snapshots yet" in page.text
    assert "hf-snapshot" in page.text


def test_hf_trends_page_ranks_by_window_gain(hf):
    page = hf.get("/hf/trends?window=7d&counter=likes")

    assert page.status_code == 200
    # 20/day for 7 days beats 5/day for 7 days, whatever the current size.
    assert page.text.index("acme/small") < page.text.index("acme/big")
    assert "+140" in page.text
    assert "+35" in page.text


def test_hf_trends_rates_columns_use_the_fixed_windows(hf):
    page = hf.get("/hf/trends?window=7d&rates=1")

    assert page.status_code == 200
    assert "+/day (1d)" in page.text
    assert "+/day (7d)" in page.text
    assert "+/day (30d)" in page.text
    assert "+20.00" in page.text


def test_hf_trends_complete_toggle_keeps_only_covered_windows(hf):
    # 90 days is beyond the 45 stored, so no row is complete for that window.
    page = hf.get("/hf/trends?window=90d&complete=1")
    assert page.status_code == 200
    assert "acme/small" not in page.text

    covered = hf.get("/hf/trends?window=30d&complete=1")
    assert covered.status_code == 200
    assert "acme/small" in covered.text


def test_hf_trends_refuses_an_unknown_window(hf):
    response = hf.get("/hf/trends?window=60d")

    assert response.status_code == 400
    assert "Unknown view window" in response.text
    assert "today, 7d, 30d, 90d, 365d" in response.text


def test_hf_trends_refuses_a_counter_the_kind_does_not_have(hf):
    # Spaces have no downloads, and a model with a bogus counter is refused too.
    response = hf.get("/hf/trends?counter=bogus")

    assert response.status_code == 400
    assert "Unknown HF counter" in response.text
    assert "likes, downloads, trending_score" in response.text


def test_hf_trends_refuses_an_unknown_sort(hf):
    response = hf.get("/hf/trends?sort=sideways")

    assert response.status_code == 400
    assert "Unknown view sort" in response.text


def test_hf_export_matches_the_page_rows(hf):
    page = hf.get("/hf/trends?window=7d&counter=likes&limit=10")
    payload = hf.get(
        "/export.json?hf=1&view=trends&window=7d&counter=likes&limit=10"
    ).json()

    assert page.status_code == 200
    names = [row["repo_id"] for row in payload["rows"]]
    assert names == ["acme/small", "acme/big"]
    assert payload["rows"][0]["gain"] == 140
    assert payload["rows"][0]["complete"] is True


def test_hf_export_refuses_an_unknown_window_like_its_page(hf):
    assert hf.get("/hf/trends?window=60d").status_code == 400
    assert hf.get("/export.csv?hf=1&view=trends&window=60d").status_code == 400


def test_hf_export_carries_only_params_the_export_implements(hf):
    page = hf.get(
        "/hf/trends?window=7d&counter=likes&rates=1&complete=1&sort=most_gained&limit=10"
    )
    import re

    hrefs = [
        html.unescape(m)
        for m in re.findall(r'href="(/export\.[a-z]+\?hf=1[^"]+)"', page.text)
    ]
    assert hrefs, "export buttons must stay linked"
    implemented = {
        "hf",
        "view",
        "window",
        "counter",
        "sort",
        "kind",
        "pipeline_tag",
        "library",
        "sdk",
        "min_likes",
        "min_gain",
        "max_value",
        "limit",
        "rates",
        "complete",
        "keyword",
    }
    for href in hrefs:
        params = [part.split("=", 1)[0] for part in href.split("?", 1)[1].split("&")]
        assert set(params) <= implemented, href
        assert hf.get(href).status_code == 200


def test_hf_boards_page_groups_by_category_and_period(hf):
    page = hf.get("/hf/boards?periods=7d,30d&categories=pipeline_tags&top=3")

    assert page.status_code == 200
    assert "text-generation" in page.text
    assert "text-classification" in page.text
    assert "7 days" in page.text and "30 days" in page.text
    # The cells are matched by the period's day count, not by int("7d") == 0.
    assert "acme/small" in page.text
    assert "acme/big" in page.text
    assert "No repos qualify for this period." not in page.text
    # The window label is not doubled up ("Last 7 days days").
    assert "days days" not in page.text


def test_hf_boards_refuses_an_unknown_category(hf):
    response = hf.get("/hf/boards?categories=bogus")

    assert response.status_code == 400
    assert "Unknown HF category" in response.text
    assert "pipeline_tags, libraries, sdks, kinds" in response.text


def test_hf_boards_export_matches_the_page_rows(hf):
    hf.get("/hf/boards?periods=7d&categories=pipeline_tags&top=3")
    payload = hf.get(
        "/export.json?hf=1&view=boards&periods=7d&categories=pipeline_tags&top=3"
    ).json()

    rows = payload["rows"]
    assert rows
    generation = next(r for r in rows if r["category"] == "text-generation")
    assert generation["repo_id"] == "acme/small"
    assert generation["period"] == 7
    assert generation["gain"] == 140


def test_hf_repo_page_shows_the_windows_and_the_series(hf):
    page = hf.get("/hf/repo/acme/small")

    assert page.status_code == 200
    assert "Counter windows" in page.text
    assert "Stored daily counters" in page.text
    # The 90-day window is beyond the stored series, so it is not claimed.
    assert "partial" in page.text


def test_hf_repo_page_404s_for_an_unindexed_repo(hf):
    response = hf.get("/hf/repo/acme/missing")

    assert response.status_code == 404
    assert "No Hugging Face repo indexed" in response.text


def test_hf_nav_link_marks_the_current_page(hf):
    page = hf.get("/hf")

    assert 'href="/hf" class="active"' in page.text
    assert 'aria-current="page"' in page.text


def test_hf_routes_never_touch_a_client(settings, db):
    """Offline is not an excuse here: the HF views read only SQLite."""
    exploding = _ExplodingClient()
    client = TestClient(create_app(settings, db, client=exploding))
    _seed(db)

    for url in ("/hf", "/hf/trends", "/hf/boards", "/hf/repo/acme/small"):
        assert client.get(url).status_code == 200, url


def test_hf_export_of_an_unknown_repo_is_refused(hf):
    response = hf.get("/export.csv?hf=1&view=repo&repo_id=acme/missing")

    assert response.status_code == 400
    assert "No Hugging Face repo indexed" in response.text


def test_hf_kind_tabs_render_every_kind(hf):
    page = hf.get("/hf")

    for label in ("Models", "Datasets", "Spaces"):
        assert label in page.text


class _ExplodingClient:
    def __getattr__(self, name):
        raise AssertionError(f"an HF view must not call client.{name}()")
