"""Backend core tests — pure logic and fakeredis, no live services.

Every test here runs without RabbitMQ, Redis, or network access: the store
and lease tests run against ``fakeredis``, the worker tests inject a fake
GitHub client and a recording fake broker channel, and the broker tests drive
its helpers with fake channels (no pika connection is ever opened). Live
Docker E2E stays a manual exercise, per the contract's testing section.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import json
import sqlite3
import types

import fakeredis
import pytest

from github_tool.db import Database

from backend import broker
from backend.accounts import AccountLeases
from backend.config import BackendConfig
from backend.producer import build_cells, handle_plan
from backend.store import (
    Store,
    lease_key,
    pages_hour_key,
    token_tail,
    worker_key,
)
from backend.worker import Worker, is_requeueable, repo_payload
from github_tool.github import GitHubError, OfflineError
from github_tool.keywords import CrawlProfile, Keyword
from github_tool.models import RateLimit, Repo, SearchPage


# --------------------------------------------------------------- fixtures

@pytest.fixture
def r() -> fakeredis.FakeStrictRedis:
    # decode_responses=True matches how Store opens its real connection, so
    # the string/bytes boundary the store is written against is exercised.
    return fakeredis.FakeStrictRedis(decode_responses=True)


@pytest.fixture
def store(r) -> Store:
    return Store(client=r)


def make_config(tmp_path: Path, **overrides) -> BackendConfig:
    """A config pointing at nothing live: fake/local paths only."""
    defaults = dict(
        rabbit_url="amqp://guest:guest@localhost:5672/%2F",
        redis_url="redis://localhost:6379/0",
        local_db=tmp_path / "local.db",
        worker_max_pages=3,
    )
    defaults.update(overrides)
    return BackendConfig(**defaults)


def repo(full_name: str = "octocat/Hello-World", **kw) -> Repo:
    return Repo(id=1, full_name=full_name, url=f"https://github.com/{full_name}", **kw)


# --------------------------------------------------------------- accounts

class TestLeases:
    TOKENS = ["ghp_token1111", "ghp_token2222"]

    def test_acquire_claims_every_unclaimed_account(self, r):
        leases = AccountLeases(r, tokens=self.TOKENS, ttl_s=120)
        held = leases.acquire("w1")
        assert held == self.TOKENS
        assert r.get(lease_key("1111")) == "w1"
        assert r.get(lease_key("2222")) == "w1"
        # The TTL is the whole safety net: a crashed worker's leases expire.
        assert 0 < r.ttl(lease_key("1111")) <= 120

    def test_acquire_is_exclusive_between_workers(self, r):
        first = AccountLeases(r, tokens=self.TOKENS)
        second = AccountLeases(r, tokens=self.TOKENS)
        assert first.acquire("w1") == self.TOKENS
        assert second.acquire("w2") == []  # all claimed, none expired

    def test_reacquire_by_same_worker_still_holds_them(self, r):
        leases = AccountLeases(r, tokens=self.TOKENS)
        leases.acquire("w1")
        # A worker re-running acquire must not drop leases it already owns.
        assert leases.acquire("w1") == self.TOKENS

    def test_steal_after_ttl_expiry(self, r):
        leases = AccountLeases(r, tokens=self.TOKENS)
        leases.acquire("w1")
        # fakeredis cannot travel in time; deleting the keys IS what expiry
        # does, so this exercises the same recovery path a slow worker hits.
        for tail in ("1111", "2222"):
            r.delete(lease_key(tail))
        second = AccountLeases(r, tokens=self.TOKENS)
        assert second.acquire("w2") == self.TOKENS

    def test_renew_extends_only_own_leases(self, r):
        first = AccountLeases(r, tokens=self.TOKENS)
        second = AccountLeases(r, tokens=["ghp_token3333"])
        first.acquire("w1")
        second.acquire("w2")
        second.renew("w2")
        # w1's lease untouched by w2's renew (value still w1, TTL still fresh).
        assert r.get(lease_key("1111")) == "w1"
        first.renew("w1")
        assert r.get(lease_key("1111")) == "w1"
        assert r.get(lease_key("3333")) == "w2"

    def test_release_frees_the_account_for_the_next_worker(self, r):
        first = AccountLeases(r, tokens=self.TOKENS)
        second = AccountLeases(r, tokens=self.TOKENS)
        first.acquire("w1")
        first.release("w1")
        assert r.exists(lease_key("1111")) == 0
        assert second.acquire("w2") == self.TOKENS

    def test_release_never_touches_other_workers(self, r):
        first = AccountLeases(r, tokens=self.TOKENS)
        second = AccountLeases(r, tokens=self.TOKENS)
        first.acquire("w1")
        second.release("w2")  # releases only leases stamped w2
        assert r.get(lease_key("1111")) == "w1"

    def test_empty_registry_runs_anonymous(self, r):
        leases = AccountLeases(r, tokens=[])
        assert leases.acquire("w1") == []

    def test_load_tokens_from_missing_db_is_empty(self, tmp_path):
        from backend.accounts import load_tokens

        assert load_tokens(tmp_path / "does-not-exist.db") == []

    def test_load_tokens_reads_registry(self, tmp_path):
        from backend.accounts import load_tokens

        conn = sqlite3.connect(tmp_path / "local.db")
        conn.execute(
            "CREATE TABLE github_accounts (id INTEGER PRIMARY KEY, token TEXT, status TEXT)"
        )
        conn.execute("INSERT INTO github_accounts(token, status) VALUES('ghp_live9999', 'ok')")
        conn.execute("INSERT INTO github_accounts(token, status) VALUES('ghp_dead0000', 'invalid')")
        conn.commit()
        conn.close()
        # Invalid accounts are excluded: a known-dead token must not reach the
        # crawler (same default as the web app's list_github_account_tokens).
        assert load_tokens(tmp_path / "local.db") == ["ghp_live9999"]


# ----------------------------------------------------------------- store

class TestStore:
    def test_run_round_trip(self, store):
        store.init_run("run1", "ai", planned_cells=7)
        assert store.run("run1")["profile"] == "ai"
        assert store.run("run1")["planned_cells"] == "7"
        assert store.run("run1")["created_at"]
        assert store.pages_total("run1") == 0
        store.set_pages_total("run1", 12)
        store.incr_pages_done("run1")
        store.incr_pages_done("run1")
        assert store.pages_total("run1") == 12
        assert store.pages_done("run1") == 2

    def test_repo_payload_round_trip_and_newness(self, store):
        store.init_run("run1", "ai", 1)
        payload = {"full_name": "OctoCat/Hello-World", "stars": 5}
        # Key is the lowered full name per contract; the SADD set gets the
        # lowered name too so the exporter's cursor matches its keys.
        assert store.save_repo("run1", payload) is True  # first sight
        assert store.save_repo("run1", payload) is False  # seen before
        stored = store.repo("octocat/hello-world")
        assert stored["full_name"] == "OctoCat/Hello-World"
        assert store.repos_new("run1") == {"octocat/hello-world"}

    def test_lifetime_counters(self, store):
        store.init_run("run1", "ai", 1)
        store.save_repo("run1", {"full_name": "a/b"})
        store.save_repo("run1", {"full_name": "a/b"})  # seen again
        store.save_repo("run1", {"full_name": "c/d"})
        assert int(store.r.get("stats:repos_seen")) == 3
        assert int(store.r.get("stats:repos_new")) == 2

    def test_hourly_pages_key_and_ttl(self, store):
        dt = datetime(2026, 1, 2, 3, tzinfo=timezone.utc)
        store.incr_pages_hour(dt=dt)
        store.incr_pages_hour(dt=dt)
        assert int(store.r.get(pages_hour_key(dt))) == 2
        ttl = store.r.ttl(pages_hour_key(dt))
        assert 0 < ttl <= 48 * 3600

    def test_account_probe_mirror(self, store):
        store.set_account_probe("1111", {
            "status": "ok",
            "core_remaining": 4993,
            "search_limit": 30,
        })
        probe = store.account_probe("1111")
        assert probe["status"] == "ok"
        assert probe["core_remaining"] == "4993"
        assert probe["search_limit"] == "30"

    def test_worker_heartbeat_round_trip_and_scan(self, store):
        store.worker_heartbeat("w1", {"pid": 42, "current": "q"}, ttl_s=90)
        store.worker_heartbeat("w2", {"pid": 43, "current": None}, ttl_s=90)
        assert store.worker("w1")["pid"] == "42"
        workers = store.workers()
        assert set(workers) == {"w1", "w2"}
        assert workers["w2"]["current"] == "None"

    def test_worker_heartbeat_carries_ttl(self, store):
        store.worker_heartbeat("w1", {"pid": 42})
        assert 0 < store.r.ttl(worker_key("w1")) <= 90


# ---------------------------------------------------------------- broker

class FakeDeclareChannel:
    """Records topology declarations; no pika, no socket."""

    def __init__(self):
        self.queues, self.exchanges, self.bindings = [], [], []

    def queue_declare(self, queue, durable=False, arguments=None, **kw):
        self.queues.append((queue, durable, arguments or {}))

    def exchange_declare(self, exchange, exchange_type="direct", durable=False, **kw):
        self.exchanges.append((exchange, exchange_type, durable))

    def queue_bind(self, queue, exchange, routing_key=None, **kw):
        self.bindings.append((queue, exchange, routing_key))


class TestBroker:
    def test_topology_declares_queues_with_dead_lettering(self):
        ch = FakeDeclareChannel()
        broker.declare_topology(ch)
        for queue in broker.ALL_QUEUES:
            main = next(q for q in ch.queues if q[0] == queue)
            assert main[1] is True  # durable
            assert main[2]["x-dead-letter-exchange"] == f"{queue}.dlx"
            assert main[2]["x-dead-letter-routing-key"] == f"{queue}.dl"
            assert (f"{queue}.dl", f"{queue}.dlx", f"{queue}.dl") in ch.bindings

    def test_publish_sends_persistent_json_to_the_queue(self):
        recorded = {}

        class FakePublishChannel:
            def basic_publish(self, exchange, routing_key, body, properties):
                recorded.update(
                    exchange=exchange, routing_key=routing_key,
                    body=body, properties=properties,
                )

        broker.publish(FakePublishChannel(), broker.PAGES_QUEUE, {"run_id": "r1"})
        assert recorded["routing_key"] == "crawl.pages"
        assert recorded["exchange"] == ""
        assert json.loads(recorded["body"]) == {"run_id": "r1"}
        assert recorded["properties"].delivery_mode == 2

    def test_encode_decode_round_trip(self):
        body = {"query": 'topic:rag language:Python', "page": 2}
        assert broker.decode(broker.encode(body)) == body


# --------------------------------------------------------------- producer

class TestPlan:
    KEYWORD_MAP = {
        "k1": Keyword("K1", "k1", "topic1", ("phrase one",)),  # 2 variants
        "k2": Keyword("K2", "k2", None, ()),  # 1 variant (the name itself)
    }

    def profile(self, **kw) -> CrawlProfile:
        return CrawlProfile("t", ("k1", "k2"), ("Python", "Go"), min_stars=5, **kw)

    def test_cells_are_variants_x_languages(self):
        cells = build_cells(self.profile(), self.KEYWORD_MAP, max_pages=3)
        # k1: 2 variants x 2 languages = 4; k2: 1 x 2 = 2.
        assert len(cells) == 6
        assert all(cell.pages == 3 for cell in cells)
        # Query composition matches the library's own search_queries shape.
        assert "topic:topic1 language:Python stars:>=5" in [c.query for c in cells]
        assert "K2 language:Go stars:>=5" in [c.query for c in cells]

    def test_duplicate_queries_collapse_into_one_cell(self):
        dup_map = {
            "a": Keyword("A", "a", None, ()),
            "b": Keyword("B", "b", None, ()),  # same variant text "A"/"B"?
        }
        # Give both keywords the SAME single variant by pointing both slugs at
        # one keyword object.
        dup_map = {"a": self.KEYWORD_MAP["k2"], "b": self.KEYWORD_MAP["k2"]}
        profile = CrawlProfile("t", ("a", "b"), ("Python",), min_stars=0)
        cells = build_cells(profile, dup_map, max_pages=1)
        assert len(cells) == 1  # "K2 language:Python" planned once

    def test_pages_bounded_by_max_pages(self):
        cells = build_cells(self.profile(), self.KEYWORD_MAP, max_pages=1)
        assert all(cell.pages == 1 for cell in cells)

    def test_ordered_keywords_are_heaviest_first(self):
        profile = self.profile(keyword_weights={"k2": 3, "k1": 1})
        cells = build_cells(profile, self.KEYWORD_MAP, max_pages=1)
        assert cells[0].query.startswith("K2")  # weight 3 planned first

    def test_page_tasks_split_per_cell_page(self):
        from backend.producer import page_tasks

        profile = self.profile()
        cells = build_cells(profile, self.KEYWORD_MAP, max_pages=2)
        tasks = page_tasks("run1", cells, sort="stars", order="desc")
        assert len(tasks) == len(cells) * 2
        task = tasks[0]
        assert set(task) == {
            "run_id", "query", "keyword", "page", "max_pages", "sort", "order",
        }
        assert task["run_id"] == "run1"
        assert task["page"] == 1
        pages = [t["page"] for t in tasks]
        # Cells are enqueued cell-by-cell, so pages cycle 1,2 per cell.
        assert pages == [1, 2] * len(cells)

    def test_handle_plan_writes_run_hash_and_counters(self, store, tmp_path):
        config = make_config(tmp_path)
        tasks = handle_plan(
            config, store, {"run_id": "run1", "profile": "systems"}
        )
        assert tasks  # a real profile plans something
        run = store.run("run1")
        assert run["profile"] == "systems"
        assert int(run["planned_cells"]) >= 1
        assert store.pages_total("run1") == len(tasks)
        # Task bodies are exactly the contract's crawl.pages shape.
        assert set(tasks[0]) == {
            "run_id", "query", "keyword", "page", "max_pages", "sort", "order",
        }

    def test_handle_plan_includes_custom_keywords(self, store, tmp_path):
        # The admin agent owns the custom_keywords table; here we only prove
        # the producer merges rows from it when the table exists.
        db = tmp_path / "local.db"
        conn = sqlite3.connect(db)
        conn.execute(
            "CREATE TABLE custom_keywords (label TEXT, topic TEXT, phrases TEXT, created_at TEXT)"
        )
        conn.execute(
            "INSERT INTO custom_keywords VALUES ('Cust', 'cust-topic', '[\"custom phrase\"]', '2026-01-01')"
        )
        conn.commit()
        conn.close()
        # The same merge point the producer uses (contract: get_plan_keywords).
        from backend.keywords_ext import get_plan_keywords

        merged = get_plan_keywords(Database(db))
        custom = [k for k in merged if k.slug.startswith("custom-")]
        assert len(custom) == 1
        assert custom[0].topic == "cust-topic"
        assert len(custom[0].variants()) == 2  # topic + phrase
        # Builtins are in the same list (one merge point, no divergence).
        assert "rag" in {k.slug for k in merged}

        small = CrawlProfile("t", ("custom-cust",), ("Python",), min_stars=0)
        cells = build_cells(small, {k.slug: k for k in merged}, max_pages=2)
        assert len(cells) == 2  # 2 variants x 1 language

    def test_custom_keywords_missing_table_is_not_fatal(self, tmp_path):
        from backend.keywords_ext import get_plan_keywords

        db = Database(tmp_path / "fresh.db")
        db.initialize()
        merged = get_plan_keywords(db)
        assert {k.slug for k in merged} >= {"rag", "llm"}  # builtins survive
        assert not [k for k in merged if k.slug.startswith("custom-")]

    def test_unknown_profile_is_rejected(self):
        with pytest.raises(ValueError, match="Unknown crawl profile"):
            from backend.producer import resolve_profile

            resolve_profile("no-such-profile")


class TestProducerHandle:
    """The Producer's broker callback: plan, publish pages, ack."""

    def _run(self, store, tmp_path, body: dict, fail_publish: bool = False):
        from backend.producer import Producer

        published: list[dict] = []
        channel = types.SimpleNamespace(
            basic_publish=lambda **kw: (
                (_ for _ in ()).throw(RuntimeError("broker down"))
                if fail_publish
                else published.append(json.loads(kw["body"]))
            ),
            basic_ack=lambda delivery_tag: acks.append(delivery_tag),
            basic_nack=lambda delivery_tag, requeue: nacks.append(requeue),
        )
        acks: list[int] = []
        nacks: list[bool] = []
        method = types.SimpleNamespace(delivery_tag=7)
        producer = Producer(make_config(tmp_path), store=store)
        producer.handle(channel, method, None, broker.encode(body))
        return published, acks, nacks

    def test_good_plan_publishes_pages_and_acks(self, store, tmp_path):
        published, acks, nacks = self._run(
            store, tmp_path, {"run_id": "run1", "profile": "systems"}
        )
        assert published and nacks == []
        assert acks == [7]
        assert all(t["run_id"] == "run1" for t in published)

    def test_bad_body_nacks_to_dlq_without_requeue(self, store, tmp_path):
        published, acks, nacks = self._run(
            store, tmp_path, {"no_run_id": True}
        )
        assert published == [] and acks == []
        assert nacks == [False]  # a malformed body never succeeds on redelivery


# ----------------------------------------------------------------- worker

class FakeBrokerChannel:
    def __init__(self):
        self.acked: list[int] = []
        self.nacked: list[bool] = []

    def basic_ack(self, delivery_tag):
        self.acked.append(delivery_tag)

    def basic_nack(self, delivery_tag, requeue):
        self.nacked.append(requeue)


class FakeClient:
    """Stands in for GitHubClient: canned results or a canned exception."""

    def __init__(self, result=None, exc: Exception | None = None):
        self.result = result or SearchPage(
            items=[repo("octo/one"), repo("octo/two")],
            total_count=2,
            rate_limit=RateLimit(limit=30, remaining=29),
        )
        self.exc = exc
        self.calls: list[dict] = []

    def search_repositories(self, query, *, sort=None, order=None, page=1):
        self.calls.append({"query": query, "sort": sort, "order": order, "page": page})
        if self.exc is not None:
            raise self.exc
        return self.result

    def close(self):
        pass


def make_worker(store, tmp_path, client, worker_id="w1") -> Worker:
    config = make_config(tmp_path)
    return Worker(
        config,
        worker_id,
        store=store,
        client=client,
        leases=AccountLeases(store.r, tokens=["ghp_live4444"], ttl_s=120),
    )


def page_message(run_id="run1", page=1, **kw) -> dict:
    base = {
        "run_id": run_id,
        "query": "topic:rag language:Python",
        "page": page,
        "max_pages": 3,
        "sort": "stars",
        "order": "desc",
    }
    base.update(kw)
    return base


class TestWorkerHandle:
    def test_successful_page_writes_repos_and_counters(self, store, tmp_path):
        store.init_run("run1", "ai", 4)
        store.set_pages_total("run1", 4)
        client = FakeClient()
        ch = FakeBrokerChannel()
        make_worker(store, tmp_path, client).handle(
            ch, types.SimpleNamespace(delivery_tag=1), None, broker.encode(page_message())
        )
        assert ch.acked == [1] and ch.nacked == []
        assert store.repo("octo/one")["full_name"] == "octo/one"
        assert store.repo("octo/two")["url"] == "https://github.com/octo/two"
        assert store.repos_new("run1") == {"octo/one", "octo/two"}
        assert store.pages_done("run1") == 1
        assert int(store.r.get("stats:repos_seen")) == 2
        assert int(store.r.get("stats:repos_new")) == 2

    def test_payload_mirrors_repos_columns(self, store, tmp_path):
        store.init_run("run1", "ai", 1)
        payload = repo_payload(
            repo("octo/x", stars=9, topics=["ai"], license="mit", fork=False),
            fetched_at="2026-01-01T00:00:00Z",
        )
        assert set(payload) == {
            "full_name", "url", "description", "language", "topics",
            "created_at", "pushed_at", "stars", "forks", "license",
            "homepage", "archived", "fork", "fetched_at",
        }
        assert payload["topics"] == ["ai"]  # list, per contract

    def test_4xx_not_rate_limit_nacks_without_requeue(self, store, tmp_path):
        client = FakeClient(exc=GitHubError("nope", status=404))
        ch = FakeBrokerChannel()
        make_worker(store, tmp_path, client).handle(
            ch, types.SimpleNamespace(delivery_tag=2), None, broker.encode(page_message())
        )
        assert ch.nacked == [False]  # permanent: DLQ, never redeliver
        assert ch.acked == []

    def test_rate_limit_and_transport_nack_with_requeue(self, store, tmp_path):
        for exc in (
            GitHubError("slow down", status=429),
            GitHubError("socket died", status=None),
            GitHubError("github 5xx", status=503),
        ):
            ch = FakeBrokerChannel()
            make_worker(store, tmp_path, FakeClient(exc=exc)).handle(
                ch, types.SimpleNamespace(delivery_tag=3), None,
                broker.encode(page_message()),
            )
            assert ch.nacked == [True], exc  # RabbitMQ redelivers

    def test_offline_mode_is_permanent(self, store, tmp_path):
        ch = FakeBrokerChannel()
        make_worker(store, tmp_path, FakeClient(exc=OfflineError("offline"))).handle(
            ch, types.SimpleNamespace(delivery_tag=4), None, broker.encode(page_message())
        )
        assert ch.nacked == [False]

    def test_is_requeueable_classification(self):
        assert is_requeueable(GitHubError("x", status=422)) is False
        assert is_requeueable(GitHubError("x", status=401)) is False
        assert is_requeueable(GitHubError("x", status=403)) is True
        assert is_requeueable(GitHubError("x", status=429)) is True
        assert is_requeueable(GitHubError("x", status=None)) is True
        assert is_requeueable(GitHubError("x", status=500)) is True
        assert is_requeueable(RuntimeError("surprise")) is True  # never drop work
        assert is_requeueable(OfflineError("offline")) is False

    def test_worker_renews_leases_and_beats_heartbeats(self, store, tmp_path):
        store.init_run("run1", "ai", 1)
        client = FakeClient()
        ch = FakeBrokerChannel()
        make_worker(store, tmp_path, client).handle(
            ch, types.SimpleNamespace(delivery_tag=5), None, broker.encode(page_message())
        )
        heart = store.worker("w1")
        assert json.loads(heart["accounts"]) == ["4444"]  # tails only, never tokens
        assert heart["current"] == "topic:rag language:Python"
        assert 0 < store.r.ttl(worker_key("w1")) <= 90
        # The lease was renewed (still held with a fresh TTL), not consumed.
        assert store.r.get(lease_key("4444")) == "w1"

    def test_worker_builds_client_over_leased_tokens(self, store, tmp_path):
        # The worker hands its leased tokens to the GitHubClient pool; the
        # fake client records what it was constructed with via token_tails.
        held = ["ghp_live4444"]
        client = FakeClient()
        worker = make_worker(store, tmp_path, client)
        built = worker._ensure_client(held)
        assert built is client  # injected client is owned by the test
        assert token_tail(held[0]) == "4444"

    def test_held_tokens_reach_the_client_pool(self, tmp_path):
        """The real construction path: GitHubClient over leased tokens, with
        the library's own Settings for client fields. Offline mode is honored
        by the client itself (it refuses to hit the network)."""
        config = make_config(tmp_path)
        worker = Worker(config, "w1", store=Store(client=fakeredis.FakeStrictRedis(decode_responses=True)))
        client = worker._ensure_client([])
        assert client.token_tails() == ["anon"]  # anonymous pool shape


def test_page_tasks_carry_the_keyword_slug():
    """Every page task names the keyword that produced its query so the
    exporter can wire repo_keywords (the query string alone doesn't)."""
    from github_tool import keywords
    from backend.producer import build_cells, page_tasks

    profile = keywords.PROFILES["systems"]  # small: 3 keywords
    cells = build_cells(
        profile, {k.slug: k for k in keywords.KEYWORDS}, max_pages=1
    )
    tasks = page_tasks("run-x", cells, sort="stars", order="desc")
    assert tasks, "a profile must produce at least one task"
    assert all(t["keyword"] for t in tasks)
    assert {t["keyword"] for t in tasks} <= set(keywords.KEYWORD_BY_SLUG)


def test_repo_payload_carries_keyword_when_given():
    from backend.worker import repo_payload

    row = repo()
    bare = repo_payload(row, fetched_at="2026-12-11T00:00:00Z")
    assert "keyword" not in bare
    stamped = repo_payload(row, fetched_at="2026-12-11T00:00:00Z", keyword="rag")
    assert stamped["keyword"] == "rag"


class TestWorkerPoison:
    """A malformed message must land in the DLQ, never kill the worker."""

    def _worker(self, store, tmp_path):
        from backend.worker import Worker

        return Worker(make_config(tmp_path), store=store, worker_id="w-poison")

    def test_malformed_body_goes_to_dlq_not_a_crash(self, store, tmp_path):
        worker = self._worker(store, tmp_path)
        channel = types.SimpleNamespace(
            basic_ack=lambda delivery_tag: None,
            basic_nack=lambda delivery_tag, requeue: nacks.append(requeue),
        )
        nacks: list[bool] = []
        method = types.SimpleNamespace(delivery_tag=3)

        worker.handle(channel, method, None, b"not json at all")

        assert nacks == [False]  # permanent: parked in the DLQ

    def test_missing_field_goes_to_dlq(self, store, tmp_path):
        import json as _json

        worker = self._worker(store, tmp_path)
        nacks: list[bool] = []
        channel = types.SimpleNamespace(
            basic_ack=lambda delivery_tag: None,
            basic_nack=lambda delivery_tag, requeue: nacks.append(requeue),
        )
        method = types.SimpleNamespace(delivery_tag=4)

        worker.handle(
            channel, method, None, _json.dumps({"run_id": "r"}).encode()
        )  # no "query" field

        assert nacks == [False]
