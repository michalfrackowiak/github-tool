"""The single owner of the backend's Redis schema.

Every key the backend reads or writes is defined here — repo payloads, run
hashes, counters, hourly stats, account-probe mirrors, leases, worker
heartbeats — so the contract table in docs/backend-architecture.md has exactly
one implementation. Other modules build keys only through this module's
helpers and never through string concatenation.

Every multi-key write goes through a pipeline: the roles run against a real
Redis over loopback or a network, and a partially applied write (a repo saved
without its run's "new" marker, a heartbeat hash with no TTL) would leave the
exporter or the admin panel reading a lie.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any


# --- key builders (the schema, in one place) -------------------------------

def repo_key(full_name: str) -> str:
    """``repo:<full_name_lowered>`` — one JSON payload per repository."""
    return f"repo:{full_name.lower()}"


def repo_new_key(run_id: str) -> str:
    """``repo:new:<run_id>`` — full names first seen in this run."""
    return f"repo:new:{run_id}"


def readme_key(full_name: str) -> str:
    """``repo:readme:<full_name_lowered>`` — raw README text (phase 2)."""
    return f"repo:readme:{full_name.lower()}"


def run_key(run_id: str) -> str:
    """``run:<run_id>`` — the run's profile/planning hash."""
    return f"run:{run_id}"


def run_pages_done_key(run_id: str) -> str:
    return f"run:{run_id}:pages_done"


def run_pages_total_key(run_id: str) -> str:
    return f"run:{run_id}:pages_total"


STATS_REPOS_SEEN = "stats:repos_seen"
STATS_REPOS_NEW = "stats:repos_new"


def pages_hour_key(dt: datetime | None = None) -> str:
    """``stats:pages:<hour:%Y%m%d%H>`` — pages fetched per hour, TTL 48h."""
    dt = dt or datetime.now(timezone.utc)
    return f"stats:pages:{dt.strftime('%Y%m%d%H')}"


def account_key(token_tail: str) -> str:
    """``account:<tail>`` — last probe status for one account (tails only)."""
    return f"account:{token_tail}"


def lease_key(token_tail: str) -> str:
    """``lease:account:<tail>`` — which worker holds the account, TTL'd."""
    return f"lease:account:{token_tail}"


def worker_key(worker_id: str) -> str:
    """``worker:<worker_id>`` — heartbeat hash, TTL'd."""
    return f"worker:{worker_id}"


def token_tail(token: str | None) -> str:
    """The only identity a token may carry outside the accounts table: its
    last four characters, or ``anon``. Never a full token, never a prefix."""
    return "anon" if not token else token[-4:]


# payload fields the exporter merges into the ``repos`` table (contract list)
REPO_PAYLOAD_FIELDS = (
    "full_name",
    "url",
    "description",
    "language",
    "topics",
    "created_at",
    "pushed_at",
    "stars",
    "forks",
    "license",
    "homepage",
    "archived",
    "fork",
    "fetched_at",
)

PAGES_HOUR_TTL_S = 48 * 3600
WORKER_HEARTBEAT_TTL_S = 90


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Store:
    """Thin, typed wrapper over one Redis connection; nothing else writes."""

    def __init__(self, url: str | None = None, *, client: Any | None = None):
        if client is None:
            import redis

            client = redis.Redis.from_url(
                url or "redis://localhost:6379/0", decode_responses=True
            )
        self.r = client

    # ------------------------------------------------------------ runs
    def init_run(self, run_id: str, profile: str, planned_cells: int) -> None:
        """Create the run hash (idempotent: a re-planned run just refreshes)."""
        p = self.r.pipeline()
        p.hset(
            run_key(run_id),
            mapping={
                "profile": profile,
                "planned_cells": planned_cells,
                "created_at": _utc_now_iso(),
            },
        )
        p.execute()

    def set_pages_total(self, run_id: str, total: int) -> None:
        self.r.set(run_pages_total_key(run_id), total)

    def incr_pages_total(self, run_id: str, n: int = 1) -> int:
        return self.r.incr(run_pages_total_key(run_id), n)

    def pages_total(self, run_id: str) -> int:
        value = self.r.get(run_pages_total_key(run_id))
        return int(value or 0)

    def incr_pages_done(self, run_id: str) -> int:
        return self.r.incr(run_pages_done_key(run_id))

    def pages_done(self, run_id: str) -> int:
        value = self.r.get(run_pages_done_key(run_id))
        return int(value or 0)

    def run(self, run_id: str) -> dict[str, str]:
        return self.r.hgetall(run_key(run_id))

    # ------------------------------------------------------------ repos
    def save_repo(self, run_id: str, payload: dict[str, Any]) -> bool:
        """Store one repo payload; True when the repo was first seen in this run.

        The payload, the run's new-repo marker, and the lifetime seen counter
        are written together; only the "new" counter is conditionally second,
        because newness depends on the SADD result.
        """
        name = payload["full_name"]
        p = self.r.pipeline()
        p.set(repo_key(name), json.dumps(payload))
        p.sadd(repo_new_key(run_id), name.lower())
        p.incr(STATS_REPOS_SEEN)
        _, sadd_count, _ = p.execute()
        if sadd_count:
            self.r.incr(STATS_REPOS_NEW)
            return True
        return False

    def repo(self, full_name: str) -> dict[str, Any] | None:
        raw = self.r.get(repo_key(full_name))
        return None if raw is None else json.loads(raw)

    def repos_new(self, run_id: str) -> set[str]:
        """Full names first seen in the run (the exporter's cursor input)."""
        return set(self.r.smembers(repo_new_key(run_id)))

    def save_readme(self, full_name: str, text: str) -> None:
        """Phase 2: raw README text; the exporter shards it, the local DB
        never receives it through this path (GitHub file limit)."""
        self.r.set(readme_key(full_name), text)

    def readme(self, full_name: str) -> str | None:
        return self.r.get(readme_key(full_name))

    # ------------------------------------------------------------ stats
    def incr_pages_hour(self, n: int = 1, dt: datetime | None = None) -> None:
        """Count fetched pages for the current UTC hour, TTL 48h (chart window)."""
        key = pages_hour_key(dt)
        total = self.r.incr(key, n)
        if total == n:
            # First hit this hour: set the TTL once instead of pushing it out
            # on every page (which would let a constantly busy hour never age).
            self.r.expire(key, PAGES_HOUR_TTL_S)

    # ------------------------------------------------------------ accounts
    def set_account_probe(self, token_tail: str, fields: dict[str, Any]) -> None:
        """Mirror an account probe (admin panel / probes) into ``account:<tail>``.

        Values are scalars (JSON-encode anything richer); keys carry a token
        tail, never a token.
        """
        mapping = {
            k: (json.dumps(v) if isinstance(v, (dict, list, bool)) else str(v))
            for k, v in fields.items()
        }
        self.r.hset(account_key(token_tail), mapping=mapping)

    def account_probe(self, token_tail: str) -> dict[str, str]:
        return self.r.hgetall(account_key(token_tail))

    # ------------------------------------------------------------ workers
    def worker_heartbeat(
        self, worker_id: str, fields: dict[str, Any], *, ttl_s: int | None = None
    ) -> None:
        """Publish a worker heartbeat with a TTL, so a crashed worker's entry
        ages out of the dashboard instead of lying about liveness forever."""
        fields = dict(fields)
        fields.setdefault("pid", "unknown")
        p = self.r.pipeline()
        p.hset(worker_key(worker_id), mapping={
            k: (json.dumps(v) if isinstance(v, (dict, list, bool)) else str(v))
            for k, v in fields.items()
        })
        p.expire(worker_key(worker_id), ttl_s or WORKER_HEARTBEAT_TTL_S)
        p.execute()

    def worker(self, worker_id: str) -> dict[str, str]:
        return self.r.hgetall(worker_key(worker_id))

    def workers(self) -> dict[str, dict[str, str]]:
        """All live worker heartbeats, keyed by worker id (scan, not KEYS)."""
        out: dict[str, dict[str, str]] = {}
        for key in self.r.scan_iter(f"{worker_key('')}*"):
            out[key[len(worker_key('')):]] = self.r.hgetall(key)
        return out
