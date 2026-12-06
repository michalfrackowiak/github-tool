"""CLI surface for the Hugging Face commands (Phase 16)."""

from __future__ import annotations

from datetime import timedelta
import json

import pytest

from github_tool.cli import main
from github_tool.models import HFRepo, utc_today


def _seed(tmp_path, make_hf_repo=None) -> str:
    from github_tool.db import Database

    db_path = tmp_path / "hf-cli.db"
    db = Database(db_path)
    db.initialize()
    today = utc_today()
    for repo_id, likes in (
        ("acme/small", 400),
        ("acme/big", 60_000),
    ):
        repo = HFRepo(
            repo_id=repo_id,
            kind="model",
            author="acme",
            likes=likes,
            downloads=likes * 10,
            pipeline_tag="text-generation",
            library_name="transformers",
        )
        db.upsert_hf_repo(repo)
        # A rising series, and the small repo grows faster per day, so the
        # ranking is decided by window gain rather than by current size.
        per_day = 20 if likes < 1000 else 5
        for offset in range(45):
            db.save_hf_daily(
                repo_id,
                "model",
                "likes",
                today - timedelta(days=offset),
                per_day * (30 - offset),
            )
    return str(db_path)


def test_hf_trends_table_ranks_by_the_window_gain(tmp_path, capsys):
    db_path = _seed(tmp_path)

    assert (
        main(
            [
                "hf-trends",
                "--db",
                db_path,
                "--counter",
                "likes",
                "--window",
                "7d",
                "--limit",
                "5",
                "--rates",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "acme/small" in out and "acme/big" in out
    # 20/day for 7 days is a 140 gain; the big repo's 5/day is a 35 gain.
    assert "+140" in out and "+35" in out
    assert "+20.00" in out
    # per_day_30d is 20 for the small repo: 45 stored days cover the window.
    assert "+/day (30d)" in out


def test_hf_trends_json_matches_the_table_rows(tmp_path, capsys):
    db_path = _seed(tmp_path)

    assert (
        main(
            [
                "hf-trends",
                "--db",
                db_path,
                "--counter",
                "likes",
                "--window",
                "7d",
                "--json",
                "--limit",
                "5",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert [row["repo_id"] for row in payload] == ["acme/small", "acme/big"]
    assert payload[0]["gain"] == 140
    assert payload[0]["complete"] is True
    assert payload[0]["window"] == 7


def test_hf_trends_refuses_an_unknown_window(tmp_path, capsys):
    db_path = _seed(tmp_path)

    # argparse owns the window vocabulary, so an unknown value exits 2 with
    # the valid list rather than being coerced to a window nobody selected.
    with pytest.raises(SystemExit) as exc:
        main(["hf-trends", "--db", db_path, "--window", "60d"])
    assert exc.value.code == 2


def test_hf_trends_rates_flag_adds_the_reference_windows(tmp_path, capsys):
    db_path = _seed(tmp_path)

    assert (
        main(
            [
                "hf-trends",
                "--db",
                db_path,
                "--counter",
                "likes",
                "--window",
                "7d",
                "--rates",
                "--json",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload[0]["per_day_1d"] == 20.0
    assert payload[0]["per_day_7d"] == 20.0
    # 30 days is stored, so unlike the CLI table above it is computable.
    assert payload[0]["per_day_30d"] == 20.0


def test_hf_boards_group_by_category_and_period(tmp_path, capsys):
    db_path = _seed(tmp_path)

    assert (
        main(
            [
                "hf-boards",
                "--db",
                db_path,
                "--counter",
                "likes",
                "--periods",
                "7d,30d",
                "--categories",
                "pipeline_tags",
                "--top",
                "3",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "text-generation" in out
    assert "7 days" in out and "30 days" in out
    assert out.count("acme/small") == 2


def test_hf_boards_accept_the_same_window_spellings_as_leaderboards(tmp_path, capsys):
    db_path = _seed(tmp_path)

    # ``today`` is 1 day, ``7d`` is 7: the shared spelling, not a second vocabulary.
    assert (
        main(
            [
                "hf-boards",
                "--db",
                db_path,
                "--periods",
                "today,7d",
                "--top",
                "2",
                "--json",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert {row["period"] for row in payload} == {1, 7}


def test_hf_boards_rejects_an_unknown_category(tmp_path, capsys):
    db_path = _seed(tmp_path)

    # argparse owns the category vocabulary, so the refusal lists the valid
    # spellings instead of silently ranking a different grouping.
    with pytest.raises(SystemExit) as exc:
        main(["hf-boards", "--db", db_path, "--categories", "nope", "--top", "3"])
    assert exc.value.code == 2


def test_hf_boards_json_and_table_agree(tmp_path, capsys):
    db_path = _seed(tmp_path)

    assert (
        main(
            [
                "hf-boards",
                "--db",
                db_path,
                "--counter",
                "likes",
                "--periods",
                "7d",
                "--json",
                "--top",
                "3",
            ]
        )
        == 0
    )
    rows = json.loads(capsys.readouterr().out)
    assert rows[0]["repo_id"] == "acme/small"
    assert rows[0]["category"] == "text-generation"
    assert rows[0]["period"] == 7


def test_hf_browse_empty_index_recommends_a_fetch(tmp_path, capsys):
    from github_tool.db import Database

    db_path = tmp_path / "empty.db"
    Database(db_path).initialize()

    assert main(["hf-models", "--db", str(db_path), "--limit", "3"]) == 0
    assert "hf-models --fetch" in capsys.readouterr().out


def test_hf_snapshot_is_refused_offline(tmp_path):
    """Offline must gate every HF network path, surfaced not swallowed."""
    db_path = _seed(tmp_path)

    assert main(["--offline", "hf-snapshot", "--db", db_path]) == 1


def test_hf_daily_writes_the_same_rows_and_is_idempotent(tmp_path, capsys, monkeypatch):
    """Phase 23.0.1: the scheduler wrapper stores exactly what hf-snapshot
    stores, and a repeated run the same day overwrites rather than duplicates
    (``save_hf_counters`` upserts the (repo, kind, counter, day) rows)."""
    from github_tool.hf import HuggingFaceClient
    from github_tool.db import Database
    from github_tool.models import HFCounters

    db_path = _seed(tmp_path)

    def fake_detail(self, kind, repo_id):
        likes = 400 if repo_id == "acme/small" else 60_000
        return HFCounters(repo_id=repo_id, likes=likes, trending_score=3.5)

    monkeypatch.setattr(HuggingFaceClient, "repo_detail", fake_detail)

    assert main(["hf-daily", "--db", db_path]) == 0
    first = json.loads(capsys.readouterr().out)
    db = Database(db_path)
    rows = db.hf_daily_rows("acme/small", "likes", 3)
    assert rows[-1].day == utc_today()
    assert rows[-1].value == 400

    # A second run the same day: the stored rows are unchanged (an upsert, not
    # a duplicate), and the run still exits 0.
    assert main(["hf-daily", "--db", db_path]) == 0
    capsys.readouterr()
    assert db.hf_daily_rows("acme/small", "likes", 3) == rows
    assert first["fetched"] == 2


def test_hf_daily_quiet_prints_nothing_on_success(tmp_path, capsys, monkeypatch):
    """--quiet is the scheduler mode: no stdout, exit code only."""
    from github_tool.hf import HuggingFaceClient
    from github_tool.models import HFCounters

    db_path = _seed(tmp_path)

    def fake_detail(self, kind, repo_id):
        return HFCounters(repo_id=repo_id, likes=10)

    monkeypatch.setattr(HuggingFaceClient, "repo_detail", fake_detail)

    assert main(["hf-daily", "--db", db_path, "--quiet"]) == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    # Without --quiet the run reports its stats (and any cache clears).
    assert main(["hf-daily", "--db", db_path]) == 0
    assert capsys.readouterr().out.strip() != ""


def test_hf_daily_quiet_still_reports_a_total_failure_on_stderr(
    tmp_path, capsys, monkeypatch
):
    """A silent failure is the one thing --quiet may not do: a scheduler that
    only watches stderr must see why the day was skipped."""
    from github_tool.hf import HuggingFaceClient

    db_path = _seed(tmp_path)

    def broken_detail(self, kind, repo_id):
        raise RuntimeError("hub down")

    monkeypatch.setattr(HuggingFaceClient, "repo_detail", broken_detail)

    assert main(["hf-daily", "--db", db_path, "--quiet"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""  # quiet stays quiet on stdout
    assert '"errors"' in captured.err
    assert '"fetched": 0' in captured.err


def test_hf_daily_is_refused_offline(tmp_path):
    db_path = _seed(tmp_path)

    assert main(["--offline", "hf-daily", "--db", db_path]) == 1


def test_hf_fetch_is_refused_offline(tmp_path):
    db_path = _seed(tmp_path)

    assert main(["--offline", "hf-fetch", "--db", db_path, "--kind", "model"]) == 1


def test_hf_fetch_stores_the_listing(tmp_path, capsys, monkeypatch):
    """The fetch-into-index path reads HFListPage.items, not .repos (regression:
    the first live run crashed with AttributeError before storing anything)."""
    from github_tool.db import Database
    from github_tool.hf import HuggingFaceClient
    from github_tool.models import HFListPage, RateLimit

    db_path = tmp_path / "hf-fetch.db"
    Database(db_path).initialize()

    def fake_list(self, kind, **kwargs):
        return HFListPage(
            items=[
                HFRepo(
                    repo_id=f"acme/{kind}-1",
                    kind=kind,
                    author="acme",
                    likes=5,
                    downloads=50,
                ),
                HFRepo(
                    repo_id=f"acme/{kind}-2",
                    kind=kind,
                    author="acme",
                    likes=3,
                    downloads=30,
                ),
            ],
            rate_limit=RateLimit(),
        )

    monkeypatch.setattr(HuggingFaceClient, "list", fake_list)

    assert (
        main(["hf-fetch", "--db", str(db_path), "--kind", "model", "--limit", "2"]) == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload == {"kind": "model", "fetched": 2, "new": 2, "query": ""}

    db = Database(db_path)
    assert db.count_hf_repos(kind="model") == 2


def test_every_hf_option_has_help_text():
    from github_tool.cli import build_parser

    parser = build_parser()
    commands = next(a for a in parser._actions if a.dest == "command")
    for name in (
        "hf-models",
        "hf-datasets",
        "hf-spaces",
        "hf-fetch",
        "hf-snapshot",
        "hf-trends",
        "hf-boards",
        "hf-links",
        "hf-daily",
    ):
        sub = commands.choices[name]
        assert any(a.help for a in sub._actions), name
