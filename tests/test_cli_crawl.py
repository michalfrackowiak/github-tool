"""Tests for the crawler steering flags on the CLI.

No live network: a ``--dry-run``/``--plan-only`` run must never open an API
client, and the invalid-value refusals never reach a request either.
"""

from __future__ import annotations

import pytest

from github_tool.cli import main
from github_tool.crawler import keyword_variants
from github_tool.keywords import PROFILES


def ai_query_count() -> int:
    """How many composed queries the ai profile expands to (before dedupe)."""
    profile = PROFILES["ai"]
    return sum(
        len(profile.language_budget()) * len(keyword_variants(slug))
        for slug in profile.ordered_keywords()
    )


def planned_rows(out: str) -> list[str]:
    """The numbered query rows of a printed plan."""
    return [line for line in out.splitlines() if line.strip()[:1].isdigit()]


def test_crawl_dry_run_prints_the_steered_queries_and_makes_no_request(
    monkeypatch, tmp_path, capsys
):
    def no_client(settings, db):  # pragma: no cover - must never run
        raise AssertionError("a dry run must not open an API client")

    monkeypatch.setattr("github_tool.cli._client", no_client)
    code = main(
        [
            "crawl",
            "--profile",
            "ai",
            "--db",
            str(tmp_path / "dry.db"),
            "--dry-run",
            "--order-by",
            "updated",
            "--pushed-after",
            "2026-09-01",
            "--min-stars",
            "100",
            "--license",
            "mit",
        ]
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "no count, search or readme request was made" in out.lower()
    assert (
        "topic:rag language:Python stars:>=100 pushed:>=2026-09-01 license:mit" in out
    )
    assert "order_by=updated" in out
    assert "Projected count calls" in out
    # One composed query per keyword x language x variant (deduped), steering
    # included in every one of them.
    assert len(planned_rows(out)) == out.count("language:")
    assert len(planned_rows(out)) <= ai_query_count()


def test_crawl_plan_only_shows_the_steering_and_the_slice_cap(
    monkeypatch, tmp_path, capsys
):
    def no_client(settings, db):  # pragma: no cover - must never run
        raise AssertionError("a plan-only run must not open an API client")

    monkeypatch.setattr("github_tool.cli._client", no_client)
    code = main(
        [
            "crawl",
            "--profile",
            "ai",
            "--db",
            str(tmp_path / "plan.db"),
            "--plan-only",
            "--max-stars",
            "20000",
            "--exclude-archived",
            "--slice-cap",
            "3",
        ]
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "archived:false" in out
    assert "count calls" in out.lower()
    # The ceiling folds into the single stars clause, never a second one.
    assert "stars:20..20000" in out
    assert "stars:20..20000 stars:" not in out
    assert "slice cap: 3" in out.lower()
    assert len(planned_rows(out)) <= ai_query_count()


def test_crawl_rejects_an_unknown_order_by_with_the_valid_list(capsys):
    code = main(["crawl", "--profile", "ai", "--dry-run", "--order-by", "sideways"])
    err = capsys.readouterr().err
    assert code == 1
    assert "sideways" in err
    assert "stars, updated, best-match" in err


def test_crawl_rejects_a_ceiling_below_the_floor(capsys):
    code = main(
        ["crawl", "--profile", "ai", "--min-stars", "500", "--max-stars", "100"]
    )
    assert code == 1
    assert "below" in capsys.readouterr().err


def test_crawl_rejects_a_malformed_recency_date(capsys):
    code = main(["crawl", "--profile", "ai", "--pushed-after", "last tuesday"])
    assert code == 1
    assert "YYYY-MM-DD" in capsys.readouterr().err


def test_crawl_rejects_an_unknown_license_key(capsys):
    code = main(["crawl", "--profile", "ai", "--license", "mits"])
    assert code == 1
    assert "mit" in capsys.readouterr().err


def test_crawl_rejects_a_nonsensical_sample_or_slice_cap(capsys):
    assert main(["crawl", "--profile", "ai", "--sample", "0"]) == 1
    assert "at least 1" in capsys.readouterr().err
    assert main(["crawl", "--profile", "ai", "--slice-cap", "0"]) == 1
    assert "at least 1" in capsys.readouterr().err


# --- Phase 15 review findings ------------------------------------------


def test_preview_states_the_run_level_cut(tmp_path, capsys):
    """``--max-slices`` is not part of the plan, so omitting it makes the preview lie.

    The run executes a capped prefix and leaves the rest pending, so the preview
    must say that instead of describing the full 88-slice plan the run will not
    perform in one go.
    """
    code = main(
        [
            "crawl",
            "--db",
            str(tmp_path / "cut.db"),
            "--profile",
            "ai",
            "--dry-run",
            "--max-slices",
            "3",
            "--min-stars",
            "100",
        ]
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "--max-slices 3" in out
    assert "first" in out and "pending" in out


def test_a_compact_iso_date_is_refused():
    """The message promises YYYY-MM-DD, so ``20260901`` must not be accepted."""
    from github_tool.crawler import parse_iso_date

    assert parse_iso_date("2026-09-01") is not None
    for value in ("20260901", "2026-9-1", "01/09/2026", "not-a-date"):
        with pytest.raises(ValueError):
            parse_iso_date(value)
