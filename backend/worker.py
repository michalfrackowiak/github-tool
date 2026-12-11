"""Worker: consumes crawl.pages, fetches one GitHub search page per task.

Per task the worker: acquires/renews account leases (accounts.py), builds ONE
GitHubClient over the leased tokens (or runs anonymous when it holds none —
degraded but functional), fetches the page with ``search_repositories``,
writes each repo payload into Redis via the store, bumps the run and stats
counters, then acks. Failure handling per the contract:

- GitHub 4xx that is NOT rate-limit related (401 bad credentials, 404/422
  unprocessable query): permanent — nack without requeue (lands in the DLQ).
- Rate-limit family (403/429), 5xx, and transport failures: transient — nack
  with requeue so RabbitMQ redelivers (possibly on a healthier worker).
- Offline mode: the client refuses the network by construction; the worker
  treats that as permanent, because a deliberately offline deployment would
  only redeliver the same task to other offline workers forever.

Tokens are held in the client and referenced only by 4-char tails in logs,
heartbeats, and the accounts-held field.
"""

from __future__ import annotations

import argparse
import logging
import os
import signal
import socket
from datetime import datetime, timezone
from typing import Any

from backend import broker
from backend.accounts import AccountLeases
from backend.config import BackendConfig, load
from backend.store import REPO_PAYLOAD_FIELDS, Store, token_tail
from github_tool.config import Settings
from github_tool.github import GitHubClient, GitHubError, OfflineError
from github_tool.models import Repo


logger = logging.getLogger(__name__)


def repo_payload(repo: Repo, *, fetched_at: str, keyword: str = "") -> dict[str, Any]:
    """The Redis repo payload: exactly the contract's column mirror.

    The worker never writes SQLite; the exporter merges these payloads into
    the repos table later, so every field here must be an upsert-able column
    value (topics as a list, bools as bools, timestamps as ISO strings).
    ``keyword`` is the plan slug that found this repo — not a repos column,
    but the exporter reads it to wire ``repo_keywords``.
    """
    full = {
        "full_name": repo.full_name,
        "url": repo.url,
        "description": repo.description,
        "language": repo.language,
        "topics": list(repo.topics or []),
        "created_at": repo.created_at,
        "pushed_at": repo.pushed_at,
        "stars": repo.stars,
        "forks": repo.forks,
        "license": repo.license,
        "homepage": repo.homepage,
        "archived": repo.archived,
        "fork": repo.fork,
        "fetched_at": fetched_at,
    }
    payload = {field: full[field] for field in REPO_PAYLOAD_FIELDS}
    if keyword:
        payload["keyword"] = keyword
    return payload


def is_requeueable(exc: BaseException) -> bool:
    """Whether a failed page task should be redelivered (True) or DLQ'd (False).

    Rationale lives at module level; this function only encodes it.
    """
    if isinstance(exc, OfflineError):
        return False  # deliberate config: redelivery cannot fix offline mode
    if isinstance(exc, GitHubError):
        if exc.status is None:
            return True  # transport failure wrapped by the client
        if exc.status in (403, 429):
            return True  # rate-limit family: another attempt may succeed
        if 400 <= exc.status < 500:
            return False  # permanent: the query/credential will never work
        return True  # 5xx: GitHub-side, retry
    return True  # unknown: keep the task, never silently drop work


class Worker:
    def __init__(
        self,
        config: BackendConfig,
        worker_id: str,
        *,
        store: Store | None = None,
        client: Any | None = None,
        leases: AccountLeases | None = None,
        settings: Settings | None = None,
        now_fn: Any = None,
    ):
        self.config = config
        self.worker_id = worker_id
        self.store = store or Store(config.redis_url)
        self.settings = settings or Settings()
        self._injected_client = client
        self._client: Any | None = client
        self._client_tokens: tuple[str, ...] | None = None
        self.leases = leases or AccountLeases(
            self.store.r, local_db=config.local_db, ttl_s=config.lease_ttl_s
        )
        self._now = now_fn or (
            lambda: datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        )
        self._stopping = False
        # Safe defaults so handle() is callable without run() (tests, embedders).
        self._started_at = self._now()
        self._held_tokens: list[str] = []

    # ------------------------------------------------------------ lifecycle
    def _ensure_client(self, tokens: list[str]) -> Any:
        """One GitHubClient per distinct token set.

        Rebuilt only when the leased pool changes; the client owns per-token
        throttle and rotation state that must not be thrown away every loop.
        """
        pool = tuple(tokens)
        if self._injected_client is not None:
            return self._injected_client  # tests/embedders own the client
        if self._client is not None and pool == self._client_tokens:
            return self._client
        if self._client is not None:
            self._client.close()
        self._client = GitHubClient(self.settings, tokens=pool)
        self._client_tokens = pool
        return self._client

    def _heartbeat(self, current: str) -> None:
        """worker:<id> hash with TTL — pid, started marker, current task,
        accounts held as tails only. The admin panel reads this, so it must
        never carry a token."""
        self.store.worker_heartbeat(
            self.worker_id,
            {
                "pid": os.getpid(),
                "started_at": self._started_at,
                "current": current,
                "accounts": [token_tail(t) for t in self._held_tokens],
            },
            ttl_s=90,
        )

    def stop(self, *_: Any) -> None:
        """SIGINT/SIGTERM-safe flag: finish the current page, then wind down."""
        self._stopping = True

    def run(self) -> None:
        self._started_at = self._now()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, self.stop)
            except ValueError:  # not the main thread (tests): skip wiring
                pass
        try:
            broker.consume(self.config, broker.PAGES_QUEUE, self.handle,
                           prefetch=broker.PAGES_PREFETCH)
        finally:
            self._shutdown()

    def _shutdown(self) -> None:
        """Release leases on clean shutdown so other workers can claim them."""
        try:
            self.leases.release(self.worker_id)
        except Exception:  # noqa: BLE001 - shutdown must never raise
            logger.exception("releasing leases on shutdown failed")

    # ------------------------------------------------------------ one task
    def handle(self, channel: Any, method: Any, properties: Any, body: bytes | str) -> None:
        """Consume one crawl.pages task end-to-end, then ack/nack.

        NOTHING may escape this method: an unhandled exception kills the
        worker process and the unacked task comes straight back — one
        malformed message would crash-loop the whole fleet. GitHub-side
        failures get the transient/permanent classification; every other
        exception (malformed body, missing field, Redis outage) is permanent
        by definition and goes to the DLQ where it is visible instead of
        being redelivered forever.
        """
        try:
            self._handle_checked(channel, method, method.delivery_tag, body)
        except (GitHubError, OfflineError) as exc:
            requeue = is_requeueable(exc)
            logger.warning(
                "page task failed (%s: %s) -> %s",
                type(exc).__name__, exc, "requeue" if requeue else "DLQ",
            )
            channel.basic_nack(delivery_tag=method.delivery_tag, requeue=requeue)
        except Exception:
            # Unknown failure = unprocessable: a redelivery would hit the
            # same fault. Park it in the DLQ for inspection.
            logger.exception("unexpected page-task failure -> DLQ")
            channel.basic_nack(delivery_tag=method.delivery_tag, requeue=False)

    def _handle_checked(
        self, channel: Any, method: Any, delivery_tag: Any, body: bytes | str
    ) -> None:
        message = broker.decode(body)
        run_id = message["run_id"]
        query = message["query"]
        page = int(message["page"])

        tokens = self.leases.acquire(self.worker_id)
        self._held_tokens = tokens
        client = self._ensure_client(tokens)
        self.leases.renew(self.worker_id)
        self._heartbeat(query)

        result = client.search_repositories(
            query, sort=message.get("sort"), order=message.get("order"), page=page,
        )

        fetched_at = self._now()
        keyword = str(message.get("keyword") or "")
        for repo in result.items:
            self.store.save_repo(
                run_id, repo_payload(repo, fetched_at=fetched_at, keyword=keyword)
            )
        # Run progress, lifetime counters, and the hourly chart bucket are
        # independent facts about the same event; each is a single key write,
        # so no cross-key pipeline is needed (and a crash between them at
        # worst undercounts a chart, never loses a repo payload).
        self.store.incr_pages_done(run_id)
        self.store.incr_pages_hour()
        self.leases.renew(self.worker_id)  # a long fetch must not expire us
        self._heartbeat(query)

        channel.basic_ack(delivery_tag=method.delivery_tag)
        logger.info(
            "run=%s query=%r page=%d: %d repo(s) [accounts: %s]",
            run_id, query, page, len(result.items),
            ", ".join(token_tail(t) for t in tokens) or "anon",
        )


def default_worker_id() -> str:
    """hostname:pid — unique per process, stable enough to follow in logs."""
    return f"{socket.gethostname()}:{os.getpid()}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m backend worker",
        description="Consume crawl.pages: fetch GitHub search pages into Redis.",
    )
    parser.add_argument(
        "--worker-id", default=default_worker_id(),
        help="identity for leases and heartbeats (default hostname:pid)",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    Worker(load(), args.worker_id).run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
