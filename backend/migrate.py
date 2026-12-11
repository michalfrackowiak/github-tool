"""One-time migration: full local DB -> repo export layout.

Splits the working database (README text included, ~1.2 GiB) into the two
artifacts the repository carries:

- ``db/github-tool.db``   metadata-only SQLite (must stay under GitHub's
  100 MB file limit, so README text and the caches never enter it), and
- ``db/readmes/*.jsonl.gz`` append-only compressed shards holding the README
  texts (``backend.rebuild`` reassembles the full DB from the two).

Run once after installing the backend, and again only if the working DB has
data the export layout is missing (the incremental exporter keeps the export
current after the first migration).
"""

from __future__ import annotations

from pathlib import Path
import gzip
import json
import logging
import sqlite3

from .config import load

logger = logging.getLogger(__name__)

# Same shard shape the exporter writes; ~2000 repos keeps every shard far
# below GitHub's 100 MB file limit at ~13 KiB of README text per repo.
SHARD_SIZE = 2000

# Tables that are caches or derived indexes, not collected data: dropping
# them is what keeps the export under the file limit.
NON_DATA_TABLES = ("http_cache", "view_cache", "data_version")


def migrate(local_db: Path, db_path: Path, readme_dir: Path) -> tuple[int, int]:
    """Split ``local_db`` into the export layout; return (repos, readmes)."""
    readme_dir.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()  # migration is a full rebuild of the export

    src = sqlite3.connect(f"file:{local_db}?mode=ro", uri=True)
    # VACUUM INTO gives a compact copy without locks on the working DB.
    staging = db_path.with_suffix(".staging.db")
    if staging.exists():
        staging.unlink()
    src.execute("VACUUM INTO ?", (str(staging),))
    src.close()

    dst = sqlite3.connect(staging)
    # The repos schema keeps its readme_text COLUMN (NULL in the export): the
    # FTS triggers and the exporter's upserts expect the full schema, and a
    # NULL column costs nothing. Only the CONTENT is withheld, because the
    # file must stay under GitHub's 100 MB limit.
    dst.execute("UPDATE repos SET readme_text = NULL")
    for table in NON_DATA_TABLES:
        dst.execute(f"DROP TABLE IF EXISTS \"{table}\"")
    dst.execute("INSERT INTO repos_fts(repos_fts) VALUES('rebuild')")
    dst.commit()
    dst.execute("VACUUM")
    dst.close()
    staging.replace(db_path)
    logger.info("metadata DB written: %s (%.1f MiB)",
                db_path, db_path.stat().st_size / (1024 * 1024))

    # Second pass over the source: stream README texts into shards.
    src = sqlite3.connect(f"file:{local_db}?mode=ro", uri=True)
    cursor = src.execute(
        "SELECT id, full_name, readme_text FROM repos "
        "WHERE readme_text IS NOT NULL ORDER BY id"
    )
    total = 0
    shard_index = 0
    shard_path = readme_dir / f"readmes-migration-{shard_index:04d}.jsonl.gz"
    out = gzip.open(shard_path, "at", encoding="utf-8")
    try:
        for repo_id, full_name, text in cursor:
            if total and total % SHARD_SIZE == 0:
                out.close()
                shard_index += 1
                shard_path = (
                    readme_dir / f"readmes-migration-{shard_index:04d}.jsonl.gz"
                )
                out = gzip.open(shard_path, "at", encoding="utf-8")
            out.write(json.dumps(
                {"id": repo_id, "full_name": full_name, "readme_text": text},
                ensure_ascii=False,
            ) + "\n")
            total += 1
    finally:
        out.close()
    src.close()
    logger.info("README shards written: %d texts in %d shard(s)",
                total, shard_index + 1)
    return db_path and total, total


def main() -> int:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    config = load()
    repos, readmes = migrate(
        config.local_db, config.db_path, config.readme_dir
    )
    print(f"migrated {repos} repos, {readmes} README texts")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
