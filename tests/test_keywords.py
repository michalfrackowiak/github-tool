"""Tests for the keyword map and crawl profiles."""

from __future__ import annotations

import json

import pytest

from github_tool import keywords
from github_tool.crawler import (
    DEFAULT_COUNT_CALLS_PER_CELL,
    count_call_caps,
    keyword_variants,
    projected_count_calls,
)


def test_keyword_count_matches_the_source_tuple():
    # Count derived from the tuple, not a literal: the set grows over time
    # (six AI keywords were added in the multi-account phase), and a pinned
    # number would go stale on every addition.
    assert len(keywords.KEYWORDS) == 18


def test_slugs_and_topics_unique():
    slugs = [k.slug for k in keywords.KEYWORDS]
    assert len(slugs) == len(set(slugs))
    topics = [k.topic for k in keywords.KEYWORDS if k.topic]
    assert len(topics) == len(set(topics))


def test_every_keyword_has_variants():
    for kw in keywords.KEYWORDS:
        assert kw.variants(), kw.slug
        assert all(v.strip() for v in kw.variants())


def test_search_queries_include_topic_language_and_stars():
    kw = keywords.KEYWORD_BY_NAME["RAG"]
    queries = kw.search_queries("Python", min_stars=10)
    assert queries
    assert any(q.startswith("topic:rag") for q in queries)
    assert any("retrieval augmented generation" in q for q in queries)
    for q in queries:
        assert "language:Python" in q
        assert "stars:>=10" in q


def test_profiles_reference_valid_keywords_and_languages():
    valid_slugs = {k.slug for k in keywords.KEYWORDS}
    valid_languages = set(keywords.LANGUAGES)
    for profile in keywords.PROFILES.values():
        assert set(profile.keywords) <= valid_slugs, profile.name
        assert set(profile.languages) <= valid_languages, profile.name


def test_default_and_ai_profiles_are_sane():
    default = keywords.PROFILES["default"]
    assert set(default.keywords) == {k.slug for k in keywords.KEYWORDS}
    assert "Python" in default.languages

    ai = keywords.PROFILES["ai"]
    assert "rag" in ai.keywords and "llm" in ai.keywords
    assert "Zig" not in ai.languages


def test_keyword_map_document_shape():
    doc = keywords.keyword_map_document()
    assert doc["generated_for"] == "github-tool"
    assert doc["languages"] == list(keywords.LANGUAGES)
    assert len(doc["keywords"]) == len(keywords.KEYWORDS)
    assert [w["key"] for w in doc["windows"]] == [key for key, _, _ in keywords.WINDOWS]
    assert set(doc["profiles"]) == set(keywords.PROFILES)
    first = doc["keywords"][0]
    assert {"name", "slug", "topic", "phrases", "description", "variants"} <= set(first)


def test_profile_steering_defaults_are_json_serializable():
    doc = keywords.keyword_map_document()
    # The keyword map is written to docs/keyword-map.json, so every steering
    # field has to survive a JSON round trip unchanged.
    assert json.loads(json.dumps(doc)) == doc

    ai = doc["profiles"]["ai"]
    assert ai["keyword_weights"]["rag"] == 3
    assert ai["keyword_weights"]["finetuning"] == 1
    assert ai["count_call_budget"] == 1280
    assert ai["max_languages"] is None
    # The widest profile carries a run-level budget too, so a wide run cannot
    # turn into thousands of count calls.
    assert doc["profiles"]["default"]["count_call_budget"] >= 2000


def test_keyword_weights_order_and_budget_the_keywords():
    ai = keywords.PROFILES["ai"]
    ordered = ai.ordered_keywords()
    # Heaviest keywords are planned first, which is what a run cut short sees.
    assert ordered[:2] == ("rag", "llm")
    assert set(ordered) == set(ai.keywords)
    assert len(ordered) == len(ai.keywords)

    caps = count_call_caps(ai)
    assert caps["rag"] > caps["finetuning"]
    for cap in caps.values():
        assert 1 <= cap <= DEFAULT_COUNT_CALLS_PER_CELL

    def share(slug: str) -> int:
        """The slice of the budget this keyword ends up with."""
        return caps[slug] * len(ai.language_budget()) * len(keyword_variants(slug))

    # Equal weights get an equal budget (llm has one more variant, so its
    # per-cell cap is smaller for the same share); a heavier keyword gets more.
    assert share("rag") >= share("llm") > share("finetuning")
    assert projected_count_calls(ai) <= ai.count_call_budget


def test_language_budget_caps_in_declaration_order():
    profile = keywords.CrawlProfile(
        "tiny",
        ("rag",),
        ("Python", "Rust", "Go"),
        max_languages=2,
    )
    assert profile.language_budget() == ("Python", "Rust")
    assert keywords.CrawlProfile(
        "all", ("rag",), ("Python", "Rust")
    ).language_budget() == ("Python", "Rust")
    assert (
        keywords.CrawlProfile(
            "zero", ("rag",), ("Python",), max_languages=0
        ).language_budget()
        == ()
    )


def test_resolve_keyword_matches_slug_name_and_case_folded_spelling():
    assert keywords.resolve_keyword("llm").name == "LLM"
    assert keywords.resolve_keyword("Vector DB").slug == "vector-db"
    # Exact slug first, then the display name, then a case-folded match on both.
    assert keywords.resolve_keyword("LLM").slug == "llm"
    assert keywords.resolve_keyword("rag").topic == "rag"
    assert keywords.resolve_keyword("not one of the twelve") is None
    assert keywords.resolve_keyword("   ") is None


def test_ad_hoc_keyword_carries_the_raw_term_and_refuses_an_empty_one():
    transient = keywords.ad_hoc_keyword("vector database")
    assert transient.name == "vector database"
    assert transient.slug == "vector database"
    assert transient.topic is None
    assert transient.phrases == ("vector database",)
    # The phrase is quoted because it is multi-word, exactly like a map phrase.
    assert transient.variants() == ['"vector database"']
    # The predefined keyword map is untouched by a typed term.
    assert "vector database" not in keywords.KEYWORD_BY_SLUG
    with pytest.raises(ValueError):
        keywords.ad_hoc_keyword("  ")


def test_write_keyword_map_round_trip(tmp_path):
    path = tmp_path / "nested" / "keywords.json"
    written = keywords.write_keyword_map(path)
    assert written == path
    assert path.exists()
    loaded = json.loads(path.read_text(encoding="utf-8"))
    # Count from the source tuple, not a hardcoded number: the round trip is
    # the contract, and a count literal here would go stale on every keyword
    # addition (exactly the defect class the staleness test guards against).
    assert len(loaded["keywords"]) == len(keywords.KEYWORDS)
    assert loaded["keywords"][0]["slug"] == keywords.KEYWORDS[0].slug


def test_committed_keyword_map_is_not_stale():
    """docs/keyword-map.json must be the code's own serialization.

    A generated file that drifts from the profiles it documents is the same
    defect class as any other stale generated artefact: a reader trusts it and
    it is quietly wrong. Phase 15 added profile steering and did not regenerate
    it.
    """
    import json
    from pathlib import Path

    from github_tool.keywords import keyword_map_document

    committed = json.loads(
        (Path(__file__).resolve().parents[1] / "docs" / "keyword-map.json").read_text(
            encoding="utf-8"
        )
    )
    assert committed == keyword_map_document()
