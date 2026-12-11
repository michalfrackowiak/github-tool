"""Account leasing: which worker may use which GitHub token right now.

Redis is only the COORDINATION layer — the registry of accounts lives in the
local SQLite DB (``~/.github-tool/github-tool.db``, the same
``github_accounts`` table the web app manages, read through
``github_tool.db``). A lease is ``SET lease:account:<tail> <worker_id> NX EX
<TTL>``: first writer wins, expired leases are claimable again, and a worker
renews its held leases in-loop so a live worker never loses an account
mid-page.

Tokens never leave this module except as return values for the worker's
GitHubClient construction, and they are never logged — tails only.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from backend.store import lease_key, token_tail


logger = logging.getLogger(__name__)

DEFAULT_TTL_S = 120


class AccountLeases:
    """Lease manager over the ``lease:account:<tail>`` keys."""

    def __init__(
        self,
        client: Any,
        *,
        tokens: list[str] | None = None,
        local_db: Path | None = None,
        ttl_s: int = DEFAULT_TTL_S,
    ):
        """``tokens`` (explicit) wins; otherwise the registry is read from the
        local DB at ``local_db``. Invalid accounts are excluded — the web app
        marks them, and feeding a known-dead token to the crawler would only
        wedge requests on it."""
        self.r = client
        self.ttl_s = ttl_s
        if tokens is None:
            tokens = load_tokens(local_db)
        self._tokens: list[str] = [t for t in (tokens or []) if t and t.strip()]
        self._by_tail: dict[str, str] = {}
        for token in self._tokens:
            tail = token_tail(token)
            # Two tokens sharing a 4-char tail share a lease key; that is the
            # same identity GitHubClient's rotation bookkeeping uses, so the
            # coordination layer matches the client's own view of accounts.
            self._by_tail[tail] = token

    @property
    def tails(self) -> list[str]:
        return list(self._by_tail)

    def _pipeline_sets(self, worker_id: str) -> tuple[list[str], list[str]]:
        """Claim every unclaimed/expired account; return (claimed, contested).

        One pipeline for all the SET NX EX attempts; the minority where NX
        failed (someone may already hold it) is checked with a second,
        read-only pipeline. Not atomic across accounts, but each lease is
        atomic and the worst case is a worker momentarily believing it holds
        nothing — never two workers believing they hold the same account.
        """
        p = self.r.pipeline()
        for tail in self._by_tail:
            p.set(lease_key(tail), worker_id, nx=True, ex=self.ttl_s)
        results = p.execute()
        claimed: list[str] = []
        contested: list[str] = []
        for tail, ok in zip(self._by_tail, results):
            (claimed if ok else contested).append(tail)
        return claimed, contested

    def acquire(self, worker_id: str) -> list[str]:
        """Claim every unclaimed/expired account for ``worker_id``.

        Returns the FULL tokens this worker holds after the call — including
        accounts it already held (a re-acquire after a renew-skip must not
        make the worker drop a lease it still owns).
        """
        claimed, contested = self._pipeline_sets(worker_id)
        still_ours: list[str] = []
        if contested:
            p = self.r.pipeline()
            for tail in contested:
                p.get(lease_key(tail))
            for tail, holder in zip(contested, p.execute()):
                if holder == worker_id:
                    still_ours.append(tail)
        held = sorted(set(claimed) | set(still_ours))
        if held:
            logger.info(
                "worker %s holds %d account(s): tails %s",
                worker_id, len(held), ", ".join(held),
            )
            if len(self._by_tail) < len(self._tokens):
                # Two tokens sharing a 4-char tail collapse to one lease key
                # (and one client-side identity); warn so the operator knows
                # an account is unreachable rather than silently unleased.
                logger.warning(
                    "token tails collide (%d tokens -> %d lease keys); "
                    "one or more accounts cannot be leased independently",
                    len(self._tokens), len(self._by_tail),
                )
        else:
            logger.info("worker %s holds no accounts; running anonymous", worker_id)
        return [self._by_tail[tail] for tail in held]

    def _tails_held_by(self, worker_id: str) -> list[str]:
        """Lease keys currently stamped with this worker id (read-only)."""
        if not self._by_tail:
            return []
        p = self.r.pipeline()
        for tail in self._by_tail:
            p.get(lease_key(tail))
        return [
            tail for tail, holder in zip(self._by_tail, p.execute())
            if holder == worker_id
        ]

    def renew(self, worker_id: str) -> None:
        """Extend the TTL on this worker's held leases (called every loop)."""
        held = self._tails_held_by(worker_id)
        if not held:
            return
        p = self.r.pipeline()
        for tail in held:
            p.expire(lease_key(tail), self.ttl_s)
        p.execute()

    def release(self, worker_id: str) -> None:
        """Drop this worker's leases (clean shutdown); other workers' untouched."""
        held = self._tails_held_by(worker_id)
        if not held:
            return
        p = self.r.pipeline()
        for tail in held:
            p.delete(lease_key(tail))
        p.execute()
        logger.info(
            "worker %s released %d lease(s): tails %s",
            worker_id, len(held), ", ".join(held),
        )


def load_tokens(local_db: Path | None) -> list[str]:
    """Raw tokens from the local accounts registry, registration order.

    A missing or un-migrated local DB yields an empty list, never an error:
    a worker on a machine that never registered accounts still crawls
    (anonymous, degraded, functional).
    """
    if local_db is None:
        return []
    try:
        from github_tool.db import Database

        return list(Database(local_db).list_github_account_tokens())
    except Exception as exc:  # noqa: BLE001 - degraded mode beats a crash
        logger.warning("account registry unreadable (%s); running anonymous", exc)
        return []
