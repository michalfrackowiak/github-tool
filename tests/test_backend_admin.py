"""Tests for the crawler backend admin panel (no live services).

Redis is fakeredis, the RabbitMQ management API is an httpx MockTransport,
and the GitHub probe client is injected — the suite must never touch Docker,
the network, or a real token. The security-relevant invariant under test:
raw tokens are accepted once, stored, and never rendered — only their tails.

POST assertions use follow_redirects=False so the 303 redirect itself is
checked (the same convention tests/test_web.py uses).
"""

from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.admin.app import EXPORT_REQUESTED_KEY, create_admin
from backend.keywords_ext import get_plan_keywords
from backend.config import BackendConfig
from github_tool.db import Database
from github_tool.keywords import KEYWORDS


@pytest.fixture
def config(tmp_path) -> BackendConfig:
    return BackendConfig(
        db_path=tmp_path / "export.db",
        local_db=tmp_path / "local.db",
        redis_url="redis://localhost:6379/0",
        rabbit_mgmt_url="http://localhost:15672",
        admin_port=8500,
    )


@pytest.fixture
def fake_redis():
    import fakeredis

    return fakeredis.FakeRedis(decode_responses=True)


def _mgmt_transport(depths: dict[str, int] | None = None, fail: bool = False):
    """A fake RabbitMQ management API: /api/queues/... answers with a message
    count per queue name; fail=True simulates the broker being down."""

    def handler(request: httpx.Request) -> httpx.Response:
        if fail:
            raise httpx.ConnectError("connection refused", request=request)
        name = request.url.path.rsplit("/", 1)[-1]
        if name in (depths or {}):
            return httpx.Response(200, json={"messages": depths[name]})
        return httpx.Response(404, json={"error": "not found"})

    return httpx.MockTransport(handler)


def _mgmt_client(depths: dict[str, int] | None = None, fail: bool = False) -> httpx.Client:
    return httpx.Client(
        transport=_mgmt_transport(depths, fail), base_url="http://localhost:15672"
    )


class FakeProbeClient:
    """Stand-in for GitHubClient.refresh_rate_limits — rows keyed by tail,
    exactly what the real probe returns for one good token."""

    def __init__(self, rows: list[dict]):
        self.rows = rows

    def refresh_rate_limits(self) -> list[dict]:
        return self.rows

    def close(self) -> None:
        pass


@pytest.fixture
def app(config: BackendConfig, fake_redis):
    application = create_admin(config)
    application.state.redis = fake_redis
    application.state.mgmt_client = _mgmt_client(
        {"crawl.plan": 2, "crawl.pages": 5, "crawl.plan.dl": 0, "crawl.pages.dl": 1}
    )
    return application


@pytest.fixture
def client(app) -> TestClient:
    return TestClient(app)


# ------------------------------------------------------------------ dashboard

def test_dashboard_renders_queues_workers_accounts_runs(app, client, fake_redis):
    database: Database = app.state.database
    database.add_github_account("work-laptop", "github_pat_testtoken1234")
    fake_redis.hset(
        "worker:w-1",
        mapping={
            "pid": "4242",
            "started_at": "2026-01-01T00:00:00Z",
            "current": "",
            "accounts": "1234",
        },
    )
    fake_redis.set("lease:account:1234", "w-1", ex=120)
    fake_redis.hset(
        "run:abc123",
        mapping={
            "profile": "ai",
            "planned_cells": "6",
            "created_at": "2026-01-01T00:00:00Z",
        },
    )
    fake_redis.set("run:abc123:pages_total", 10)
    fake_redis.set("run:abc123:pages_done", 4)
    fake_redis.hset("account:1234", mapping={"status": "ok", "core_remaining": "4900"})
    fake_redis.set("stats:repos_seen", 120)
    fake_redis.set("stats:repos_new", 42)
    fake_redis.set("stats:pages:2026010110", 7)

    response = client.get("/")
    assert response.status_code == 200
    html = response.text
    # Queue depths and DL counts from the fake management API.
    assert ">2<" in html and ">5<" in html and ">1<" in html
    # Worker heartbeat, lease holder, run progress, hourly stat.
    assert "w-1" in html and "4242" in html
    assert "abc123" in html and "4/10" in html
    assert "2026010110" in html
    assert "120" in html and "42" in html
    # Token tail rendered, never the token itself.
    assert "••••1234" in html
    assert "github_pat_testtoken1234" not in html
    assert "testtoken" not in html
    # No offline banner when every source answered.
    assert "unreachable" not in html


def test_dashboard_offline_banner_no_500(app, client, config):
    app.state.mgmt_client = _mgmt_client(fail=True)
    app.state.redis = None  # force the lazy real client at a dead port
    app.state.config = BackendConfig(
        db_path=config.db_path,
        local_db=config.local_db,
        redis_url="redis://127.0.0.1:1/0",  # nothing listens there
        rabbit_mgmt_url=config.rabbit_mgmt_url,
        admin_port=config.admin_port,
    )
    response = client.get("/")
    assert response.status_code == 200  # degraded, never a 500
    assert "unreachable" in response.text
    assert "docker compose up -d" in response.text
    # The registry (SQLite) is independent of both services and still renders.
    assert "No accounts yet" in response.text


# ------------------------------------------------------------------- accounts

def test_account_add_flow_tail_only_and_409(app, client):
    response = client.post(
        "/accounts/add",
        data={"label": "laptop", "token": "ghp_secrettoken9876"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    page = client.get("/").text
    assert "••••9876" in page
    assert "ghp_secrettoken9876" not in page
    assert "secrettoken" not in page
    # Duplicate label: 409, same semantics as the web app's accounts routes.
    duplicate = client.post(
        "/accounts/add",
        data={"label": "laptop", "token": "ghp_other9999"},
        follow_redirects=False,
    )
    assert duplicate.status_code == 409
    assert "ghp_other9999" not in duplicate.text
    # Validation failures are a 400 (refused, never coerced).
    assert (
        client.post(
            "/accounts/add", data={"label": "", "token": "x"}, follow_redirects=False
        ).status_code
        == 400
    )
    assert (
        client.post(
            "/accounts/add",
            data={"label": "x" * 65, "token": "t"},
            follow_redirects=False,
        ).status_code
        == 400
    )


def test_account_delete_flow(app, client):
    client.post(
        "/accounts/add",
        data={"label": "gone", "token": "ghp_temp4321"},
        follow_redirects=False,
    )
    accounts = app.state.database.list_github_accounts()
    assert len(accounts) == 1
    account_id = accounts[0]["id"]
    assert (
        client.post(
            "/accounts/delete", data={"account_id": account_id}, follow_redirects=False
        ).status_code
        == 303
    )
    assert app.state.database.list_github_accounts() == []
    assert (
        client.post(
            "/accounts/delete", data={"account_id": account_id}, follow_redirects=False
        ).status_code
        == 404
    )


def test_account_refresh_persists_and_mirrors(app, client, fake_redis):
    app.state.database.add_github_account("probe-me", "ghp_probetail1234")
    app.state.github_client = FakeProbeClient(
        [
            {
                "token_tail": "1234",
                "ok": True,
                "error": None,
                "core_remaining": 4900,
                "core_limit": 5000,
                "core_reset": "2026-01-01T01:00:00Z",
                "search_remaining": 28,
                "search_limit": 30,
                "search_reset": "2026-01-01T00:01:00Z",
            }
        ]
    )
    response = client.post("/accounts/refresh", follow_redirects=False)
    assert response.status_code == 303
    row = app.state.database.list_github_accounts()[0]
    assert row["status"] == "ok"
    assert row["core_remaining"] == 4900
    # The Redis mirror carries the same probe for cross-process visibility.
    mirror = fake_redis.hgetall("account:1234")
    assert mirror["status"] == "ok"
    assert mirror["core_remaining"] == "4900"
    assert mirror["core_limit"] == "5000"
    assert "checked_at" in mirror
    # The mirror, and the page, never carry the raw token.
    assert all("ghp_" not in str(v) for v in mirror.values())


# ------------------------------------------------------------------- keywords

def test_keyword_add_delete_and_dashboard_listing(app, client):
    response = client.post(
        "/keywords/add",
        data={
            "label": "RAG pipelines",
            "topic": "rag",
            "phrases": "retrieval augmented\nrag pipeline\n",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    page = client.get("/").text
    assert "RAG pipelines" in page
    assert "custom" in page  # custom rows are clearly marked
    rows = app.state.database.list_custom_keywords()
    assert rows == [
        {
            "label": "RAG pipelines",
            "topic": "rag",
            "phrases": ["retrieval augmented", "rag pipeline"],
            "created_at": rows[0]["created_at"],
        }
    ]
    duplicate = client.post(
        "/keywords/add",
        data={"label": "RAG pipelines", "topic": "rag", "phrases": "x\n"},
        follow_redirects=False,
    )
    assert duplicate.status_code == 409
    assert (
        client.post(
            "/keywords/add",
            data={"label": "", "topic": "t", "phrases": "x\n"},
            follow_redirects=False,
        ).status_code
        == 400
    )
    assert (
        client.post(
            "/keywords/add",
            data={"label": "k", "topic": "", "phrases": "x\n"},
            follow_redirects=False,
        ).status_code
        == 400
    )
    assert (
        client.post(
            "/keywords/add",
            data={"label": "k", "topic": "t", "phrases": " \n"},
            follow_redirects=False,
        ).status_code
        == 400
    )

    assert (
        client.post(
            "/keywords/delete",
            data={"label": "RAG pipelines"},
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert app.state.database.list_custom_keywords() == []
    assert (
        client.post(
            "/keywords/delete",
            data={"label": "RAG pipelines"},
            follow_redirects=False,
        ).status_code
        == 404
    )


def test_get_plan_keywords_merges_builtin_and_custom(config):
    database = Database(config.local_db)
    database.initialize()
    # Without a database argument (or with none registered): the builtin map.
    builtin = get_plan_keywords()
    assert builtin == list(KEYWORDS)
    database.add_custom_keyword("RAG pipelines", "rag", ["retrieval augmented"])
    merged = get_plan_keywords(database)
    # Builtins keep their order; the custom row is appended as a Keyword.
    assert [k.slug for k in merged[: len(KEYWORDS)]] == [k.slug for k in KEYWORDS]
    custom = merged[-1]
    assert isinstance(custom, type(KEYWORDS[0]))
    assert custom.name == "RAG pipelines"
    assert custom.topic == "rag"
    # variants() quotes multi-word phrases, exactly like the builtin planner.
    assert "topic:rag" in custom.variants()
    assert '"retrieval augmented"' in custom.variants()
    # The producer can plan search queries straight off the merged list.
    assert any("topic:rag" in q for q in custom.search_queries())


def test_export_trigger_sets_marker(app, client, fake_redis):
    assert not fake_redis.get(EXPORT_REQUESTED_KEY)
    response = client.post("/export/trigger", follow_redirects=False)
    assert response.status_code == 303
    assert fake_redis.get(EXPORT_REQUESTED_KEY) == "1"


def test_export_trigger_without_redis_is_friendly(app, client, config):
    app.state.redis = None
    app.state.config = BackendConfig(
        db_path=config.db_path,
        local_db=config.local_db,
        redis_url="redis://127.0.0.1:1/0",
        rabbit_mgmt_url=config.rabbit_mgmt_url,
        admin_port=config.admin_port,
    )
    response = client.post("/export/trigger", follow_redirects=False)
    assert response.status_code == 503
    assert "Could not request an export" in response.text
