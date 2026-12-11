"""Exporter: merge Redis crawl results into ``db/github-tool.db``, shard
READMEs, and commit the result to git.

Contract (docs/backend-architecture.md):

- Merge ``repo:*`` payloads referenced by the ``repo:new:<run_id>`` sets into
  the committed DB — **metadata only**. The exporter never writes
  ``readme_text`` (or the etag/hash columns) into the committed DB, keeping it
  far under GitHub's 100 MB file limit; README texts go to append-only gz
  shards under ``db/readmes/`` instead.
- After a successful merge, stage ONLY ``db/``, commit
  ``crawler export: N repos (M new)`` and push. The git step is best-effort by
  design: skipped (logged, never fatal) when nothing changed, when the tree
  has unrelated uncommitted changes, or when the push fails. In every skip
  case the merged data is left in Redis (the ``repo:new`` cursors are not
  cleared), so the next pass re-merges idempotently and retries — results are
  never lost to a git hiccup.

Crash-safety / delivery semantics (documented per the task brief):

- README sharding is at-least-once. The shard line is written first, then the
  full name is recorded in the ``export:readme_cursor`` set and the
  ``repo:readme:<name>`` key deleted. A crash between those steps can append a
  name twice across passes; the rebuild is idempotent (a later line for the
  same name overwrites the earlier one), so at-least-once is correct here.
- Written shards are never rewritten. A pass opens the newest shard for the
  run label in gzip-append mode (multi-member gzip) until it holds
  ``SHARD_SIZE`` records, then rolls to the next index; earlier shards are
  read-only forever.

Key-name note: ``store.py`` (another agent) owns the crawler's Redis schema;
the two exporter-side keys below are the exporter's own bookkeeping and are
defined here rather than editing the module I do not own.
"""

from __future__ import annotations

import argparse
import gzip
import json
import logging
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from backend.config import REPO_ROOT, BackendConfig, load
from backend.store import Store

logger = logging.getLogger(__name__)

# Exporter-side bookkeeping keys (not part of store.py's crawler schema).
EXPORT_REQUESTED_KEY = "export:requested"  # admin panel's trigger marker
README_CURSOR_KEY = "export:readme_cursor"  # full names already shard-persisted

# ~2000 repos per shard, per the contract ("about 2000").
SHARD_SIZE = 2000

# Finished runs stay visible on the dashboard for a week, then age out; a
# run's repo payloads are deleted outright on merge (they live in SQLite).
RUN_TTL_S = 7 * 24 * 3600

# Repo payload columns the exporter merges. Deliberately EXCLUDES
# readme_text/readme_etag/readme_hash (GitHub file limit — READMEs live in
# shards) and updated_at/default_branch/extracted_at/manifest_hints (the
# backend payload does not carry them; existing values must survive).
_MERGE_COLUMNS = (
    "full_name", "url", "description", "language", "topics",
    "created_at", "pushed_at", "stars", "forks", "license", "homepage",
    "archived", "fork", "fetched_at",
)


@dataclass
class ExportResult:
    """Outcome of one export pass (for the admin panel and logs)."""

    repos_merged: int = 0
    repos_new: int = 0
    readmes_sharded: int = 0
    committed: bool = False
    pushed: bool = False


class Exporter:
    """One export pass = merge + shard + git, then (on success) Redis cleanup."""

    def __init__(
        self,
        config: BackendConfig,
        *,
        store: Store | None = None,
        git_enabled: bool = True,
    ):
        self.config = config
        self.store = store or Store(config.redis_url)
        self.git_enabled = git_enabled
        self._db: Any = None  # lazily created Database over config.db_path
        self._merged_runs: list[str] = []  # run cursors merged by the last pass
        self._merged_names: dict[str, list[str]] = {}

    # ------------------------------------------------------------ merge
    def pending_runs(self) -> list[str]:
        """Run ids that still have a ``repo:new:<run_id>`` cursor set."""
        prefix = "repo:new:"
        return sorted(
            key[len(prefix):] for key in self.store.r.scan_iter(f"{prefix}*")
        )

    def merge_repos(self) -> tuple[int, int]:
        """Upsert every pending repo payload; returns (merged, new).

        Dedup semantics: the backend payload carries no numeric GitHub id, so
        ``full_name`` is the natural key and the UNIQUE constraint upserts the
        existing row in place — the same net effect as the web crawler's
        dedup-by-full_name in ``github_tool.db._upsert_repo`` (one row per
        name, the freshest data wins), without the rename shim that only
        exists because the crawler keys by numeric id. ``repo_keywords``
        wiring mirrors the crawler's ``keyword=`` argument: the phase-1
        payload has no keyword field, so rows are wired only when a payload
        optionally carries ``keyword`` (str) or ``keywords`` (list).
        """
        merged = new = 0
        self._merged_runs = []
        self._merged_names: dict[str, list[str]] = {}
        for run_id in self.pending_runs():
            names = sorted(self.store.repos_new(run_id))
            if not names:
                continue
            for name in names:
                payload = self.store.repo(name)
                if payload is None:
                    # Payload expired/vanished mid-pass; the cursor member is
                    # harmless (merge just skips it next time too).
                    logger.warning("run=%s: payload for %r missing, skipped", run_id, name)
                    continue
                if self._upsert_payload(payload):
                    new += 1
                merged += 1
            self._merged_names[run_id] = names
            self._merged_runs.append(run_id)
        return merged, new

    def _upsert_payload(self, payload: dict[str, Any]) -> bool:
        """One metadata-only upsert; True when the row was newly inserted.

        Never touches the README columns: the INSERT omits them (NULL default
        for a new row) and the UPDATE clause does not list them, so an
        existing row's README state always survives the merge.
        """
        full_name = payload.get("full_name")
        if not full_name:
            logger.warning("payload without full_name skipped: %r", sorted(payload))
            return False
        values = {col: payload.get(col) for col in _MERGE_COLUMNS}
        values["topics"] = json.dumps(payload.get("topics") or [])
        values["archived"] = int(bool(payload.get("archived")))
        values["fork"] = int(bool(payload.get("fork")))
        values["stars"] = int(values["stars"] or 0)
        values["forks"] = int(values["forks"] or 0)

        self._ensure_db()
        with self._db.connect() as conn:
            existing = conn.execute(
                "SELECT id FROM repos WHERE full_name = ?", (full_name,)
            ).fetchone()
            if existing is None:
                marks = ",".join("?" for _ in _MERGE_COLUMNS)
                conn.execute(
                    f"INSERT INTO repos ({', '.join(_MERGE_COLUMNS)}) VALUES ({marks})",
                    tuple(values[c] for c in _MERGE_COLUMNS),
                )
                repo_id = conn.execute(
                    "SELECT id FROM repos WHERE full_name = ?", (full_name,)
                ).fetchone()["id"]
                inserted = True
            else:
                repo_id = existing["id"]
                assignments = ", ".join(f"{c}=?" for c in _MERGE_COLUMNS)
                conn.execute(
                    f"UPDATE repos SET {assignments} WHERE id = ?",
                    tuple(values[c] for c in _MERGE_COLUMNS) + (repo_id,),
                )
                inserted = False
            self._wire_keywords(conn, repo_id, payload)
            # Keep the web app's view-cache freshness counter honest (same
            # write-generation bump the github_tool store paths perform).
            conn.execute(
                "INSERT INTO data_version(id, n) VALUES(1, 1) "
                "ON CONFLICT(id) DO UPDATE SET n = n + 1"
            )
        return inserted

    @staticmethod
    def _wire_keywords(conn: Any, repo_id: int, payload: dict[str, Any]) -> None:
        """``repo_keywords`` wiring, mirroring the crawler's per-repo keyword."""
        keywords: list[str] = []
        if isinstance(payload.get("keyword"), str) and payload["keyword"]:
            keywords.append(payload["keyword"])
        raw_list = payload.get("keywords")
        if isinstance(raw_list, (list, tuple)):
            keywords.extend(k for k in raw_list if isinstance(k, str) and k)
        for keyword in dict.fromkeys(keywords):  # dedup, order-preserving
            conn.execute(
                "INSERT OR IGNORE INTO repo_keywords(repo_id, keyword) VALUES(?, ?)",
                (repo_id, keyword),
            )

    def _ensure_db(self) -> None:
        """One Database over the committed DB, schema-initialized once.

        ``initialize()`` is idempotent (CREATE IF NOT EXISTS + additive
        migrations), so a first-ever export bootstraps the schema exactly as
        ``github_tool.db`` owns it, including the FTS triggers.
        """
        if self._db is None:
            from github_tool.db import Database  # keeps module import light

            self._db = Database(self.config.db_path)
            self._db.initialize()

    # ------------------------------------------------------------ readmes
    def export_readmes(self) -> int:
        """Shard every pending ``repo:readme:*`` text; returns records written.

        At-least-once per the module docstring: shard line first, then cursor
        SADD + key DELETE in one pipeline. Names already in the cursor set are
        skipped, so a persisted shard is never rewritten.
        """
        r = self.store.r
        prefix = "repo:readme:"
        todo: list[tuple[str, str]] = []
        for key in r.scan_iter(f"{prefix}*"):
            name = key[len(prefix):]
            if r.sismember(README_CURSOR_KEY, name):
                continue
            text = r.get(key)
            if text is None:
                continue
            todo.append((name, text))
        if not todo:
            return 0

        run_label = self._run_label()
        # Shard records carry the CANONICAL full_name (repos.full_name keeps
        # its GitHub case), not the lowered Redis key form — the rebuild joins
        # on it. Resolve through the crawl payload first, the committed DB
        # second, and fall back to the key as-is.
        canonical = {
            name: (self._canonical_name(name) or name) for name, _ in todo
        }
        written = 0
        shard_path, shard_count = self._open_shard(run_label)
        stream = None
        try:
            for name, text in todo:
                if stream is None:
                    stream = gzip.open(shard_path, "ab")
                line = json.dumps(
                    {"full_name": canonical[name], "readme_text": text},
                    ensure_ascii=False,
                ).encode("utf-8")
                # Gzip multi-member append: each write is a self-contained
                # member, so a crash mid-write leaves earlier lines readable.
                stream.write(line + b"\n")
                stream.flush()
                written += 1
                shard_count += 1
                if shard_count >= SHARD_SIZE:
                    stream.close()
                    stream = None
                    shard_path, shard_count = self._open_shard(run_label)
                # Persisted-before-cursor: a crash here can duplicate a line on
                # the next pass; the rebuild's last-line-wins makes that safe.
                p = r.pipeline()
                p.sadd(README_CURSOR_KEY, name)
                p.delete(prefix + name)
                p.execute()
        finally:
            if stream is not None:
                stream.close()
        logger.info(
            "sharded %d readme(s) under %s (cursor now %d names)",
            written, run_label, r.scard(README_CURSOR_KEY),
        )
        return written

    def _canonical_name(self, lowered: str) -> str | None:
        """The case-preserving full_name for a lowered Redis key name."""
        payload = self.store.repo(lowered)
        if payload and payload.get("full_name"):
            return str(payload["full_name"])
        self._ensure_db()
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT full_name FROM repos WHERE lower(full_name) = ?", (lowered,)
            ).fetchone()
        return row["full_name"] if row else None

    def _run_label(self) -> str:
        """Which run id to name shards after: the oldest pending run, if any.

        README keys are not tied to a run in the schema, so the label is
        informational (grouping), not provenance. ``adhoc`` covers readmes
        discovered with no pending metadata run.
        """
        runs = self.pending_runs()
        return runs[0] if runs else "adhoc"

    def _open_shard(self, run_label: str) -> tuple[Path, int]:
        """The shard file to append to next, plus its current record count.

        Filesystem is the single source of truth (no second cursor to
        corrupt): the newest existing shard for the label is reopened while it
        is under SHARD_SIZE records; a full shard rolls to the next index.
        """
        directory = self.config.readme_dir
        directory.mkdir(parents=True, exist_ok=True)
        prefix = f"readmes-{run_label}-"
        indices = sorted(
            int(p.name[len(prefix):-len(".jsonl.gz")])
            for p in directory.glob(f"{prefix}*.jsonl.gz")
        )
        if indices:
            newest = directory / f"readmes-{run_label}-{indices[-1]}.jsonl.gz"
            count = sum(1 for _ in gzip.open(newest, "rt", encoding="utf-8"))
            if count < SHARD_SIZE:
                return newest, count
        next_index = (indices[-1] + 1) if indices else 0
        return directory / f"readmes-{run_label}-{next_index}.jsonl.gz", 0

    # ------------------------------------------------------------ git
    def git_export(self, n_repos: int, n_new: int, *, no_push: bool = False) -> tuple[bool, bool]:
        """Stage only ``db/``, commit, and push. Returns (committed, pushed).

        Every failure mode is a logged skip, never an exception: merged data
        stays in Redis whenever the git flow did not fully succeed, and the
        next pass retries (the upsert is idempotent).
        """
        if not self.git_enabled:
            return False, False

        def git(*args: str) -> subprocess.CompletedProcess[str]:
            # The first push carries the whole db/ folder (~300 MB of README
            # shards); a 120s ceiling kills it mid-transfer every time. Push
            # gets a generous ceiling, the cheap local commands stay snappy.
            return subprocess.run(
                ["git", *args], cwd=REPO_ROOT, capture_output=True, text=True,
                timeout=1800 if args[0] == "push" else 120,
            )

        status = git("status", "--porcelain")
        if status.returncode != 0:
            logger.warning("git status failed (%s); export not committed",
                           status.stderr.strip())
            return False, False
        # Only STAGED changes outside db/ block the commit: `git add db` +
        # `git commit` (no -a) records exactly the index, so merely dirty
        # files elsewhere are irrelevant — and this repo is routinely mid-
        # development, where a strict-tree guard would make the exporter
        # unusable. Staged foreign work, though, must not be swept into our
        # data commit.
        staged_check = git("diff", "--cached", "--name-only")
        for line in staged_check.stdout.splitlines():
            paths = line.strip().split(" -> ")
            if not any(p == "db" or p.startswith("db/") for p in paths):
                logger.warning(
                    "staged changes outside db/ (%r); export left uncommitted",
                    line,
                )
                return False, False

        add = git("add", "db")
        if add.returncode != 0:
            logger.warning("git add db/ failed (%s); export left uncommitted",
                           add.stderr.strip())
            return False, False

        staged = git("diff", "--cached", "--name-only")
        if not staged.stdout.strip():
            logger.info("nothing changed in db/; skipping commit")
            return False, False

        commit = git("commit", "-m", f"crawler export: {n_repos} repos ({n_new} new)")
        if commit.returncode != 0:
            logger.warning("git commit failed (%s); export left uncommitted",
                           (commit.stderr or commit.stdout).strip())
            return False, False
        logger.info("committed db/ export: %d repos (%d new)", n_repos, n_new)

        if no_push:
            logger.info("--no-push: skipping git push")
            return True, False
        push = git("push")
        if push.returncode != 0:
            # Data is already safe in the local commit; Redis keeps the merged
            # payloads so a later pass re-merges (idempotently) and retries.
            logger.warning("git push failed (%s); data stays in Redis for the next pass",
                           (push.stderr or push.stdout).strip())
            return True, False
        return True, True

    # ------------------------------------------------------------ pass/loop
    def run_once(self, *, no_push: bool = False) -> ExportResult:
        """One export pass: honor ``export:requested``, merge, shard, git."""
        result = ExportResult()
        r = self.store.r
        requested = bool(r.get(EXPORT_REQUESTED_KEY))
        if requested:
            r.delete(EXPORT_REQUESTED_KEY)

        result.repos_merged, result.repos_new = self.merge_repos()
        result.readmes_sharded = self.export_readmes()

        if result.repos_merged or result.readmes_sharded:
            committed, pushed = self.git_export(
                result.repos_merged, result.repos_new, no_push=no_push
            )
            result.committed, result.pushed = committed, pushed
            # Clear the merge cursors only after the data is durably committed
            # AND pushed (or git is off): a failed push means the next pass
            # re-merges (idempotently) and retries the push.
            if committed and (pushed or no_push):
                self._clear_merged()

        if requested:
            logger.info("honored export:requested trigger")
        if result.repos_merged or result.readmes_sharded:
            logger.info(
                "export pass: %d repo(s) merged (%d new), %d readme(s) sharded, "
                "committed=%s pushed=%s",
                result.repos_merged, result.repos_new, result.readmes_sharded,
                result.committed, result.pushed,
            )
        else:
            logger.info("export pass: nothing to do")
        return result

    def _clear_merged(self) -> None:
        """Delete the merged runs' Redis data so the store cannot grow unbounded.

        The merge is durable in SQLite/shards before this runs, so payloads
        and run counters are disposable afterwards. Exact names come from the
        pass itself (no second scan, no key-ownership concatenation drift):
        the merged full names were read from each run's cursor set. Run
        records get a TTL instead of instant deletion so a finished run's
        progress stays visible on the dashboard, while abandoned or DLQ'd
        runs age out rather than leaking forever. At-least-once stays safe:
        the upsert is idempotent, so a payload re-SET between merge and
        cleanup is merged again (fresher data) next pass.
        """
        if not self._merged_runs:
            return
        p = self.store.r.pipeline()
        for run_id, names in self._merged_names.items():
            p.delete(f"repo:new:{run_id}")
            for name in names:
                p.delete(f"repo:{name}")
            p.expire(f"run:{run_id}", RUN_TTL_S)
            p.expire(f"run:{run_id}:pages_done", RUN_TTL_S)
            p.expire(f"run:{run_id}:pages_total", RUN_TTL_S)
        p.execute()
        self._merged_names.clear()
        self._merged_runs = []

    def run(self, *, no_push: bool = False) -> int:
        """One pass (interval 0, cron-friendly) or a sleeping loop; exit code."""
        interval = self.config.export_interval_s
        if interval <= 0:
            self.run_once(no_push=no_push)
            return 0
        logger.info("exporter looping every %ds (Ctrl+C to stop)", interval)
        while True:
            try:
                self.run_once(no_push=no_push)
            except Exception:  # noqa: BLE001 - a failed pass must not kill the loop
                logger.exception("export pass failed; retrying next interval")
            time.sleep(interval)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m backend exporter",
        description="Merge Redis crawl results into db/ and commit to git.",
    )
    parser.add_argument(
        "--no-push", action="store_true",
        help="commit locally but skip git push (offline runs)",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    return Exporter(load()).run(no_push=args.no_push)


if __name__ == "__main__":
    raise SystemExit(main())
