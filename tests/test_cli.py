"""Tests for the command-line interface (no live network)."""

from __future__ import annotations

from datetime import timedelta
import html
import json
import re

from github_tool.cli import main


def test_init_db_creates_database(tmp_path, capsys):
    db_path = tmp_path / "cli.db"
    code = main(["init-db", "--db", str(db_path)])
    out = capsys.readouterr()
    assert code == 0
    assert db_path.exists()
    assert "Database ready" in out.out


def test_keywords_json_writes_the_full_keyword_map(tmp_path, capsys):
    path = tmp_path / "keywords.json"
    code = main(["keywords", "--json", str(path)])
    out = capsys.readouterr()
    assert code == 0
    assert path.exists()
    assert "Wrote" in out.out
    payload = json.loads(path.read_text(encoding="utf-8"))
    from github_tool import keywords as kw

    assert len(payload["keywords"]) == len(kw.KEYWORDS)


def test_links_prints_search_and_trending_urls(capsys):
    code = main(["links", "rag", "--language", "Python", "--window", "7d"])
    out = capsys.readouterr().out
    assert code == 0
    assert "https://github.com/search?" in out
    assert "https://github.com/trending/python?since=weekly" in out
    assert "pushed%3A%3E%3D" in out


def test_schedule_cron(capsys):
    code = main(["schedule", "--format", "cron"])
    out = capsys.readouterr().out
    assert code == 0
    assert "15 2 * * *" in out
    assert "crawl --profile default" in out


def test_trends_empty_state_returns_zero(tmp_path, capsys):
    db_path = tmp_path / "trends.db"
    code = main(["trends", "--db", str(db_path), "--limit", "5"])
    out = capsys.readouterr().out
    assert code == 0
    assert "No rows" in out


def test_trends_rates_flag_adds_rate_columns(tmp_path, capsys, make_repo):
    from datetime import timedelta

    from github_tool.db import Database
    from github_tool.models import StarDay, utc_today

    db_path = tmp_path / "rates.db"
    database = Database(db_path)
    database.initialize()
    today = utc_today()
    database.upsert_repo(make_repo(810, "acme/complete-30", stars=1000))
    database.save_star_days(
        810,
        [StarDay(today - timedelta(days=o), 10) for o in range(7)]
        + [StarDay(today - timedelta(days=o), 1) for o in range(7, 30)],
    )
    database.upsert_repo(make_repo(811, "acme/partial-30", stars=1000))
    database.save_star_days(
        811, [StarDay(today - timedelta(days=o), 10) for o in range(7)]
    )

    assert (
        main(
            [
                "trends",
                "--db",
                str(db_path),
                "--window",
                "30d",
                "--min-stars",
                "0",
                "--rates",
                "--json",
            ]
        )
        == 0
    )
    rows = {row["full_name"]: row for row in json.loads(capsys.readouterr().out)}
    assert rows["acme/complete-30"]["per_day_1d"] == 10.0
    assert rows["acme/complete-30"]["per_day_7d"] == 10.0
    assert rows["acme/complete-30"]["per_day_30d"] == 3.1
    assert rows["acme/partial-30"]["per_day_7d"] == 10.0
    # A partial 30-day window exports an empty cell, never a guess.
    assert rows["acme/partial-30"]["per_day_30d"] == ""

    assert (
        main(
            [
                "trends",
                "--db",
                str(db_path),
                "--window",
                "30d",
                "--min-stars",
                "0",
                "--rates",
            ]
        )
        == 0
    )
    table = capsys.readouterr().out
    for header in ("+/day (1d)", "+/week (7d)", "+/month (30d)"):
        assert header in table
    assert "+3.10" in table
    assert "—" in table

    # Without the flag the table keeps its previous width and the JSON keys.
    assert (
        main(["trends", "--db", str(db_path), "--window", "30d", "--min-stars", "0"])
        == 0
    )
    plain = capsys.readouterr().out
    assert "+/day (1d)" not in plain

    assert (
        main(
            [
                "trends",
                "--db",
                str(db_path),
                "--window",
                "30d",
                "--min-stars",
                "0",
                "--json",
            ]
        )
        == 0
    )
    plain_rows = json.loads(capsys.readouterr().out)
    assert plain_rows[0].keys() == {
        "rank",
        "full_name",
        "url",
        "language",
        "stars",
        "forks",
        "gain",
        "fork_ratio",
        "relative_growth",
        "acceleration",
        "language_percentile",
        "is_new",
        "license",
    }


def test_export_trends_uses_trend_columns(tmp_path, capsys):
    from github_tool.export import TREND_COLUMNS

    code = main(
        ["export", "--db", str(tmp_path / "export.db"), "--trends", "--format", "csv"]
    )
    out = capsys.readouterr().out
    assert code == 0
    assert out.splitlines()[0] == ",".join(TREND_COLUMNS)

    code = main(
        ["export", "--db", str(tmp_path / "export2.db"), "--trends", "--format", "md"]
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "# Trending" in out


def test_extract_manifests_fetches_requirements_variants(
    monkeypatch, capsys, db, make_repo
):
    from github_tool import cli

    db.upsert_repo(make_repo(710, "acme/multi-manifest"))
    db.update_readme(710, "## Install\n\npip install demo\n", '"etag"', "hash")

    class ManifestClient:
        def __init__(self):
            self.fetched: list[str] = []

        def repo_root_files(self, full_name):
            return [
                "requirements.txt",
                "requirements-dev.txt",
                "pyproject.toml",
                "docs",
            ]

        def get_file(self, full_name, path):
            self.fetched.append(path)
            return "requests==2.31.0\n"

        def close(self):
            pass

    client = ManifestClient()
    monkeypatch.setattr(cli, "_client", lambda settings, database: client)

    code = cli.main(["extract", "--db", str(db.path), "--manifests", "--limit", "1"])

    assert code == 0
    assert client.fetched == [
        "requirements.txt",
        "requirements-dev.txt",
        "pyproject.toml",
    ]
    assert "Extracted 1 repos" in capsys.readouterr().out


def test_search_in_readme_flag_reaches_the_query(tmp_path, monkeypatch, capsys):
    from types import SimpleNamespace

    from github_tool import cli

    class Client:
        query = None

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def search_repositories(self, query, **kwargs):
            self.query = query
            return SimpleNamespace(
                items=[],
                total_count=0,
                rate_limit=SimpleNamespace(remaining=None, limit=None),
            )

    client = Client()
    monkeypatch.setattr(cli, "_client", lambda settings, database: client)

    code = cli.main(
        [
            "search",
            "rag",
            "--db",
            str(tmp_path / "search.db"),
            "--in-readme",
            "--limit",
            "1",
        ]
    )

    assert code == 0
    assert "in:readme" in client.query


def test_search_include_forks_flag_reaches_the_query(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from github_tool import cli

    class Client:
        query = None

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def search_repositories(self, query, **kwargs):
            self.query = query
            return SimpleNamespace(
                items=[],
                total_count=0,
                rate_limit=SimpleNamespace(remaining=None, limit=None),
            )

    client = Client()
    monkeypatch.setattr(cli, "_client", lambda settings, database: client)

    code = cli.main(
        [
            "search",
            "rag",
            "--db",
            str(tmp_path / "search.db"),
            "--include-forks",
            "--limit",
            "1",
        ]
    )

    assert code == 0
    assert "fork:true" in client.query


def test_unknown_keyword_returns_error(capsys):
    code = main(["links", "not-a-keyword"])
    captured = capsys.readouterr()
    assert code != 0
    assert "Unknown keyword" in captured.err


def test_search_auto_saves_api_and_local_history(tmp_path, monkeypatch, make_repo):
    from types import SimpleNamespace

    from github_tool import cli
    from github_tool.db import Database

    class Client:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def search_repositories(self, query, **kwargs):
            return SimpleNamespace(
                items=[make_repo(901, "acme/history", description="rag demo")],
                total_count=1,
                rate_limit=SimpleNamespace(remaining=None, limit=None),
            )

    monkeypatch.setattr(cli, "_client", lambda settings, database: Client())
    db_path = tmp_path / "history.db"
    db = Database(db_path)
    db.initialize()
    db.upsert_repo(make_repo(901, "acme/history", description="rag demo"))

    assert (
        cli.main(
            [
                "search",
                "rag",
                "--db",
                str(db_path),
                "--in-readme",
                "--include-forks",
                "--limit",
                "1",
            ]
        )
        == 0
    )
    assert (
        cli.main(["search", "rag", "--db", str(db_path), "--local", "--limit", "1"])
        == 0
    )

    entries = db.list_search_history()
    assert [entry["source"] for entry in entries] == ["local", "api"]
    api_params = entries[1]["params"]
    assert api_params["keyword"] == "rag"
    assert api_params["in_readme"] == "1"
    assert api_params["forks"] == "1"
    assert api_params["limit"] == "1"
    assert entries[1]["result_count"] == 1
    assert entries[0]["source"] == "local"
    assert entries[0]["params"]["q"] == "RAG"  # effective local FTS query
    assert (
        "language" not in entries[0]["params"]
    )  # --language is ignored by local search


def test_search_explicit_query_records_effective_window(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from github_tool import cli
    from github_tool.db import Database

    class Client:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def search_repositories(self, query, **kwargs):
            return SimpleNamespace(
                items=[],
                total_count=0,
                rate_limit=SimpleNamespace(remaining=None, limit=None),
            )

    monkeypatch.setattr(cli, "_client", lambda settings, database: Client())
    db_path = tmp_path / "explicit.db"
    Database(db_path).initialize()

    assert (
        cli.main(
            [
                "search",
                "rag",
                "--db",
                str(db_path),
                "--query",
                "retrieval",
                "--window",
                "7d",
            ]
        )
        == 0
    )

    entry = Database(db_path).list_search_history()[0]
    assert entry["params"]["q"].startswith("retrieval pushed:>=")
    assert entry["params"]["window"] == "7d"


def test_search_api_failure_still_creates_history(tmp_path, monkeypatch, capsys):
    from github_tool import cli
    from github_tool.db import Database
    from github_tool.github import GitHubError

    class FailingClient:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def search_repositories(self, query, **kwargs):
            raise GitHubError("search unavailable")

    monkeypatch.setattr(cli, "_client", lambda settings, database: FailingClient())
    db_path = tmp_path / "api-failure.db"
    Database(db_path).initialize()

    assert cli.main(["search", "rag", "--db", str(db_path), "--limit", "1"]) == 1
    assert "search unavailable" in capsys.readouterr().err

    entries = Database(db_path).list_search_history()
    assert len(entries) == 1
    assert entries[0]["source"] == "api"
    assert entries[0]["result_count"] == 0
    assert entries[0]["params"]["keyword"] == "rag"


def test_history_write_failure_does_not_hide_cli_results(
    tmp_path, monkeypatch, capsys, make_repo
):
    from github_tool import cli
    from github_tool.db import Database

    db_path = tmp_path / "history-failure.db"
    db = Database(db_path)
    db.initialize()
    db.upsert_repo(make_repo(902, "acme/cli-history-failure", description="rag"))

    def fail_history(self, *args, **kwargs):
        raise RuntimeError("history storage unavailable")

    monkeypatch.setattr(cli.Database, "record_search", fail_history)

    assert (
        cli.main(["search", "rag", "--db", str(db_path), "--local", "--limit", "1"])
        == 0
    )
    assert "acme/cli-history-failure" in capsys.readouterr().out


# --------------------------------------------------------------- leaderboards
def _seed_leaderboards(settings, make_repo):
    """Two languages plus one repo crawled under two keywords."""
    from github_tool.db import Database
    from github_tool.models import StarDay, utc_today

    database = Database(settings.db_path)
    database.initialize()
    today = utc_today()
    famous = make_repo(820, "acme/famous", stars=50_000, language="Python")
    rising = make_repo(821, "acme/rising", stars=80, language="Python")
    gopher = make_repo(822, "acme/gopher", stars=120, language="Go")
    for repo in (famous, rising, gopher):
        database.upsert_repo(repo)
    database.set_keywords(rising.id, ["rag", "llm"])
    # +5 today, +25 over 7 days, +48 over 30 days.
    for offset, gain in enumerate((5, 7, 9, 1, 1, 1, 1)):
        database.save_star_days(
            rising.id, [StarDay(today - timedelta(days=offset), gain)]
        )
    for offset in range(7, 30):
        database.save_star_days(rising.id, [StarDay(today - timedelta(days=offset), 1)])
    return str(settings.db_path)


def test_leaderboards_tables_group_by_category_and_period(settings, capsys, make_repo):
    db_path = _seed_leaderboards(settings, make_repo)

    assert main(["leaderboards", "--db", db_path, "--periods", "today,7d"]) == 0
    out = capsys.readouterr().out

    assert "Python — 2 repos indexed" in out
    assert "Go — 1 repo indexed" in out
    assert "Today" in out and "Last 7 days" in out
    assert "#  Repository" in out and "Language" in out and "Gain" in out
    # The 80-star repo outranks the 50,000-star one, which gained nothing.
    assert out.index("acme/rising") < out.index("acme/famous")
    assert "+25" in out
    # A repo with no history is flagged instead of looking like a full window.
    assert "(partial)" in out


def test_leaderboards_keyword_boards_group_by_crawled_keyword(
    settings, capsys, make_repo
):
    db_path = _seed_leaderboards(settings, make_repo)

    assert (
        main(
            [
                "leaderboards",
                "--db",
                db_path,
                "--categories",
                "keywords",
                "--periods",
                "7d",
                "--top",
                "1",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "rag — 1 repo indexed" in out
    assert "llm — 1 repo indexed" in out
    # Grouping by keyword, so the language stays a column.
    assert "Python" in out


def test_leaderboards_rejects_unknown_category_and_period(settings, capsys, make_repo):
    db_path = _seed_leaderboards(settings, make_repo)

    code = main(["leaderboards", "--db", db_path, "--categories", "langs"])
    assert code == 1
    # Valid values are named, never a silent fallback to languages.
    err = capsys.readouterr().err
    assert "languages" in err and "keywords" in err

    assert main(["leaderboards", "--db", db_path, "--periods", "60d"]) == 1
    assert "Unknown window" in capsys.readouterr().err

    assert main(["leaderboards", "--db", db_path, "--periods", "today,7d"]) == 0


def test_leaderboards_applies_the_shared_trend_filters(settings, capsys, make_repo):
    import json as _json

    db_path = _seed_leaderboards(settings, make_repo)

    assert main(["leaderboards", "--db", db_path, "--min-stars", "100", "--json"]) == 0
    rows = _json.loads(capsys.readouterr().out)
    # The 80-star rising repo is below the floor; famous and gopher are not.
    # Both pools then hold one repo, so the boards come out alphabetically.
    assert [row["full_name"] for row in rows] == ["acme/gopher", "acme/famous"]

    assert main(["leaderboards", "--db", db_path, "--min-gain", "100", "--json"]) == 0
    rows = _json.loads(capsys.readouterr().out)
    assert rows == []

    assert (
        main(["leaderboards", "--db", db_path, "--license", "apache-2.0", "--json"])
        == 0
    )
    assert _json.loads(capsys.readouterr().out) == []


def test_leaderboards_json_matches_the_web_export(settings, capsys, make_repo):
    """The CLI emits exactly the rows the page's export button returns."""
    from fastapi.testclient import TestClient

    from github_tool.db import Database
    from github_tool.web.app import create_app

    db_path = _seed_leaderboards(settings, make_repo)
    assert (
        main(
            [
                "leaderboards",
                "--db",
                db_path,
                "--categories",
                "keywords",
                "--periods",
                "today,7d",
                "--top",
                "3",
                "--json",
            ]
        )
        == 0
    )
    cli_rows = json.loads(capsys.readouterr().out)
    assert cli_rows
    assert set(cli_rows[0]) == {
        "category",
        "period",
        "rank",
        "full_name",
        "url",
        "language",
        "stars",
        "gain",
        "complete",
    }

    client = TestClient(create_app(settings, Database(db_path), client=None))
    payload = client.get(
        "/export.json?leaderboards=1&categories=keywords&periods=today,7d&top=3"
    ).json()
    assert cli_rows == payload["rows"]


def test_leaderboards_empty_index_recommends_a_crawl(tmp_path, capsys):
    db_path = str(tmp_path / "empty.db")
    assert main(["leaderboards", "--db", db_path]) == 0
    out = capsys.readouterr().out
    assert "No boards" in out
    assert "python -m github_tool backfill" in out


def test_cli_leaderboards_empty_index_says_no_repos_match_filters(
    tmp_path, capsys, make_repo
):
    """A populated index whose repos are all below --min-stars is not a crawl problem."""
    from github_tool.db import Database

    db_path = str(tmp_path / "filtered.db")
    database = Database(db_path)
    database.initialize()
    # Indexed, but under the engine's default star floor.
    database.upsert_repo(make_repo(980, "acme/small", stars=10))

    assert main(["leaderboards", "--db", db_path]) == 0
    out = capsys.readouterr().out
    assert "No boards match these filters" in out
    assert "1 repos are indexed" in out
    assert "--min-stars" in out
    # The crawl advice is only true for an empty index.
    assert "python -m github_tool backfill" not in out

    # An empty index still gets the crawl advice.
    assert main(["leaderboards", "--db", str(tmp_path / "empty.db")]) == 0
    empty = capsys.readouterr().out
    assert "No boards" in empty
    assert "python -m github_tool backfill" in empty


def test_trends_complete_flag_drops_partial_rows(tmp_path, capsys, make_repo):
    from github_tool.db import Database
    from github_tool.models import StarDay, utc_today

    db_path = tmp_path / "complete.db"
    database = Database(db_path)
    database.initialize()
    today = utc_today()
    database.upsert_repo(make_repo(830, "acme/complete-30", stars=1000))
    database.upsert_repo(make_repo(831, "acme/partial-30", stars=900))
    database.save_star_days(
        830, [StarDay(today - timedelta(days=o), 10) for o in range(30)]
    )
    # Only 7 of the 30 days: a bigger observed gain, but not a full window.
    database.save_star_days(
        831, [StarDay(today - timedelta(days=o), 60) for o in range(7)]
    )

    assert (
        main(
            [
                "trends",
                "--db",
                str(db_path),
                "--window",
                "30d",
                "--min-stars",
                "0",
                "--complete",
                "--json",
            ]
        )
        == 0
    )
    rows = json.loads(capsys.readouterr().out)
    assert [row["full_name"] for row in rows] == ["acme/complete-30"]

    assert (
        main(
            [
                "trends",
                "--db",
                str(db_path),
                "--window",
                "30d",
                "--min-stars",
                "0",
                "--complete",
            ]
        )
        == 0
    )
    table = capsys.readouterr().out
    assert "acme/complete-30" in table
    assert "acme/partial-30" not in table


# ------------------------------------------------- Phase 14: new sorts and views
def _seed_decaying_index(db_path, make_repo):
    from github_tool.db import Database
    from github_tool.models import StarDay, utc_today

    database = Database(db_path)
    database.initialize()
    today = utc_today()
    loser = make_repo(900, "acme/loser", stars=2000)
    gainer = make_repo(901, "acme/gainer", stars=2000)
    # One repo born inside the window, so the "new" view has something to rank.
    born = make_repo(
        902,
        "acme/newcomer",
        stars=700,
        created_at=(today - timedelta(days=3)).isoformat(),
    )
    for repo in (loser, gainer, born):
        database.upsert_repo(repo)
    database.save_star_days(
        900, [StarDay(today - timedelta(days=o), -50) for o in range(7)]
    )
    database.save_star_days(
        901, [StarDay(today - timedelta(days=o), 20) for o in range(7)]
    )
    return db_path


def test_trends_decaying_sort_prints_a_signed_loss(tmp_path, capsys, make_repo):
    db_path = _seed_decaying_index(tmp_path / "decay.db", make_repo)

    assert (
        main(
            [
                "trends",
                "--db",
                str(db_path),
                "--window",
                "7d",
                "--sort",
                "decaying",
                "--min-stars",
                "0",
                "--limit",
                "5",
            ]
        )
        == 0
    )
    table = capsys.readouterr().out
    # A loss is printed as a loss, never as "+-350" ...
    assert "-350" in table
    assert "+-350" not in table
    # ... and a repo that gained stars is not listed as one that lost them.
    assert "acme/gainer" not in table


def test_trends_json_reports_the_language_percentile(tmp_path, capsys, make_repo):
    from github_tool.db import Database
    from github_tool.models import StarDay, utc_today

    db_path = tmp_path / "pct.db"
    database = Database(db_path)
    database.initialize()
    today = utc_today()
    top = make_repo(950, "acme/py-top", stars=1000, language="Python")
    second = make_repo(951, "acme/py-second", stars=1000, language="Python")
    database.upsert_repo(top)
    database.upsert_repo(second)
    database.save_star_days(
        950, [StarDay(today - timedelta(days=o), 20) for o in range(7)]
    )
    database.save_star_days(
        951, [StarDay(today - timedelta(days=o), 10) for o in range(7)]
    )

    assert (
        main(
            [
                "trends",
                "--db",
                str(db_path),
                "--window",
                "7d",
                "--min-stars",
                "0",
                "--json",
            ]
        )
        == 0
    )
    rows = json.loads(capsys.readouterr().out)
    # Top of the language first, and the percentile is the position inside it.
    assert [row["full_name"] for row in rows] == ["acme/py-top", "acme/py-second"]
    assert [row["language_percentile"] for row in rows] == [100.0, 0.0]


def test_trends_max_stars_flag_narrows_the_pool(tmp_path, capsys, make_repo):
    from github_tool.db import Database
    from github_tool.models import StarDay, utc_today

    db_path = tmp_path / "ceiling.db"
    database = Database(db_path)
    database.initialize()
    today = utc_today()
    small = make_repo(910, "acme/small-fast", stars=400)
    huge = make_repo(911, "acme/huge-slow", stars=60_000)
    database.upsert_repo(small)
    database.upsert_repo(huge)
    database.save_star_days(
        910,
        [StarDay(today, 100)]
        + [StarDay(today - timedelta(days=o), 0) for o in range(1, 7)],
    )
    database.save_star_days(
        911,
        [StarDay(today, 600)]
        + [StarDay(today - timedelta(days=o), 0) for o in range(1, 7)],
    )

    assert (
        main(
            [
                "trends",
                "--db",
                str(db_path),
                "--window",
                "7d",
                "--sort",
                "breakout",
                "--max-stars",
                "5000",
                "--min-stars",
                "0",
            ]
        )
        == 0
    )
    table = capsys.readouterr().out
    assert "acme/small-fast" in table
    assert "acme/huge-slow" not in table


def test_new_command_lists_repos_created_inside_the_window(tmp_path, capsys, make_repo):
    from github_tool.db import Database
    from github_tool.models import utc_today

    db_path = tmp_path / "new.db"
    database = Database(db_path)
    database.initialize()
    today = utc_today()
    fresh = make_repo(
        920, "acme/fresh", stars=50, created_at=(today - timedelta(days=3)).isoformat()
    )
    fresher = make_repo(
        921,
        "acme/fresher",
        stars=900,
        created_at=(today - timedelta(days=1)).isoformat(),
    )
    old = make_repo(
        922,
        "acme/old",
        stars=5000,
        created_at=(today - timedelta(days=400)).isoformat(),
    )
    for repo in (fresh, fresher, old):
        database.upsert_repo(repo)

    assert (
        main(["new", "--db", str(db_path), "--window", "30d", "--min-stars", "0"]) == 0
    )
    table = capsys.readouterr().out
    assert "acme/fresher" in table and "acme/fresh" in table
    assert "acme/old" not in table


def test_cli_languages_empty_matrix_distinguishes_index_from_filters(
    tmp_path, capsys, make_repo
):
    """The matrix says the filters excluded the repos when the index is populated."""
    from github_tool.db import Database

    db_path = str(tmp_path / "lang-filtered.db")
    database = Database(db_path)
    database.initialize()
    # Indexed, but under the default star floor.
    database.upsert_repo(make_repo(990, "acme/small", stars=10))

    assert main(["languages", "--db", db_path]) == 0
    out = capsys.readouterr().out
    assert "No languages match these filters" in out
    assert "1 repos are indexed" in out
    assert "--min-stars" in out
    assert "No languages indexed yet" not in out
    assert "python -m github_tool backfill" not in out

    # An empty index keeps the crawl advice.
    assert main(["languages", "--db", str(tmp_path / "lang-empty.db")]) == 0
    empty = capsys.readouterr().out
    assert "No languages indexed yet" in empty
    assert "python -m github_tool backfill" in empty


def test_languages_command_prints_the_matrix(tmp_path, capsys, make_repo):
    from github_tool.db import Database
    from github_tool.models import StarDay, utc_today

    db_path = tmp_path / "langs.db"
    database = Database(db_path)
    database.initialize()
    today = utc_today()
    python_repo = make_repo(930, "acme/py", stars=100, language="Python")
    gopher = make_repo(931, "acme/go", stars=100, language="Go")
    database.upsert_repo(python_repo)
    database.upsert_repo(gopher)
    database.save_star_days(
        930, [StarDay(today - timedelta(days=o), 5) for o in range(7)]
    )
    database.save_star_days(
        931, [StarDay(today - timedelta(days=o), 3) for o in range(7)]
    )

    assert (
        main(
            [
                "languages",
                "--db",
                str(db_path),
                "--periods",
                "today,7d",
                "--min-stars",
                "0",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "acme/py" in out and "acme/go" in out
    # One block per language, one column per period.
    assert "Today" in out and "Last 7 days" in out


def test_compare_command_prints_both_sides(tmp_path, capsys, make_repo):
    db_path = _seed_decaying_index(tmp_path / "compare.db", make_repo)

    assert (
        main(
            [
                "compare",
                "--db",
                str(db_path),
                "--window",
                "7d",
                "--top",
                "5",
                "--min-stars",
                "0",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "Gainers" in out and "Decliners" in out
    assert out.index("Gainers") < out.index("Decliners")
    assert "acme/gainer" in out.split("Decliners")[0]
    assert "acme/loser" in out.split("Decliners")[1]
    # Neither side drops the other, so the two halves cannot disagree.
    assert "-350" in out


def test_languages_json_matches_the_web_export(tmp_path, capsys, make_repo):
    """The CLI emits exactly the rows the page's export button returns."""
    from fastapi.testclient import TestClient

    from github_tool.config import Settings
    from github_tool.db import Database
    from github_tool.models import StarDay, utc_today
    from github_tool.web.app import create_app

    db_path = str(tmp_path / "parity.db")
    database = Database(db_path)
    database.initialize()
    today = utc_today()
    for repo_id, name, per_day in ((940, "acme/py", 5), (941, "acme/go", 9)):
        database.upsert_repo(
            make_repo(
                repo_id, name, stars=100, language="Python" if repo_id == 940 else "Go"
            )
        )
        database.save_star_days(
            repo_id, [StarDay(today - timedelta(days=o), per_day) for o in range(7)]
        )

    assert (
        main(
            [
                "languages",
                "--db",
                db_path,
                "--periods",
                "today,7d",
                "--top",
                "2",
                "--min-stars",
                "0",
                "--json",
            ]
        )
        == 0
    )
    cli_rows = json.loads(capsys.readouterr().out)
    assert cli_rows
    assert set(cli_rows[0]) == {
        "language",
        "window",
        "rank",
        "full_name",
        "url",
        "stars",
        "gain",
        "complete",
    }

    client = TestClient(create_app(Settings(db_path=db_path), database, client=None))
    payload = client.get(
        "/export.json?view=languages&periods=today,7d&top=2&min_stars=0"
    ).json()
    assert cli_rows == payload["rows"]


def test_compare_and_new_json_match_the_web_export(tmp_path, capsys, make_repo):
    from fastapi.testclient import TestClient

    from github_tool.config import Settings
    from github_tool.db import Database
    from github_tool.web.app import create_app

    db_path = str(_seed_decaying_index(tmp_path / "parity2.db", make_repo))
    client = TestClient(
        create_app(Settings(db_path=db_path), Database(db_path), client=None)
    )

    assert (
        main(
            [
                "compare",
                "--db",
                db_path,
                "--window",
                "7d",
                "--top",
                "3",
                "--min-stars",
                "0",
                "--json",
            ]
        )
        == 0
    )
    cli_compare = json.loads(capsys.readouterr().out)
    assert cli_compare and set(cli_compare[0]) == {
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
    assert (
        cli_compare
        == client.get("/export.json?view=compare&window=7d&top=3&min_stars=0").json()[
            "rows"
        ]
    )

    assert (
        main(["new", "--db", db_path, "--window", "30d", "--min-stars", "0", "--json"])
        == 0
    )
    cli_new = json.loads(capsys.readouterr().out)
    assert set(cli_new[0]) == {
        "rank",
        "full_name",
        "url",
        "language",
        "stars",
        "forks",
        "created_at",
        "license",
    }
    assert (
        cli_new
        == client.get("/export.json?view=new&window=30d&min_stars=0").json()["rows"]
    )


# ------------------------------------------------- Phase 17: keyword-rankings
def _seed_keyword_rankings(settings, make_repo):
    """rag has one fully covered repo; llm has one fast and one partial one."""
    from github_tool.db import Database
    from github_tool.models import StarDay, utc_today

    database = Database(settings.db_path)
    database.initialize()
    today = utc_today()
    fast = make_repo(1700, "acme/fast", stars=200)
    llm_fast = make_repo(1701, "acme/llm-fast", stars=300)
    llm_slow = make_repo(1702, "acme/llm-slow", stars=400)
    for repo in (fast, llm_fast, llm_slow):
        database.upsert_repo(repo)
    database.set_keywords(fast.id, ["rag"])
    database.set_keywords(llm_fast.id, ["llm"])
    database.set_keywords(llm_slow.id, ["llm"])
    # rag: +3/day across the whole 30 days; llm-fast: +5/day for the week only;
    # llm-slow: +2/day for 20 days back.
    for offset in range(30):
        database.save_star_days(fast.id, [StarDay(today - timedelta(days=offset), 3)])
    for offset in range(7):
        database.save_star_days(
            llm_fast.id, [StarDay(today - timedelta(days=offset), 5)]
        )
    for offset in range(20):
        database.save_star_days(
            llm_slow.id, [StarDay(today - timedelta(days=offset), 2)]
        )
    return str(settings.db_path)


def test_cli_keyword_rankings_tables_group_by_period(settings, capsys, make_repo):
    db_path = _seed_keyword_rankings(settings, make_repo)

    assert (
        main(["keyword-rankings", "--db", db_path, "--periods", "7d,30d", "--top", "3"])
        == 0
    )
    out = capsys.readouterr().out

    assert "Last 7 days" in out and "Last 30 days" in out
    assert (
        "#  Keyword" in out and "Repos" in out and "Avg" in out and "Best mover" in out
    )
    # The two windows honestly disagree about which keyword moved most.
    week = out.split("Last 7 days")[1].split("Last 30 days")[0]
    month = out.split("Last 30 days")[1]
    assert week.index("LLM") < week.index("RAG")
    assert month.index("RAG") < month.index("LLM")
    assert "+49" in week and "+21" in week
    assert "+90" in month and "+75" in month
    # A partial window is counted, not laundered into a plausible number.
    assert "2/2" in week and "0/2" in month


def test_cli_keyword_rankings_json_matches_the_web_export(settings, capsys, make_repo):
    """The CLI emits exactly the rows the page's export button returns."""
    from fastapi.testclient import TestClient

    from github_tool.db import Database
    from github_tool.export import KEYWORD_COLUMNS
    from github_tool.web.app import create_app

    db_path = _seed_keyword_rankings(settings, make_repo)
    assert (
        main(
            [
                "keyword-rankings",
                "--db",
                db_path,
                "--periods",
                "7d,30d",
                "--top",
                "5",
                "--json",
            ]
        )
        == 0
    )
    cli_rows = json.loads(capsys.readouterr().out)
    assert cli_rows
    assert set(cli_rows[0]) == set(KEYWORD_COLUMNS)
    assert [(row["period"], row["keyword"]) for row in cli_rows] == [
        (7, "llm"),
        (7, "rag"),
        (30, "rag"),
        (30, "llm"),
    ]

    client = TestClient(create_app(settings, Database(db_path), client=None))
    payload = client.get("/export.json?view=keywords&periods=7d,30d&top=5").json()
    assert cli_rows == payload["rows"]

    # The shared trend filters reach the ranking from both surfaces: the
    # 200-star rag repo is below the floor, so rag stays listed with honest
    # zeros and ranks after llm instead of vanishing.
    assert (
        main(["keyword-rankings", "--db", db_path, "--min-stars", "250", "--json"]) == 0
    )
    assert [row["keyword"] for row in json.loads(capsys.readouterr().out)] == [
        "llm",
        "rag",
        "llm",
        "rag",
    ]


def test_cli_keyword_rankings_rejects_unknown_period(settings, capsys, make_repo):
    db_path = _seed_keyword_rankings(settings, make_repo)

    assert main(["keyword-rankings", "--db", db_path, "--periods", "60d"]) == 1
    err = capsys.readouterr().err
    assert "60d" in err
    # Valid values are named, never a silent fallback to 7d and 30d.
    for key in ("today", "7d", "30d", "90d", "365d"):
        assert key in err

    assert main(["keyword-rankings", "--db", db_path, "--periods", "today,7d"]) == 0


def test_cli_keyword_rankings_empty_index_recommends_a_crawl(tmp_path, capsys):
    db_path = str(tmp_path / "empty.db")
    assert main(["keyword-rankings", "--db", db_path]) == 0
    out = capsys.readouterr().out
    assert "No keyword rankings" in out
    assert "python -m github_tool backfill" in out


def test_cli_keyword_rankings_names_the_filters_on_a_populated_index(
    tmp_path, capsys, make_repo
):
    """A populated index whose repos are all below --min-stars is not a crawl problem."""
    from github_tool.db import Database

    db_path = str(tmp_path / "filtered.db")
    database = Database(db_path)
    database.initialize()
    # Indexed, but under the engine's default star floor.
    database.upsert_repo(make_repo(980, "acme/small", stars=10))

    assert main(["keyword-rankings", "--db", db_path]) == 0
    out = capsys.readouterr().out
    assert "No keyword rankings match these filters" in out
    assert "1 repos are indexed" in out
    assert "--min-stars" in out
    # The crawl advice is only true for an empty index.
    assert "python -m github_tool backfill" not in out


# ------------------------------------------------------ Phase 19: watch list
def test_watch_add_remove_list_roundtrip(tmp_path, capsys, make_repo):
    from github_tool.db import Database

    db_path = str(tmp_path / "watch.db")
    database = Database(db_path)
    database.initialize()
    database.upsert_repo(make_repo(2000, "acme/watched", stars=123))

    # An unknown repo is refused with advice, never watched silently.
    assert main(["watch", "add", "acme/missing", "--db", db_path]) == 1
    assert "not in the local index" in capsys.readouterr().out

    assert main(["watch", "add", "acme/watched", "--db", db_path]) == 0
    assert "Watching acme/watched" in capsys.readouterr().out

    # Watching again updates the note instead of duplicating the row.
    assert (
        main(["watch", "add", "acme/watched", "--note", "keep", "--db", db_path]) == 0
    )
    out = capsys.readouterr().out
    assert "Already watching" in out and "note updated" in out

    assert main(["watch", "list", "--db", db_path]) == 0
    out = capsys.readouterr().out
    assert "acme/watched" in out and "keep" in out and "123" in out

    assert main(["watch", "remove", "acme/watched", "--db", db_path]) == 0
    assert main(["watch", "remove", "acme/watched", "--db", db_path]) == 1
    assert "was not watched" in capsys.readouterr().out


def _seed_watch_index(tmp_path, make_repo):
    """Two watched repos: one fully covered, one lagging behind."""
    from github_tool.db import Database
    from github_tool.models import StarDay, utc_today

    db_path = str(tmp_path / "watch-digest.db")
    database = Database(db_path)
    database.initialize()
    today = utc_today()
    database.upsert_repo(make_repo(2100, "acme/full", stars=200))
    database.upsert_repo(make_repo(2101, "acme/partial", stars=300))
    database.add_watch(2100)
    database.add_watch(2101, note="watch closely")
    database.save_star_days(
        2100, [StarDay(today - timedelta(days=o), 5) for o in range(30)]
    )
    # Only two days of history, five days old: nothing covers the last day.
    database.save_star_days(
        2101, [StarDay(today - timedelta(days=o), 7) for o in range(2, 4)]
    )
    return db_path, today


def test_watch_digest_json_matches_the_web_export(tmp_path, capsys, make_repo):
    """The CLI emits exactly the rows the /watchlist export button returns."""
    from fastapi.testclient import TestClient

    from github_tool.config import Settings
    from github_tool.db import Database
    from github_tool.export import WATCHLIST_COLUMNS
    from github_tool.web.app import create_app

    db_path, today = _seed_watch_index(tmp_path, make_repo)
    settings = Settings(db_path=db_path)
    client = TestClient(create_app(settings, Database(db_path), client=None))

    # The export runs first and never mutates state; the CLI digest advances
    # the baseline after printing, so the export must be read before it.
    payload = client.get("/export.json?view=watchlist").json()
    assert payload["title"] == "Watchlist digest"

    assert main(["watch", "digest", "--db", db_path, "--json"]) == 0
    cli_rows = json.loads(capsys.readouterr().out)
    assert cli_rows
    assert set(cli_rows[0]) == set(WATCHLIST_COLUMNS)
    assert [row["full_name"] for row in cli_rows] == ["acme/full", "acme/partial"]
    assert cli_rows[0]["gain_7d"] == 35 and cli_rows[0]["complete_7d"] is True
    assert cli_rows[0]["gain_30d"] == 150 and cli_rows[0]["complete_30d"] is True
    assert cli_rows[1]["note"] == "watch closely"
    # The lagging repo is flagged, never laundered into a complete number.
    assert cli_rows[1]["stale"] is True and cli_rows[1]["complete_1d"] is False
    # Same keys, same order, same values: the pinned parity.
    assert cli_rows == payload["rows"]

    # The digest advanced the baseline, so an export read *after* it reports
    # the (honest) zero new gains of the same day, not the same table again.
    after = client.get("/export.json?view=watchlist").json()["rows"]
    assert after[0]["gain_7d"] == 0 and after[0]["complete_7d"] is True


def test_watch_digest_rebaselines_on_reset(tmp_path, capsys, make_repo):
    from github_tool.db import Database

    db_path, today = _seed_watch_index(tmp_path, make_repo)
    database = Database(db_path)

    assert main(["watch", "digest", "--db", db_path]) == 0
    capsys.readouterr()
    assert database.watchlist_state()["baseline"] == today.isoformat()

    # A plain re-digest reports only new gains (zero on the same day).
    assert main(["watch", "digest", "--db", db_path]) == 0
    assert "+0" in capsys.readouterr().out

    # --reset forgets the baseline first, so this run reports the ordinary
    # full windows again, then re-baselines from today.
    assert main(["watch", "digest", "--db", db_path, "--reset"]) == 0
    out = capsys.readouterr().out
    assert "+35" in out and "+150" in out
    assert "stale" in out and "acme/partial" in out
    assert database.watchlist_state()["baseline"] == today.isoformat()


# ---------------------------------------------------------------------------
# Phase 20 — Atom feeds for trends
# ---------------------------------------------------------------------------


def test_trends_feed_url_prints_without_opening_the_db_or_network(tmp_path, capsys):
    """--feed-url is pure URL construction: no database file, no network."""
    db_path = tmp_path / "never-created.db"
    code = main(
        [
            "trends",
            "--db",
            str(db_path),
            "--offline",
            "--feed-url",
            "--window",
            "30d",
            "--sort",
            "hot_new",
            "--keyword",
            "rag",
            "--language",
            "Python",
            "--min-stars",
            "10",
            "--limit",
            "25",
        ]
    )
    out = capsys.readouterr().out.strip()
    assert code == 0
    assert out == (
        "/feeds/trends.xml?window=30d&sort=hot_new&min_stars=10"
        "&language=Python&keyword=rag&limit=25"
    )
    # Offline-safe by construction: not even the database was opened.
    assert not db_path.exists()


def test_trends_feed_url_matches_the_web_autodiscovery_link(
    tmp_path, db, capsys, make_repo
):
    """CLI and web build the feed URL from the same TrendFilters vocabulary."""
    from datetime import timedelta

    from github_tool.models import StarDay
    from fastapi.testclient import TestClient

    from github_tool.web.app import create_app
    from test_web import FakeClient, _today

    today = _today()
    db.upsert_repo(make_repo(901, "acme/feed-cli", stars=100), keyword="rag")
    db.save_star_days(901, [StarDay(today - timedelta(days=1), 5)])
    client = TestClient(create_app(db=db, client=FakeClient()))
    page = client.get("/trends?window=7d&keyword=rag")
    link = re.search(r'href="([^"]*feeds/trends\.xml[^"]*)"', page.text).group(1)

    code = main(
        [
            "trends",
            "--feed-url",
            "--window",
            "7d",
            "--keyword",
            "rag",
            "--min-stars",
            "50",
            "--limit",
            "100",
        ]
    )
    out = capsys.readouterr().out.strip()

    assert code == 0
    # The page's link is HTML-escaped and carries the same params in the same
    # canonical order, because both go through feeds.TrendFilters.
    assert html.unescape(link) == out
