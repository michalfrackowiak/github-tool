"""Hugging Face rankings: gain windows over ``hf_daily``, boards, and rates.

Phase 16, and deliberately a mirror of ``github_tool/trends.py``. The question
this engine answers is the one the star engine answers — "what grew most
recently" — over a host whose popularity metric is likes/downloads/trendingScore
instead of stars. Two design rules are copied rather than re-derived:

1. **The completeness rule.** A window is only reported as complete when our own
   ``hf_daily`` snapshots reach its start (with the same two-day grace
   ``trends.star_gain`` grants), or when the repo was created inside the window.
   A repo with three stored days can never show a plausible seven-day gain, and
   the rows that do not have full coverage sort *below* the ones that do.
2. **One DB pass per request.** Every ranking is a slice of one candidate pool
   plus one ``bulk_hf_windows`` read, exactly like ``trends.leaderboards()``.

Counters are independent series, so a repo can have complete like history and no
download history at all; that is why every gain here is keyed by counter *and*
window instead of by window alone.
"""

from __future__ import annotations

from datetime import date
from typing import Any, Iterable, Mapping, Sequence

from .models import HFTrendRow, HFRepo, utc_today


# Ranking windows, identical to the GitHub trend engine's, so the UI, the CLI,
# and the docs can name "today / 7d / 30d" once for both hosts.
HF_WINDOWS: tuple[int, ...] = (1, 7, 30, 90, 365)

# The three counters the Hub exposes. ``likes`` is the universal one; the other
# two are per-kind (see ``COUNTERS_BY_KIND``) and are never fabricated for a kind
# that does not have them.
HF_COUNTERS: tuple[str, ...] = ("likes", "downloads", "trending_score")
COUNTERS_BY_KIND: dict[str, tuple[str, ...]] = {
    "model": HF_COUNTERS,
    "dataset": HF_COUNTERS,
    # Spaces have no download count, but they DO report a trending score —
    # verified live: ``GET /api/spaces/{repo}?expand[]=likes&expand[]=trendingScore``
    # returns 200 with both, while the same request for ``downloads`` is a 400.
    "space": ("likes", "trending_score"),
}
HF_COUNTER_LABELS: dict[str, str] = {
    "likes": "Likes",
    "downloads": "Downloads",
    "trending_score": "Trending score",
}

# Fixed reference windows behind the per-day rate columns. They do NOT follow the
# selected ranking window, so "per_day_7d" means the same thing on every screen.
HF_RATE_FIELDS: tuple[tuple[str, int], ...] = (
    ("per_day_1d", 1),
    ("per_day_7d", 7),
    ("per_day_30d", 30),
)

HF_KINDS: tuple[str, ...] = ("model", "dataset", "space")

SORTS: tuple[str, ...] = (
    "most_gained",
    "decaying",
    "breakout",
    "fastest_growth",
    "accelerating",
    "new_rising",
    "hot_new",
    "value",
    "updated",
)

# Momentum rankings about growth that has stopped or reversed. ``min_gain`` is a
# floor on the gain column, so applying it to these would delete every row they
# exist to surface — the same exemption ``trends`` grants its own pair.
_NO_GAIN_FLOOR_SORTS = frozenset({"decaying"})

BOARD_CATEGORIES: tuple[str, ...] = ("pipeline_tag", "library", "sdk", "kind")

# The spellings the UI and the CLI accept for ``category``. Singular is the
# engine's own name; the plurals are the UI's, exactly like
# ``trends.LEADERBOARD_CATEGORY_KEYS``. One owner, so the form, the 400 message,
# and the CLI flag cannot disagree.
# Rows-per-board options on the boards page, next to the categories so the two
# belong to one place.
HF_BOARD_TOP_OPTIONS: tuple[int, ...] = (5, 10, 25, 50)

BOARD_CATEGORY_KEYS: dict[str, str] = {
    "pipeline_tag": "pipeline_tag",
    "pipeline_tags": "pipeline_tag",
    "library": "library",
    "libraries": "library",
    "sdk": "sdk",
    "sdks": "sdk",
    "kind": "kind",
    "kinds": "kind",
}

_UNBOUNDED = 1_000_000


def _today(today: date | None) -> date:
    return today or utc_today()


def _parse_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def valid_counters(kind: str) -> tuple[str, ...]:
    """Counters the Hub reports for a kind, or a ValueError listing them."""
    if kind not in COUNTERS_BY_KIND:
        raise ValueError(f"kind must be one of {HF_KINDS}, got {kind!r}")
    return COUNTERS_BY_KIND[kind]


def validate_counter(counter: str, kind: str = "model") -> str:
    """Refuse a counter a kind does not have instead of reporting its zero.

    A space has no download count, so ``hf trends --kind space --counter
    downloads`` would rank every space by a 0 that is not a missing dowload
    count but an absent metric. It is refused with the valid list.
    """
    valid = valid_counters(kind)
    if counter not in valid:
        raise ValueError(
            f"counter must be one of {valid} for kind {kind!r}, got {counter!r}"
        )
    return counter


def _candidates(
    db,
    *,
    kind: str | None = None,
    pipeline_tag: str | None = None,
    library_name: str | None = None,
    sdk: str | None = None,
    min_likes: int = 0,
    keyword: str | None = None,
    limit: int | None = None,
) -> list[HFRepo]:
    """The one candidate pool every ranking slices, in a single query."""
    return db.list_hf_repos(
        kind=kind,
        pipeline_tag=pipeline_tag,
        library_name=library_name,
        sdk=sdk,
        min_likes=min_likes,
        keyword=keyword,
        limit=limit if limit is not None else _UNBOUNDED,
    )


def compute_hf_row(
    db,
    repo: HFRepo,
    *,
    counter: str,
    windows: Mapping[int, tuple[int, bool]] | None = None,
    today: date | None = None,
    all_windows: Mapping[str, Mapping[int, tuple[int, bool]]] | None = None,
) -> HFTrendRow:
    """A ranked row: the counter's window gains, plus derived metrics.

    ``all_windows`` is the shape ``bulk_hf_windows`` returns (counter to window
    to ``(gain, complete)``); it is preferred when given, so a page built from
    the bulk read carries every counter's completeness at no extra cost.
    """
    today = _today(today)
    created = _parse_date(repo.created_at)
    gains: dict[str, dict[int, int]] = {}
    complete: dict[str, dict[int, bool]] = {}
    for wanted in HF_COUNTERS:
        source = (
            all_windows[wanted]
            if all_windows is not None and wanted in all_windows
            else (
                windows
                if windows is not None
                else db.hf_windows(repo.repo_id, wanted, HF_WINDOWS, today, created)[
                    wanted
                ]
            )
        )
        gains[wanted] = {window: source[window][0] for window in HF_WINDOWS}
        complete[wanted] = {window: source[window][1] for window in HF_WINDOWS}
    is_new = created is not None and 0 <= (today - created).days <= 90
    return HFTrendRow(repo=repo, gains=gains, complete=complete, is_new=is_new)


def _sorted_rows(
    rows: list[HFTrendRow], sort: str, counter: str, window: int
) -> list[HFTrendRow]:
    """Rank rows for one counter and window, incomplete-data last.

    Every comparator sorts on ``(has a measured value, the value)`` descending,
    so a row whose window is not covered — which has ``None`` for the derived
    measures — lands below every row that is. That is the same inherited trick
    ``trends._sorted_rows`` uses, and it is why no sort needs its own
    incomplete-handling.
    """
    if sort == "most_gained":
        return sorted(
            rows,
            key=lambda r: (r.gain(counter, window), r.value(counter)),
            reverse=True,
        )
    if sort == "decaying":
        # The mirror of most_gained, restricted to repos that actually lost the
        # counter. A repo that gained nothing has not "lost the most", so
        # ranking every non-negative row here would let a page claim a loss it
        # never measured.
        losers = [r for r in rows if r.gain(counter, window) < 0]
        return sorted(
            losers,
            key=lambda r: (
                r.is_complete(counter, window),
                -r.gain(counter, window),
                r.value(counter),
            ),
            reverse=True,
        )
    if sort in {"breakout", "fastest_growth"}:
        # Relative growth among repos below ``max_value``. The ceiling is a
        # candidate filter in ``hf_trends``, so this comparator is
        # ``fastest_growth``'s; without a ceiling the two are the same ranking,
        # which is the documented difference rather than a hidden default.
        return sorted(
            rows,
            key=lambda r: (
                r.relative_for(counter, window) is not None,
                r.relative_for(counter, window) or 0.0,
                r.gain(counter, window),
            ),
            reverse=True,
        )
    if sort == "accelerating":
        return sorted(
            rows,
            key=lambda r: (
                r.acceleration_for(counter, window) is not None,
                r.acceleration_for(counter, window) or 0.0,
                r.gain(counter, window),
            ),
            reverse=True,
        )
    if sort == "new_rising":
        rising = [r for r in rows if r.is_new]
        return sorted(
            rising,
            key=lambda r: (
                r.gain(counter, window),
                r.is_complete(counter, window),
                r.relative_for(counter, window) or 0.0,
            ),
            reverse=True,
        )
    if sort == "hot_new":
        hot = [r for r in rows if r.is_new]
        return sorted(
            hot,
            key=lambda r: (
                r.relative_for(counter, window) is not None,
                r.relative_for(counter, window) or 0.0,
                r.gain(counter, window),
            ),
            reverse=True,
        )
    if sort == "value":
        return sorted(
            rows, key=lambda r: (r.value(counter), r.repo.repo_id), reverse=True
        )
    if sort == "updated":
        return sorted(
            rows,
            key=lambda r: (
                r.repo.last_modified is not None,
                r.repo.last_modified or "",
                r.repo.repo_id,
            ),
            reverse=True,
        )
    raise ValueError(f"Unknown HF sort: {sort!r}")


def _pool_rows(
    db,
    *,
    counter: str,
    kind: str | None,
    pipeline_tag: str | None,
    library_name: str | None,
    sdk: str | None,
    min_likes: int,
    keyword: str | None,
    today: date,
) -> list[HFTrendRow]:
    """One candidate query plus one bulk window read for the whole pool."""
    if kind is not None:
        validate_counter(counter, kind)
    repos = _candidates(
        db,
        kind=kind,
        pipeline_tag=pipeline_tag,
        library_name=library_name,
        sdk=sdk,
        min_likes=min_likes,
        keyword=keyword,
    )
    if not repos:
        return []
    created_by_id = {repo.repo_id: _parse_date(repo.created_at) for repo in repos}
    by_id = db.bulk_hf_windows(
        [repo.repo_id for repo in repos],
        counters=HF_COUNTERS,
        windows=HF_WINDOWS,
        today=today,
        created_by_id=created_by_id,
    )
    return [
        compute_hf_row(
            db,
            repo,
            counter=counter,
            today=today,
            all_windows=by_id.get(repo.repo_id),
        )
        for repo in repos
    ]


def hf_trends(
    db,
    *,
    counter: str = "likes",
    kind: str | None = None,
    window: int = 7,
    sort: str = "most_gained",
    pipeline_tag: str | None = None,
    library_name: str | None = None,
    sdk: str | None = None,
    min_likes: int = 0,
    keyword: str | None = None,
    min_gain: int = 0,
    complete_only: bool = False,
    max_value: int | None = None,
    limit: int | None = 50,
    today: date | None = None,
) -> list[HFTrendRow]:
    """Rank indexed HF repos by recent growth of one counter.

    ``complete_only`` drops rows whose selected window is not backed by complete
    history, after ranking and before ``min_gain``/``limit`` — the order
    ``trends.get_trending`` uses, so the surviving rows keep their order and the
    counts the caller shows stay honest.

    ``max_value`` is the ceiling the ``breakout`` ranking exists for: repos above
    it never enter the candidate pool, so a 40-like repo growing 30% outranks a
    15,000-like repo growing 1%. It is a filter, so it narrows every sort.
    """
    if window not in HF_WINDOWS:
        raise ValueError(f"window must be one of {HF_WINDOWS}, got {window!r}")
    if sort not in SORTS:
        raise ValueError(f"sort must be one of {SORTS}, got {sort!r}")
    if kind is not None:
        validate_counter(counter, kind)
    else:
        validate_counter(counter, "model")
    if min_gain < 0:
        raise ValueError("min_gain must be non-negative")
    if max_value is not None and max_value < 0:
        raise ValueError("max_value must be non-negative")
    if min_likes < 0:
        raise ValueError("min_likes must be non-negative")

    today = _today(today)
    rows = _pool_rows(
        db,
        counter=counter,
        kind=kind,
        pipeline_tag=pipeline_tag,
        library_name=library_name,
        sdk=sdk,
        min_likes=min_likes,
        keyword=keyword,
        today=today,
    )
    if max_value is not None:
        rows = [r for r in rows if r.value(counter) <= max_value]
    rows = _sorted_rows(rows, sort, counter, window)
    if complete_only:
        rows = [r for r in rows if r.is_complete(counter, window)]
    if sort not in _NO_GAIN_FLOOR_SORTS:
        rows = [r for r in rows if r.gain(counter, window) >= min_gain]
    if limit is not None:
        rows = rows[:limit]
    return rows


def _category_value(repo: HFRepo, category: str) -> str:
    """The group a repo belongs to for a board dimension.

    An unlabelled repo lands in "(none)" rather than being dropped: "unlabelled"
    is a position, not a missing value — the same rule ``trends`` applies to a
    repo with no language.
    """
    if category == "pipeline_tag":
        return repo.pipeline_tag or "(none)"
    if category == "library":
        return repo.library_name or "(none)"
    if category == "sdk":
        return repo.sdk or "(none)"
    if category == "kind":
        return repo.kind or "(none)"
    raise ValueError(f"category must be one of {BOARD_CATEGORIES}, got {category!r}")


def hf_boards(
    db,
    *,
    counter: str = "likes",
    periods: Sequence[int] = (1, 7, 30),
    category: str = "pipeline_tag",
    top: int = 10,
    kind: str | None = None,
    pipeline_tag: str | None = None,
    library_name: str | None = None,
    sdk: str | None = None,
    min_likes: int = 0,
    keyword: str | None = None,
    min_gain: int = 0,
    today: date | None = None,
) -> list[dict]:
    """Top-``top`` most-gained boards per category and per period.

    One candidate pool and one bulk window read feed every board on the page,
    exactly like ``trends.leaderboards()``; ranking reuses ``_sorted_rows(...,
    "most_gained", ...)`` and then caps at ``top``, so the incomplete-data
    invariant is inherited rather than reimplemented. ``top`` is applied after
    ranking for the same reason ``hf_trends``' ``limit`` is: capping the pool
    first would rank by the current counter and drop a fast-growing small repo.
    """
    if category not in BOARD_CATEGORIES:
        raise ValueError(
            f"category must be one of {BOARD_CATEGORIES}, got {category!r}"
        )
    wanted_periods = list(dict.fromkeys(int(p) for p in periods))
    if not wanted_periods:
        raise ValueError(f"periods must list at least one of {HF_WINDOWS}")
    for period in wanted_periods:
        if period not in HF_WINDOWS:
            raise ValueError(f"period must be one of {HF_WINDOWS}, got {period!r}")
    if top < 1:
        raise ValueError("top must be at least 1")
    if min_gain < 0:
        raise ValueError("min_gain must be non-negative")

    today = _today(today)
    rows = _pool_rows(
        db,
        counter=counter,
        kind=kind,
        pipeline_tag=pipeline_tag,
        library_name=library_name,
        sdk=sdk,
        min_likes=min_likes,
        keyword=keyword,
        today=today,
    )
    groups: dict[str, list[HFTrendRow]] = {}
    for row in rows:
        groups.setdefault(_category_value(row.repo, category), []).append(row)

    boards: list[dict] = []
    for name in sorted(groups, key=lambda group: (-len(groups[group]), group)):
        group_rows = groups[name]
        for period in wanted_periods:
            ranked = _sorted_rows(group_rows, "most_gained", counter, period)
            ranked = [r for r in ranked if r.gain(counter, period) >= min_gain]
            boards.append(
                {
                    "category": name,
                    "period": period,
                    "pool": len(group_rows),
                    "entries": [
                        (rank, row) for rank, row in enumerate(ranked[:top], start=1)
                    ],
                }
            )
    return boards


def hf_index_summary(db, today: date | None = None) -> dict[str, Any]:
    """What the /hf overview card shows: counts, leader, and snapshot coverage.

    Reads the candidate list once and the stored series bounds once, so the page
    costs two statements rather than one per kind.
    """
    today = _today(today)
    counts = db.hf_counts_by_kind()
    leaders: dict[str, HFRepo | None] = {}
    for kind in counts:
        rows = db.list_hf_repos(kind=kind, limit=1)
        leaders[kind] = rows[0] if rows else None
    days = db.hf_daily_day_span(today)
    return {
        "counts": counts,
        "leaders": leaders,
        "total": sum(counts.values()),
        "snapshot_days": days,
        "latest_day": max(days) if days else None,
    }


def window_label(days: int) -> str:
    """Display label for a ranking window, using the web UI's own words."""
    return f"{days} day" + ("" if days == 1 else "s")


def iter_counter_labels(kinds: Iterable[str]) -> dict[str, list[str]]:
    """The counters worth advertising per kind, for the UI and the CLI help."""
    return {kind: list(COUNTERS_BY_KIND.get(kind, ())) for kind in kinds}
