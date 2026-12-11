"""Tests for the Phase 16 Hugging Face tables: schema v3, upserts, FTS, windows."""

from __future__ import annotations

from datetime import date, timedelta


from github_tool.db import SCHEMA_VERSION, Database
from github_tool.models import HFRepo, utc_today


def make_hf_repo(repo_id="acme/widget", kind="model", **kwargs) -> HFRepo:
    defaults = dict(
        author="acme",
        likes=100,
        downloads=5000,
        pipeline_tag="text-generation",
        library_name="transformers",
        tags=["transformers", "text-generation"],
        description="A demo model card",
        created_at="2026-01-05T00:00:00Z",
        last_modified="2026-11-20T00:00:00Z",
    )
    defaults.update(kwargs)
    return HFRepo(repo_id=repo_id, kind=kind, **defaults)


# ------------------------------------------------------------------- schema v4
def test_schema_version_is_current_and_hf_tables_exist(db):
    with db.connect() as conn:
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        version = conn.execute(
            "SELECT value FROM schema_meta WHERE key='version'"
        ).fetchone()[0]
        triggers = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger'"
            )
        }
    # v4 adds the crawler backend's custom_keywords table (purely additive).
    assert SCHEMA_VERSION == 4
    assert int(version) == 4
    assert {"hf_repos", "hf_repo_keywords", "hf_daily", "hf_fts"} <= tables
    # The FTS table is kept in sync by triggers, exactly like repos_fts.
    assert {"hf_ai", "hf_ad", "hf_au"} <= triggers


def test_initialize_upgrades_a_v2_database_to_the_hf_tables(tmp_path):
    path = tmp_path / "old.db"
    database = Database(path)
    database.initialize()
    with database.connect() as conn:
        for table in ("hf_repos", "hf_repo_keywords", "hf_daily", "hf_fts"):
            conn.execute(f"DROP TABLE IF EXISTS {table}")
        for trigger in ("hf_ai", "hf_ad", "hf_au"):
            conn.execute(f"DROP TRIGGER IF EXISTS {trigger}")
        conn.execute("PRAGMA user_version = 2")
        conn.execute("DELETE FROM schema_meta WHERE key='version'")
        conn.execute("INSERT INTO schema_meta(key, value) VALUES('version', '2')")

    database.initialize()
    with database.connect() as conn:
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        version = int(
            conn.execute(
                "SELECT value FROM schema_meta WHERE key='version'"
            ).fetchone()[0]
        )
        user_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    assert {"hf_repos", "hf_repo_keywords", "hf_daily", "hf_fts"} <= tables
    assert version == SCHEMA_VERSION
    assert user_version == SCHEMA_VERSION


def test_hf_migration_is_additive_only_and_keeps_existing_rows(db):
    repo = make_hf_repo()
    assert db.upsert_hf_repo(repo) is True
    # Running the additive migration again must not drop or duplicate anything.
    with db.connect() as conn:
        conn.executescript("")
    db.initialize()
    assert db.count_hf_repos() == 1
    assert db.get_hf_repo(repo.repo_id).likes == 100


# ----------------------------------------------------------------------- upserts
def test_upsert_hf_repo_is_idempotent_and_updates_the_row(db):
    repo = make_hf_repo()
    assert db.upsert_hf_repo(repo) is True
    assert db.upsert_hf_repo(repo) is False

    fresh = make_hf_repo(likes=250, downloads=9000)
    assert db.upsert_hf_repo(fresh) is False
    stored = db.get_hf_repo("acme/widget")
    assert stored.likes == 250 and stored.downloads == 9000
    assert db.count_hf_repos() == 1


def test_upsert_hf_repo_stores_keyword_membership_and_tags(db):
    repo = make_hf_repo()
    db.upsert_hf_repo(repo, keyword="rag")
    stored = db.get_hf_repo(repo.repo_id)
    assert stored.tags == ["transformers", "text-generation"]
    assert db.hf_keyword_membership() == {("acme/widget", "model"): ["rag"]}


def test_hf_repos_have_a_unique_id_per_kind(db):
    """The same owner/name can exist as a model and as a dataset."""
    db.upsert_hf_repo(make_hf_repo("acme/data", kind="model"))
    db.upsert_hf_repo(make_hf_repo("acme/data", kind="dataset", likes=5))
    assert db.count_hf_repos() == 2
    assert db.list_hf_repos(kind="dataset", limit=10)[0].likes == 5


def test_list_hf_repos_filters_by_kind_and_popularity(db):
    db.upsert_hf_repo(make_hf_repo("acme/a", likes=10))
    db.upsert_hf_repo(make_hf_repo("acme/b", likes=500, downloads=10))
    db.upsert_hf_repo(make_hf_repo("acme/c", kind="space", likes=999, sdk="gradio"))

    rows = db.list_hf_repos(limit=10)
    assert [r.repo_id for r in rows] == ["acme/c", "acme/b", "acme/a"]
    assert [r.repo_id for r in db.list_hf_repos(kind="model", limit=10)] == [
        "acme/b",
        "acme/a",
    ]
    assert [r.repo_id for r in db.list_hf_repos(kind="space", limit=10)] == ["acme/c"]
    assert [r.repo_id for r in db.list_hf_repos(min_likes=400, limit=10)] == [
        "acme/c",
        "acme/b",
    ]


def test_list_hf_repos_filters_by_pipeline_tag_library_and_gated(db):
    db.upsert_hf_repo(make_hf_repo("acme/a", pipeline_tag="text-generation"))
    db.upsert_hf_repo(
        make_hf_repo("acme/b", pipeline_tag="text2text-generation", library_name="peft")
    )
    db.upsert_hf_repo(
        make_hf_repo(
            "acme/c",
            gated="auto",
            pipeline_tag="text-classification",
            library_name=None,
        )
    )

    assert [
        r.repo_id for r in db.list_hf_repos(pipeline_tag="text2text-generation")
    ] == ["acme/b"]
    assert [r.repo_id for r in db.list_hf_repos(library_name="transformers")] == [
        "acme/a"
    ]
    assert [r.repo_id for r in db.list_hf_repos(gated_only=True)] == ["acme/c"]


def test_hf_fts_matches_repo_id_description_and_tags(db):
    db.upsert_hf_repo(
        make_hf_repo(
            "acme/widget", description="retrieval augmented demo", tags=["customcode"]
        )
    )
    db.upsert_hf_repo(make_hf_repo("acme/other", description="unrelated"))

    hits = db.search_hf_fts("augmented")
    assert [r.repo_id for r in hits] == ["acme/widget"]
    assert [r.repo_id for r in db.search_hf_fts("widget")] == ["acme/widget"]
    assert [r.repo_id for r in db.search_hf_fts("customcode")] == ["acme/widget"]


def test_hf_fts_is_kept_in_sync_by_the_triggers(db):
    db.upsert_hf_repo(make_hf_repo("acme/widget", description="first text"))
    db.upsert_hf_repo(make_hf_repo("acme/widget", description="second text"))
    assert [r.repo_id for r in db.search_hf_fts("first")] == []
    assert [r.repo_id for r in db.search_hf_fts("second")] == ["acme/widget"]
    db.delete_hf_repo("acme/widget")
    assert db.search_hf_fts("second") == []


def test_hf_fts_query_is_quoted_so_a_quote_cannot_break_the_match(db):
    db.upsert_hf_repo(make_hf_repo("acme/widget"))
    # A malformed FTS expression must not raise; it simply matches nothing.
    assert db.search_hf_fts('"' + "'" * 3) == []


# ------------------------------------------------------------------- daily rows
def test_save_hf_daily_is_idempotent_and_overwrites_the_day(db):
    db.upsert_hf_repo(make_hf_repo())
    today = utc_today()
    db.save_hf_daily("acme/widget", "model", "likes", today, 100)
    db.save_hf_daily("acme/widget", "model", "likes", today, 100)
    db.save_hf_daily("acme/widget", "model", "likes", today, 140)
    rows = db.hf_daily_rows("acme/widget", "likes", 1)
    assert [(r.day, r.value) for r in rows] == [(today, 140)]


def test_hf_daily_rows_are_ordered_and_bounded_by_the_window(db, today):
    db.upsert_hf_repo(make_hf_repo())
    for offset, value in ((30, 10), (7, 60), (1, 90), (0, 100)):
        db.save_hf_daily(
            "acme/widget", "model", "likes", today - timedelta(days=offset), value
        )
    # One row per repo per day per counter: another counter is its own series.
    db.save_hf_daily("acme/widget", "model", "downloads", today, 5000)

    likes = db.hf_daily_rows("acme/widget", "likes", 7, today=today)
    # A 7-day window covers today and the six days before it, so the row from
    # seven days ago is outside it and the one from thirty days ago is long gone.
    assert [(r.day, r.value) for r in likes] == [
        (today - timedelta(days=1), 90),
        (today, 100),
    ]
    assert db.hf_daily_rows("acme/widget", "downloads", 1, today=today)[0].value == 5000


def test_bulk_hf_windows_covers_every_counter_from_one_pass(db, today):
    db.upsert_hf_repo(make_hf_repo("acme/a"))
    db.upsert_hf_repo(make_hf_repo("acme/b"))
    for offset in range(8):
        db.save_hf_daily(
            "acme/a",
            "model",
            "likes",
            today - timedelta(days=offset),
            50 + (7 - offset),
        )
        db.save_hf_daily(
            "acme/a",
            "model",
            "downloads",
            today - timedelta(days=offset),
            1000 + 10 * (7 - offset),
        )
        db.save_hf_daily("acme/b", "model", "likes", today - timedelta(days=offset), 5)

    windows = db.bulk_hf_windows(
        ["acme/a", "acme/b"],
        counters=("likes", "downloads"),
        windows=(1, 7),
        today=today,
        created_by_id={"acme/a": None, "acme/b": None},
    )
    assert windows["acme/a"]["likes"][1] == (1, True)
    # Eight stored days bracket a seven-day window exactly.
    assert windows["acme/a"]["likes"][7] == (7, True)
    assert windows["acme/a"]["downloads"][7] == (70, True)
    # No stored download rows at all: nothing invented.
    assert windows["acme/b"]["downloads"][1] == (0, False)
    assert windows["acme/b"]["downloads"][7] == (0, False)


def test_bulk_hf_windows_matches_the_single_repo_read(db, today):
    """The bulk read is the one-pass path a page uses; it must not disagree."""
    db.upsert_hf_repo(make_hf_repo("acme/solo"))
    for offset, value in ((7, 10), (6, 12), (0, 40)):
        db.save_hf_daily(
            "acme/solo", "model", "likes", today - timedelta(days=offset), value
        )

    single = db.hf_windows("acme/solo", "likes", (1, 7), today=today)
    bulk = db.bulk_hf_windows(
        ["acme/solo"], counters=("likes",), windows=(1, 7), today=today
    )
    assert single == bulk["acme/solo"]
    # A baseline from seven days ago brackets the window; a one-day window has no
    # recent baseline, so it reports the observed change instead of a guess.
    assert single["likes"][7] == (30, True)
    assert single["likes"][1] == (0, False)


def test_partial_hf_history_is_not_a_complete_window(db, today):
    """The incomplete-data-last rule, mirrored from trends.star_gain."""
    db.upsert_hf_repo(make_hf_repo("acme/partial"))
    # Only three of the seven days: a real gain, but not a seven-day window.
    for offset, value in ((2, 100), (1, 130), (0, 160)):
        db.save_hf_daily(
            "acme/partial", "model", "likes", today - timedelta(days=offset), value
        )

    assert db.hf_windows("acme/partial", "likes", (7,), today=today)["likes"][7] == (
        60,
        False,
    )
    assert db.hf_windows("acme/partial", "likes", (1,), today=today)["likes"][1] == (
        30,
        True,
    )


def test_hf_windows_credits_a_repo_created_inside_the_window(db, today):
    """A repo born inside the window has all the history the window can hold."""
    db.upsert_hf_repo(
        make_hf_repo("acme/baby", created_at=today.isoformat() + "T00:00:00Z")
    )
    db.save_hf_daily("acme/baby", "model", "likes", today, 12)
    db.save_hf_daily("acme/baby", "model", "likes", today - timedelta(days=1), 4)

    windows = db.hf_windows(
        "acme/baby",
        "likes",
        (7,),
        today=today,
        created=date.fromisoformat(db.get_hf_repo("acme/baby").created_at[:10]),
    )
    assert windows["likes"][7] == (8, True)


def test_hf_daily_day_count_reports_stored_coverage(db, today):
    db.upsert_hf_repo(make_hf_repo("acme/count"))
    for offset in range(3):
        db.save_hf_daily(
            "acme/count", "model", "likes", today - timedelta(days=offset), 10
        )
    assert db.hf_daily_day_count("acme/count", "likes", 7, today=today) == 3


# -------------------------------------------------------------- cross-source link
def test_hf_repo_remembers_the_explicit_github_link(db):
    db.upsert_hf_repo(make_hf_repo())
    db.link_hf_repo_github("acme/widget", "Stability-AI/generative-models")
    assert (
        db.get_hf_repo("acme/widget").github_full_name
        == "Stability-AI/generative-models"
    )
    assert [
        r.repo_id for r in db.hf_repos_for_github("Stability-AI/generative-models")
    ] == ["acme/widget"]


def test_github_links_are_case_insensitive_on_lookup(db):
    db.upsert_hf_repo(make_hf_repo())
    db.link_hf_repo_github("acme/widget", "acme/Repo")
    assert [r.repo_id for r in db.hf_repos_for_github("ACME/repo")] == ["acme/widget"]


def test_no_github_link_is_stored_when_the_card_names_none(db):
    db.upsert_hf_repo(make_hf_repo())
    assert db.get_hf_repo("acme/widget").github_full_name is None
    assert db.hf_repos_for_github("anything/at-all") == []


def test_linking_an_unknown_hf_repo_is_a_no_op(db):
    db.link_hf_repo_github("nope/missing", "owner/repo")
    assert db.count_hf_repos() == 0


def test_counts_by_kind_summarises_the_index(db):
    db.upsert_hf_repo(make_hf_repo("acme/a"))
    db.upsert_hf_repo(make_hf_repo("acme/b"))
    db.upsert_hf_repo(make_hf_repo("acme/c", kind="dataset"))
    assert db.hf_counts_by_kind() == {"model": 2, "dataset": 1}


def test_hf_repo_parameters_are_never_interpolated_into_sql(db):
    """A hostile id must be bound as a value, not spliced into the statement."""
    hostile = "acme/x'; DROP TABLE hf_repos;--"
    db.upsert_hf_repo(make_hf_repo(hostile))
    assert db.get_hf_repo(hostile).repo_id == hostile
    assert db.delete_hf_repo(hostile) is True
    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM hf_repos").fetchone()[0] == 0
