"""Tests for the SQLite store."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from github_tool.db import UNSET, Database, SCHEMA_VERSION
from github_tool.models import Repo, StarDay


TODAY = date(2026, 11, 24)


def _repo(repo_id: int = 1, *, name: str | None = None, **overrides) -> Repo:
    full_name = name or f"owner{repo_id}/repo{repo_id}"
    values = dict(
        id=repo_id,
        full_name=full_name,
        url=f"https://github.com/{full_name}",
        description="A demo repository",
        language="Python",
        topics=["rag", "llm"],
        stars=100,
        forks=5,
    )
    values.update(overrides)
    return Repo(**values)


def test_initialize_is_idempotent_and_sets_version(db):
    db.initialize()
    db.initialize()
    with db.connect() as conn:
        row = conn.execute(
            "SELECT value FROM schema_meta WHERE key='version'"
        ).fetchone()
    assert row is not None
    assert int(row["value"]) == SCHEMA_VERSION


def test_upsert_dedupes_by_numeric_id(db):
    first = db.upsert_repo(_repo(1))
    second = db.upsert_repo(_repo(1, stars=200))
    assert first is True
    assert second is False
    assert db.count_repos() == 1
    assert db.get_repo(1).stars == 200


def test_upsert_rename_preserves_readme(db):
    db.upsert_repo(
        _repo(1, name="old/name", readme_text="README body", readme_etag='"etag-1"')
    )
    db.upsert_repo(_repo(1, name="new/name", readme_text=None, readme_etag=None))
    repo = db.get_repo(1)
    assert repo.full_name == "new/name"
    assert repo.readme_text == "README body"
    assert repo.readme_etag == '"etag-1"'
    assert db.get_repo("new/name").id == 1


def test_topics_round_trip(db):
    db.upsert_repo(_repo(2, topics=["database", "sql"]))
    repo = db.get_repo(2)
    assert repo.topics == ["database", "sql"]


def test_fts_search_by_readme_and_description(db):
    db.upsert_repo(
        _repo(
            1,
            description="Vector search engine for embeddings",
            readme_text="This library makes retrieval augmented generation easy.",
        )
    )
    db.upsert_repo(
        _repo(2, description="Unrelated tool", readme_text="Nothing to see here.")
    )

    assert [r.id for r in db.search_fts("retrieval")] == [1]
    assert [r.id for r in db.search_fts("vector")] == [1]
    assert db.search_fts("zzzznotthere") == []


def test_fts_handles_quotes_and_punctuation(db):
    db.upsert_repo(
        _repo(
            1,
            description="A Database toolkit (C++), fast",
            readme_text="Works with PostgreSQL.",
        )
    )
    # These would be FTS5 syntax errors if the input were not sanitised.
    results = db.search_fts('"Database" (C++), toolkit')
    assert [r.id for r in results] == [1]
    assert db.search_fts('"') == []
    assert db.search_fts("!!! ???") == []


def test_keyword_counts(db):
    db.upsert_repo(_repo(1), keyword="rag")
    db.upsert_repo(_repo(2), keyword="rag")
    db.upsert_repo(_repo(3), keyword="llm")
    assert db.keyword_counts() == {"rag": 2, "llm": 1}


def test_keyword_membership_maps_every_repo_to_its_keywords(db):
    db.upsert_repo(_repo(1), keyword="rag")
    db.upsert_repo(_repo(2), keyword="rag")
    db.set_keywords(2, ["llm"])
    db.upsert_repo(_repo(3))

    assert db.keyword_membership() == {1: ["rag"], 2: ["rag", "llm"]}


def test_star_daily_upsert_and_inclusive_window(db):
    db.upsert_repo(_repo(1))
    db.save_star_days(
        1,
        [
            StarDay(TODAY, 5),
            StarDay(TODAY - timedelta(days=6), 11),
            StarDay(TODAY - timedelta(days=10), 99),
        ],
    )
    db.save_star_days(1, [StarDay(TODAY, 7)])  # upsert replaces today's row

    rows, total = db.sum_star_days(1, 7, today=TODAY)
    assert rows == 2
    assert total == 18  # 7 + 11, the 10-day-old row is outside the window

    stored = db.get_star_days(1, since=TODAY - timedelta(days=6), until=TODAY)
    assert [(d.day, d.gained) for d in stored] == [
        (TODAY - timedelta(days=6), 11),
        (TODAY, 7),
    ]


def test_snapshot_fallback_and_count(db):
    db.upsert_repo(_repo(1))
    assert db.snapshot_gain(1, 7, today=TODAY) is None
    db.save_snapshot(1, 100, 1, day=TODAY - timedelta(days=7))
    db.save_snapshot(1, 150, 2, day=TODAY)
    assert db.snapshot_count(1) == 2
    assert db.snapshot_gain(1, 7, today=TODAY) == 50

    db.save_snapshot(1, 160, 3, day=TODAY)  # upsert same day
    assert db.snapshot_count(1) == 2
    assert db.snapshot_gain(1, 7, today=TODAY) == 60


def test_crawl_run_lifecycle(db):
    run_id = db.start_run("ai")
    run = db.get_run(run_id)
    assert run["profile"] == "ai"
    assert run["status"] == "running"
    assert db.latest_run()["id"] == run_id

    db.add_slices(
        run_id,
        [
            {
                "query": "topic:rag language:Python",
                "keyword": "rag",
                "language": "Python",
                "total_count": 5,
            },
            {
                "query": "topic:llm language:Python",
                "keyword": "llm",
                "language": "Python",
                "total_count": 900,
            },
        ],
    )
    pending = db.pending_slices(run_id)
    assert [p["query"] for p in pending] == [
        "topic:rag language:Python",
        "topic:llm language:Python",
    ]

    db.update_slice(pending[0]["id"], status="done", pages_done=1)
    db.update_slice(pending[1]["id"], status="failed", error="boom")
    assert [p["query"] for p in db.pending_slices(run_id)] == [
        "topic:llm language:Python"
    ]
    assert db.slice_counts(run_id) == {"done": 1, "failed": 1}

    db.update_run(
        run_id, status="done", cursor='{"next": 2}', finished_at="2026-11-24T00:00:00Z"
    )
    run = db.get_run(run_id)
    assert run["status"] == "done"
    assert run["cursor"] == '{"next": 2}'
    assert run["finished_at"] == "2026-11-24T00:00:00Z"


def test_saved_searches_upsert_list_delete(db):
    db.save_search("Weekly RAG", {"keyword": "rag", "window": "7d"})
    db.save_search("Weekly RAG", {"keyword": "rag", "window": "30d"})
    db.save_search("LLM", {"keyword": "llm"})

    saved = db.list_saved_searches()
    assert [s["name"] for s in saved] == ["LLM", "Weekly RAG"]
    rag = next(s for s in saved if s["name"] == "Weekly RAG")
    assert rag["params"]["window"] == "30d"

    assert db.delete_saved_search("LLM") is True
    assert db.delete_saved_search("LLM") is False
    assert [s["name"] for s in db.list_saved_searches()] == ["Weekly RAG"]


def test_http_cache_round_trip(db):
    assert db.get_http_cache("https://api.github.com/x") is None
    db.put_http_cache("https://api.github.com/x", '"abc"', '{"ok": true}')
    assert db.get_http_cache("https://api.github.com/x") == ('"abc"', '{"ok": true}')

    db.put_http_cache("https://api.github.com/x", '"def"', '{"ok": false}')
    assert db.get_http_cache("https://api.github.com/x") == ('"def"', '{"ok": false}')


def test_extraction_tables_replace_get_and_mark_status(db):
    db.upsert_repo(_repo(1))
    db.replace_install_commands(
        1,
        [
            {"cmd": "pip install demo", "source_line": 3, "confidence": "high"},
            {
                "cmd": "python -m demo",
                "source_line": 5,
                "confidence": "low",
                "command_type": "run",
            },
        ],
    )
    commands = db.get_install_commands(1)
    assert [c["cmd"] for c in commands] == ["pip install demo", "python -m demo"]
    assert commands[1]["command_type"] == "run"

    db.replace_install_commands(
        1, [{"cmd": "uv pip install demo", "source_line": 3, "confidence": "medium"}]
    )
    assert [c["cmd"] for c in db.get_install_commands(1)] == ["uv pip install demo"]

    db.replace_hw_requirements(
        1,
        [{"gpu": True, "vram_gb": 24.0, "source_line": 7, "confidence": "medium"}],
    )
    reqs = db.get_hw_requirements(1)
    assert len(reqs) == 1
    assert reqs[0]["vram_gb"] == 24.0

    assert db.extraction_status(1)["extracted_at"] is None
    db.mark_extracted(1, "hash-abc")
    status = db.extraction_status(1)
    assert status["readme_hash"] == "hash-abc"
    assert status["extracted_at"]


def test_export_rows_filters(db):
    db.upsert_repo(_repo(1, language="Python", stars=500))
    db.upsert_repo(_repo(2, language="Rust", stars=50))
    db.upsert_repo(_repo(3, language="Python", stars=5, archived=True))
    db.upsert_repo(_repo(4, language="Python", stars=900, fork=True))

    names = [r["full_name"] for r in db.export_rows(language="Python")]
    assert names == ["owner1/repo1"]

    assert {r["id"] for r in db.export_rows(min_stars=50)} == {1, 2}
    assert {r["id"] for r in db.export_rows(min_stars=50, include_forks=True)} == {
        1,
        2,
        4,
    }
    assert {
        r["id"] for r in db.export_rows(language="Python", include_archived=True)
    } == {1, 3}
    assert {r["id"] for r in db.export_rows(language="Python", include_forks=True)} == {
        1,
        4,
    }

    rows = db.export_rows(limit=2)
    assert len(rows) == 2
    assert {
        "id",
        "full_name",
        "url",
        "description",
        "language",
        "stars",
        "forks",
        "license",
    } <= set(rows[0])


def test_search_history_is_separate_from_named_saves(db):
    db.save_search("Weekly RAG", {"keyword": "rag"})
    db.record_search(
        {"keyword": "rag", "source": "local", "language": ["Python"]},
        source="local",
        result_count=3,
    )
    db.record_search({"keyword": "llm", "source": "api"}, source="api", result_count=8)

    history = db.list_search_history()
    assert [entry["source"] for entry in history] == ["api", "local"]
    assert history[0]["params"] == {"keyword": "llm", "source": "api"}
    assert history[1]["result_count"] == 3
    assert [s["name"] for s in db.list_saved_searches()] == ["Weekly RAG"]

    assert db.clear_search_history() == 2
    assert db.list_search_history() == []
    assert [s["name"] for s in db.list_saved_searches()] == ["Weekly RAG"]


def test_crawl_job_claim_is_single_flight_and_updates(db):
    params = {"profile": "ai", "max_slices": 1}
    claimed = db.claim_crawl_job("job-1", "ai", params)
    assert claimed is not None
    assert claimed["status"] == "queued"
    assert db.claim_crawl_job("job-2", "ai", params) is None
    assert db.active_crawl_job()["id"] == "job-1"

    db.update_crawl_job(
        "job-1",
        status="running",
        phase="crawling",
        run_id="run-1",
        summary={"slices_done": 1, "repos_inserted": 2, "repos_updated": 1},
    )
    job = db.get_crawl_job("job-1")
    assert job["status"] == "running"
    assert job["run_id"] == "run-1"
    assert job["summary"]["repos_updated"] == 1
    assert job["params"] == params

    db.update_crawl_job(
        "job-1",
        status="completed",
        phase="done",
        summary={"slices_done": 1},
        finished_at="2026-11-28T00:00:00Z",
    )
    assert db.active_crawl_job() is None
    assert db.get_crawl_job("job-1")["status"] == "completed"
    assert db.claim_crawl_job("job-3", "ai", params) is not None


def test_initialize_upgrades_schema_version_and_adds_phase11_tables(tmp_path):
    from github_tool.db import Database

    path = tmp_path / "old.db"
    database = Database(path)
    database.initialize()
    with database.connect() as conn:
        conn.execute("DROP TABLE search_history")
        conn.execute("DROP TABLE crawl_jobs")
        conn.execute("DELETE FROM schema_meta WHERE key='version'")
        conn.execute("INSERT INTO schema_meta(key, value) VALUES('version', '1')")

    database.initialize()
    with database.connect() as conn:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        version = conn.execute(
            "SELECT value FROM schema_meta WHERE key='version'"
        ).fetchone()[0]
    assert {"search_history", "crawl_jobs"} <= tables
    # Version 4 adds the custom_keywords table (crawler backend admin panel;
    # purely additive, no data migration needed).
    assert int(version) == SCHEMA_VERSION == 4
    # Phase 16 rides along in the same additive upgrade.
    assert {"hf_repos", "hf_repo_keywords", "hf_daily"} <= tables


def test_stale_crawl_job_is_released_and_run_lookup_is_time_bounded(db):
    assert db.claim_crawl_job("stale", "ai", {"profile": "ai"}) is not None
    with db.connect() as conn:
        conn.execute(
            "UPDATE crawl_jobs SET updated_at='2020-01-01T00:00:00Z' WHERE id='stale'"
        )
    assert db.reap_stale_crawl_jobs() == 1
    assert db.active_crawl_job() is None
    stale = db.get_crawl_job("stale")
    assert stale["status"] == "failed"
    assert "restart" in stale["error"]

    run_id = db.start_run("ai")
    assert db.latest_run_since("2020-01-01T00:00:00Z")["id"] == run_id
    assert db.latest_run_since("2100-01-01T00:00:00Z") is None


def test_claim_reaps_stale_job_before_checking_single_flight(db):
    assert db.claim_crawl_job("old", "ai", {"profile": "ai"}) is not None
    with db.connect() as conn:
        conn.execute(
            "UPDATE crawl_jobs SET updated_at='2020-01-01T00:00:00Z' WHERE id='old'"
        )

    assert db.claim_crawl_job("new", "ai", {"profile": "ai"}) is not None

    assert db.get_crawl_job("old")["status"] == "failed"
    assert db.active_crawl_job()["id"] == "new"


def test_list_repos_without_readme_skips_readme_text(db):
    db.upsert_repo(_repo(1, name="acme/readme", readme_text="README body"))
    db.upsert_repo(_repo(2, name="acme/other", readme_text="", language="Go"))

    with_readme = db.list_repos(limit=10)
    summaries = db.list_repos(limit=10, with_readme=False)

    assert [r.full_name for r in with_readme] == [r.full_name for r in summaries]
    assert with_readme[0].readme_text == "README body"
    # Ranking and listing only need metadata; the projection must still map a
    # complete Repo for every other column.
    assert summaries[0].readme_text is None
    assert (summaries[0].stars, summaries[0].language, summaries[0].full_name) == (
        100,
        "Python",
        "acme/readme",
    )


def test_search_fts_ids_and_repos_by_ids(db):
    db.upsert_repo(_repo(1, name="acme/vector-db", readme_text="vector database"))
    db.upsert_repo(_repo(2, name="acme/http", readme_text="plain http server"))

    ids = db.search_fts_ids("vector", limit=10)
    assert ids == [1]

    repos = db.repos_by_ids(ids + [999])
    assert [r.full_name for r in repos] == ["acme/vector-db"]
    assert repos[0].readme_text == "vector database"


def test_count_fts_matches_honours_browse_filters(db):
    db.upsert_repo(
        _repo(1, name="acme/py", readme_text="vector store", language="Python")
    )
    db.upsert_repo(_repo(2, name="acme/go", readme_text="vector store", language="Go"))
    db.upsert_repo(
        _repo(3, name="acme/archived", readme_text="vector store", archived=True)
    )

    assert db.count_fts_matches("vector") == 2
    assert db.count_fts_matches("vector", languages=["Python"]) == 1
    assert db.count_fts_matches("vector", include_archived=True) == 3
    assert db.count_fts_matches("nope") == 0


def test_export_rows_by_ids_preserves_requested_order(db):
    db.upsert_repo(_repo(1, name="acme/a"))
    db.upsert_repo(_repo(2, name="acme/b"))

    rows = db.export_rows_by_ids([2, 1])

    assert [row["full_name"] for row in rows] == ["acme/b", "acme/a"]
    assert set(rows[0]) == {
        "id",
        "full_name",
        "url",
        "description",
        "language",
        "stars",
        "forks",
        "license",
        "created_at",
        "pushed_at",
        "archived",
        "fork",
    }
    assert db.export_rows_by_ids([]) == []


# ------------------------------------------------------- Phase 19: watchlist
def test_watchlist_roundtrip(db):
    db.upsert_repo(_repo(1, name="acme/watched"))
    db.upsert_repo(_repo(2, name="acme/other"))

    assert db.add_watch(1, note="keep an eye") is True
    # Re-watching updates the note and keeps "watched since" honest.
    assert db.add_watch(1, note="updated note") is False
    assert db.is_watched(1) is True
    assert db.is_watched(2) is False

    rows = db.list_watchlist()
    assert [row["full_name"] for row in rows] == ["acme/watched"]
    assert rows[0]["note"] == "updated note"
    assert rows[0]["stars"] == 100
    assert db.watched_ids() == {1}

    assert db.remove_watch("acme/watched") is True
    assert db.is_watched(1) is False
    assert db.remove_watch(2) is False  # never watched


def test_add_watch_without_a_note_keeps_the_existing_note(db):
    """Re-watching without a note must not erase what was written before."""
    db.upsert_repo(_repo(1))
    db.add_watch(1, note="keep an eye")

    db.add_watch(1)

    assert db.list_watchlist()[0]["note"] == "keep an eye"
    # An explicit new note still replaces the old one.
    db.add_watch(1, note="fresh note")
    assert db.list_watchlist()[0]["note"] == "fresh note"


def test_watchlist_tables_are_an_additive_migration(tmp_path):
    path = tmp_path / "old.db"
    database = Database(path)
    database.initialize()
    with database.connect() as conn:
        conn.execute("DROP TABLE watchlist")
        conn.execute("DROP TABLE watchlist_state")

    database.initialize()
    with database.connect() as conn:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
    assert {"watchlist", "watchlist_state"} <= tables


def test_watchlist_watch_dies_with_its_repo(db):
    """The FK cascade keeps a deleted repo from leaving an orphaned watch."""
    db.upsert_repo(_repo(1))
    db.add_watch(1)
    with db.connect() as conn:
        conn.execute("DELETE FROM repos WHERE id=1")
    assert db.list_watchlist() == []
    assert db.watched_ids() == set()


def test_watchlist_state_roundtrip(db):
    from datetime import date

    assert db.watchlist_state() == {"baseline": None, "last_digest": None}
    db.record_digest(date(2026, 11, 24))
    state = db.watchlist_state()
    assert state["baseline"] == "2026-11-24"
    assert state["last_digest"]
    # Reset clears both rows rather than writing empty strings.
    db.set_watchlist_state(baseline=None)
    assert db.watchlist_state() == {"baseline": None, "last_digest": None}


# ---------------------------------------------------------- github accounts
def test_add_and_list_github_accounts_never_leak_the_token(db):
    db.add_github_account("main", "ghp_aaaa1111")
    db.add_github_account("backup", "ghp_bbbb2222")
    accounts = db.list_github_accounts()
    assert [a["label"] for a in accounts] == ["main", "backup"]
    assert [a["token_tail"] for a in accounts] == ["1111", "2222"]
    assert [a["status"] for a in accounts] == ["unverified", "unverified"]
    # The projection drops the raw token at the single mapping point; assert
    # that no full token string appears anywhere in the list output.
    dumped = repr(accounts)
    assert "ghp_" not in dumped
    assert "aaaa1111" not in dumped and "bbbb2222" not in dumped
    assert "token" not in accounts[0]


def test_add_github_account_rejects_duplicates_with_ui_friendly_errors(db):
    db.add_github_account("main", "ghp_aaaa1111")
    with pytest.raises(ValueError) as label_error:
        db.add_github_account("main", "ghp_bbbb2222")
    assert "label" in str(label_error.value)
    with pytest.raises(ValueError) as token_error:
        db.add_github_account("spare", "ghp_aaaa1111")
    # The duplicate-token message identifies the token only by its tail.
    assert "1111" in str(token_error.value)
    assert "ghp_" not in str(token_error.value)
    with pytest.raises(ValueError):
        db.add_github_account("", "ghp_cccc3333")
    with pytest.raises(ValueError):
        db.add_github_account("empty", "  ")
    assert db.list_github_accounts() == [
        {
            "id": 1,
            "label": "main",
            "token_tail": "1111",
            "status": "unverified",
            "error": None,
            "core_remaining": None,
            "core_limit": None,
            "core_reset": None,
            "search_remaining": None,
            "search_limit": None,
            "search_reset": None,
            "checked_at": None,
            "created_at": db.list_github_accounts()[0]["created_at"],
        }
    ]


def test_delete_github_account_returns_whether_a_row_went_away(db):
    db.add_github_account("main", "ghp_aaaa1111")
    db.add_github_account("backup", "ghp_bbbb2222")
    assert db.delete_github_account(2) is True
    assert db.delete_github_account(2) is False
    assert [a["label"] for a in db.list_github_accounts()] == ["main"]


def test_github_account_tokens_are_ordered_by_registration(db):
    db.add_github_account("second", "ghp_bbbb2222")
    db.add_github_account("first", "ghp_aaaa1111")
    db.add_github_account("third", "ghp_cccc3333")
    # id order, not label order: this is the rotation order the client uses.
    assert db.list_github_account_tokens() == [
        "ghp_bbbb2222",
        "ghp_aaaa1111",
        "ghp_cccc3333",
    ]
    assert db.delete_github_account(2)
    assert db.list_github_account_tokens() == ["ghp_bbbb2222", "ghp_cccc3333"]


def test_update_github_account_status_sets_only_provided_fields(db):
    account = db.add_github_account("main", "ghp_aaaa1111")
    db.update_github_account_status(
        account["id"],
        status="ok",
        core_remaining=4999,
        core_limit=5000,
        core_reset="2026-11-24T12:00:00Z",
        checked_at="2026-11-24T11:00:00Z",
    )
    row = db.list_github_accounts()[0]
    assert row["status"] == "ok"
    assert row["core_remaining"] == 4999
    assert row["core_limit"] == 5000
    assert row["core_reset"] == "2026-11-24T12:00:00Z"
    assert row["checked_at"] == "2026-11-24T11:00:00Z"
    # Fields the probe did not report stay untouched (search_* are still None).
    assert row["search_remaining"] is None and row["search_limit"] is None
    assert row["error"] is None

    # A second, narrower update must not erase what the first wrote.
    db.update_github_account_status(account["id"], search_limit=30)
    row = db.list_github_accounts()[0]
    assert row["core_remaining"] == 4999 and row["search_limit"] == 30


def test_update_github_account_status_clears_error_with_unset_sentinel(db):
    account = db.add_github_account("main", "ghp_aaaa1111")
    db.update_github_account_status(account["id"], status="invalid", error="401 bad credentials")
    assert db.list_github_accounts()[0]["error"] == "401 bad credentials"

    # error=None means "not provided": the stale error must survive.
    db.update_github_account_status(account["id"], status="ok")
    assert db.list_github_accounts()[0]["error"] == "401 bad credentials"

    # error=UNSET means "clear to NULL": the probe-success wipe.
    db.update_github_account_status(account["id"], error=UNSET, search_reset=None)
    row = db.list_github_accounts()[0]
    assert row["error"] is None and row["status"] == "ok"
    # A None kwarg for search_reset was "not provided", not a clear.
    assert row["search_reset"] is None  # was never set in the first place
    db.update_github_account_status(account["id"], search_reset="2026-11-24T12:00:00Z")
    db.update_github_account_status(account["id"], search_reset=UNSET)
    assert db.list_github_accounts()[0]["search_reset"] is None


def test_update_github_account_status_refuses_unknown_status_and_id(db):
    account = db.add_github_account("main", "ghp_aaaa1111")
    with pytest.raises(ValueError):
        db.update_github_account_status(account["id"], status="maybe")
    with pytest.raises(ValueError):
        db.update_github_account_status(account["id"], status=UNSET)
    with pytest.raises(ValueError):
        db.update_github_account_status(999, status="ok")
    assert db.list_github_accounts()[0]["status"] == "unverified"


def test_github_accounts_table_survives_an_old_database(tmp_path):
    """A database created before the accounts table gains it on initialize()."""
    path = tmp_path / "old-accounts.db"
    database = Database(path)
    database.initialize()
    with database.connect() as conn:
        conn.execute("DROP TABLE github_accounts")
    database.initialize()  # additive: the table is recreated, nothing else moves
    database.add_github_account("main", "ghp_aaaa1111")
    assert [a["token_tail"] for a in database.list_github_accounts()] == ["1111"]


def test_invalid_accounts_are_excluded_from_crawler_tokens(db):
    """A token a probe rejected (401) must not reach the crawler pool — but
    the probe route itself still reads it so a recovered token can come back."""
    healthy = db.add_github_account("healthy", "ghp_aaaa1111")
    db.add_github_account("revoked", "ghp_bbbb2222")
    db.update_github_account_status(
        db.list_github_accounts()[1]["id"], status="invalid", error="401"
    )
    assert db.list_github_account_tokens() == ["ghp_aaaa1111"]
    # The probe path opts back in to every raw token, invalid or not.
    assert db.list_github_account_tokens(include_invalid=True) == [
        "ghp_aaaa1111",
        "ghp_bbbb2222",
    ]
    # Flipping the status back to ok restores the crawler pool: recovery works.
    db.update_github_account_status(healthy["id"], status="invalid", error="401")
    assert db.list_github_account_tokens() == []
    db.update_github_account_status(
        healthy["id"], status="ok", error=UNSET
    )
    assert db.list_github_account_tokens() == ["ghp_aaaa1111"]
