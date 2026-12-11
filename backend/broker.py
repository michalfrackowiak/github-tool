"""RabbitMQ connection and topology — the single place queue names live.

The contract (docs/backend-architecture.md) fixes three durable queues, each
with its own dead-letter exchange so a message rejected without requeue lands
somewhere inspectable instead of vanishing:

===============  =========================================================
queue            body (JSON)
===============  =========================================================
``crawl.plan``   ``{"run_id": str, "profile": str}``
``crawl.pages``  ``{"run_id", "query", "page", "max_pages", "sort", "order"}``
``crawl.repos``  ``{"run_id": str, "full_name": str}`` (phase 2, enrichment)
===============  =========================================================

Only plain functions plus one reconnecting consume loop live here — no global
connection state, so tests can drive the helpers with a fake channel and the
reconnect loop with patched ``pika``. Tokens never pass through this module.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from typing import Any

from backend.config import BackendConfig


logger = logging.getLogger(__name__)

PLAN_QUEUE = "crawl.plan"
PAGES_QUEUE = "crawl.pages"
REPOS_QUEUE = "crawl.repos"

ALL_QUEUES: tuple[str, ...] = (PLAN_QUEUE, PAGES_QUEUE, REPOS_QUEUE)

# The search quota is the scarce resource: a free worker must not hoard pages.
PAGES_PREFETCH = 1

# Reconnect backoff on AMQP connection loss (seconds; doubles up to the cap).
RECONNECT_MIN_S = 1.0
RECONNECT_MAX_S = 30.0


def dlx_exchange(queue: str) -> str:
    """The per-queue dead-letter exchange name: ``<queue>.dlx``."""
    return f"{queue}.dlx"


def dl_queue(queue: str) -> str:
    """The per-queue dead-letter queue name: ``<queue>.dl``."""
    return f"{queue}.dl"


def connect(config: BackendConfig) -> Any:
    """One blocking AMQP connection from the configured URL."""
    import pika

    return pika.BlockingConnection(pika.URLParameters(config.rabbit_url))


def declare_topology(channel: Any) -> None:
    """Declare every queue, its dead-letter exchange/queue, and the binding.

    Idempotent by design: RabbitMQ treats re-declaration with identical
    arguments as a no-op, so every role (and every reconnect) can call this
    before its first publish or consume.
    """
    for queue in ALL_QUEUES:
        # The DLX is a fanout: exactly one dead-letter queue binds to it, so
        # fanout and direct behave identically while keeping the topology
        # trivial to extend (an audit consumer could bind later).
        channel.exchange_declare(
            exchange=dlx_exchange(queue), exchange_type="fanout", durable=True
        )
        channel.queue_declare(queue=dl_queue(queue), durable=True)
        channel.queue_bind(
            queue=dl_queue(queue), exchange=dlx_exchange(queue), routing_key=dl_queue(queue)
        )
        channel.queue_declare(
            queue=queue,
            durable=True,
            arguments={
                "x-dead-letter-exchange": dlx_exchange(queue),
                "x-dead-letter-routing-key": dl_queue(queue),
            },
        )


def publish(channel: Any, queue: str, body: dict[str, Any]) -> None:
    """Publish one JSON task to a (default-exchange) queue, persistent.

    ``delivery_mode=2`` is not optional: the broker may restart between the
    producer's enqueue and the worker's ack, and a lost page task would
    silently desync ``pages_total`` from the pages the run will ever see.
    """
    channel.basic_publish(
        exchange="",
        routing_key=queue,
        body=json.dumps(body).encode("utf-8"),
        properties=_properties(channel),
    )


def _properties(channel: Any) -> Any:
    """Build persistent-message properties through pika lazily.

    Imported lazily so tests can pass a fake channel that never sees pika.
    """
    import pika

    return pika.BasicProperties(delivery_mode=2, content_type="application/json")


def decode(body: bytes | str) -> dict[str, Any]:
    """Parse a task body; malformed JSON raises (the caller decides to DLQ)."""
    return json.loads(body if isinstance(body, str) else body.decode("utf-8"))


def encode(body: dict[str, Any]) -> bytes:
    """The one place a task body is serialized, so producers and tests agree."""
    return json.dumps(body).encode("utf-8")


def consume(
    config: BackendConfig,
    queue: str,
    handler: Callable[[Any, Any, Any, dict[str, Any]], None],
    *,
    prefetch: int = 1,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Consume ``queue`` forever, reconnecting on AMQP connection loss.

    ``handler(channel, method, properties, body_dict)`` receives the already
    decoded JSON body; it must ack/nack itself. A connection-level failure
    (broker restart, dropped socket) is logged and retried with bounded
    backoff — the topology is re-declared on every (re)connect, so a fresh
    broker boot needs no manual setup. KeyboardInterrupt (SIGINT in the main
    thread) exits the loop cleanly; the caller closes the connection.
    """
    import pika.exceptions

    backoff = RECONNECT_MIN_S
    while True:
        connection = None
        try:
            connection = connect(config)
            channel = connection.channel()
            declare_topology(channel)
            channel.basic_qos(prefetch_count=prefetch)
            channel.basic_consume(
                queue=queue, auto_ack=False, on_message_callback=handler
            )
            backoff = RECONNECT_MIN_S  # a successful connect resets the backoff
            logger.info("consuming %s", queue)
            channel.start_consuming()
            # start_consuming only returns when the channel is closed
            # (e.g. queue.deleted); treat it like any other connection loss.
            logger.warning("consume channel closed; reconnecting")
        except KeyboardInterrupt:
            logger.info("interrupted; stopping consumer for %s", queue)
            return
        except (
            pika.exceptions.AMQPConnectionError,
            pika.exceptions.ConnectionClosedByBroker,
            pika.exceptions.StreamLostError,
            pika.exceptions.ChannelClosedByBroker,
        ) as exc:
            logger.warning(
                "AMQP connection lost (%s); reconnecting in %.1fs", exc, backoff
            )
            sleep(backoff)
            backoff = min(backoff * 2, RECONNECT_MAX_S)
        finally:
            # Never leak the dead socket across reconnects: a BlockingConnection
            # holds an OS file descriptor until closed.
            if connection is not None and connection.is_open:
                connection.close()
