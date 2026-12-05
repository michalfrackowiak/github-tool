"""Tests for the query planner (pure logic, fake count function)."""

from __future__ import annotations

from datetime import date
import re

import pytest

from github_tool.keywords import Keyword
from github_tool.planner import (
    MAX_RESULTS,
    QuerySlice,
    compose_query,
    plan_keyword,
    plan_slices,
)


def test_in_readme_qualifier_is_carried_into_every_slice():
    assert compose_query("rag", "Python", (0, None), in_readme=True) == (
        "rag in:readme language:Python"
    )
    slices = plan_slices("rag", None, lambda query: 5, in_readme=True)
    assert len(slices) == 1
    assert "in:readme" in slices[0].query

    def count_fn(query: str) -> int:
        if "stars:" not in query or "stars:>=" in query:
            return 50_000
        return 100

    split = plan_slices("rag", None, count_fn, in_readme=True)
    assert len(split) > 1
    assert all("in:readme" in sl.query for sl in split)


def test_include_forks_qualifier_is_carried_into_every_slice():
    assert compose_query("rag", "Python", (0, None), include_forks=True) == (
        "rag fork:true language:Python"
    )
    slices = plan_slices("rag", None, lambda query: 5, include_forks=True)
    assert len(slices) == 1
    assert "fork:true" in slices[0].query

    def count_fn(query: str) -> int:
        if "stars:" not in query or "stars:>=" in query:
            return 50_000
        return 100

    split = plan_slices("rag", None, count_fn, include_forks=True)
    assert len(split) > 1
    assert all("fork:true" in sl.query for sl in split)


def test_under_cap_base_query_returns_one_slice_without_star_qualifier():
    slices = plan_slices("rag", "Python", lambda query: 5, today=date(2026, 11, 24))
    assert len(slices) == 1
    only = slices[0]
    assert only.query == "rag language:Python"
    assert "stars:" not in only.query
    assert only.keyword == "rag"
    assert only.language == "Python"
    assert only.estimated_count == 5
    assert only.overflow is False


def test_over_cap_base_query_splits_by_stars_ranges():
    def count_fn(query: str) -> int:
        match = re.search(r"stars:(\d+)\.\.(\d+)", query)
        if match:
            lo, hi = int(match.group(1)), int(match.group(2))
            return (hi - lo + 1) * 3
        if "stars:>=" in query:
            return 800
        return 50_000

    slices = plan_slices("rag", "Python", count_fn, today=date(2026, 11, 24))
    assert len(slices) > 1
    assert all("language:Python" in sl.query for sl in slices)
    assert any(re.search(r"stars:\d+\.\.\d+", sl.query) for sl in slices)
    for sl in slices:
        if not sl.overflow:
            assert sl.estimated_count is not None
            assert sl.estimated_count <= MAX_RESULTS


def test_open_ended_bucket_splits_by_created_date_and_overflows_only_at_leaf():
    def count_fn(query: str) -> int:
        if "created:" in query:
            match = re.search(
                r"created:(\d{4}-\d{2}-\d{2})\.\.(\d{4}-\d{2}-\d{2})", query
            )
            if match:
                start = date.fromisoformat(match.group(1))
                end = date.fromisoformat(match.group(2))
                return 5000 if (end - start).days > 31 else 2000
            return 5000
        if "stars:>=100000" in query:
            return 5000
        if "stars:" in query:
            return 10
        return 20_000

    slices = plan_slices("rag", "Python", count_fn, today=date(2026, 11, 24))
    assert slices
    assert any("created:" in sl.query for sl in slices)

    overflow = [sl for sl in slices if sl.overflow and not sl.truncated]
    assert overflow, "the unsplittable leaf must be flagged"
    for sl in overflow:
        assert sl.created[0] is not None and sl.created[1] is not None
        assert (sl.created[1] - sl.created[0]).days <= 31
    assert any(sl.stars == (100000, None) for sl in overflow)
    for sl in slices:
        if not sl.overflow:
            assert sl.estimated_count <= MAX_RESULTS


def test_plan_keyword_runs_all_variants_and_dedupes():
    from github_tool.keywords import get_keyword

    rag = get_keyword("rag")
    expected_queries = set(rag.variants())
    slices = plan_keyword("rag", "Python", lambda query: 5, today=date(2026, 11, 24))
    queries = [sl.query for sl in slices]
    assert len(slices) == len(expected_queries)
    assert len(queries) == len(set(queries))
    assert {sl.keyword for sl in slices} == {"rag"}
    assert any(q.startswith("topic:rag") for q in queries)
    for variant in expected_queries:
        assert any(q.startswith(variant) for q in queries)

    duplicate = Keyword("Dup", "dup", "dup-topic", ("same phrase", "same phrase"))
    deduped = plan_keyword(duplicate, None, lambda query: 5, today=date(2026, 11, 24))
    queries = [sl.query for sl in deduped]
    assert len(queries) == len(set(queries)) == 2
    assert "topic:dup-topic" in queries[0]


def test_plan_keyword_forwards_in_readme_and_forks():
    slices = plan_keyword(
        "rag",
        "Python",
        lambda query: 5,
        today=date(2026, 11, 24),
        in_readme=True,
        include_forks=True,
    )
    assert slices
    for sl in slices:
        assert "in:readme" in sl.query
        assert "fork:true" in sl.query


def test_compose_query_emits_every_steering_qualifier_in_one_place():
    # Fixed qualifier order: base, in:readme, fork:true, language, stars,
    # created, pushed, license, archived — all emitted here and nowhere else.
    assert (
        compose_query(
            "rag",
            "Python",
            (0, None),
            min_stars=100,
            max_stars=20000,
            created_after=date(2026, 9, 1),
            pushed_after=date(2026, 9, 1),
            license="mit",
            exclude_archived=True,
            in_readme=True,
            include_forks=True,
        )
        == "rag in:readme fork:true language:Python stars:100..20000 "
        "created:>=2026-09-01 pushed:>=2026-09-01 license:mit archived:false"
    )
    # A recency floor with no bookend emits the bare >= qualifier.
    assert (
        compose_query("rag", None, (0, None), created_after=date(2026, 9, 1))
        == "rag created:>=2026-09-01"
    )
    assert (
        compose_query("rag", None, (0, None), pushed_after=date(2026, 9, 1))
        == "rag pushed:>=2026-09-01"
    )
    # A ceiling with no floor is the open-ended <= form.
    assert compose_query("rag", None, (0, None), max_stars=20000) == "rag stars:<=20000"
    assert compose_query("rag", None, (0, None), license="apache-2.0") == (
        "rag license:apache-2.0"
    )
    assert compose_query("rag", None, (0, None), exclude_archived=True) == (
        "rag archived:false"
    )
    # No steering means no new qualifier: the default query is unchanged.
    assert (
        compose_query("rag", "Python", (10, 49)) == "rag language:Python stars:10..49"
    )


def test_ceiling_and_floor_fold_into_one_qualifier_each():
    # GitHub unions repeated qualifiers of the same kind instead of intersecting
    # them, so a ceiling beside a range must replace the clause, not add one.
    query = compose_query("rag", None, (5000, 19999), min_stars=20, max_stars=20000)
    assert query == "rag stars:5000..19999"
    assert query.count("stars:") == 1

    query = compose_query("rag", None, (0, None), min_stars=20, max_stars=20000)
    assert query == "rag stars:20..20000"
    assert query.count("stars:") == 1

    # The same rule for the recency floor: one created: clause per query.
    query = compose_query(
        "rag",
        None,
        (0, None),
        (date(2026, 10, 1), date(2026, 11, 1)),
        created_after=date(2026, 9, 1),
    )
    assert query == "rag created:2026-10-01..2026-11-01"
    assert query.count("created:") == 1

    # A slice range that predates the floor keeps the floor, so the query still
    # asks a question GitHub can answer instead of an inverted range.
    query = compose_query(
        "rag",
        None,
        (0, None),
        (date(2010, 1, 1), date(2010, 6, 1)),
        created_after=date(2026, 9, 1),
    )
    assert query == "rag created:>=2026-09-01"
    assert query.count("created:") == 1


def test_plan_slices_carries_the_steering_into_every_slice():
    # The base query (floor folded with the ceiling) is over the cap, so the
    # planner splits it; every emitted slice must carry the whole steering.
    base = (
        "rag language:Python stars:50..20000 created:>=2025-01-01 "
        "pushed:>=2026-01-01 license:mit archived:false"
    )

    def count_fn(query: str) -> int:
        return 50_000 if query == base else 100

    slices = plan_slices(
        "rag",
        "Python",
        count_fn,
        today=date(2026, 11, 24),
        min_stars=50,
        max_stars=20000,
        created_after=date(2025, 1, 1),
        pushed_after=date(2026, 1, 1),
        license="mit",
        exclude_archived=True,
    )
    assert len(slices) > 1
    for sl in slices:
        assert "pushed:>=2026-01-01" in sl.query
        assert "license:mit" in sl.query
        assert "archived:false" in sl.query
        # One qualifier of each kind: repeated clauses union instead of narrow.
        assert sl.query.count("stars:") == 1
        assert sl.query.count("created:") <= 1
        # Nothing is planned above the ceiling...
        ceiling = re.search(r"stars:(\d+)\.\.(\d+)|stars:<=(\d+)", sl.query)
        assert ceiling is not None
        top = int(ceiling.group(2) or ceiling.group(3))
        assert top <= 20000
        # ...and no created range starts before the recency floor.
        made = re.search(r"created:(\d{4}-\d{2}-\d{2})", sl.query)
        if made:
            assert date.fromisoformat(made.group(1)) >= date(2025, 1, 1)


def test_plan_slices_emits_the_floor_qualifier_when_nothing_is_split():
    slices = plan_slices(
        "rag",
        "Python",
        lambda query: 5,
        today=date(2026, 11, 24),
        created_after=date(2025, 1, 1),
        pushed_after=date(2026, 1, 1),
        license="mit",
        exclude_archived=True,
    )
    assert len(slices) == 1
    assert slices[0].query == (
        "rag language:Python created:>=2025-01-01 pushed:>=2026-01-01 "
        "license:mit archived:false"
    )


def test_plan_keyword_forwards_every_new_steering_option():
    slices = plan_keyword(
        "rag",
        "Python",
        lambda query: 5,
        today=date(2026, 11, 24),
        min_stars=50,
        max_stars=20000,
        created_after=date(2025, 1, 1),
        pushed_after=date(2026, 1, 1),
        license="mit",
        exclude_archived=True,
    )
    assert slices
    for sl in slices:
        # The floor and the ceiling arrive as one clause, never two.
        assert "stars:50..20000" in sl.query
        assert sl.query.count("stars:") == 1
        assert "created:>=2025-01-01" in sl.query
        assert "pushed:>=2026-01-01" in sl.query
        assert "license:mit" in sl.query
        assert "archived:false" in sl.query
        assert sl.keyword == "rag"


def test_ceiling_above_the_lowest_segment_clamps_the_plan():
    def count_fn(query: str) -> int:
        # Every explicit star range fits; the open forms do not.
        return 100 if re.search(r"stars:\d+\.\.\d+", query) else 50_000

    slices = plan_slices(
        "rag", "Python", count_fn, today=date(2026, 11, 24), max_stars=49
    )
    assert len(slices) > 1
    for sl in slices:
        bounds = re.search(r"stars:(\d+)\.\.(\d+)", sl.query)
        assert bounds is not None
        assert int(bounds.group(2)) <= 49
    # The segments above the ceiling are never planned at all.
    assert not any("stars:50..199" in sl.query for sl in slices)
    assert not any("stars:>=100000" in sl.query for sl in slices)
    # ...and the boundary between two segments still covers the ceiling itself.
    assert any("stars:10..49" in sl.query for sl in slices)


def test_an_inverted_star_range_is_refused_rather_than_composed():
    # The planner never asks for a slice above the ceiling; a hand-built one is
    # a query GitHub cannot answer, so it is a defect rather than a string.
    with pytest.raises(ValueError):
        compose_query("rag", None, (100000, None), max_stars=20000)
    with pytest.raises(ValueError):
        compose_query("rag", None, (100, 50))


def test_a_ceiling_below_the_floor_is_refused():
    with pytest.raises(ValueError):
        plan_slices(
            "rag",
            "Python",
            lambda query: 5,
            today=date(2026, 11, 24),
            min_stars=100,
            max_stars=50,
        )
    with pytest.raises(ValueError):
        plan_keyword(
            "rag",
            "Python",
            lambda query: 5,
            today=date(2026, 11, 24),
            min_stars=100,
            max_stars=50,
        )


def test_dry_planning_needs_no_count_function():
    # plan_slices() without a count function is the request-free path the CLI's
    # --dry-run/--plan-only mode uses: the steering is still composed.
    slices = plan_slices(
        "rag",
        "Python",
        None,
        today=date(2026, 11, 24),
        min_stars=100,
        max_stars=20000,
        created_after=date(2026, 9, 1),
        license="mit",
        exclude_archived=True,
    )
    assert slices
    assert slices[0].query == (
        "rag language:Python stars:100..20000 created:>=2026-09-01 "
        "license:mit archived:false"
    )
    assert slices[0].estimated_count is None


def test_compose_query_formats_stars_and_dates():
    assert compose_query("rag", None, (0, None)) == "rag"
    assert (
        compose_query("rag", "Python", (10, 49)) == "rag language:Python stars:10..49"
    )
    assert compose_query("rag", None, (100000, None)) == "rag stars:>=100000"
    assert compose_query("rag", None, (0, 4999), min_stars=10) == "rag stars:10..4999"
    assert (
        compose_query("rag", None, (50, 199), (date(2025, 1, 1), date(2025, 6, 30)))
        == "rag stars:50..199 created:2025-01-01..2025-06-30"
    )
    assert (
        compose_query("rag", None, (0, None), (date(2025, 1, 1), None))
        == "rag created:>=2025-01-01"
    )
    assert (
        compose_query("rag", None, (0, None), (None, date(2025, 1, 1)))
        == "rag created:<=2025-01-01"
    )


def test_zero_to_nine_bucket_gets_an_explicit_star_range():
    def count_fn(query: str) -> int:
        if "stars:0..9" in query:
            return 5
        if "stars:" in query:
            return 5
        return 50_000

    slices = plan_slices("rag", "Python", count_fn, today=date(2026, 11, 24))
    assert any("stars:0..9" in sl.query for sl in slices)


def test_query_slice_as_dict_and_label():
    sl = QuerySlice(
        query="rag language:Python stars:10..49 created:2025-01-01..2025-06-30",
        keyword="rag",
        language="Python",
        stars=(10, 49),
        created=(date(2025, 1, 1), date(2025, 6, 30)),
    )
    payload = sl.as_dict()
    assert payload["query"] == sl.query
    assert "stars 10-49" in sl.label
    assert "created 2025-01-01..2025-06-30" in sl.label


def test_last_allowed_count_is_not_mislabelled_as_overflow():
    def count_fn(query: str) -> int:
        return 5 if "stars:0..9" in query else 5000

    slices = plan_slices(
        "rag", "Python", count_fn, today=date(2026, 11, 24), max_count_calls=2
    )
    small = [sl for sl in slices if "stars:0..9" in sl.query]
    assert small
    assert small[0].estimated_count == 5
    assert small[0].overflow is False


def test_max_slices_emits_one_explicit_truncation_marker():
    slices = plan_slices(
        "rag",
        "Python",
        lambda _q: 5000,
        today=date(2026, 11, 24),
        max_slices=2,
    )
    markers = [sl for sl in slices if sl.truncated]
    assert len(markers) == 1
    assert markers[0].overflow is True
    assert markers[0].estimated_count is None


# --------------------------------------------------------------------------
# Phase 15 review fixes: the star ceiling must bound the plan, never widen it
# --------------------------------------------------------------------------


def _bucketed_counts(base: str, ceiling: int) -> "object":
    """A counter that forces segmentation, then accepts every real bucket.

    Both whole-range spellings must come back too big — the bare keyword query
    and the one with the ceiling folded in — or the planner takes its cheap path
    and emits a single slice, and the bucketing under test never runs.
    """

    def count(query: str) -> int:
        if query in (base, f"{base} stars:<={ceiling}"):
            return 5000
        if "stars:" in query:
            return 5
        return 10**9

    return count


def _star_range(query: str) -> tuple[int, int] | None:
    match = re.search(r"stars:(?:(\d+)\.\.(\d+)|>=(\d+)|<=(\d+))", query)
    if not match:
        return None
    lo = int(match.group(1) or match.group(3) or match.group(4) or 0)
    hi = int(match.group(2) or match.group(3) or match.group(4) or lo)
    return lo, hi


def test_ceiling_does_not_widen_a_below_ceiling_segment():
    """A segment whose own range fits under the ceiling keeps that range.

    Folding the ceiling into every segment (`stars:1000..20000`) would widen a
    bucket the planner deliberately narrowed. The segment is clamped to
    `min(segment_ceiling, max_stars)` — never the other way round — and
    segments whose floor is already above the ceiling are not planned at all.
    """
    ceiling = 20_000
    base = "topic:rag language:Python"
    slices = plan_slices(
        "rag",
        "Python",
        _bucketed_counts(base, ceiling),
        base_query="topic:rag",
        max_stars=ceiling,
        today=date(2026, 11, 30),
    )

    queries = [sl.query for sl in slices]
    assert "topic:rag language:Python stars:1000..4999" in queries
    assert "topic:rag language:Python stars:0..9" in queries
    # Nothing is planned above the ceiling, in any form.
    for query in queries:
        lo, hi = _star_range(query)
        assert hi <= ceiling, query
        assert "stars:>=100000" not in query
    assert all(not sl.overflow for sl in slices)


def test_ceiling_above_a_segment_leaves_that_segment_alone():
    """A ceiling larger than a segment's own range must not truncate it.

    A 1,000,000-star ceiling says nothing about the 100,000-and-above bucket, so
    that bucket keeps its own width and is only *bounded* by the ceiling
    (``stars:100000..1000000``) rather than collapsed onto the ceiling or made a
    point query. A segment whose floor is already above the ceiling is dropped
    outright instead of being planned as a query the ceiling rules out.
    """
    ceiling = 1_000_000
    base = "topic:rag language:Python"
    queries = [
        sl.query
        for sl in plan_slices(
            "rag",
            "Python",
            _bucketed_counts(base, ceiling),
            base_query="topic:rag",
            max_stars=ceiling,
            today=date(2026, 11, 30),
        )
    ]
    assert "topic:rag language:Python stars:100000..1000000" in queries
    for query in queries:
        lo, hi = _star_range(query)
        assert hi <= ceiling, query
        assert lo <= ceiling, query


def test_license_keys_are_only_values_github_search_accepts():
    """Every allowlisted license must be a value the search qualifier accepts.

    Verified live against `GET /search/repositories?q=license:<key>`: a key the
    search index does not know returns HTTP 422 rather than degrading to a text
    search, so an over-permissive allowlist would only move the failure to the
    first planning request. The seven keys GitHub rejects are recorded in the
    crawler comment and must not come back without a new live check.
    """
    from github_tool.crawler import LICENSE_KEYS

    rejected = {
        "apache-1.1",
        "cdla-permissive-2.0",
        "cdla-sharing-1.0",
        "mpl-1.1",
        "noassertion",
        "python-2.0",
        "zpl-2.1",
    }
    assert rejected.isdisjoint(LICENSE_KEYS)
    assert len(LICENSE_KEYS) == len(set(LICENSE_KEYS))
    assert "mit" in LICENSE_KEYS and "apache-2.0" in LICENSE_KEYS
