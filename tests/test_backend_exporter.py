"""Exporter + rebuild tests — fakeredis and temp SQLite DBs, no live services.

Every test runs without Redis, RabbitMQ, network, or the real repository
checkout: Redis is ``fakeredis``, the committed DB and README shards live in
``tmp_path``, and the git flow is exercised either against a throwaway
``git init`` repo (no remote, so a push attempt fails harmlessly) or skipped
entirely via the git-skip paths. The rebuild is verified by counting rows and
querying FTS against the restore.
"""

from __future__ import annotations

import gzip
import json
import sqlite3
import subprocess
from pathlib import Path

import fakeredis
import pytest

from backend import exporter as exporter_mod
from backend.config import BackendConfig
from backend.exporter import (
    EXPORT_REQUESTED_KEY,
    README_CURSOR_KEY,
    Exporter,
)
from backend.rebuild import rebuild
from backend.store import Store, repo_new_key, readme_key, repo_key

# ----------------------------------------------------------------- fixtures


@pytest.fixture
def r() -> fakeredis.FakeStrictRedis:
    return fakeredis.FakeStrictRedis(decode_responses=True)


def make_config(tmp_path: Path, **overrides) -> BackendConfig:
    defaults = dict(
        db_path=tmp_path / "db" / "github-tool.db",
        readme_dir=tmp_path / "db" / "readmes",
        local_db=tmp_path / "local" / "github-tool.db",
    )
    defaults.update(overrides)
    return BackendConfig(**defaults)


@pytest.fixture
def config(tmp_path) -> BackendConfig:
    return make_config(tmp_path)


@pytest.fixture
def store(r) -> Store:
    return Store(client=r)


@pytest.fixture
def exporter(config, store) -> Exporter:
    return Exporter(config, store=store, git_enabled=False)


def payload(name: str, *, stars: int = 10, **extra) -> dict:
    """A minimal contract-shaped repo payload (what backend/worker.py writes)."""
    base = {
        "full_name": name,
        "url": f"https://github.com/{name}",
        "description": "desc",
        "language": "Python",
        "topics": ["ai"],
        "created_at": "2025-01-01T00:00:00Z",
        "pushed_at": "2026-01-01T00:00:00Z",
        "stars": stars,
        "forks": 2,
        "license": "MIT",
        "homepage": None,
        "archived": False,
        "fork": False,
        "fetched_at": "2026-02-01T00:00:00Z",
    }
    base.update(extra)
    return base


def seed_run(store: Store, run_id: str, payloads: list[dict]) -> None:
    for p in payloads:
        store.save_repo(run_id, p)


def db_rows(config: BackendConfig, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(config.db_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


# ------------------------------------------------------------------- merge


def test_merge_creates_and_updates_repos_metadata_only(exporter, store, config, r):
    seed_run(store, "run1", [
        payload("owner/Alpha", stars=5, keyword="ai-agents"),
        payload("owner/Beta", stars=7),
    ])
    merged, new = exporter.merge_repos()
    assert (merged, new) == (2, 2)

    rows = db_rows(config, "SELECT * FROM repos ORDER BY full_name")
    assert [row["full_name"] for row in rows] == ["owner/Alpha", "owner/Beta"]
    assert rows[0]["stars"] == 5
    # Metadata ONLY: the README columns must never be written by the exporter.
    assert all(row["readme_text"] is None for row in rows)
    assert all(row["readme_etag"] is None for row in rows)

    # Keyword wiring mirrors the crawler's per-repo keyword argument.
    wired = db_rows(config, "SELECT repo_id, keyword FROM repo_keywords")
    assert len(wired) == 1 and wired[0]["keyword"] == "ai-agents"


def test_merge_dedups_by_full_name_and_updates(exporter, store, config):
    seed_run(store, "run1", [payload("owner/Alpha", stars=5)])
    seed_run(store, "run2", [payload("owner/Alpha", stars=99)])
    merged, new = exporter.merge_repos()
    assert (merged, new) == (2, 1)  # second pass updates, not inserts

    rows = db_rows(config, "SELECT full_name, stars FROM repos")
    assert len(rows) == 1
    assert rows[0]["stars"] == 99  # freshest payload wins, same row


def test_merge_missing_payload_is_skipped_not_fatal(exporter, store):
    store.r.sadd(repo_new_key("run1"), "ghost/repo")  # no repo: payload behind it
    merged, new = exporter.merge_repos()
    assert (merged, new) == (0, 0)


class FakeGit:
    """Scripted ``git`` CLI: records every invocation, returns canned output.

    Keyed by subcommand; anything unscripted returns returncode 0/empty. The
    scripted outputs mirror real git shapes (porcelain lines, --name-only
    lists), so the exporter's branching is exercised against realistic data
    without opening a single pipe.
    """

    def __init__(self, **script: dict[str, object]):
        self.script = script  # git subcommand -> {"returncode", "stdout", "stderr"}
        self.calls: list[list[str]] = []

    def __call__(self, args, cwd, capture_output, text, timeout):
        self.calls.append(list(args))
        canned = self.script.get(args[1], {})  # args[1] is the subcommand
        return subprocess.CompletedProcess(
            args, canned.get("returncode", 0),
            stdout=canned.get("stdout", ""), stderr=canned.get("stderr", ""),
        )

    def ran(self, subcommand: str) -> bool:
        return any(len(args) > 1 and args[1] == subcommand for args in self.calls)


@pytest.fixture
def fake_git(monkeypatch) -> FakeGit:
    """Replace the exporter's git subprocess with a FakeGit instance."""
    fake = FakeGit()

    def run(args, **kwargs):
        return fake(args, kwargs.get("cwd"), True, True, kwargs.get("timeout"))

    monkeypatch.setattr(exporter_mod.subprocess, "run", run)
    return fake


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=root, capture_output=True, text=True, check=True
    ).stdout


def test_run_once_clears_cursors_only_after_commit(tmp_path, r, store, fake_git):
    config = make_config(tmp_path)
    exp = Exporter(config, store=store)
    seed_run(store, "run1", [payload("owner/Alpha")])
    store.r.set(EXPORT_REQUESTED_KEY, "1")
    fake_git.script["diff"] = {"stdout": "db/github-tool.db\n"}

    # Push fails (scripted): data must stay in Redis for the next pass.
    fake_git.script["push"] = {"returncode": 1, "stderr": "no remote"}
    result = exp.run_once()
    assert result.repos_merged == 1
    assert result.committed and not result.pushed
    assert store.r.exists(repo_new_key("run1"))
    assert store.r.exists(repo_key("owner/Alpha"))
    assert not store.r.exists(EXPORT_REQUESTED_KEY)  # trigger honored + deleted

    # Push succeeds: the run cursor is cleared after the commit.
    del fake_git.script["push"]
    result = exp.run_once()
    assert result.committed and result.pushed
    assert not store.r.exists(repo_new_key("run1"))


# ------------------------------------------------------------------ shards


def test_readme_sharding_append_only_and_cursor_tracked(exporter, store, config, r):
    # Payloads present (the normal worker flow), so shard records carry the
    # canonical-case full_name resolved from them, not the lowered key form.
    seed_run(store, "run1", [payload("owner/Alpha"), payload("owner/Beta")])
    store.save_readme("owner/Alpha", "alpha readme")
    store.save_readme("owner/Beta", "beta readme")
    written = exporter.export_readmes()
    assert written == 2

    shards = sorted(config.readme_dir.glob("readmes-run1-0.jsonl.gz"))
    assert len(shards) == 1
    lines = gzip.open(shards[0], "rt", encoding="utf-8").read().splitlines()
    records = [json.loads(line) for line in lines]
    assert {rec["full_name"] for rec in records} == {"owner/Alpha", "owner/Beta"}
    assert all(rec["readme_text"] for rec in records)

    # Cursor tracked + source keys deleted only after persistence.
    assert set(r.smembers(README_CURSOR_KEY)) == {"owner/alpha", "owner/beta"}
    assert not r.exists(readme_key("owner/Alpha"))
    assert not r.exists(readme_key("owner/Beta"))

    # Re-running persists nothing: cursor names are never rewritten.
    assert exporter.export_readmes() == 0

    # A NEW readme appends to the same shard (multi-member gzip), never rewrites.
    store.save_readme("owner/Gamma", "gamma readme")
    assert exporter.export_readmes() == 1
    lines = gzip.open(shards[0], "rt", encoding="utf-8").read().splitlines()
    assert len(lines) == 3


def test_readme_shard_rolls_at_capacity(exporter, store, config, monkeypatch):
    monkeypatch.setattr(exporter_mod, "SHARD_SIZE", 2)
    for i in range(3):
        store.save_readme(f"owner/repo{i}", f"text {i}")
    assert exporter.export_readmes() == 3
    shards = sorted(config.readme_dir.glob("readmes-*.jsonl.gz"))
    assert [p.name for p in shards] == ["readmes-adhoc-0.jsonl.gz", "readmes-adhoc-1.jsonl.gz"]
    counts = [
        len(gzip.open(p, "rt", encoding="utf-8").read().splitlines()) for p in shards
    ]
    assert counts == [2, 1]


# ------------------------------------------------------------------ rebuild


def test_rebuild_restores_readme_text_and_fts_idempotently(exporter, store, config, r, tmp_path):
    seed_run(store, "run1", [
        payload("owner/Alpha", keyword="ai-agents"),
        payload("owner/Beta"),
    ])
    exporter.merge_repos()
    store.save_readme("owner/Alpha", "alpha readme body about transformers")
    exporter.export_readmes()

    out = tmp_path / "local" / "full.db"
    rebuild(out, db_path=config.db_path, readme_dir=config.readme_dir)

    conn = sqlite3.connect(out)
    conn.row_factory = sqlite3.Row
    rows = {
        row["full_name"]: row["readme_text"]
        for row in conn.execute("SELECT full_name, readme_text FROM repos")
    }
    assert rows["owner/Alpha"] == "alpha readme body about transformers"
    assert rows["owner/Beta"] is None  # never sharded -> stays NULL
    # FTS rebuilt through the schema machinery, matching row counts.
    total = conn.execute("SELECT COUNT(*) FROM repos").fetchone()[0]
    fts = conn.execute("SELECT COUNT(*) FROM repos_fts").fetchone()[0]
    hits = conn.execute(
        "SELECT full_name FROM repos_fts WHERE repos_fts MATCH 'transformers'"
    ).fetchall()
    conn.close()
    assert fts == total == 2
    assert [h["full_name"] for h in hits] == ["owner/Alpha"]

    # Idempotent: a second run yields the same restored content.
    rebuild(out, db_path=config.db_path, readme_dir=config.readme_dir)
    conn = sqlite3.connect(out)
    assert conn.execute("SELECT COUNT(*) FROM repos_fts").fetchone()[0] == 2
    assert conn.execute(
        "SELECT readme_text FROM repos WHERE full_name='owner/Alpha'"
    ).fetchone()[0] == "alpha readme body about transformers"
    conn.close()


# ---------------------------------------------------------------------- git


def test_git_commits_db_only_and_skips_push_with_flag(fake_git, store, tmp_path):
    config = make_config(tmp_path)
    exporter = Exporter(config, store=store)
    seed_run(store, "run1", [payload("owner/Alpha")])
    exporter.merge_repos()
    fake_git.script["diff"] = {"stdout": "db/github-tool.db\n"}

    committed, pushed = exporter.git_export(1, 1, no_push=True)
    assert committed and not pushed
    assert not fake_git.ran("push")  # --no-push
    assert [c[1] for c in fake_git.calls] == [
        "status", "diff", "add", "diff", "commit",
    ]
    assert fake_git.calls[2] == ["git", "add", "db"]  # ONLY db/ is staged
    assert fake_git.calls[4] == [
        "git", "commit", "-m", "crawler export: 1 repos (1 new)",
    ]


def test_git_skips_on_staged_foreign_changes(fake_git, store, tmp_path):
    """Staged (index) work outside db/ must not be swept into the data commit;
    merely DIRTY files elsewhere are irrelevant -- git add db + commit records
    exactly the index, and this repo is routinely mid-development."""
    config = make_config(tmp_path)
    exporter = Exporter(config, store=store)
    seed_run(store, "run1", [payload("owner/Alpha")])
    exporter.merge_repos()
    # Dirty-but-unstaged foreign file: no longer blocks the export.
    fake_git.script["status"] = {"stdout": " M unrelated.txt\n"}
    # Staged foreign file: still blocks.
    fake_git.script["diff"] = {"stdout": "staged.txt\n"}

    committed, pushed = exporter.git_export(1, 1)
    assert not committed and not pushed
    assert not fake_git.ran("commit")


def test_git_skips_when_nothing_staged(fake_git, store, tmp_path):
    config = make_config(tmp_path)
    exporter = Exporter(config, store=store)
    seed_run(store, "run1", [payload("owner/Alpha")])
    exporter.merge_repos()
    # status clean, diff --cached empty (git add matched nothing).
    committed, pushed = exporter.git_export(1, 1)
    assert not committed and not pushed
    assert not fake_git.ran("commit")


def test_git_push_failure_is_logged_not_fatal(fake_git, store, tmp_path):
    config = make_config(tmp_path)
    exporter = Exporter(config, store=store)
    seed_run(store, "run1", [payload("owner/Alpha")])
    exporter.merge_repos()
    fake_git.script["diff"] = {"stdout": "db/github-tool.db\n"}
    fake_git.script["push"] = {"returncode": 128, "stderr": "no remote"}

    committed, pushed = exporter.git_export(1, 1)
    assert committed and not pushed  # commit survives; push failure only logged
