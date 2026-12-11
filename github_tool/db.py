"""SQLite store: schema, FTS5, crawl checkpoints, saved searches, caches."""

from __future__ import annotations

from contextlib import contextmanager
import logging
from datetime import date, timedelta
import json
from pathlib import Path
import sqlite3
from typing import Any, Iterable, Iterator, Mapping, Sequence

from .models import HFDay, HFRepo, Repo, StarDay, parse_datetime, utc_today

logger = logging.getLogger(__name__)


def _parse_date(value: str | None) -> date | None:
    """Parse an ISO timestamp (or date) to a date, returning None safely."""
    if not value:
        return None
    normalised = parse_datetime(value)
    if not normalised:
        return None
    try:
        return date.fromisoformat(normalised[:10])
    except ValueError:
        return None


# 4: adds the custom_keywords table (standalone crawler backend). Purely
# additive — CREATE TABLE IF NOT EXISTS in SCHEMA covers databases created by
# older builds on their next initialize(), so no data migration is needed.
SCHEMA_VERSION = 4

# Sentinel for ``update_github_account_status``: a plain ``None`` keyword means
# "not provided — leave the column alone", while passing ``UNSET`` explicitly
# means "clear this nullable column to NULL" (e.g. wiping a stale error after a
# successful probe). ``None`` cannot carry both meanings, and the probe caller
# needs both — hence a module-level sentinel object instead of a magic string.
# Public (no underscore): callers outside this module — the web refresh route
# and tests — legitimately need to import it.
UNSET: Any = object()

# Repo columns needed to rank and list repositories. Excludes the README text,
# which listing/ranking paths never read, so those queries stay cheap.
_REPO_SUMMARY_SELECT = (
    "id, full_name, url, description, language, topics, created_at, pushed_at, "
    "updated_at, archived, fork, stars, forks, license, homepage, default_branch, fetched_at"
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS repos (
    id INTEGER PRIMARY KEY,
    full_name TEXT NOT NULL UNIQUE,
    url TEXT NOT NULL,
    description TEXT,
    language TEXT,
    topics TEXT NOT NULL DEFAULT '[]',
    created_at TEXT,
    pushed_at TEXT,
    updated_at TEXT,
    archived INTEGER NOT NULL DEFAULT 0,
    fork INTEGER NOT NULL DEFAULT 0,
    stars INTEGER NOT NULL DEFAULT 0,
    forks INTEGER NOT NULL DEFAULT 0,
    license TEXT,
    homepage TEXT,
    default_branch TEXT,
    readme_text TEXT,
    readme_etag TEXT,
    readme_hash TEXT,
    fetched_at TEXT,
    extracted_at TEXT,
    manifest_hints TEXT
);
CREATE INDEX IF NOT EXISTS idx_repos_language ON repos(language);
CREATE INDEX IF NOT EXISTS idx_repos_stars ON repos(stars DESC);
CREATE INDEX IF NOT EXISTS idx_repos_pushed ON repos(pushed_at DESC);

CREATE VIRTUAL TABLE IF NOT EXISTS repos_fts USING fts5(
    full_name,
    description,
    readme_text,
    content='repos',
    content_rowid='id',
    tokenize='unicode61'
);
CREATE TRIGGER IF NOT EXISTS repos_ai AFTER INSERT ON repos BEGIN
    INSERT INTO repos_fts(rowid, full_name, description, readme_text)
    VALUES (new.id, new.full_name, new.description, new.readme_text);
END;
CREATE TRIGGER IF NOT EXISTS repos_ad AFTER DELETE ON repos BEGIN
    INSERT INTO repos_fts(repos_fts, rowid, full_name, description, readme_text)
    VALUES ('delete', old.id, old.full_name, old.description, old.readme_text);
END;
CREATE TRIGGER IF NOT EXISTS repos_au AFTER UPDATE ON repos BEGIN
    INSERT INTO repos_fts(repos_fts, rowid, full_name, description, readme_text)
    VALUES ('delete', old.id, old.full_name, old.description, old.readme_text);
    INSERT INTO repos_fts(rowid, full_name, description, readme_text)
    VALUES (new.id, new.full_name, new.description, new.readme_text);
END;

CREATE TABLE IF NOT EXISTS repo_keywords (
    repo_id INTEGER NOT NULL REFERENCES repos(id) ON DELETE CASCADE,
    keyword TEXT NOT NULL,
    PRIMARY KEY (repo_id, keyword)
);
CREATE INDEX IF NOT EXISTS idx_repo_keywords_keyword ON repo_keywords(keyword);

CREATE TABLE IF NOT EXISTS star_daily (
    repo_id INTEGER NOT NULL REFERENCES repos(id) ON DELETE CASCADE,
    day TEXT NOT NULL,
    stars_gained INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (repo_id, day)
);

CREATE TABLE IF NOT EXISTS snapshots (
    repo_id INTEGER NOT NULL REFERENCES repos(id) ON DELETE CASCADE,
    day TEXT NOT NULL,
    stars INTEGER NOT NULL,
    forks INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (repo_id, day)
);

CREATE TABLE IF NOT EXISTS crawl_runs (
    id TEXT PRIMARY KEY,
    profile TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    cursor TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'running',
    error TEXT
);

CREATE TABLE IF NOT EXISTS crawl_slices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL REFERENCES crawl_runs(id) ON DELETE CASCADE,
    idx INTEGER NOT NULL,
    query TEXT NOT NULL,
    keyword TEXT,
    language TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    total_count INTEGER,
    estimated_count INTEGER,
    overflow INTEGER NOT NULL DEFAULT 0,
    pages_done INTEGER NOT NULL DEFAULT 0,
    graphql_cursor TEXT,
    error TEXT,
    UNIQUE(run_id, idx)
);

CREATE TABLE IF NOT EXISTS saved_searches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    params TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- Automatic history is intentionally separate from named saves: names stay
-- unique and user-controlled, while every executed search leaves a row here.
CREATE TABLE IF NOT EXISTS search_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    params TEXT NOT NULL,
    source TEXT NOT NULL,
    result_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

-- Phase 24: multi-account token rotation. One row per GitHub PAT the user
-- registers. Tokens live in the local SQLite store (the same place the rest of
-- the crawl state lives), never in the repo; every read path that leaves this
-- class MUST go through ``list_github_accounts`` (which projects the token to
-- its last four characters) so no UI or export can ever print a full token.
-- ``status`` is one of 'ok' | 'invalid' | 'unverified' and is only ever written
-- by the explicit /rate_limit probe (``GitHubClient.refresh_rate_limits``), so a
-- row added but never checked stays 'unverified' — the UI shows the truth
-- instead of guessing. The core_*/search_* columns mirror the /rate_limit
-- payload for the account, refreshed with each probe.
CREATE TABLE IF NOT EXISTS github_accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    label TEXT NOT NULL UNIQUE,
    token TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL DEFAULT 'unverified',
    error TEXT,
    core_remaining INTEGER,
    core_limit INTEGER,
    core_reset TEXT,
    search_remaining INTEGER,
    search_limit INTEGER,
    search_reset TEXT,
    checked_at TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS crawl_jobs (
    id TEXT PRIMARY KEY,
    run_id TEXT,
    profile TEXT NOT NULL,
    params TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    phase TEXT NOT NULL DEFAULT 'queued',
    summary TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_crawl_jobs_status ON crawl_jobs(status);

-- --------------------------------------------------------- Phase 19: watchlist
-- One row per watched repo. ``repo_id`` is UNIQUE (not a composite key): a
-- repo is watched once, whatever it was crawled under. The FK keeps a deleted
-- repo from leaving an orphaned watch behind, mirroring repo_keywords.
CREATE TABLE IF NOT EXISTS watchlist (
    repo_id INTEGER NOT NULL UNIQUE REFERENCES repos(id) ON DELETE CASCADE,
    note TEXT,
    created_at TEXT NOT NULL
);

-- Last-digest state for the watchlist: the baseline date consecutive digests
-- report gains since, plus when the last digest ran. A deliberate key/value
-- row (not columns on watchlist): the state is global, and a repo-less table
-- keeps the watchlist itself one-row-per-repo.
CREATE TABLE IF NOT EXISTS watchlist_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS http_cache (
    url TEXT PRIMARY KEY,
    etag TEXT,
    body TEXT NOT NULL,
    fetched_at TEXT NOT NULL
);

-- Phase 22: materialized web views. The payload is the fully rendered
-- response body (see github_tool/viewcache.py, the one owner of this table);
-- ``meta`` JSON carries the view class and URL so ``cache-clear --view`` and
-- the crawl-completion invalidation can drop a class without a second table.
CREATE TABLE IF NOT EXISTS view_cache (
    key TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    content_type TEXT NOT NULL,
    computed_at TEXT NOT NULL,
    meta TEXT NOT NULL DEFAULT '{}'
);

-- Phase 22: one monotone counter bumped by every data write (repos, star
-- days, snapshots, HF rows), insert or in-place update. The view cache's
-- freshness check reads this single row instead of scanning the big tables,
-- so an update-shaped write (a backfill, a same-day re-crawl) invalidates
-- cached views exactly like an insert does.
CREATE TABLE IF NOT EXISTS data_version (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    n INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS install_commands (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo_id INTEGER NOT NULL REFERENCES repos(id) ON DELETE CASCADE,
    cmd TEXT NOT NULL,
    source_line INTEGER NOT NULL,
    confidence TEXT NOT NULL,
    command_type TEXT NOT NULL DEFAULT 'install',
    seen_at TEXT NOT NULL,
    UNIQUE(repo_id, cmd, source_line)
);

CREATE TABLE IF NOT EXISTS hw_requirements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo_id INTEGER NOT NULL REFERENCES repos(id) ON DELETE CASCADE,
    gpu INTEGER,
    vram_gb REAL,
    ram_gb REAL,
    disk_gb REAL,
    os TEXT,
    source_line INTEGER NOT NULL,
    confidence TEXT NOT NULL,
    seen_at TEXT NOT NULL
);

-- ------------------------------------------------------ Phase 16: Hugging Face
-- The Hub equivalent of repos/star_daily. ``hf_repos`` is keyed by the TEXT
-- ``owner/name`` id the Hub uses (there is no numeric id), which is also why the
-- FTS table mirrors it by rowid rather than by id.
CREATE TABLE IF NOT EXISTS hf_repos (
    repo_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    author TEXT,
    likes INTEGER NOT NULL DEFAULT 0,
    -- 0 for spaces: the Hub reports no download count for a space. The per-kind
    -- column sets (github_tool.export) omit the column rather than print a 0.
    downloads INTEGER NOT NULL DEFAULT 0,
    trending_score REAL,
    pipeline_tag TEXT,
    library_name TEXT,
    sdk TEXT,
    tags TEXT NOT NULL DEFAULT '[]',
    description TEXT,
    gated TEXT,
    private INTEGER NOT NULL DEFAULT 0,
    created_at TEXT,
    last_modified TEXT,
    github_full_name TEXT,
    fetched_at TEXT,
    -- One row per (id, kind): the same owner/name can be a model and a dataset,
    -- and those are two different repos with two different counter histories.
    PRIMARY KEY (repo_id, kind)
);
CREATE INDEX IF NOT EXISTS idx_hf_repos_kind ON hf_repos(kind);
CREATE INDEX IF NOT EXISTS idx_hf_repos_likes ON hf_repos(likes DESC);
CREATE INDEX IF NOT EXISTS idx_hf_repos_pipeline ON hf_repos(pipeline_tag);
CREATE INDEX IF NOT EXISTS idx_hf_repos_github ON hf_repos(github_full_name);

CREATE VIRTUAL TABLE IF NOT EXISTS hf_fts USING fts5(
    repo_id,
    description,
    tags,
    content='hf_repos',
    content_rowid='rowid',
    tokenize='unicode61'
);
CREATE TRIGGER IF NOT EXISTS hf_ai AFTER INSERT ON hf_repos BEGIN
    INSERT INTO hf_fts(rowid, repo_id, description, tags)
    VALUES (new.rowid, new.repo_id, new.description, new.tags);
END;
CREATE TRIGGER IF NOT EXISTS hf_ad AFTER DELETE ON hf_repos BEGIN
    INSERT INTO hf_fts(hf_fts, rowid, repo_id, description, tags)
    VALUES ('delete', old.rowid, old.repo_id, old.description, old.tags);
END;
CREATE TRIGGER IF NOT EXISTS hf_au AFTER UPDATE ON hf_repos BEGIN
    INSERT INTO hf_fts(hf_fts, rowid, repo_id, description, tags)
    VALUES ('delete', old.rowid, old.repo_id, old.description, old.tags);
    INSERT INTO hf_fts(rowid, repo_id, description, tags)
    VALUES (new.rowid, new.repo_id, new.description, new.tags);
END;

-- Crawled-keyword membership, mirroring repo_keywords (composite primary key).
-- The composite foreign key mirrors hf_repos' own key, so a keyword link can
-- name a model and a dataset that happen to share an owner/name.
CREATE TABLE IF NOT EXISTS hf_repo_keywords (
    repo_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    keyword TEXT NOT NULL,
    PRIMARY KEY (repo_id, kind, keyword),
    FOREIGN KEY (repo_id, kind) REFERENCES hf_repos(repo_id, kind) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_hf_repo_keywords_keyword ON hf_repo_keywords(keyword);

-- One row per repo per day per counter. Unlike star_daily (which stores a daily
-- *gain*, because GitHub's star-history endpoint reports gains), the Hub only
-- exposes cumulative counters, so a row holds the value observed that day and a
-- window gain is a difference. Composite key makes a re-snapshot idempotent.
CREATE TABLE IF NOT EXISTS hf_daily (
    repo_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    counter TEXT NOT NULL,
    day TEXT NOT NULL,
    value INTEGER NOT NULL,
    PRIMARY KEY (repo_id, kind, counter, day)
);
CREATE INDEX IF NOT EXISTS idx_hf_daily_series ON hf_daily(repo_id, counter, day DESC);
CREATE INDEX IF NOT EXISTS idx_hf_daily_counter_day ON hf_daily(counter, kind, day);

-- Crawler backend custom keywords (docs/backend-architecture.md). Rows the
-- admin panel manages and the producer merges with github_tool.keywords.KEYWORDS
-- when planning a run. ``phrases`` is a JSON list of literal query phrases;
-- label is the unique human handle. Additive, standalone-crawler-scoped: the
-- web app never reads this table.
CREATE TABLE IF NOT EXISTS custom_keywords (
    label TEXT PRIMARY KEY,
    topic TEXT NOT NULL,
    phrases TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


def _iso_now() -> str:
    from datetime import datetime, timezone

    return (
        datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    )


def _windows_from_rows(
    daily: Sequence[tuple[date, int]],
    snapshots: Sequence[tuple[date, int]],
    windows: Sequence[int],
    today: date,
    created: date | None,
) -> dict[int, tuple[int, bool]]:
    """Pure window math shared by single-repo and bulk trend queries."""

    def snapshot_gain(days: int) -> int | None:
        since = today - timedelta(days=days)
        latest = next(((d, s) for d, s in reversed(snapshots) if d <= today), None)
        baseline = next(((d, s) for d, s in reversed(snapshots) if d <= since), None)
        if latest is None or baseline is None:
            return None
        if (today - latest[0]).days > 2 or (since - baseline[0]).days > 2:
            return None
        return latest[1] - baseline[1]

    out: dict[int, tuple[int, bool]] = {}
    for days in windows:
        start = today - timedelta(days=max(days - 1, 0))
        in_window = [(d, g) for d, g in daily if start <= d <= today]
        if in_window:
            total = sum(g for _, g in in_window)
            first = min(d for d, _ in in_window)
            complete = first <= start + timedelta(days=2) or (
                created is not None and created >= start
            )
            if complete:
                out[days] = (total, True)
                continue
            snapped = snapshot_gain(days)
            out[days] = (snapped, True) if snapped is not None else (total, False)
            continue
        snapped = snapshot_gain(days)
        out[days] = (snapped, True) if snapped is not None else (0, False)
    return out


def _hf_windows_from_rows(
    daily: Sequence[tuple[date, int]],
    windows: Sequence[int],
    today: date,
    created: date | None,
) -> dict[int, tuple[int, bool]]:
    """Window gains for one HF counter series, plus completeness.

    ``hf_daily`` holds cumulative counter values (the only thing the Hub
    reports), not daily gains, so the window is a close-to-close difference and
    the completeness rule is ``Database.snapshot_gain``'s rather than
    ``trends.star_gain``'s: both ends must be bracketed by a stored row within
    two days, or the repo must have been created inside the window, because then
    all of its history fits. A series with no baseline row — a repo's first week
    of snapshots, say — is *not* a complete window, however many days it holds.

    When the bracket is missing, the gain reported is the change across the days
    actually stored, never across an assumed baseline: a partial window must not
    be laundered into a plausible number, which is the invariant the whole
    Phase 16 window math exists to keep.
    """

    out: dict[int, tuple[int, bool]] = {}
    for days in windows:
        since = today - timedelta(days=days)
        if not daily:
            out[days] = (0, False)
            continue
        latest_day, latest_value = daily[-1]
        at_or_before = [(d, v) for d, v in daily if d <= since]
        bracketed = bool(at_or_before)
        if bracketed:
            baseline_day, baseline_value = at_or_before[-1]
            bracketed = (since - baseline_day).days <= 2 and (
                today - latest_day
            ).days <= 2
        in_window = [(d, v) for d, v in daily if since < d <= today]
        if bracketed:
            total = latest_value - baseline_value  # type: ignore[possibly-undefined]
        elif in_window:
            total = in_window[-1][1] - in_window[0][1]
        else:
            total = 0
        complete = bracketed or (created is not None and created >= since)
        out[days] = (total, complete)
    return out


class Database:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._memory_conn: sqlite3.Connection | None = None
        if str(self.path) == ":memory:":
            self._memory_conn = self._new_connection()

    def _new_connection(self) -> sqlite3.Connection:
        if str(self.path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        if str(self.path) != ":memory:":
            conn.execute("PRAGMA journal_mode = WAL")
        return conn

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        if self._memory_conn is not None:
            try:
                yield self._memory_conn
                self._memory_conn.commit()
            except Exception:
                self._memory_conn.rollback()
                raise
            return
        conn = self._new_connection()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def initialize(self) -> None:
        with self.connect() as conn:
            conn.executescript(SCHEMA)
            self._migrate(conn)
            conn.execute(
                "INSERT INTO schema_meta(key, value) VALUES('version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(SCHEMA_VERSION),),
            )
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        """Additive migrations for databases created by older builds."""
        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(repos)").fetchall()
        }
        additions = {
            "description": "TEXT",
            "topics": "TEXT NOT NULL DEFAULT '[]'",
            "updated_at": "TEXT",
            "license": "TEXT",
            "homepage": "TEXT",
            "default_branch": "TEXT",
            "readme_etag": "TEXT",
            "readme_hash": "TEXT",
            "extracted_at": "TEXT",
            "manifest_hints": "TEXT",
        }
        for name, ddl in additions.items():
            if name not in columns:
                conn.execute(f"ALTER TABLE repos ADD COLUMN {name} {ddl}")
        slice_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(crawl_slices)").fetchall()
        }
        slice_additions = {
            "estimated_count": "INTEGER",
            "overflow": "INTEGER NOT NULL DEFAULT 0",
            "graphql_cursor": "TEXT",
        }
        for name, ddl in slice_additions.items():
            if name not in slice_columns:
                conn.execute(f"ALTER TABLE crawl_slices ADD COLUMN {name} {ddl}")
        # Phase 16: additive only, same rule. A database written by a build that
        # already had the HF tables gains any column added since; one written
        # before them gets the whole set created by ``SCHEMA`` above.
        hf_repo_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(hf_repos)").fetchall()
        }
        hf_repo_additions = {
            "author": "TEXT",
            "sdk": "TEXT",
            "description": "TEXT",
            "gated": "TEXT",
            "created_at": "TEXT",
            "last_modified": "TEXT",
            "github_full_name": "TEXT",
            "fetched_at": "TEXT",
        }
        for name, ddl in hf_repo_additions.items():
            if name not in hf_repo_columns:
                conn.execute(f"ALTER TABLE hf_repos ADD COLUMN {name} {ddl}")

    # ------------------------------------------------------------------ repos
    def upsert_repo(self, repo: Repo, keyword: str | None = None) -> bool:
        with self.connect() as conn:
            inserted = self._upsert_repo(conn, repo, keyword)
            self._bump_data_version(conn)
        return inserted

    def data_version(self) -> int:
        """The current write-generation counter (0 before any write)."""
        try:
            with self.connect() as conn:
                row = conn.execute("SELECT n FROM data_version WHERE id=1").fetchone()
                return int(row[0]) if row else 0
        except Exception:  # noqa: BLE001 - a failed read must never fail a view
            logger.exception("data_version read failed")
            return -1

    @staticmethod
    def _bump_data_version(conn: sqlite3.Connection) -> None:
        conn.execute(
            "INSERT INTO data_version(id, n) VALUES(1, 1) "
            "ON CONFLICT(id) DO UPDATE SET n = n + 1"
        )

    @staticmethod
    def _upsert_repo(
        conn: sqlite3.Connection, repo: Repo, keyword: str | None = None
    ) -> bool:
        # GitHub reuses names after renames. Free a name held by a different
        # numeric id so the current owner wins without aborting the crawl.
        stale = conn.execute(
            "SELECT id FROM repos WHERE full_name=? AND id<>?",
            (repo.full_name, repo.id),
        ).fetchall()
        for row in stale:
            conn.execute(
                "UPDATE repos SET full_name=? WHERE id=?",
                (f"{repo.full_name}#{row['id']}", row["id"]),
            )
        existed = (
            conn.execute("SELECT 1 FROM repos WHERE id = ?", (repo.id,)).fetchone()
            is not None
        )
        conn.execute(
            """
            INSERT INTO repos (id, full_name, url, description, language, topics,
                               created_at, pushed_at, updated_at, archived, fork,
                               stars, forks, license, homepage, default_branch,
                               readme_text, readme_etag, readme_hash, fetched_at)
            VALUES (:id, :full_name, :url, :description, :language, :topics,
                    :created_at, :pushed_at, :updated_at, :archived, :fork,
                    :stars, :forks, :license, :homepage, :default_branch,
                    :readme_text, :readme_etag, :readme_hash, :fetched_at)
            ON CONFLICT(id) DO UPDATE SET
                full_name=excluded.full_name,
                url=excluded.url,
                description=excluded.description,
                language=excluded.language,
                topics=excluded.topics,
                created_at=excluded.created_at,
                pushed_at=excluded.pushed_at,
                updated_at=excluded.updated_at,
                archived=excluded.archived,
                fork=excluded.fork,
                stars=excluded.stars,
                forks=excluded.forks,
                license=excluded.license,
                homepage=excluded.homepage,
                default_branch=excluded.default_branch,
                readme_text=COALESCE(excluded.readme_text, repos.readme_text),
                readme_etag=COALESCE(excluded.readme_etag, repos.readme_etag),
                readme_hash=COALESCE(excluded.readme_hash, repos.readme_hash),
                fetched_at=COALESCE(excluded.fetched_at, repos.fetched_at)
            """,
            {
                "id": repo.id,
                "full_name": repo.full_name,
                "url": repo.url,
                "description": repo.description,
                "language": repo.language,
                "topics": json.dumps(repo.topics or []),
                "created_at": repo.created_at,
                "pushed_at": repo.pushed_at,
                "updated_at": repo.updated_at,
                "archived": int(repo.archived),
                "fork": int(repo.fork),
                "stars": repo.stars,
                "forks": repo.forks,
                "license": repo.license,
                "homepage": repo.homepage,
                "default_branch": repo.default_branch,
                "readme_text": repo.readme_text,
                "readme_etag": repo.readme_etag,
                "readme_hash": repo.readme_hash,
                "fetched_at": repo.fetched_at or _iso_now(),
            },
        )
        if keyword:
            conn.execute(
                "INSERT OR IGNORE INTO repo_keywords(repo_id, keyword) VALUES(?, ?)",
                (repo.id, keyword),
            )
        return not existed

    @staticmethod
    def _row_to_repo(row: sqlite3.Row | dict[str, Any]) -> Repo:
        try:
            topics = json.loads(row["topics"] or "[]")
        except (json.JSONDecodeError, TypeError):
            topics = []
        return Repo(
            id=row["id"],
            full_name=row["full_name"],
            url=row["url"],
            description=row["description"],
            language=row["language"],
            topics=topics,
            created_at=row["created_at"],
            pushed_at=row["pushed_at"],
            updated_at=row["updated_at"],
            archived=bool(row["archived"]),
            fork=bool(row["fork"]),
            stars=row["stars"],
            forks=row["forks"],
            license=row["license"],
            homepage=row["homepage"],
            default_branch=row["default_branch"],
            readme_text=row["readme_text"],
            readme_etag=row["readme_etag"],
            readme_hash=row["readme_hash"],
            fetched_at=row["fetched_at"],
        )

    def get_repo(self, repo_id_or_name: int | str) -> Repo | None:
        with self.connect() as conn:
            if isinstance(repo_id_or_name, int) or str(repo_id_or_name).isdigit():
                row = conn.execute(
                    "SELECT * FROM repos WHERE id = ?", (int(repo_id_or_name),)
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM repos WHERE full_name = ?", (str(repo_id_or_name),)
                ).fetchone()
        return self._row_to_repo(row) if row else None

    def list_repos(
        self,
        language: str | None = None,
        min_stars: int = 0,
        limit: int = 100,
        include_archived: bool = False,
        include_forks: bool = False,
        keyword: str | None = None,
        with_readme: bool = True,
    ) -> list[Repo]:
        """List repos by star count, newest first, with the browse filters.

        ``with_readme=False`` skips README text, which no listing path uses: a
        100-row browse then avoids pulling megabytes of READMEs out of SQLite.
        Callers that need README text keep the default.
        """
        clauses = ["stars >= ?"]
        params: list[Any] = [min_stars]
        if language:
            clauses.append("language = ?")
            params.append(language)
        if keyword:
            clauses.append(
                "EXISTS (SELECT 1 FROM repo_keywords rk WHERE rk.repo_id = repos.id AND rk.keyword = ?)"
            )
            params.append(keyword)
        if not include_archived:
            clauses.append("archived = 0")
        if not include_forks:
            clauses.append("fork = 0")
        params.append(limit)
        select = "*" if with_readme else _REPO_SUMMARY_SELECT
        sql = f"SELECT {select} FROM repos WHERE {' AND '.join(clauses)} ORDER BY stars DESC LIMIT ?"
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [
            self._row_to_repo(r if with_readme else self._as_summary_row(r))
            for r in rows
        ]

    @staticmethod
    def _as_summary_row(row: Any) -> dict[str, Any]:
        """Fill the README columns with ``None`` so ``_row_to_repo`` can map a
        display-only projection that never selected them."""
        data: dict[str, Any] = {
            "readme_text": None,
            "readme_etag": None,
            "readme_hash": None,
        }
        data.update({key: row[key] for key in row.keys()})
        return data

    def count_repos(
        self,
        language: str | None = None,
        min_stars: int = 0,
        include_archived: bool = True,
        include_forks: bool = True,
        keyword: str | None = None,
    ) -> int:
        """Count indexed repos, optionally narrowed by the /search browse filters.

        Called without arguments it counts the whole index, which is what
        ``/health`` and the Discover stats card report. The search page passes
        every filter explicitly, mirroring ``list_repos``' browsing defaults, so
        it can state how many indexed repos its filters match. ``keyword`` narrows
        the count to the crawled-keyword membership, exactly as ``list_repos``
        does, so the count and the rows it describes cannot disagree.
        """
        clauses = ["stars >= ?"]
        params: list[Any] = [min_stars]
        if language:
            clauses.append("language = ?")
            params.append(language)
        if keyword:
            clauses.append(
                "EXISTS (SELECT 1 FROM repo_keywords rk WHERE rk.repo_id = repos.id AND rk.keyword = ?)"
            )
            params.append(keyword)
        if not include_archived:
            clauses.append("archived = 0")
        if not include_forks:
            clauses.append("fork = 0")
        with self.connect() as conn:
            return int(
                conn.execute(
                    f"SELECT COUNT(*) FROM repos WHERE {' AND '.join(clauses)}", params
                ).fetchone()[0]
            )

    def keyword_counts(self) -> dict[str, int]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT keyword, COUNT(*) AS n FROM repo_keywords GROUP BY keyword ORDER BY n DESC"
            ).fetchall()
        return {r["keyword"]: int(r["n"]) for r in rows}

    def keyword_membership(self) -> dict[int, list[str]]:
        """Every (repo, keyword) pair in one query, as a repo-id to keywords map.

        Keyword leaderboards need to know which keyword groups a repo belongs
        to, which the single-keyword ``list_repos`` filter cannot answer. One
        query keeps the read cheap on a large index.
        """
        members: dict[int, list[str]] = {}
        with self.connect() as conn:
            for row in conn.execute("SELECT repo_id, keyword FROM repo_keywords"):
                members.setdefault(int(row["repo_id"]), []).append(row["keyword"])
        return members

    @staticmethod
    def _fts_query(query: str) -> str:
        terms = [t for t in query.replace('"', " ").split() if t]
        return " ".join(f'"{t.replace(chr(34), chr(34) * 2)}"' for t in terms)

    def search_fts(self, query: str, limit: int = 50) -> list[Repo]:
        match = self._fts_query(query)
        if not match:
            return []
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT r.* FROM repos_fts f
                JOIN repos r ON r.id = f.rowid
                WHERE repos_fts MATCH ?
                ORDER BY rank
                LIMIT ?
                """,
                (match, limit),
            ).fetchall()
        return [self._row_to_repo(r) for r in rows]

    def search_fts_ids(self, query: str, limit: int = 5000) -> list[int]:
        """Ids of repos matching the full-text query, in FTS rank order.

        Returns ids only: a page can narrow a broad query without pulling
        README text into memory, then fetch just the rows it will show.
        """
        match = self._fts_query(query)
        if not match:
            return []
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT rowid FROM repos_fts WHERE repos_fts MATCH ? ORDER BY rank LIMIT ?",
                (match, limit),
            ).fetchall()
        return [int(row[0]) for row in rows]

    def repos_by_ids(self, repo_ids: Sequence[int]) -> list[Repo]:
        """Fetch repos by id in the requested order, ignoring unknown ids."""
        ids = list(dict.fromkeys(int(i) for i in repo_ids))
        if not ids:
            return []
        found: dict[int, Repo] = {}
        with self.connect() as conn:
            for start in range(0, len(ids), 500):
                chunk = ids[start : start + 500]
                marks = ",".join("?" for _ in chunk)
                for row in conn.execute(
                    f"SELECT * FROM repos WHERE id IN ({marks})", chunk
                ):
                    repo = self._row_to_repo(row)
                    found[repo.id] = repo
        return [found[i] for i in ids if i in found]

    def count_fts_matches(
        self,
        query: str,
        *,
        languages: Sequence[str] | None = None,
        min_stars: int = 0,
        license: str | None = None,
        include_archived: bool = False,
        include_forks: bool = False,
    ) -> int:
        """Exact count of repos matching a full-text query plus /search filters.

        One SQL statement, so a search page can report how many indexed repos
        match without loading any of them.
        """
        match = self._fts_query(query)
        if not match:
            return 0
        clauses = ["r.stars >= ?"]
        params: list[Any] = [min_stars]
        langs = [lang for lang in (languages or []) if lang]
        if langs:
            clauses.append(f"r.language IN ({','.join('?' for _ in langs)})")
            params.extend(langs)
        if license:
            clauses.append("LOWER(r.license) = ?")
            params.append(license.strip().lower())
        if not include_archived:
            clauses.append("r.archived = 0")
        if not include_forks:
            clauses.append("r.fork = 0")
        sql = (
            "SELECT COUNT(*) FROM repos r WHERE r.id IN "
            "(SELECT rowid FROM repos_fts WHERE repos_fts MATCH ?)"
        )
        params.insert(0, match)
        with self.connect() as conn:
            return int(
                conn.execute(f"{sql} AND {' AND '.join(clauses)}", params).fetchone()[0]
            )

    def update_readme(
        self, repo_id: int, text: str | None, etag: str | None, readme_hash: str | None
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE repos SET readme_text=?, readme_etag=?, readme_hash=?, fetched_at=? WHERE id=?",
                (text, etag, readme_hash, _iso_now(), repo_id),
            )

    def readme_etag(self, repo_id: int) -> str | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT readme_etag FROM repos WHERE id=?", (repo_id,)
            ).fetchone()
        return row["readme_etag"] if row else None

    def set_keywords(self, repo_id: int, keywords: Iterable[str]) -> None:
        with self.connect() as conn:
            conn.executemany(
                "INSERT OR IGNORE INTO repo_keywords(repo_id, keyword) VALUES(?, ?)",
                [(repo_id, k) for k in keywords],
            )

    # ---------------------------------------------------------- Hugging Face
    def upsert_hf_repo(self, repo: HFRepo, keyword: str | None = None) -> bool:
        """Store one indexed HF repo; returns whether it was newly inserted.

        Idempotent by ``repo_id``: a re-listing updates the same row instead of
        appending a second one, which is what makes ``hf snapshot`` a no-op the
        second time it runs on the same day.
        """
        with self.connect() as conn:
            inserted = self._upsert_hf_repo(conn, repo, keyword)
            self._bump_data_version(conn)
        return inserted

    @staticmethod
    def _upsert_hf_repo(
        conn: sqlite3.Connection, repo: HFRepo, keyword: str | None = None
    ) -> bool:
        existed = (
            conn.execute(
                "SELECT 1 FROM hf_repos WHERE repo_id=? AND kind=?",
                (repo.repo_id, repo.kind),
            ).fetchone()
            is not None
        )
        conn.execute(
            """
            INSERT INTO hf_repos (repo_id, kind, author, likes, downloads, trending_score,
                                  pipeline_tag, library_name, sdk, tags, description, gated,
                                  private, created_at, last_modified, github_full_name, fetched_at)
            VALUES (:repo_id, :kind, :author, :likes, :downloads, :trending_score,
                    :pipeline_tag, :library_name, :sdk, :tags, :description, :gated,
                    :private, :created_at, :last_modified, :github_full_name, :fetched_at)
            ON CONFLICT(repo_id, kind) DO UPDATE SET
                author=excluded.author,
                likes=excluded.likes,
                downloads=excluded.downloads,
                trending_score=excluded.trending_score,
                pipeline_tag=excluded.pipeline_tag,
                library_name=excluded.library_name,
                sdk=excluded.sdk,
                tags=excluded.tags,
                description=excluded.description,
                gated=excluded.gated,
                private=excluded.private,
                created_at=excluded.created_at,
                last_modified=excluded.last_modified,
                github_full_name=COALESCE(excluded.github_full_name, hf_repos.github_full_name),
                fetched_at=excluded.fetched_at
            """,
            {
                "repo_id": repo.repo_id,
                "kind": repo.kind,
                "author": repo.author,
                "likes": repo.likes,
                # 0 when the Hub reports no download count for the kind (a space):
                # the column is NOT NULL, and the per-kind column sets and the HF
                # daily series both omit it rather than show a fabricated 0.
                "downloads": repo.downloads or 0,
                "trending_score": repo.trending_score,
                "pipeline_tag": repo.pipeline_tag,
                "library_name": repo.library_name,
                "sdk": repo.sdk,
                "tags": json.dumps(repo.tags or []),
                "description": repo.description,
                "gated": repo.gated,
                "private": int(repo.private),
                "created_at": repo.created_at,
                "last_modified": repo.last_modified,
                # A link is only ever written by the explicit card-link path, so a
                # plain listing upsert must never wipe one.
                "github_full_name": repo.github_full_name or None,
                "fetched_at": _iso_now(),
            },
        )
        if keyword:
            conn.execute(
                "INSERT OR IGNORE INTO hf_repo_keywords(repo_id, kind, keyword) VALUES(?, ?, ?)",
                (repo.repo_id, repo.kind, keyword),
            )
        return not existed

    @staticmethod
    def _row_to_hf_repo(row: sqlite3.Row) -> HFRepo:
        try:
            tags = json.loads(row["tags"] or "[]")
        except (json.JSONDecodeError, TypeError):
            tags = []
        return HFRepo(
            repo_id=row["repo_id"],
            kind=row["kind"],
            author=row["author"],
            likes=int(row["likes"] or 0),
            downloads=int(row["downloads"] or 0),
            trending_score=row["trending_score"],
            pipeline_tag=row["pipeline_tag"],
            library_name=row["library_name"],
            sdk=row["sdk"],
            tags=tags,
            description=row["description"],
            gated=row["gated"],
            private=bool(row["private"]),
            created_at=row["created_at"],
            last_modified=row["last_modified"],
            github_full_name=row["github_full_name"],
        )

    def get_hf_repo(self, repo_id: str, kind: str | None = None) -> HFRepo | None:
        """One indexed repo, or None. ``kind`` disambiguates a shared owner/name."""
        sql = "SELECT * FROM hf_repos WHERE repo_id=?"
        params: list[Any] = [str(repo_id)]
        if kind is not None:
            sql += " AND kind=?"
            params.append(kind)
        with self.connect() as conn:
            row = conn.execute(sql, params).fetchone()
        return self._row_to_hf_repo(row) if row else None

    def get_hf_repos(
        self, repo_ids: Sequence[str], kind: str | None = None
    ) -> list[HFRepo]:
        """Every indexed row for these ids, in the requested order.

        Ids are looked up in batches so a long explicit list stays one statement
        per batch, and an id that is not indexed is skipped rather than guessed
        at. With ``kind`` the lookup is scoped to that kind, so a snapshot aimed
        at models never touches a dataset that happens to share the owner/name.
        """
        wanted = list(dict.fromkeys(str(rid) for rid in repo_ids))
        if not wanted:
            return []
        found: dict[tuple[str, str], HFRepo] = {}
        with self.connect() as conn:
            for start in range(0, len(wanted), 400):
                chunk = wanted[start : start + 400]
                marks = ",".join("?" for _ in chunk)
                sql = f"SELECT * FROM hf_repos WHERE repo_id IN ({marks})"
                params: list[Any] = list(chunk)
                if kind is not None:
                    sql += " AND kind=?"
                    params.append(kind)
                for row in conn.execute(sql, params):
                    repo = self._row_to_hf_repo(row)
                    found[(repo.repo_id, repo.kind)] = repo
        if kind is not None:
            return [found[(rid, kind)] for rid in wanted if (rid, kind) in found]
        ordered: list[HFRepo] = []
        for rid in wanted:
            for (found_id, _found_kind), repo in found.items():
                if found_id == rid:
                    ordered.append(repo)
        return ordered

    def list_hf_repos(
        self,
        kind: str | None = None,
        *,
        pipeline_tag: str | None = None,
        library_name: str | None = None,
        sdk: str | None = None,
        gated_only: bool = False,
        min_likes: int = 0,
        keyword: str | None = None,
        limit: int = 100,
    ) -> list[HFRepo]:
        """Indexed repos, most-liked first, with the browse filters.

        One statement for the candidate pool: the ranking engine calls this once
        per request and then slices in memory, the same shape as ``list_repos``.
        """
        clauses = ["likes >= ?"]
        params: list[Any] = [min_likes]
        if kind:
            clauses.append("kind = ?")
            params.append(kind)
        if pipeline_tag:
            clauses.append("pipeline_tag = ?")
            params.append(pipeline_tag)
        if library_name:
            clauses.append("library_name = ?")
            params.append(library_name)
        if sdk:
            clauses.append("sdk = ?")
            params.append(sdk)
        if gated_only:
            clauses.append("gated IS NOT NULL")
        if keyword:
            clauses.append(
                "EXISTS (SELECT 1 FROM hf_repo_keywords hk "
                "WHERE hk.repo_id = hf_repos.repo_id AND hk.keyword = ?)"
            )
            params.append(keyword)
        params.append(limit)
        sql = (
            f"SELECT * FROM hf_repos WHERE {' AND '.join(clauses)} "
            "ORDER BY likes DESC, repo_id LIMIT ?"
        )
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_hf_repo(row) for row in rows]

    def count_hf_repos(self, kind: str | None = None) -> int:
        sql = "SELECT COUNT(*) FROM hf_repos"
        params: list[Any] = []
        if kind:
            sql += " WHERE kind=?"
            params.append(kind)
        with self.connect() as conn:
            return int(conn.execute(sql, params).fetchone()[0])

    def hf_counts_by_kind(self) -> dict[str, int]:
        """Row count per kind, for the index overview card."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT kind, COUNT(*) n FROM hf_repos GROUP BY kind"
            ).fetchall()
        return {row["kind"]: int(row["n"]) for row in rows}

    def delete_hf_repo(self, repo_id: str, kind: str | None = None) -> bool:
        sql = "DELETE FROM hf_repos WHERE repo_id=?"
        params: list[Any] = [str(repo_id)]
        if kind is not None:
            sql += " AND kind=?"
            params.append(kind)
        with self.connect() as conn:
            cur = conn.execute(sql, params)
        return cur.rowcount > 0

    def set_hf_keywords(self, repo_id: str, kind: str, keywords: Iterable[str]) -> None:
        with self.connect() as conn:
            conn.executemany(
                "INSERT OR IGNORE INTO hf_repo_keywords(repo_id, kind, keyword) VALUES(?, ?, ?)",
                [(repo_id, kind, keyword) for keyword in keywords],
            )

    def hf_keyword_membership(self) -> dict[tuple[str, str], list[str]]:
        """Every (repo, keyword) pair in one query, keyed by (repo_id, kind)."""
        members: dict[tuple[str, str], list[str]] = {}
        with self.connect() as conn:
            for row in conn.execute(
                "SELECT repo_id, kind, keyword FROM hf_repo_keywords"
            ):
                members.setdefault((str(row["repo_id"]), str(row["kind"])), []).append(
                    row["keyword"]
                )
        return members

    def search_hf_fts(self, query: str, limit: int = 50) -> list[HFRepo]:
        """Indexed HF repos whose id, description, or tags match every term."""
        match = self._fts_query(query)
        if not match:
            return []
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT r.* FROM hf_fts f
                JOIN hf_repos r ON r.rowid = f.rowid
                WHERE hf_fts MATCH ?
                ORDER BY rank
                LIMIT ?
                """,
                (match, limit),
            ).fetchall()
        return [self._row_to_hf_repo(row) for row in rows]

    def link_hf_repo_github(
        self, repo_id: str, github_full_name: str, kind: str | None = None
    ) -> bool:
        """Record the explicit GitHub link for an HF repo.

        The caller extracted ``github_full_name`` from a model card, so this is a
        store-and-forget write: nothing here invents a link, and a name that
        matches no indexed GitHub repo is still stored (the page then says the
        mirror is not indexed, which is the truth).
        """
        sql = "UPDATE hf_repos SET github_full_name=? WHERE repo_id=?"
        params: list[Any] = [github_full_name, str(repo_id)]
        if kind is not None:
            sql += " AND kind=?"
            params.append(kind)
        with self.connect() as conn:
            cur = conn.execute(sql, params)
        return cur.rowcount > 0

    def hf_repos_for_github(self, github_full_name: str) -> list[HFRepo]:
        """HF repos that declare this GitHub repo, most-liked first."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM hf_repos WHERE LOWER(github_full_name)=LOWER(?) "
                "ORDER BY likes DESC",
                (str(github_full_name),),
            ).fetchall()
        return [self._row_to_hf_repo(row) for row in rows]

    # ------------------------------------------------------- HF counter history
    def save_hf_daily(
        self,
        repo_id: str,
        kind: str,
        counter: str,
        day: date,
        value: int,
    ) -> None:
        """Store (or overwrite) one counter observation for one day."""
        with self.connect() as conn:
            self._save_hf_daily(conn, repo_id, kind, counter, day, value)
            self._bump_data_version(conn)

    def _save_hf_daily(
        self,
        conn: sqlite3.Connection,
        repo_id: str,
        kind: str,
        counter: str,
        day: date,
        value: int,
    ) -> None:
        conn.execute(
            "INSERT INTO hf_daily(repo_id, kind, counter, day, value) VALUES(?, ?, ?, ?, ?) "
            "ON CONFLICT(repo_id, kind, counter, day) DO UPDATE SET value=excluded.value",
            (repo_id, kind, counter, day.isoformat(), int(value)),
        )

    def save_hf_counters(
        self,
        repo_id: str,
        kind: str,
        counters: Mapping[str, int],
        day: date,
    ) -> None:
        """Store every counter for one repo in a single connection."""
        if not counters:
            return
        with self.connect() as conn:
            for counter, value in counters.items():
                self._save_hf_daily(conn, repo_id, kind, counter, day, int(value))
            self._bump_data_version(conn)

    def hf_daily_rows(
        self,
        repo_id: str,
        counter: str,
        days: int,
        today: date | None = None,
    ) -> list[HFDay]:
        """The stored ``(day, value)`` series inside the inclusive window."""
        today = today or utc_today()
        since = today - timedelta(days=max(days - 1, 0))
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT day, value FROM hf_daily "
                "WHERE repo_id=? AND counter=? AND day>=? AND day<=? ORDER BY day",
                (repo_id, counter, since.isoformat(), today.isoformat()),
            ).fetchall()
        return [
            HFDay(date.fromisoformat(row["day"]), int(row["value"])) for row in rows
        ]

    def hf_daily_day_span(self, today: date | None = None) -> list[date]:
        """Every day any counter was snapshotted, oldest first.

        One statement for the index overview: "the newest snapshot is from X"
        needs to know the newest stored day across all repos, not just one.
        """
        today = today or utc_today()
        cutoff = today - timedelta(days=365)
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT day FROM hf_daily WHERE day>=? AND day<=? ORDER BY day",
                (cutoff.isoformat(), today.isoformat()),
            ).fetchall()
        return [date.fromisoformat(row["day"]) for row in rows]

    def hf_daily_day_count(
        self, repo_id: str, counter: str, days: int, today: date | None = None
    ) -> int:
        """How many of the window's days are actually stored.

        Shown on the detail page next to the history, so a partial window is
        stated as a number of days rather than presented as full coverage.
        """
        today = today or utc_today()
        since = today - timedelta(days=max(days - 1, 0))
        with self.connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) n FROM hf_daily "
                "WHERE repo_id=? AND counter=? AND day>=? AND day<=?",
                (repo_id, counter, since.isoformat(), today.isoformat()),
            ).fetchone()
        return int(row["n"])

    def hf_daily_days(
        self,
        counter: str,
        *,
        kind: str | None = None,
        today: date | None = None,
    ) -> list[date]:
        """Every day this counter was snapshotted, oldest first, last 367 days.

        The range matches the widest read the rising-apps engine makes (the
        365d window's series read reaches ``window_start - 2``), so a day the
        engine can actually use as a baseline is never missing from the
        machine-readable availability list.

        The machine-readable "what is available" answer behind the Phase 23
        rising-apps view: scoped to one counter (and kind, because ``hf_daily``
        is keyed by ``(repo_id, kind, counter, day)`` and a model and a space
        sharing an id are two series), so a space page never claims days a
        model's snapshots filled in.
        """
        today = today or utc_today()
        cutoff = today - timedelta(days=367)
        clauses = ["counter=?", "day>=?", "day<=?"]
        params: list[Any] = [counter, cutoff.isoformat(), today.isoformat()]
        if kind:
            clauses.append("kind=?")
            params.append(kind)
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT DISTINCT day FROM hf_daily WHERE {' AND '.join(clauses)} "
                "ORDER BY day",
                params,
            ).fetchall()
        return [date.fromisoformat(row["day"]) for row in rows]

    def bulk_hf_series(
        self,
        repo_ids: Sequence[str],
        counter: str,
        *,
        kind: str | None = None,
        since: date,
        until: date,
    ) -> dict[str, list[HFDay]]:
        """Stored ``(day, value)`` series for many repos over one day range.

        The Phase 23 rising-apps read: the whole candidate pool's raw series in
        a single connection, batched like ``bulk_hf_windows`` so SQLite's
        variable limit is never approached. ``kind`` filters the read because
        the ``hf_daily`` key includes it — without the filter a repo that is
        both a model and a space would merge two unrelated series.
        """
        ids = list(dict.fromkeys(str(i) for i in repo_ids))
        if not ids:
            return {}
        series: dict[str, list[HFDay]] = {repo_id: [] for repo_id in ids}
        clauses = ["counter=?", "day>=?", "day<=?"]
        params: list[Any] = [counter, since.isoformat(), until.isoformat()]
        if kind:
            clauses.append("kind=?")
            params.append(kind)
        clause_sql = " AND ".join(clauses)
        with self.connect() as conn:
            for start in range(0, len(ids), 400):
                chunk = ids[start : start + 400]
                marks = ",".join("?" for _ in chunk)
                for row in conn.execute(
                    f"SELECT repo_id, day, value FROM hf_daily "
                    f"WHERE repo_id IN ({marks}) AND {clause_sql} "
                    f"ORDER BY repo_id, day",
                    (*chunk, *params),
                ):
                    repo_id = str(row["repo_id"])
                    if repo_id in series:
                        series[repo_id].append(
                            HFDay(date.fromisoformat(row["day"]), int(row["value"]))
                        )
        return series

    def hf_sdk_values(self, kind: str | None = None) -> list[str]:
        """Distinct stored SDK values, oldest-free alphabetical order.

        The rising-apps category picker's vocabulary: data-driven, because the
        SDKs present depend on what the crawl indexed, and a picker naming an
        SDK the index never saw would be a 400 factory.
        """
        sql = "SELECT DISTINCT sdk FROM hf_repos WHERE sdk IS NOT NULL AND sdk != ''"
        params: list[Any] = []
        if kind:
            sql += " AND kind=?"
            params.append(kind)
        sql += " ORDER BY sdk"
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [str(row["sdk"]) for row in rows]

    def hf_windows(
        self,
        repo_id: str,
        counters: Sequence[str] | str,
        windows: Sequence[int],
        today: date | None = None,
        created: date | None = None,
    ) -> dict[str, dict[int, tuple[int, bool]]]:
        """All window gains for one repo's counters, from one connection.

        ``created`` is the repo's creation *date* (parsed by the caller from the
        stored ISO stamp): a repo born inside the window has all the history the
        window can hold, which is the same exemption ``trends.star_gain`` grants.
        """
        today = today or utc_today()
        wanted_counters = (
            [counters] if isinstance(counters, str) else [str(c) for c in counters]
        )
        wanted_windows = list(dict.fromkeys(int(w) for w in windows))
        if not wanted_counters or not wanted_windows:
            return {}
        earliest = today - timedelta(days=max(max(wanted_windows) - 1, 0) + 2)
        series: dict[str, list[tuple[date, int]]] = {
            counter: [] for counter in wanted_counters
        }
        with self.connect() as conn:
            marks = ",".join("?" for _ in wanted_counters)
            for row in conn.execute(
                f"SELECT counter, day, value FROM hf_daily "
                f"WHERE repo_id=? AND counter IN ({marks}) AND day>=? AND day<=? "
                f"ORDER BY counter, day",
                (repo_id, *wanted_counters, earliest.isoformat(), today.isoformat()),
            ):
                series[str(row["counter"])].append(
                    (date.fromisoformat(row["day"]), int(row["value"]))
                )
        return {
            counter: _hf_windows_from_rows(
                series[counter], wanted_windows, today, created
            )
            for counter in wanted_counters
        }

    def bulk_hf_windows(
        self,
        repo_ids: Sequence[str],
        *,
        counters: Sequence[str],
        windows: Sequence[int],
        today: date | None = None,
        created_by_id: Mapping[str, date | None] | None = None,
    ) -> dict[str, dict[str, dict[int, tuple[int, bool]]]]:
        """Window gains for many repos and counters using a single connection.

        The HF equivalent of ``bulk_trend_windows``: the ranking engine calls
        this once per request with the whole candidate pool, so a page never
        opens one connection per repo. Repos are read in batches so SQLite's
        variable limit is never approached.
        """
        today = today or utc_today()
        ids = list(dict.fromkeys(str(i) for i in repo_ids))
        wanted_counters = [str(c) for c in counters]
        wanted_windows = list(dict.fromkeys(int(w) for w in windows))
        if not ids or not wanted_counters or not wanted_windows:
            return {}
        # Two days of slack beyond the longest window: the newest row *before* a window
        # opens is its baseline, so the read has to reach that far back.
        earliest = (
            today - timedelta(days=max(max(wanted_windows) - 1, 0) + 2)
        ).isoformat()
        through = today.isoformat()
        daily: dict[tuple[str, str], list[tuple[date, int]]] = {
            (repo_id, counter): [] for repo_id in ids for counter in wanted_counters
        }
        created_by_id = created_by_id or {}
        with self.connect() as conn:
            for start in range(0, len(ids), 400):
                chunk = ids[start : start + 400]
                marks = ",".join("?" for _ in chunk)
                counter_marks = ",".join("?" for _ in wanted_counters)
                for row in conn.execute(
                    f"SELECT repo_id, counter, day, value FROM hf_daily "
                    f"WHERE repo_id IN ({marks}) AND counter IN ({counter_marks}) "
                    f"AND day>=? AND day<=? ORDER BY repo_id, counter, day",
                    (*chunk, *wanted_counters, earliest, through),
                ):
                    key = (str(row["repo_id"]), str(row["counter"]))
                    if key in daily:
                        daily[key].append(
                            (date.fromisoformat(row["day"]), int(row["value"]))
                        )
        return {
            repo_id: {
                counter: _hf_windows_from_rows(
                    daily[(repo_id, counter)],
                    wanted_windows,
                    today,
                    (created_by_id or {}).get(repo_id),
                )
                for counter in wanted_counters
            }
            for repo_id in ids
        }

    # --------------------------------------------------------------- star data
    def save_star_days(self, repo_id: int, days: Iterable[StarDay]) -> None:
        rows = [(repo_id, d.day.isoformat(), d.gained) for d in days]
        if not rows:
            return
        with self.connect() as conn:
            conn.executemany(
                "INSERT INTO star_daily(repo_id, day, stars_gained) VALUES(?, ?, ?) "
                "ON CONFLICT(repo_id, day) DO UPDATE SET stars_gained=excluded.stars_gained",
                rows,
            )
            self._bump_data_version(conn)

    def get_star_days(
        self, repo_id: int, since: date | None = None, until: date | None = None
    ) -> list[StarDay]:
        clauses = ["repo_id = ?"]
        params: list[Any] = [repo_id]
        if since:
            clauses.append("day >= ?")
            params.append(since.isoformat())
        if until:
            clauses.append("day <= ?")
            params.append(until.isoformat())
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT day, stars_gained FROM star_daily WHERE {' AND '.join(clauses)} ORDER BY day",
                params,
            ).fetchall()
        return [
            StarDay(date.fromisoformat(r["day"]), int(r["stars_gained"])) for r in rows
        ]

    def sum_star_days(
        self, repo_id: int, days: int, today: date | None = None
    ) -> tuple[int, int]:
        """Return (number of daily rows, sum) for the inclusive window."""
        today = today or utc_today()
        since = today - timedelta(days=max(days - 1, 0))
        with self.connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) n, COALESCE(SUM(stars_gained), 0) s FROM star_daily "
                "WHERE repo_id=? AND day >= ? AND day <= ?",
                (repo_id, since.isoformat(), today.isoformat()),
            ).fetchone()
        return int(row["n"]), int(row["s"])

    def trend_windows(
        self,
        repo_id: int,
        windows: Sequence[int],
        today: date | None = None,
        created: date | None = None,
    ) -> dict[int, tuple[int, bool]]:
        """All window gains for one repo using a single database connection."""
        today = today or utc_today()
        windows = list(windows)
        if not windows:
            return {}
        earliest = today - timedelta(days=max(max(windows) - 1, 0))
        with self.connect() as conn:
            daily_rows = conn.execute(
                "SELECT day, stars_gained FROM star_daily "
                "WHERE repo_id=? AND day>=? AND day<=? ORDER BY day",
                (repo_id, earliest.isoformat(), today.isoformat()),
            ).fetchall()
            snapshot_rows = conn.execute(
                "SELECT day, stars FROM snapshots WHERE repo_id=? AND day<=? ORDER BY day",
                (repo_id, today.isoformat()),
            ).fetchall()

        daily = [
            (date.fromisoformat(r["day"]), int(r["stars_gained"])) for r in daily_rows
        ]
        snapshots = [
            (date.fromisoformat(r["day"]), int(r["stars"])) for r in snapshot_rows
        ]
        return _windows_from_rows(daily, snapshots, windows, today, created)

    def bulk_trend_windows(
        self,
        repo_ids: Sequence[int],
        windows: Sequence[int],
        today: date | None = None,
        created_by_id: Mapping[int, date | None] | None = None,
        daily_by_id: dict[int, list[StarDay]] | None = None,
        latest_snapshot_by_id: dict[int, date] | None = None,
    ) -> dict[int, dict[int, tuple[int, bool]]]:
        """Window gains for many repos using a single connection.

        ``get_trending`` used to open one connection per candidate repo, which
        made large local indexes unusably slow. Rows are fetched in batches so
        SQLite's variable limit is never approached.

        ``daily_by_id`` is an optional out-param for the one ranking that needs
        per-day shape (``cooling``): it is filled from the read this method
        already makes, so per-day data still costs one connection per request.
        Repos with no daily rows are left out of it rather than mapped to an
        empty list.

        ``latest_snapshot_by_id`` is the same kind of out-param for the Atom
        feed's ``updated`` timestamps: the most recent snapshot day per repo,
        read from the snapshot rows this method already fetches (no lower
        bound, so it is the latest observation, not a windowed one). Repos
        with no snapshots are left out rather than mapped to a guessed day.
        """
        today = today or utc_today()
        ids = list(dict.fromkeys(repo_ids))
        if not ids or not windows:
            return {}
        earliest = (today - timedelta(days=max(max(windows) - 1, 0))).isoformat()
        through = today.isoformat()
        daily_rows: dict[int, list[tuple[date, int]]] = {rid: [] for rid in ids}
        snaps_by_id: dict[int, list[tuple[date, int]]] = {rid: [] for rid in ids}
        created_by_id = created_by_id or {}
        with self.connect() as conn:
            for start in range(0, len(ids), 500):
                chunk = ids[start : start + 500]
                marks = ",".join("?" for _ in chunk)
                for row in conn.execute(
                    f"SELECT repo_id, day, stars_gained FROM star_daily "
                    f"WHERE repo_id IN ({marks}) AND day>=? AND day<=? ORDER BY repo_id, day",
                    (*chunk, earliest, through),
                ):
                    daily_rows[row["repo_id"]].append(
                        (date.fromisoformat(row["day"]), int(row["stars_gained"]))
                    )
                for row in conn.execute(
                    f"SELECT repo_id, day, stars FROM snapshots "
                    f"WHERE repo_id IN ({marks}) AND day<=? ORDER BY repo_id, day",
                    (*chunk, through),
                ):
                    snaps_by_id[row["repo_id"]].append(
                        (date.fromisoformat(row["day"]), int(row["stars"]))
                    )
        if daily_by_id is not None:
            daily_by_id.update(
                {
                    rid: [StarDay(day, gained) for day, gained in rows]
                    for rid, rows in daily_rows.items()
                    if rows
                }
            )
        if latest_snapshot_by_id is not None:
            latest_snapshot_by_id.update(
                {rid: snaps[-1][0] for rid, snaps in snaps_by_id.items() if snaps}
            )
        return {
            rid: _windows_from_rows(
                daily_rows[rid],
                snaps_by_id[rid],
                windows,
                today,
                created_by_id.get(rid),
            )
            for rid in ids
        }

    def bulk_star_series(
        self,
        repo_ids: Sequence[int],
        *,
        since: date,
        today: date,
        created_by_id: dict[int, date | None] | None = None,
    ) -> dict[int, tuple[list[tuple[date, int]], list[tuple[date, int]]]]:
        """Raw per-day and snapshot series for many repos, one connection.

        The bulk shape ``watchlist_digest`` computes digest windows from: one
        batched read of ``star_daily`` gains and ``snapshots`` counters, the
        same batching ``bulk_trend_windows`` uses so SQLite's variable limit
        is never approached. Window math stays in the engine, which keeps the
        honesty rules in one place and lets tests inject series directly.

        ``created_by_id`` is the same kind of out-param ``daily_by_id`` is for
        ``bulk_trend_windows``: each repo's creation day, read from the rows
        this method already touches, so the engine can exempt a repo whose
        whole lifetime fits inside a window without a second query.
        """
        ids = list(dict.fromkeys(repo_ids))
        daily: dict[int, list[tuple[date, int]]] = {rid: [] for rid in ids}
        snaps: dict[int, list[tuple[date, int]]] = {rid: [] for rid in ids}
        if not ids:
            return {}
        with self.connect() as conn:
            for start in range(0, len(ids), 500):
                chunk = ids[start : start + 500]
                marks = ",".join("?" for _ in chunk)
                if created_by_id is not None:
                    for row in conn.execute(
                        f"SELECT id, created_at FROM repos WHERE id IN ({marks})",
                        chunk,
                    ):
                        parsed = _parse_date(row["created_at"])
                        created_by_id[row["id"]] = parsed
                for row in conn.execute(
                    f"SELECT repo_id, day, stars_gained FROM star_daily "
                    f"WHERE repo_id IN ({marks}) AND day>=? AND day<=? ORDER BY repo_id, day",
                    (*chunk, since.isoformat(), today.isoformat()),
                ):
                    daily[row["repo_id"]].append(
                        (date.fromisoformat(row["day"]), int(row["stars_gained"]))
                    )
                for row in conn.execute(
                    f"SELECT repo_id, day, stars FROM snapshots "
                    f"WHERE repo_id IN ({marks}) AND day>=? AND day<=? ORDER BY repo_id, day",
                    (*chunk, since.isoformat(), today.isoformat()),
                ):
                    snaps[row["repo_id"]].append(
                        (date.fromisoformat(row["day"]), int(row["stars"]))
                    )
        return {rid: (daily[rid], snaps[rid]) for rid in ids}

    def star_day_bounds(
        self, repo_id: int, days: int, today: date | None = None
    ) -> tuple[date | None, date | None]:
        """First and last stored day inside the inclusive window."""
        today = today or utc_today()
        since = today - timedelta(days=max(days - 1, 0))
        with self.connect() as conn:
            row = conn.execute(
                "SELECT MIN(day) lo, MAX(day) hi FROM star_daily "
                "WHERE repo_id=? AND day >= ? AND day <= ?",
                (repo_id, since.isoformat(), today.isoformat()),
            ).fetchone()
        if not row or row["lo"] is None:
            return None, None
        return date.fromisoformat(row["lo"]), date.fromisoformat(row["hi"])

    def save_snapshot(
        self, repo_id: int, stars: int, forks: int = 0, day: date | None = None
    ) -> None:
        day = day or utc_today()
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO snapshots(repo_id, day, stars, forks) VALUES(?, ?, ?, ?) "
                "ON CONFLICT(repo_id, day) DO UPDATE SET stars=excluded.stars, forks=excluded.forks",
                (repo_id, day.isoformat(), stars, forks),
            )
            self._bump_data_version(conn)

    def snapshot_gain(
        self, repo_id: int, days: int, today: date | None = None
    ) -> int | None:
        today = today or utc_today()
        since = today - timedelta(days=days)
        with self.connect() as conn:
            latest = conn.execute(
                "SELECT day, stars FROM snapshots WHERE repo_id=? AND day<=? ORDER BY day DESC LIMIT 1",
                (repo_id, today.isoformat()),
            ).fetchone()
            baseline = conn.execute(
                "SELECT day, stars FROM snapshots WHERE repo_id=? AND day<=? ORDER BY day DESC LIMIT 1",
                (repo_id, since.isoformat()),
            ).fetchone()
        if not latest or not baseline:
            return None
        # Only use snapshots that actually bracket the requested window. An
        # arbitrarily old baseline would report e.g. months of growth as a
        # "1-day" gain.
        if (today - date.fromisoformat(latest["day"])).days > 2:
            return None
        if (since - date.fromisoformat(baseline["day"])).days > 2:
            return None
        return int(latest["stars"]) - int(baseline["stars"])

    def snapshot_count(self, repo_id: int) -> int:
        with self.connect() as conn:
            return int(
                conn.execute(
                    "SELECT COUNT(*) FROM snapshots WHERE repo_id=?", (repo_id,)
                ).fetchone()[0]
            )

    def get_snapshots(
        self, repo_id: int, since: date | None = None, until: date | None = None
    ) -> list[dict[str, Any]]:
        clauses = ["repo_id = ?"]
        params: list[Any] = [repo_id]
        if since:
            clauses.append("day >= ?")
            params.append(since.isoformat())
        if until:
            clauses.append("day <= ?")
            params.append(until.isoformat())
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT day, stars, forks FROM snapshots WHERE {' AND '.join(clauses)} ORDER BY day",
                params,
            ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------- crawl runs
    def start_run(self, profile: str) -> str:
        import uuid

        run_id = uuid.uuid4().hex
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO crawl_runs(id, profile, started_at, status, cursor) VALUES(?, ?, ?, 'running', '{}')",
                (run_id, profile, _iso_now()),
            )
        return run_id

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM crawl_runs WHERE id=?", (run_id,)
            ).fetchone()
        return dict(row) if row else None

    def latest_run(self) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM crawl_runs ORDER BY started_at DESC LIMIT 1"
            ).fetchone()
        return dict(row) if row else None

    def latest_run_since(self, started_at: str) -> dict[str, Any] | None:
        """Find the run a web job started without assuming it is the newest run."""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM crawl_runs WHERE started_at >= ? ORDER BY started_at DESC LIMIT 1",
                (started_at,),
            ).fetchone()
        return dict(row) if row else None

    def update_run(self, run_id: str, **fields: Any) -> None:
        if not fields:
            return
        allowed = {"status", "cursor", "finished_at", "error"}
        updates = {k: v for k, v in fields.items() if k in allowed}
        if not updates:
            return
        assignments = ", ".join(f"{k}=?" for k in updates)
        with self.connect() as conn:
            conn.execute(
                f"UPDATE crawl_runs SET {assignments} WHERE id=?",
                (*updates.values(), run_id),
            )

    def add_slices(self, run_id: str, slices: list[dict[str, Any]]) -> None:
        with self.connect() as conn:
            for idx, sl in enumerate(slices):
                conn.execute(
                    "INSERT OR IGNORE INTO crawl_slices"
                    "(run_id, idx, query, keyword, language, total_count, estimated_count, overflow) "
                    "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        run_id,
                        idx,
                        sl["query"],
                        sl.get("keyword"),
                        sl.get("language"),
                        sl.get("total_count"),
                        sl.get("estimated_count"),
                        1 if sl.get("overflow") else 0,
                    ),
                )

    def pending_slices(self, run_id: str) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM crawl_slices WHERE run_id=? AND status NOT IN ('done', 'partial') "
                "ORDER BY idx",
                (run_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def update_slice(self, slice_id: int, **fields: Any) -> None:
        allowed = {
            "status",
            "total_count",
            "estimated_count",
            "overflow",
            "pages_done",
            "graphql_cursor",
            "error",
        }
        updates = {k: v for k, v in fields.items() if k in allowed}
        if not updates:
            return
        assignments = ", ".join(f"{k}=?" for k in updates)
        with self.connect() as conn:
            conn.execute(
                f"UPDATE crawl_slices SET {assignments} WHERE id=?",
                (*updates.values(), slice_id),
            )

    def slice_counts(self, run_id: str) -> dict[str, int]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) n FROM crawl_slices WHERE run_id=? GROUP BY status",
                (run_id,),
            ).fetchall()
        return {r["status"]: int(r["n"]) for r in rows}

    # ----------------------------------------------------------- saved searches
    def save_search(self, name: str, params: dict[str, Any]) -> int:
        with self.connect() as conn:
            cur = conn.execute(
                "INSERT INTO saved_searches(name, params, created_at) VALUES(?, ?, ?) "
                "ON CONFLICT(name) DO UPDATE SET params=excluded.params",
                (name, json.dumps(params), _iso_now()),
            )
            return int(cur.lastrowid or 0)

    def list_saved_searches(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM saved_searches ORDER BY name").fetchall()
        return [
            {
                "id": r["id"],
                "name": r["name"],
                "params": json.loads(r["params"]),
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def delete_saved_search(self, name: str) -> bool:
        with self.connect() as conn:
            cur = conn.execute("DELETE FROM saved_searches WHERE name=?", (name,))
            return cur.rowcount > 0

    # -------------------------------------------------------- github accounts
    # The one rule for this section: the raw token never leaves the store. Rows
    # are projected through ``_row_to_account`` which replaces the token with
    # its last four characters, and the only raw-token read is
    # ``list_github_account_tokens`` — used solely to feed the crawler client,
    # never a UI, log, or export.

    @staticmethod
    def _row_to_account(row: sqlite3.Row) -> dict[str, Any]:
        """Project a github_accounts row for display: token -> token_tail.

        The full token is dropped here, at the single mapping point, rather than
        trusting every caller to omit it. ``token_tail`` is enough for a human to
        recognise which credential a row is (and enough for the client to key its
        per-token rate-limit bookkeeping) while being useless as a credential.
        """
        token = row["token"]
        return {
            "id": int(row["id"]),
            "label": row["label"],
            "token_tail": token[-4:],
            "status": row["status"],
            "error": row["error"],
            "core_remaining": row["core_remaining"],
            "core_limit": row["core_limit"],
            "core_reset": row["core_reset"],
            "search_remaining": row["search_remaining"],
            "search_limit": row["search_limit"],
            "search_reset": row["search_reset"],
            "checked_at": row["checked_at"],
            "created_at": row["created_at"],
        }

    def add_github_account(self, label: str, token: str) -> dict[str, Any]:
        """Register one GitHub PAT; returns the projected row (no raw token).

        Refused, never coerced: whitespace around a pasted label or token is
        trimmed (a form paste routinely ends with a newline) but an empty label
        or token is a ValueError, not something stored and patched later.
        Duplicate labels and duplicate tokens raise ValueError with messages
        meant for the UI: they name which of the two constraints fired and, for
        a duplicate token, show only the existing row's tail, never its token.
        The UNIQUE constraints in the schema are the backstop; the explicit
        checks exist so the error message can say *which* duplicate it was —
        an IntegrityError from SQLite cannot distinguish label from token.
        """
        label = (label or "").strip()
        token = (token or "").strip()
        if not label:
            raise ValueError("Account label must not be empty.")
        if not token:
            raise ValueError("Account token must not be empty.")
        with self.connect() as conn:
            if conn.execute(
                "SELECT 1 FROM github_accounts WHERE label=?", (label,)
            ).fetchone():
                raise ValueError(
                    f"An account labeled {label!r} already exists. "
                    "Choose a different label."
                )
            if conn.execute(
                "SELECT 1 FROM github_accounts WHERE token=?", (token,)
            ).fetchone():
                raise ValueError(
                    f"This token (…{token[-4:]}) is already registered "
                    "under a different label."
                )
            try:
                conn.execute(
                    "INSERT INTO github_accounts(label, token, created_at) "
                    "VALUES(?, ?, ?)",
                    (label, token, _iso_now()),
                )
            except sqlite3.IntegrityError as exc:
                # Two concurrent adds can both pass the SELECT guards above and
                # then race on INSERT; the UNIQUE constraints are the real
                # backstop. Surface it as the same ValueError the pre-checks
                # use so the web route's 409 path handles it (the raw sqlite
                # message names the table, never a token value).
                raise ValueError(
                    f"Account {label!r} or its token (…{token[-4:]}) was "
                    "already registered by a concurrent add."
                ) from exc
            row = conn.execute(
                "SELECT * FROM github_accounts WHERE label=?", (label,)
            ).fetchone()
        return self._row_to_account(row)

    def delete_github_account(self, account_id: int) -> bool:
        """Remove one account by id; True when a row actually went away."""
        with self.connect() as conn:
            cur = conn.execute(
                "DELETE FROM github_accounts WHERE id=?", (int(account_id),)
            )
            return cur.rowcount > 0

    def list_github_accounts(self) -> list[dict[str, Any]]:
        """All accounts, oldest first, with tokens reduced to their tails.

        This is the only listing path any caller should use; see the section
        comment. Id order is the registration order, which is also the rotation
        order the crawler client uses, so the UI and the crawler always agree on
        what "first account" means.
        """
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM github_accounts ORDER BY id"
            ).fetchall()
        return [self._row_to_account(row) for row in rows]

    def list_github_account_tokens(
        self, *, include_invalid: bool = False
    ) -> list[str]:
        """Raw tokens in registration order, for the crawler client only.

        The single sanctioned raw-token read. The crawler rotates through these
        to multiply rate limits; nothing that renders, exports, or logs may
        call this.

        Accounts a limit-probe has rejected (``status='invalid'`` — GitHub
        answered 401) are excluded by default: feeding a known-dead token to
        the crawler would only wedge requests on it. The probe route passes
        ``include_invalid=True`` because re-checking a rejected account is how
        it recovers (a token that works again flips the status back to ``ok``).
        """
        query = "SELECT token FROM github_accounts"
        if not include_invalid:
            query += " WHERE status != 'invalid'"
        with self.connect() as conn:
            rows = conn.execute(query + " ORDER BY id").fetchall()
        return [row["token"] for row in rows]

    def update_github_account_status(
        self,
        account_id: int,
        *,
        status: str | None = None,
        error: str | None | object = None,
        core_remaining: int | None = None,
        core_limit: int | None = None,
        core_reset: str | None | object = None,
        search_remaining: int | None = None,
        search_limit: int | None = None,
        search_reset: str | None | object = None,
        checked_at: str | None = None,
    ) -> None:
        """Patch the probe columns of one account; only provided fields move.

        The sentinel protocol: every keyword defaults to ``None``, which means
        "not provided — do not touch this column". To *clear* a nullable column
        (the module-level ``UNSET`` sentinel is exported for this), pass it
        explicitly: ``error=UNSET`` writes NULL, while ``error=None`` writes
        nothing. This is what lets the probe wipe a stale error after a success
        without a second UPDATE, and keeps a partial update from erasing fields
        another caller (the crawler's live tracking) wrote meanwhile.

        ``status`` is validated against the three stored values — refused, never
        coerced: an unknown status is a ValueError, not something mapped to
        "unverified" on the caller's behalf. An unknown account id raises
        ValueError too, so a UI racing a delete fails loudly instead of
        silently updating nothing.
        """
        if status is UNSET:
            # Refused, never coerced: status is NOT NULL in the schema, so a
            # "clear" request would crash at the UPDATE instead — say so here.
            raise ValueError("status cannot be cleared; pass a status value.")
        if status is not None and status not in {"ok", "invalid", "unverified"}:
            raise ValueError(
                f"Unknown account status {status!r}; "
                "expected 'ok', 'invalid' or 'unverified'."
            )
        columns: dict[str, Any] = {
            "status": status,
            "error": error,
            "core_remaining": core_remaining,
            "core_limit": core_limit,
            "core_reset": core_reset,
            "search_remaining": search_remaining,
            "search_limit": search_limit,
            "search_reset": search_reset,
            "checked_at": checked_at,
        }
        sets: list[str] = []
        params: list[Any] = []
        for name, value in columns.items():
            if value is None:
                continue  # not provided: leave the stored value alone
            if value is UNSET:
                sets.append(f"{name} = NULL")  # explicit clear
            else:
                sets.append(f"{name} = ?")
                params.append(value)
        if not sets:
            return  # nothing provided: a no-op, not an UPDATE that rewrites NULLs
        with self.connect() as conn:
            if conn.execute(
                "SELECT 1 FROM github_accounts WHERE id=?", (int(account_id),)
            ).fetchone() is None:
                raise ValueError(f"No account with id {account_id}.")
            params.append(int(account_id))
            conn.execute(
                f"UPDATE github_accounts SET {', '.join(sets)} WHERE id=?", params
            )

    # -------------------------------------------------------- custom keywords
    # The standalone crawler backend's extra planning keywords. Unlike
    # github_accounts there is no secret here: rows are plain label/topic/
    # phrases triples, so no projection layer is needed — but the same
    # "refused, never coerced" validation discipline applies at the store
    # boundary so a bad row can never reach the producer's planner.

    def add_custom_keyword(self, label: str, topic: str, phrases: list[str]) -> dict[str, Any]:
        """Add one custom crawl keyword; returns the stored row.

        Refused, never coerced: an empty or (after strip) whitespace-only
        label, an empty topic, or a phrases list with no non-empty phrase is a
        ValueError, not something trimmed into validity. A duplicate label is
        a ValueError too, with a message meant for the admin UI. ``phrases`` is
        stored as a JSON list (the schema's TEXT column) and echoed back as a
        Python list.
        """
        label = (label or "").strip()
        topic = (topic or "").strip()
        cleaned = [str(p).strip() for p in (phrases or [])]
        cleaned = [p for p in cleaned if p]
        if not label:
            raise ValueError("Keyword label must not be empty.")
        if not topic:
            raise ValueError("Keyword topic must not be empty.")
        if not cleaned:
            raise ValueError("At least one non-empty phrase is required.")
        with self.connect() as conn:
            if conn.execute(
                "SELECT 1 FROM custom_keywords WHERE label=?", (label,)
            ).fetchone():
                raise ValueError(
                    f"A keyword labeled {label!r} already exists. "
                    "Choose a different label."
                )
            created_at = _iso_now()
            conn.execute(
                "INSERT INTO custom_keywords(label, topic, phrases, created_at) "
                "VALUES(?, ?, ?, ?)",
                (label, topic, json.dumps(cleaned), created_at),
            )
        return {
            "label": label,
            "topic": topic,
            "phrases": cleaned,
            "created_at": created_at,
        }

    def delete_custom_keyword(self, label: str) -> bool:
        """Remove one custom keyword by label; True when a row went away."""
        with self.connect() as conn:
            cur = conn.execute(
                "DELETE FROM custom_keywords WHERE label=?", ((label or "").strip(),)
            )
            return cur.rowcount > 0

    def list_custom_keywords(self) -> list[dict[str, Any]]:
        """All custom keywords, registration order, phrases decoded to a list."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT label, topic, phrases, created_at FROM custom_keywords "
                "ORDER BY created_at, label"
            ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            try:
                phrases = json.loads(row["phrases"])
            except ValueError:
                # A hand-edited DB row is not the UI's problem to crash on;
                # show the truth (an unparseable list) as an empty one.
                phrases = []
            out.append(
                {
                    "label": row["label"],
                    "topic": row["topic"],
                    "phrases": phrases if isinstance(phrases, list) else [],
                    "created_at": row["created_at"],
                }
            )
        return out

    # -------------------------------------------------------------- watchlist
    def add_watch(self, repo_id: int, note: str | None = None) -> bool:
        """Watch a repo; return False when it was already watched.

        Re-watching updates the note only when a new one is given: a re-watch
        without a note keeps the existing one (``COALESCE``), so a plain
        re-watch can never erase what was written before. Either way the
        original ``created_at`` survives, so "watched since" stays true.
        """
        with self.connect() as conn:
            existing = conn.execute(
                "SELECT 1 FROM watchlist WHERE repo_id=?", (repo_id,)
            ).fetchone()
            if existing is None:
                conn.execute(
                    "INSERT INTO watchlist(repo_id, note, created_at) VALUES(?, ?, ?)",
                    (repo_id, note, _iso_now()),
                )
                return True
            conn.execute(
                "UPDATE watchlist SET note=COALESCE(?, note) WHERE repo_id=?",
                (note, repo_id),
            )
            return False

    def remove_watch(self, repo_id_or_name: int | str) -> bool:
        """Unwatch by numeric id or full name; return whether a row went away."""
        with self.connect() as conn:
            if isinstance(repo_id_or_name, str) and not repo_id_or_name.isdigit():
                cur = conn.execute(
                    "DELETE FROM watchlist WHERE repo_id IN "
                    "(SELECT id FROM repos WHERE full_name=?)",
                    (repo_id_or_name,),
                )
            else:
                cur = conn.execute(
                    "DELETE FROM watchlist WHERE repo_id=?",
                    (int(repo_id_or_name),),
                )
            return cur.rowcount > 0

    def list_watchlist(self) -> list[dict[str, Any]]:
        """Watched repos with their summary columns, oldest watch first."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT w.repo_id, w.note, w.created_at, "
                "repos.full_name, repos.url, repos.language, repos.stars "
                "FROM watchlist w JOIN repos ON repos.id = w.repo_id "
                "ORDER BY w.created_at, repos.full_name"
            ).fetchall()
        return [
            {
                "repo_id": r["repo_id"],
                "full_name": r["full_name"],
                "url": r["url"],
                "language": r["language"],
                "stars": int(r["stars"]),
                "note": r["note"],
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def watched_ids(self) -> set[int]:
        with self.connect() as conn:
            return {
                int(r["repo_id"])
                for r in conn.execute("SELECT repo_id FROM watchlist").fetchall()
            }

    def is_watched(self, repo_id: int) -> bool:
        with self.connect() as conn:
            return (
                conn.execute(
                    "SELECT 1 FROM watchlist WHERE repo_id=?", (repo_id,)
                ).fetchone()
                is not None
            )

    def watchlist_state(self) -> dict[str, str | None]:
        """Last-digest state: the gains baseline and when a digest last ran."""
        with self.connect() as conn:
            rows = {
                r["key"]: r["value"]
                for r in conn.execute("SELECT key, value FROM watchlist_state")
            }
        return {
            "baseline": rows.get("baseline"),
            "last_digest": rows.get("last_digest"),
        }

    def set_watchlist_state(
        self, *, baseline: date | None, last_digest: str | None = None
    ) -> None:
        """Persist the digest baseline (and optionally the last-run stamp)."""
        with self.connect() as conn:
            for key, value in (
                ("baseline", baseline.isoformat() if baseline else None),
                ("last_digest", last_digest),
            ):
                if value is None:
                    conn.execute("DELETE FROM watchlist_state WHERE key=?", (key,))
                else:
                    conn.execute(
                        "INSERT INTO watchlist_state(key, value) VALUES(?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (key, value),
                    )

    def record_digest(self, baseline: date) -> None:
        """Advance the digest baseline to ``baseline`` and stamp the run.

        This is what makes consecutive digests report only new gains: the
        next digest's windows are clamped at the date stored here.
        """
        with self.connect() as conn:
            for key, value in (
                ("baseline", baseline.isoformat()),
                ("last_digest", _iso_now()),
            ):
                conn.execute(
                    "INSERT INTO watchlist_state(key, value) VALUES(?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, value),
                )

    # --------------------------------------------------------- search history
    def record_search(
        self, params: dict[str, Any], *, source: str = "api", result_count: int = 0
    ) -> int:
        """Append an automatic search-history entry; named saves are untouched."""
        with self.connect() as conn:
            cur = conn.execute(
                "INSERT INTO search_history(params, source, result_count, created_at) "
                "VALUES(?, ?, ?, ?)",
                (
                    json.dumps(params, sort_keys=True),
                    source,
                    int(result_count),
                    _iso_now(),
                ),
            )
            return int(cur.lastrowid or 0)

    def list_search_history(self, limit: int = 20) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM search_history ORDER BY id DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        return [
            {
                "id": r["id"],
                "params": json.loads(r["params"]),
                "source": r["source"],
                "result_count": int(r["result_count"]),
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def clear_search_history(self) -> int:
        with self.connect() as conn:
            cur = conn.execute("DELETE FROM search_history")
            return cur.rowcount

    # ------------------------------------------------------------- crawl jobs
    def claim_crawl_job(
        self, job_id: str, profile: str, params: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Claim the single active web crawl slot, or return ``None`` if busy.

        ``BEGIN IMMEDIATE`` makes the check-and-insert atomic even if the app is
        later run with more than one worker process against the same database.
        """
        now = _iso_now()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._reap_stale_crawl_jobs_conn(conn)
            active = conn.execute(
                "SELECT id FROM crawl_jobs WHERE status IN ('queued', 'running') LIMIT 1"
            ).fetchone()
            if active is not None:
                return None
            conn.execute(
                "INSERT INTO crawl_jobs(id, profile, params, status, phase, created_at, updated_at) "
                "VALUES(?, ?, ?, 'queued', 'queued', ?, ?)",
                (job_id, profile, json.dumps(params, sort_keys=True), now, now),
            )
            return {
                "id": job_id,
                "profile": profile,
                "params": dict(params),
                "status": "queued",
                "phase": "queued",
                "created_at": now,
                "updated_at": now,
            }

    def get_crawl_job(self, job_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM crawl_jobs WHERE id=?", (job_id,)
            ).fetchone()
        return self._crawl_job_row(row) if row is not None else None

    def active_crawl_job(self) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM crawl_jobs WHERE status IN ('queued', 'running') "
                "ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
        return self._crawl_job_row(row) if row is not None else None

    @staticmethod
    def _reap_stale_crawl_jobs_conn(
        conn: sqlite3.Connection, max_age_seconds: int = 900
    ) -> int:
        """Release jobs idle long enough to be considered abandoned."""
        from datetime import datetime, timedelta, timezone

        cutoff = (
            (
                datetime.now(timezone.utc)
                - timedelta(seconds=max(0, int(max_age_seconds)))
            )
            .isoformat(timespec="seconds")
            .replace("+00:00", "Z")
        )
        error = f"Interrupted by a server restart or stale worker (idle > {max_age_seconds}s)."
        now = _iso_now()
        cur = conn.execute(
            "UPDATE crawl_jobs SET status='failed', phase='error', error=?, finished_at=?, "
            "updated_at=? WHERE status IN ('queued', 'running') AND updated_at < ?",
            (error, now, now, cutoff),
        )
        return cur.rowcount

    def reap_stale_crawl_jobs(self, max_age_seconds: int = 900) -> int:
        """Release jobs left behind by a killed/restarted web process.

        Called at app startup and again while claiming a slot. Heartbeats keep
        a live crawl's ``updated_at`` fresh so it is never reaped mid-run.
        """
        with self.connect() as conn:
            return self._reap_stale_crawl_jobs_conn(conn, max_age_seconds)

    def update_crawl_job(self, job_id: str, **fields: Any) -> None:
        if not fields:
            return
        allowed = {"run_id", "status", "phase", "summary", "error", "finished_at"}
        updates = {k: v for k, v in fields.items() if k in allowed}
        updates["updated_at"] = _iso_now()
        if "summary" in updates and updates["summary"] is not None:
            updates["summary"] = json.dumps(updates["summary"], sort_keys=True)
        assignments = ", ".join(f"{k}=?" for k in updates)
        with self.connect() as conn:
            conn.execute(
                f"UPDATE crawl_jobs SET {assignments} WHERE id=?",
                (*updates.values(), job_id),
            )

    @staticmethod
    def _crawl_job_row(row: sqlite3.Row) -> dict[str, Any]:
        summary = row["summary"]
        return {
            "id": row["id"],
            "run_id": row["run_id"],
            "profile": row["profile"],
            "params": json.loads(row["params"]),
            "status": row["status"],
            "phase": row["phase"],
            "summary": json.loads(summary) if summary else None,
            "error": row["error"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "finished_at": row["finished_at"],
        }

    # ---------------------------------------------------------------- http cache
    def get_http_cache(self, url: str) -> tuple[str | None, str] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT etag, body FROM http_cache WHERE url=?", (url,)
            ).fetchone()
        return (row["etag"], row["body"]) if row else None

    def put_http_cache(self, url: str, etag: str | None, body: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO http_cache(url, etag, body, fetched_at) VALUES(?, ?, ?, ?) "
                "ON CONFLICT(url) DO UPDATE SET etag=excluded.etag, body=excluded.body, fetched_at=excluded.fetched_at",
                (url, etag, body, _iso_now()),
            )

    # --------------------------------------------------------------- extraction
    def replace_install_commands(
        self, repo_id: int, commands: Iterable[dict[str, Any]]
    ) -> None:
        now = _iso_now()
        with self.connect() as conn:
            conn.execute("DELETE FROM install_commands WHERE repo_id=?", (repo_id,))
            conn.executemany(
                "INSERT OR IGNORE INTO install_commands(repo_id, cmd, source_line, confidence, command_type, seen_at) "
                "VALUES(?, ?, ?, ?, ?, ?)",
                [
                    (
                        repo_id,
                        c["cmd"],
                        c["source_line"],
                        c["confidence"],
                        c.get("command_type", "install"),
                        now,
                    )
                    for c in commands
                ],
            )

    def replace_hw_requirements(
        self, repo_id: int, reqs: Iterable[dict[str, Any]]
    ) -> None:
        now = _iso_now()
        with self.connect() as conn:
            conn.execute("DELETE FROM hw_requirements WHERE repo_id=?", (repo_id,))
            conn.executemany(
                "INSERT INTO hw_requirements(repo_id, gpu, vram_gb, ram_gb, disk_gb, os, source_line, confidence, seen_at) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        repo_id,
                        r.get("gpu"),
                        r.get("vram_gb"),
                        r.get("ram_gb"),
                        r.get("disk_gb"),
                        r.get("os"),
                        r["source_line"],
                        r["confidence"],
                        now,
                    )
                    for r in reqs
                ],
            )

    def get_install_commands(self, repo_id: int) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM install_commands WHERE repo_id=? ORDER BY source_line",
                (repo_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_hw_requirements(self, repo_id: int) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM hw_requirements WHERE repo_id=? ORDER BY source_line",
                (repo_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def mark_extracted(self, repo_id: int, readme_hash: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE repos SET readme_hash=?, extracted_at=? WHERE id=?",
                (readme_hash, _iso_now(), repo_id),
            )

    def extraction_status(self, repo_id: int) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT readme_hash, extracted_at FROM repos WHERE id=?", (repo_id,)
            ).fetchone()
        return dict(row) if row else None

    def update_manifest_hints(self, repo_id: int, hints: dict[str, Any]) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE repos SET manifest_hints=? WHERE id=?",
                (json.dumps(hints), repo_id),
            )

    def get_manifest_hints(self, repo_id: int) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT manifest_hints FROM repos WHERE id=?", (repo_id,)
            ).fetchone()
        if not row or not row["manifest_hints"]:
            return None
        try:
            value = json.loads(row["manifest_hints"])
        except (TypeError, ValueError):
            return None
        return value if isinstance(value, dict) else None

    # ----------------------------------------------------------------- exports
    def export_rows(
        self,
        language: str | None = None,
        min_stars: int = 0,
        limit: int = 1000,
        include_archived: bool = False,
        include_forks: bool = False,
        keyword: str | None = None,
        license: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses = ["r.stars >= ?"]
        params: list[Any] = [min_stars]
        join = ""
        if keyword:
            join = "JOIN repo_keywords rk ON rk.repo_id = r.id"
            clauses.append("rk.keyword = ?")
            params.append(keyword)
        if language:
            clauses.append("r.language = ?")
            params.append(language)
        if license:
            clauses.append("LOWER(r.license) = ?")
            params.append(license.strip().lower())
        if not include_archived:
            clauses.append("r.archived = 0")
        if not include_forks:
            clauses.append("r.fork = 0")
        params.append(limit)
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT DISTINCT r.* FROM repos r {join} WHERE {' AND '.join(clauses)} "
                f"ORDER BY r.stars DESC LIMIT ?",
                params,
            ).fetchall()
        return [self._export_row(row) for row in rows]

    @staticmethod
    def _export_row(row: Any) -> dict[str, Any]:
        """Export-shaped dict for one repos row (the single mapping owner)."""
        return {
            "id": row["id"],
            "full_name": row["full_name"],
            "url": row["url"],
            "description": row["description"] or "",
            "language": row["language"] or "",
            "stars": row["stars"],
            "forks": row["forks"],
            "license": row["license"] or "",
            "created_at": row["created_at"] or "",
            "pushed_at": row["pushed_at"] or "",
            "archived": bool(row["archived"]),
            "fork": bool(row["fork"]),
        }

    def export_rows_by_ids(self, repo_ids: Sequence[int]) -> list[dict[str, Any]]:
        """Export rows for these ids, in the requested order."""
        ids = list(dict.fromkeys(int(i) for i in repo_ids))
        if not ids:
            return []
        by_id: dict[int, Any] = {}
        with self.connect() as conn:
            for start in range(0, len(ids), 500):
                chunk = ids[start : start + 500]
                marks = ",".join("?" for _ in chunk)
                for row in conn.execute(
                    f"SELECT * FROM repos WHERE id IN ({marks})", chunk
                ):
                    by_id[int(row["id"])] = row
        return [self._export_row(by_id[i]) for i in ids if i in by_id]
