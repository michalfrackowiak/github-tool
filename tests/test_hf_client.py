"""Tests for the Hugging Face client using an in-process MockTransport.

The client mirrors ``GitHubClient`` deliberately (see ``github_tool/hf.py``), so
these tests assert the same behaviours this suite already pins for GitHub:
parameter assembly, the Bearer header, ETag 304 revalidation, bounded retries
with captured sleeps, and the offline gate running *before* the transport.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from github_tool.config import Settings
from github_tool.github import OfflineError
from github_tool.hf import HuggingFaceClient, HuggingFaceError
from github_tool.models import HFCounters


FIXTURES = Path(__file__).parent / "fixtures"
MODELS_URL = "https://huggingface.co/api/models"
DETAIL_URL = "https://huggingface.co/api/models/deepseek-ai/DeepSeek-R1"
CARD_URL = "https://huggingface.co/deepseek-ai/DeepSeek-R1/raw/main/README.md"

# HF reports its anonymous budget on the IETF draft-9 headers instead of
# GitHub's X-RateLimit-* triplet.
RATE_HEADERS = {
    "RateLimit": '"api";r=498;t=287',
    "RateLimit-Policy": '"api";q=500;t=300',
}


def load_fixture(name: str):
    path = FIXTURES / name
    if path.suffix == ".json":
        return json.loads(path.read_text(encoding="utf-8"))
    return path.read_text(encoding="utf-8")


def build_client(settings: Settings, handler, db=None, clock=lambda: 1_000.0):
    sleeps: list[float] = []
    client = HuggingFaceClient(
        settings,
        transport=httpx.MockTransport(handler),
        cache=db,
        sleep=lambda seconds: sleeps.append(seconds),
        clock=clock,
    )
    return client, sleeps


def hf_settings(tmp_path=None, **kwargs) -> Settings:
    base = dict(search_min_interval=0.0, offline=False, max_retries=3)
    base.update(kwargs)
    return Settings(**base)


# ------------------------------------------------------------------ list calls
def test_list_models_sends_kind_sort_direction_and_limit():
    models = load_fixture("hf_models.json")
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return httpx.Response(
            200, json=models, headers={**RATE_HEADERS, "ETag": '"m1"'}
        )

    client, _ = build_client(hf_settings(), handler)
    try:
        page = client.list("model", sort="likes", direction=-1, limit=3, full=True)
    finally:
        client.close()

    assert page.items and page.items[0].repo_id == "deepseek-ai/DeepSeek-R1"
    assert page.items[0].kind == "model"
    assert page.items[0].pipeline_tag == "text-generation"
    assert page.items[0].library_name == "transformers"
    assert page.items[0].downloads == 1413009
    assert page.items[0].likes == 14498
    # A sort=likes listing carries no trendingScore, so nothing is fabricated.
    assert page.items[0].trending_score is None
    assert page.from_cache is False
    assert page.etag == '"m1"'
    url = str(seen["url"])
    assert f"{MODELS_URL}?" in url
    assert "sort=likes" in url
    assert "direction=-1" in url
    assert "limit=3" in url
    assert "full=true" in url


def test_list_spaces_maps_the_space_fields_and_omits_downloads():
    spaces = load_fixture("hf_spaces.json")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/spaces"
        return httpx.Response(200, json=spaces, headers=RATE_HEADERS)

    client, _ = build_client(hf_settings(), handler)
    try:
        page = client.list("space", sort="likes", direction=-1, limit=3)
    finally:
        client.close()

    first = page.items[0]
    assert first.repo_id == "enzostvs/deepsite"
    assert first.sdk == "docker"
    assert first.likes == 16604
    # Spaces report no download count and no trending score: not a zero, absent.
    assert first.downloads == 0
    assert first.trending_score is None
    assert first.pipeline_tag is None
    assert first.last_modified is None
    assert first.created_at == "2025-03-26T19:26:05Z"


def test_list_datasets_uses_the_dataset_endpoint():
    datasets = load_fixture("hf_datasets.json")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/datasets"
        return httpx.Response(200, json=datasets, headers=RATE_HEADERS)

    client, _ = build_client(hf_settings(), handler)
    try:
        page = client.list("dataset", limit=3)
    finally:
        client.close()
    assert page.items
    assert all(item.kind == "dataset" for item in page.items)


def test_list_search_and_filter_params_ride_along():
    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return httpx.Response(200, json=[], headers=RATE_HEADERS)

    seen: dict[str, object] = {}
    client, _ = build_client(hf_settings(), handler)
    try:
        client.list(
            "model",
            search="deepseek",
            pipeline_tag="text-generation",
            library="transformers",
            author="deepseek-ai",
        )
    finally:
        client.close()
    url = str(seen["url"])
    assert "search=deepseek" in url
    assert "pipeline_tag=text-generation" in url
    assert "library=transformers" in url
    assert "author=deepseek-ai" in url


def test_unknown_kind_and_sort_are_refused_with_the_valid_lists():
    client, _ = build_client(
        hf_settings(), lambda request: httpx.Response(200, json=[])
    )
    try:
        with pytest.raises(ValueError) as kind_error:
            client.list("repo")
        assert "model" in str(kind_error.value) and "dataset" in str(kind_error.value)

        with pytest.raises(ValueError) as sort_error:
            client.list("model", sort="stars")
        assert "likes" in str(sort_error.value)
        assert "trendingScore" in str(sort_error.value)

        with pytest.raises(ValueError) as direction_error:
            client.list("model", direction="desc")
        assert "-1" in str(direction_error.value)

        with pytest.raises(ValueError) as limit_error:
            client.list("model", limit=0)
        assert "1" in str(limit_error.value)
    finally:
        client.close()


# ----------------------------------------------------------------- repo detail
def test_repo_detail_expands_all_three_counters():
    detail = load_fixture("hf_repo_detail.json")
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return httpx.Response(
            200, json=detail, headers={**RATE_HEADERS, "ETag": '"d1"'}
        )

    client, _ = build_client(hf_settings(), handler)
    try:
        counters = client.repo_detail("model", "deepseek-ai/DeepSeek-R1")
    finally:
        client.close()

    assert counters == HFCounters(
        repo_id="deepseek-ai/DeepSeek-R1",
        likes=14498,
        downloads=1413009,
        trending_score=9.0,
    )
    url = str(seen["url"])
    assert url.startswith(DETAIL_URL)
    # The three counters are asked for explicitly; the invalid spellings the Hub
    # rejects with HTTP 400 (likesRecent, downloadsAllTime) are never sent.
    assert "expand%5B%5D=downloads" in url or "expand[]=downloads" in url
    assert "expand%5B%5D=likes" in url or "expand[]=likes" in url
    assert "expand%5B%5D=trendingScore" in url or "expand[]=trendingScore" in url
    assert "likesRecent" not in url


def test_repo_detail_404_is_a_not_found_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, headers=RATE_HEADERS)

    client, _ = build_client(hf_settings(), handler)
    try:
        with pytest.raises(HuggingFaceError) as excinfo:
            client.repo_detail("model", "nope/missing")
    finally:
        client.close()
    assert excinfo.value.status == 404


def test_repo_detail_rejects_an_unknown_kind():
    client, _ = build_client(
        hf_settings(), lambda request: httpx.Response(200, json={})
    )
    try:
        with pytest.raises(ValueError):
            client.repo_detail("lora", "owner/name")
    finally:
        client.close()


# ------------------------------------------------------------------ model card
def test_model_card_returns_the_raw_markdown():
    card = load_fixture("hf_card.md")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/deepseek-ai/DeepSeek-R1/raw/main/README.md"
        return httpx.Response(200, text=card, headers=RATE_HEADERS)

    client, _ = build_client(hf_settings(), handler)
    try:
        text = client.model_card("deepseek-ai/DeepSeek-R1")
    finally:
        client.close()
    assert text is not None and text.startswith("---")


def test_model_card_404_returns_none():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, headers=RATE_HEADERS)

    client, _ = build_client(hf_settings(), handler)
    try:
        assert client.model_card("owner/missing") is None
    finally:
        client.close()


# ------------------------------------------------------------- cache and retry
def test_etag_cache_304_returns_the_cached_listing(db):
    models = load_fixture("hf_models.json")
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.headers.get("If-None-Match") == '"m1"':
            return httpx.Response(304, headers=RATE_HEADERS)
        return httpx.Response(
            200, json=models, headers={**RATE_HEADERS, "ETag": '"m1"'}
        )

    settings = hf_settings()
    client, _ = build_client(settings, handler, db=db)
    try:
        first = client.list("model", limit=3)
        second = client.list("model", limit=3)
    finally:
        client.close()

    assert first.from_cache is False
    assert second.from_cache is True
    assert [i.repo_id for i in first.items] == [i.repo_id for i in second.items]
    assert "If-None-Match" not in calls[0].headers
    assert calls[1].headers["If-None-Match"] == '"m1"'


def test_retry_after_429_is_honoured():
    models = load_fixture("hf_models.json")
    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        if attempts["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "2", **RATE_HEADERS})
        return httpx.Response(200, json=models, headers=RATE_HEADERS)

    client, sleeps = build_client(hf_settings(), handler)
    try:
        page = client.list("model", limit=3)
    finally:
        client.close()

    assert page.items
    assert sleeps == [2.0]
    assert attempts["n"] == 2


def test_429_without_retry_after_uses_the_ratelimit_reset():
    models = load_fixture("hf_models.json")
    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        if attempts["n"] == 1:
            # Budget exhausted: 0 left of the 500/5-minute window, reset in 120s.
            return httpx.Response(429, headers={"RateLimit": '"api";r=0;t=120'})
        return httpx.Response(200, json=models, headers=RATE_HEADERS)

    client, sleeps = build_client(hf_settings(), handler, clock=lambda: 1_000.0)
    try:
        page = client.list("model", limit=3)
    finally:
        client.close()

    assert page.items
    assert attempts["n"] == 2
    assert sleeps and sleeps[0] == pytest.approx(121.0)


def test_retries_are_bounded_then_raise():
    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        return httpx.Response(500, text="server error")

    settings = hf_settings(max_retries=2)
    client, sleeps = build_client(settings, handler)
    try:
        with pytest.raises(HuggingFaceError) as excinfo:
            client.list("model", limit=3)
    finally:
        client.close()

    assert excinfo.value.status == 500
    assert attempts["n"] == settings.max_retries + 1
    assert len(sleeps) == settings.max_retries


def test_bearer_header_is_sent_only_when_a_token_is_configured():
    models = load_fixture("hf_models.json")
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=models, headers=RATE_HEADERS)

    client, _ = build_client(hf_settings(hf_token="hf-secret-token"), handler)
    try:
        client.list("model", limit=1)
    finally:
        client.close()
    assert seen[0].headers["Authorization"] == "Bearer hf-secret-token"

    anonymous, _ = build_client(hf_settings(), handler)
    try:
        anonymous.list("model", limit=1)
    finally:
        anonymous.close()
    assert "Authorization" not in seen[1].headers


# --------------------------------------------------------------------- offline
def test_offline_never_touches_the_transport_for_any_hf_path(db):
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("transport must not be called in offline mode")

    settings = hf_settings(db_path=db.path, offline=True)
    client, _ = build_client(settings, handler, db=db)
    try:
        for call in (
            lambda: client.list("model"),
            lambda: client.repo_detail("model", "owner/name"),
            lambda: client.model_card("owner/name"),
        ):
            with pytest.raises(RuntimeError) as excinfo:
                call()
            assert isinstance(excinfo.value, OfflineError)
            assert "Offline mode is enabled" in str(excinfo.value)
    finally:
        client.close()


def test_offline_error_is_raised_before_any_request_is_made(db):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        calls["n"] += 1
        raise AssertionError("transport must not be called in offline mode")

    settings = hf_settings(db_path=db.path, offline=True)
    client, _ = build_client(settings, handler, db=db)
    try:
        # The gate is inside _raw_request, so a 400 from a bad parameter is
        # refused by validation first and the transport is still never touched.
        with pytest.raises(ValueError):
            client.list("bogus")
        with pytest.raises(OfflineError):
            client.list("model")
    finally:
        client.close()
    assert calls["n"] == 0


def test_repo_detail_asks_only_for_counters_the_kind_has():
    """A space has no `downloads`; the Hub answers an unknown option with 400.

    Verified live: `GET /api/spaces/{repo}?expand[]=downloads` returns HTTP 400
    naming the options it accepts, so asking a space for one fails the whole read
    rather than being ignored. The expand list is per kind.
    """
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(
            200, json=load_fixture("hf_repo_detail.json"), headers=RATE_HEADERS
        )

    client, _ = build_client(hf_settings(), handler)
    try:
        client.repo_detail("space", "acme/demo")
    finally:
        client.close()

    url = seen[0]
    assert "expand%5B%5D=likes" in url or "expand[]=likes" in url
    assert "expand%5B%5D=trendingScore" in url or "expand[]=trendingScore" in url
    assert "downloads" not in url


def test_repo_detail_models_still_expand_all_three():
    """The per-kind list must not quietly drop a counter a model does have."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(
            200, json=load_fixture("hf_repo_detail.json"), headers=RATE_HEADERS
        )

    client, _ = build_client(hf_settings(), handler)
    try:
        client.repo_detail("model", "acme/demo")
    finally:
        client.close()

    url = seen[0]
    for option in ("likes", "downloads", "trendingScore"):
        assert f"expand%5B%5D={option}" in url or f"expand[]={option}" in url, option
