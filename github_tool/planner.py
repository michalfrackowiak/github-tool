"""Phase 3 query planner: slice GitHub search queries to stay under the
1,000-result cap.

The planner uses logarithmic star buckets first, then splits large buckets by
star midpoint and finally by creation-date ranges. Each slice is a standalone
query the crawler can run and checkpoint independently.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Callable

from .keywords import Keyword
from .models import utc_today


MAX_RESULTS = 1000
GITHUB_EPOCH = date(2008, 1, 1)
# Slices one query may be split into before the plan is cut short.
DEFAULT_MAX_SLICES = 60

STAR_SEGMENTS: tuple[tuple[int, int | None], ...] = (
    (0, 9),
    (10, 49),
    (50, 199),
    (200, 999),
    (1000, 4999),
    (5000, 19999),
    (20000, 99999),
    (100000, None),
)


@dataclass(frozen=True)
class QuerySlice:
    query: str
    keyword: str | None = None
    language: str | None = None
    stars: tuple[int, int | None] = (0, None)
    created: tuple[date | None, date | None] = (None, None)
    estimated_count: int | None = None
    overflow: bool = False
    # True only for the summary slice emitted when max_slices cut the plan short.
    truncated: bool = False

    @property
    def label(self) -> str:
        bits = []
        if self.keyword:
            bits.append(self.keyword)
        if self.language:
            bits.append(self.language)
        lo, hi = self.stars
        bits.append(f"stars {lo}+" if hi is None else f"stars {lo}-{hi}")
        if self.created[0] or self.created[1]:
            bits.append(
                f"created {self.created[0] or '...'}..{self.created[1] or '...'}"
            )
        return " · ".join(bits)

    def as_dict(self) -> dict[str, object]:
        return {
            "query": self.query,
            "keyword": self.keyword,
            "language": self.language,
            "estimated_count": self.estimated_count,
            "overflow": self.overflow,
        }


def _stars_qualifier(stars: tuple[int, int | None]) -> str:
    lo, hi = stars
    if hi is None:
        return f"stars:>={lo}"
    return f"stars:{lo}..{hi}"


def _star_bounds(
    stars: tuple[int, int | None],
    min_stars: int = 0,
    max_stars: int | None = None,
) -> tuple[int, int | None]:
    """Fold a slice's star range, the floor and the ceiling into one range.

    GitHub *unions* repeated qualifiers of the same kind instead of intersecting
    them, so ``stars:>=20 stars:<=20000`` would widen the query rather than
    narrow it. One clause must therefore carry the whole answer: the ceiling
    replaces the range's upper end instead of being appended beside it.
    """
    lo = max(stars[0], min_stars, 0)
    hi = stars[1]
    if hi is None:
        hi = max_stars
    elif max_stars is not None:
        hi = min(hi, max_stars)
    if hi is not None:
        hi = max(hi, 0)
    return lo, hi


def _created_bounds(
    created: tuple[date | None, date | None],
    created_after: date | None = None,
) -> tuple[date | None, date | None]:
    """Fold a recency floor into the slice's creation range, for the same reason
    ``_star_bounds`` folds the ceiling: two ``created:`` clauses union."""
    start, end = created
    if created_after is not None:
        start = created_after if start is None else max(start, created_after)
        if end is not None and end < start:
            # The slice predates the floor; the newer constraint wins so the
            # query still asks something GitHub can answer.
            end = None
    return start, end


def _created_qualifier(created: tuple[date | None, date | None]) -> str | None:
    start, end = created
    if not start and not end:
        return None
    if start and end:
        return f"created:{start.isoformat()}..{end.isoformat()}"
    if start:
        return f"created:>={start.isoformat()}"
    return f"created:<={end.isoformat()}"  # type: ignore[union-attr]


def compose_query(
    base: str,
    language: str | None,
    stars: tuple[int, int | None],
    created: tuple[date | None, date | None] = (None, None),
    *,
    min_stars: int = 0,
    max_stars: int | None = None,
    created_after: date | None = None,
    pushed_after: date | None = None,
    license: str | None = None,
    exclude_archived: bool = False,
    in_readme: bool = False,
    include_forks: bool = False,
) -> str:
    """Assemble one crawl query — the single place a qualifier is emitted.

    Every steering option threads through here so the REST path, the GraphQL
    path and every test that asserts an exact query string see the same string.
    Fixed qualifier order: ``base in:readme fork:true language:X stars:lo..hi
    created:lo..hi pushed:>=DATE license:X archived:false``.
    """
    parts = [base]
    star_lo, star_hi = _star_bounds(stars, min_stars, max_stars)
    if star_hi is not None and star_lo > star_hi:
        raise ValueError(
            f"Star range {star_lo}..{star_hi} is inverted; the planner never "
            "plans a slice above its ceiling, so a caller building one by hand "
            "is asking for a query GitHub cannot answer"
        )
    if in_readme:
        parts.append("in:readme")
    if include_forks:
        parts.append("fork:true")
    if language:
        parts.append(f"language:{language}")
    if star_hi is not None or star_lo > 0:
        if star_lo == 0 and stars[1] is None and min_stars == 0:
            # A ceiling with no floor is the open-ended <= form. A planned slice
            # range keeps both ends (stars:0..9) so its bucketing stays visible.
            parts.append(f"stars:<={star_hi}")
        else:
            parts.append(_stars_qualifier((star_lo, star_hi)))
    created_q = _created_qualifier(_created_bounds(created, created_after))
    if created_q:
        parts.append(created_q)
    if pushed_after is not None:
        parts.append(f"pushed:>={pushed_after.isoformat()}")
    if license:
        parts.append(f"license:{license}")
    if exclude_archived:
        parts.append("archived:false")
    return " ".join(parts)


def plan_slices(
    keyword: str,
    language: str | None,
    count_fn: Callable[[str], int] | None = None,
    *,
    base_query: str | None = None,
    min_stars: int = 0,
    max_stars: int | None = None,
    created_after: date | None = None,
    pushed_after: date | None = None,
    license: str | None = None,
    exclude_archived: bool = False,
    max_results: int = MAX_RESULTS,
    today: date | None = None,
    max_slices: int = DEFAULT_MAX_SLICES,
    max_count_calls: int | None = None,
    memo: dict[str, int] | None = None,
    in_readme: bool = False,
    include_forks: bool = False,
) -> list[QuerySlice]:
    """Return slices whose estimated result count is <= ``max_results``.

    ``count_fn(query)`` must return GitHub's ``total_count`` for one query, or
    be omitted for a request-free plan (the CLI's ``--dry-run``/``--plan-only``
    mode): without one, no range is ever known to fit, so the plan is the
    unsplit base query per call. Results that cannot be split below the cap are
    marked ``overflow`` and still returned, so no data is silently dropped.
    ``max_count_calls`` bounds the number of live count requests (each is a
    search call); once the budget is exhausted the remaining ranges are emitted
    flagged as overflow. When ``max_slices`` cuts the plan short, one broad
    overflow slice marks the omitted ranges instead of dropping them silently.

    Every steering option is forwarded to :func:`compose_query`, the one owner
    of qualifier emission, and ``max_stars``/``created_after`` additionally
    bound the plan itself: no segment is planned above the ceiling and no date
    split starts before the recency floor.
    """
    if max_stars is not None and min_stars > max_stars:
        raise ValueError(
            f"max_stars ({max_stars}) is below min_stars ({min_stars}); "
            "a ceiling below the floor matches nothing"
        )
    if count_fn is None:
        # A request-free plan: the cheap path answers "fits" for every query,
        # so exactly one composed query is emitted per call.
        def count_fn(query: str) -> int:  # noqa: ARG001 - shape of the real one
            return max_results

        measured = False
    else:
        measured = True

    today = today or utc_today()
    base = base_query if base_query is not None else keyword
    memo = memo if memo is not None else {}
    calls = 0
    floor = created_after if created_after is not None else GITHUB_EPOCH

    def build(
        stars: tuple[int, int | None],
        created: tuple[date | None, date | None],
    ) -> str:
        return compose_query(
            base,
            language,
            stars,
            created,
            min_stars=min_stars,
            max_stars=max_stars,
            created_after=created_after,
            pushed_after=pushed_after,
            license=license,
            exclude_archived=exclude_archived,
            in_readme=in_readme,
            include_forks=include_forks,
        )

    def count(
        stars: tuple[int, int | None], created: tuple[date | None, date | None]
    ) -> int:
        nonlocal calls
        query = build(stars, created)
        if query not in memo:
            memo[query] = count_fn(query)
            calls += 1
        return memo[query]

    def exhausted() -> bool:
        return max_count_calls is not None and calls >= max_count_calls

    def overflow_slice(
        stars: tuple[int, int | None],
        created: tuple[date | None, date | None],
        *,
        truncated: bool = False,
    ) -> QuerySlice:
        return QuerySlice(
            query=build(stars, created),
            keyword=keyword,
            language=language,
            stars=stars,
            created=created,
            estimated_count=None,
            overflow=True,
            truncated=truncated,
        )

    out: list[QuerySlice] = []
    truncated_by_cap = False

    # Cheap path: one count for the whole (language, min-stars) query. Most
    # keyword/language combos are under the cap, so this avoids 8 bucket counts.
    base_total = count((0, None), (None, None))
    if base_total <= max_results:
        out.append(
            QuerySlice(
                query=build((0, None), (None, None)),
                keyword=keyword,
                language=language,
                stars=(min_stars if min_stars > 0 else 0, None),
                created=(None, None),
                # An unmeasured (request-free) plan reports no count: printing
                # one would launder a projection into a measurement.
                estimated_count=base_total if measured else None,
                overflow=False,
            )
        )
        return out

    def emit(
        stars: tuple[int, int | None],
        created: tuple[date | None, date | None],
        known: int | None = None,
    ) -> None:
        nonlocal truncated_by_cap
        if len(out) >= max_slices:
            truncated_by_cap = True
            return
        if known is None:
            if exhausted():
                out.append(overflow_slice(stars, created))
                return
            known = count(stars, created)
        n = known
        out.append(
            QuerySlice(
                query=build(stars, created),
                keyword=keyword,
                language=language,
                stars=stars,
                created=created,
                estimated_count=n,
                overflow=n > max_results,
            )
        )

    def split_date(
        stars: tuple[int, int | None], lo: date, hi: date, depth: int
    ) -> None:
        nonlocal truncated_by_cap
        if len(out) >= max_slices:
            truncated_by_cap = True
            return
        if exhausted():
            out.append(overflow_slice(stars, (lo, hi)))
            return
        n = count(stars, (lo, hi))
        if n <= max_results or depth >= 8 or (hi - lo).days <= 31:
            out.append(
                QuerySlice(
                    query=build(stars, (lo, hi)),
                    keyword=keyword,
                    language=language,
                    stars=stars,
                    created=(lo, hi),
                    estimated_count=n,
                    overflow=n > max_results,
                )
            )
            return
        mid = lo + timedelta(days=(hi - lo).days // 2)
        split_date(stars, lo, mid, depth + 1)
        split_date(stars, mid + timedelta(days=1), hi, depth + 1)

    def split_stars(lo: int, hi: int | None, depth: int) -> None:
        nonlocal truncated_by_cap
        if len(out) >= max_slices:
            truncated_by_cap = True
            return
        stars = (lo, hi)
        if exhausted():
            out.append(overflow_slice(stars, (None, None)))
            return
        n = count(stars, (None, None))
        if n <= max_results:
            # Pass the count we already paid for: emit() must not mistake the
            # exhausted budget for an unknown/overflowing slice.
            emit(stars, (None, None), n)
            return
        if hi is None:
            # Open-ended upper bucket: split by creation date instead.
            split_date(stars, floor, today, 0)
            return
        if lo >= hi or depth >= 6:
            split_date(stars, floor, today, 0)
            return
        mid = (lo + hi) // 2
        split_stars(lo, mid, depth + 1)
        split_stars(mid + 1, hi, depth + 1)

    for segment_lo, segment_hi in STAR_SEGMENTS:
        if max_stars is not None and segment_lo > max_stars:
            continue
        if segment_hi is not None and max_stars is not None:
            segment_hi = min(segment_hi, max_stars)
        lo = max(segment_lo, min_stars)
        if segment_hi is not None and lo > segment_hi:
            continue
        if len(out) >= max_slices:
            truncated_by_cap = True
            break
        split_stars(lo, segment_hi, 0)

    if truncated_by_cap and max_slices > 0:
        # One broad, explicitly flagged slice stands in for the ranges that
        # did not fit the cap, so the crawler still sees the omission.
        marker = overflow_slice((0, None), (floor, today), truncated=True)
        if marker.query not in {sl.query for sl in out}:
            out.append(marker)

    return out


def plan_keyword(
    keyword: Keyword | str,
    language: str | None,
    count_fn: Callable[[str], int] | None = None,
    *,
    min_stars: int = 0,
    max_stars: int | None = None,
    created_after: date | None = None,
    pushed_after: date | None = None,
    license: str | None = None,
    exclude_archived: bool = False,
    max_results: int = MAX_RESULTS,
    today: date | None = None,
    max_count_calls: int | None = None,
    memo: dict[str, int] | None = None,
    in_readme: bool = False,
    include_forks: bool = False,
) -> list[QuerySlice]:
    """Plan every variant of a keyword and merge by query.

    Generic keywords ("DB", "API") get a topic query plus phrase queries, so the
    crawler sees more than one slice family per keyword. Every steering option
    is forwarded to each generated slice, matching ``plan_slices`` and
    ``Crawler.plan_profile``; an option accepted here but not there (or the
    reverse) would silently drop the qualifier.
    """
    from .keywords import get_keyword

    kw = get_keyword(keyword) if isinstance(keyword, str) else keyword
    memo = memo if memo is not None else {}
    slices: list[QuerySlice] = []
    seen: set[str] = set()
    for base in kw.variants():
        for sl in plan_slices(
            kw.slug,
            language,
            count_fn,
            base_query=base,
            min_stars=min_stars,
            max_stars=max_stars,
            created_after=created_after,
            pushed_after=pushed_after,
            license=license,
            exclude_archived=exclude_archived,
            max_results=max_results,
            today=today,
            max_count_calls=max_count_calls,
            memo=memo,
            in_readme=in_readme,
            include_forks=include_forks,
        ):
            if sl.query in seen:
                continue
            seen.add(sl.query)
            slices.append(sl)
    return slices
