"""Rebuild: produce a FULL working database from the committed export.

Reads the metadata-only ``db/github-tool.db`` (which by contract carries no
README text) plus the append-only README shards under ``db/readmes/*.jsonl.gz``,
and produces a complete local DB — ``repos.readme_text`` restored, ``repos_fts``
rebuilt through the schema's own FTS machinery, triggers intact — at
``~/.github-tool/github-tool.db`` (``config.local_db``) or ``--out PATH``.

Usage: ``python -m backend rebuild [--out PATH]`` (also ``python -m backend.rebuild``).

Idempotency: the output database is recreated from the committed export on
every run, so re-running with unchanged inputs yields an equivalent database.
Shard records are applied in filename order with last-line-wins, which is what
makes the exporter's at-least-once README delivery safe.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import logging
import sqlite3
from pathlib import Path

from backend.config import load
from github_tool.db import Database

logger = logging.getLogger(__name__)


def _restore_from_shards(conn: sqlite3.Connection, readme_dir: Path) -> int:
    """Apply every shard record to ``repos.readme_text``; returns rows restored.

    The export schema's FTS triggers keep ``repos_fts`` in step with each
    UPDATE — but re-running the whole FTS after restore makes that per-row
    bookkeeping pure waste on a 50k-row restore, so the FTS triggers are
    lifted for the bulk load (plain UPDATEs, one batched transaction per
    shard) and the final 'rebuild' command reindexes everything once. The
    triggers are saved and recreated verbatim, so the schema the library
    owns ends up byte-identical.
    """
    restored = 0
    triggers = conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE type='trigger' "
        "AND sql LIKE '%repos_fts%'"
    ).fetchall()
    for name, _ in triggers:
        conn.execute(f'DROP TRIGGER IF EXISTS "{name}"')
    # A rebuild is disposable: if it crashes, it is simply re-run. Durability
    # per statement buys nothing here and costs many minutes on 50k rows.
    conn.execute("PRAGMA synchronous = OFF")
    # Case-insensitive lookup in Python, not SQL: "COLLATE NOCASE" in the
    # WHERE clause defeats the unique index and turns 50k updates into 50k
    # full scans (O(n^2) -- the difference between seconds and half an hour).
    rowids = dict(
        conn.execute("SELECT LOWER(full_name), id FROM repos").fetchall()
    )
    shards = sorted(readme_dir.glob("readmes-*.jsonl.gz")) if readme_dir.is_dir() else []
    for shard in shards:
        updates: list[tuple[str, str, int]] = []
        try:
            with gzip.open(shard, "rt", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError:
                        # A truncated shard (crash mid-append) yields a
                        # malformed or cut-off line, not an exception at the
                        # right place -- keep every complete record and let
                        # the EOF guard below cover the cut stream.
                        logger.warning("%s: skipping malformed line", shard.name)
                        continue
                    rowid = rowids.get(str(record.get("full_name", "")).lower())
                    text = record.get("readme_text")
                    if rowid is None or text is None:
                        logger.warning(
                            "%s: no matching repo for %r; skipped",
                            shard.name, record.get("full_name"),
                        )
                        continue
                    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
                    updates.append((text, digest, rowid))
        except EOFError:
            # A gzip member truncated by a crash mid-append ends early; every
            # complete line already parsed stays restored (at-least-once:
            # rebuilding over an existing output simply overwrites).
            logger.warning("%s: truncated shard; keeping %d complete record(s)",
                           shard.name, len(updates))
        with conn:
            conn.executemany(
                "UPDATE repos SET readme_text = ?, readme_hash = ? WHERE id = ?",
                updates,
            )
        restored += len(updates)
    for name, sql in triggers:
        conn.execute(sql)  # verbatim: the library's own trigger definitions
    return restored


def rebuild(out_path: Path, *, db_path: Path | None = None, readme_dir: Path | None = None) -> Path:
    """Build the full database at ``out_path``; returns the path written."""
    config = load()
    db_path = db_path or config.db_path
    readme_dir = readme_dir or config.readme_dir
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    # Start from an exact copy of the committed export (the sqlite backup API
    # is WAL-safe, unlike copying files next to a live WAL sidecar).
    src = sqlite3.connect(str(db_path))
    dst = sqlite3.connect(str(out_path))
    with dst:
        src.backup(dst)
    src.close()
    dst.close()

    # Re-open through github_tool.db so initialize() re-applies the schema,
    # migrations, and FTS triggers on the copy exactly as the library owns them.
    db = Database(out_path)
    db.initialize()

    with db.connect() as conn:
        restored = _restore_from_shards(conn, readme_dir)
        conn.execute("INSERT INTO repos_fts(repos_fts) VALUES('rebuild')")

    with db.connect() as conn:
        total = conn.execute("SELECT COUNT(*) FROM repos").fetchone()[0]
        with_readme = conn.execute(
            "SELECT COUNT(*) FROM repos WHERE readme_text IS NOT NULL"
        ).fetchone()[0]
        fts_rows = conn.execute("SELECT COUNT(*) FROM repos_fts").fetchone()[0]
    logger.info(
        "rebuild complete at %s: %d repos, %d with README text restored, "
        "%d FTS rows (idempotent; safe to re-run)",
        out_path, total, with_readme, fts_rows,
    )
    if with_readme != restored:
        logger.info(
            "note: %d shard rows were updates to repos whose README was already "
            "restored earlier in the stream (at-least-once delivery)",
            restored - with_readme,
        )
    return out_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m backend rebuild",
        description="Rebuild the full local DB (README text + FTS) from db/.",
    )
    parser.add_argument(
        "--out", default=None,
        help="output database path (default ~/.github-tool/github-tool.db)",
    )
    parser.add_argument(
        "--db", default=None, help="source exported DB (default db/github-tool.db)"
    )
    parser.add_argument(
        "--readme-dir", default=None, help="shard directory (default db/readmes)"
    )
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    rebuild(
        Path(args.out) if args.out else load().local_db,
        db_path=Path(args.db) if args.db else None,
        readme_dir=Path(args.readme_dir) if args.readme_dir else None,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
