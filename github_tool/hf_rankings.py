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

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Iterable, Mapping, Sequence

from .models import HFDay, HFTrendRow, HFRepo, utc_today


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


# ---------------------------------------------------------------------------
# Phase 23: rising applications. "Applications" are Hugging Face Spaces (the
# Hub's app kind), the category is the Space's ``sdk`` (gradio/docker/
# static/streamlit), and the growth question is the relative one: how much did
# the counter rise over the window, normalized by the value it started from.
# The honesty rule is the Phase 16 one, applied to a chart instead of a table:
# the view shows exactly the days ``hf_daily`` holds, labels what is missing,
# and never draws a line into a day nobody snapshotted.
# ---------------------------------------------------------------------------

# The chart windows, keyed as the URL spells them. 180d has no equivalent in
# ``HF_WINDOWS`` (the ranking engine's set) — this engine owns its own
# vocabulary because a chart wants evenly spread horizons, not the ranking
# set's today/7d/30d shortcuts.
RISING_APP_WINDOWS: dict[str, int] = {
    "7d": 7,
    "30d": 30,
    "90d": 90,
    "180d": 180,
    "365d": 365,
}

# Bucket spellings for the chart's x axis. A cumulative counter cannot be
# summed across days, so a bucket carries the last value observed inside it.
APP_BUCKETS: tuple[str, ...] = ("daily", "weekly", "monthly")

APP_TOP_OPTIONS: tuple[int, ...] = (10, 25, 100)

# Per-category cap spellings: how many rising spaces one ``sdk`` may
# contribute to the ranked list. ``all`` is the uncapped ranking.
APP_CAP_KEYS: tuple[str, ...] = ("all", "top1", "top3", "top10")
APP_CAP_OPTIONS: dict[str, int | None] = {
    "all": None,
    "top1": 1,
    "top3": 3,
    "top10": 10,
}

# Kind this engine is about; "applications" are Spaces and nothing else, so a
# model's like history can never masquerade as an app's.
RISING_APP_KIND = "space"

# The two counters a Space actually reports (see ``COUNTERS_BY_KIND``).
APP_COUNTERS: tuple[str, ...] = COUNTERS_BY_KIND[RISING_APP_KIND]

# Chart y-scale spellings. ``absolute`` plots the counters as stored;
# ``indexed`` re-expresses every series in percent of its own window-start
# baseline (start = 100), which is the honest escape hatch for a shared axis
# whose absolute range is dominated by the biggest app: every line is still
# computed from stored observations, only re-scaled, and the chart labels it.
APP_SCALES: tuple[str, ...] = ("absolute", "indexed")


@dataclass
class RisingAppRow:
    """One ranked Space: its observed rise over the window, plus the series.

    ``series`` is the raw stored daily observations, oldest first — the chart
    buckets them for display, but the evidence stays daily. ``complete`` is the
    same bracket rule ``_hf_windows_from_rows`` applies: the stored series
    reaches the window's start (two-day grace) and reaches today. A partial row
    keeps its observed rise and is labelled, never hidden.
    """

    repo: HFRepo
    category: str
    baseline: int
    latest: int
    gain: int
    relative_pct: float
    complete: bool
    series: list[HFDay]


@dataclass(frozen=True)
class AppTrendFilters:
    """The parsed /apps/trends filter set — one owner for the page and the
    JSON endpoint, so the two can never disagree about what was asked for.

    Mirrors ``feeds.TrendFilters``: the values are exactly what the engine
    accepts, and ``window_key``/``cap_key`` travel next to their resolved
    values because the URL spells keys, not day counts.
    """

    window_key: str
    window: int
    bucket: str
    top: int
    cap_key: str
    cap: int | None
    category: str
    counter: str
    scale: str = "absolute"

    def query_kwargs(self) -> dict[str, Any]:
        """Keyword arguments for :func:`rising_apps` — one call owner."""
        return {
            "counter": self.counter,
            "window_days": self.window,
            "sdk": self.category or None,
            "top": self.top,
            "per_category_cap": self.cap,
        }

    def url_params(self) -> dict[str, str]:
        """The URL vocabulary: the same names the page's form puts in links."""
        params = {
            "window": self.window_key,
            "bucket": self.bucket,
            "top": str(self.top),
            "cap": self.cap_key,
            "counter": self.counter,
            "scale": self.scale,
        }
        if self.category:
            params["category"] = self.category
        return params


def parse_app_filters(
    params: Mapping[str, str],
    *,
    valid_categories: Sequence[str],
) -> tuple[AppTrendFilters | None, str | None]:
    """Parse the /apps/trends query, refusing every malformed value.

    Returns ``(filters, None)`` or ``(None, message)``. The message is the
    shared refusal-with-valid-list sentence, so the page and ``series.json``
    raise it word for word the same way — the caller picks the response shape.
    An unknown ``category`` is refused against the SDKs the index actually
    holds: a picker option that would silently rank nothing is a lie, not a
    filter.
    """

    def refuse(param: str, unknown: str, valid: Iterable[Any]) -> str:
        return (
            f"Unknown apps-trend {param}: {unknown!r}. "
            f"Valid values: {', '.join(str(v) for v in valid)}."
        )

    window_key = params.get("window") or "7d"
    if window_key not in RISING_APP_WINDOWS:
        return None, refuse("window", window_key, RISING_APP_WINDOWS)
    bucket = params.get("bucket") or "daily"
    if bucket not in APP_BUCKETS:
        return None, refuse("bucket", bucket, APP_BUCKETS)
    top_raw = params.get("top") or "10"
    if top_raw not in {str(value) for value in APP_TOP_OPTIONS}:
        return None, refuse("top", top_raw, APP_TOP_OPTIONS)
    cap_key = params.get("cap") or "all"
    if cap_key not in APP_CAP_OPTIONS:
        return None, refuse("per-category cap", cap_key, APP_CAP_KEYS)
    counter = params.get("counter") or "likes"
    if counter not in APP_COUNTERS:
        return None, refuse("counter", counter, APP_COUNTERS)
    scale = params.get("scale") or "absolute"
    if scale not in APP_SCALES:
        return None, refuse("scale", scale, APP_SCALES)
    category = (params.get("category") or "").strip()
    if category and category not in set(valid_categories):
        return None, refuse("category", category, ("(all)", *valid_categories))
    filters = AppTrendFilters(
        window_key=window_key,
        window=RISING_APP_WINDOWS[window_key],
        bucket=bucket,
        top=int(top_raw),
        cap_key=cap_key,
        cap=APP_CAP_OPTIONS[cap_key],
        category=category,
        counter=counter,
        scale=scale,
    )
    return filters, None


def bucket_key(day: date, bucket: str) -> str:
    """The bucket label one observation day falls into.

    Weekly buckets are ISO weeks (Monday-start, ``2026-W49`` spelling) and
    monthly buckets are calendar months, so a bucket boundary is a fact of the
    calendar rather than of when the snapshots happened to run.
    """
    if bucket == "weekly":
        iso = day.isocalendar()
        return f"{iso[0]:04d}-W{iso[1]:02d}"
    if bucket == "monthly":
        return f"{day.year:04d}-{day.month:02d}"
    return day.isoformat()


def bucketize(series: Sequence[HFDay], bucket: str) -> list[tuple[str, int]]:
    """Aggregate a cumulative daily series into buckets, oldest first.

    ``hf_daily`` holds cumulative counter values, so the honest aggregation is
    "the value at the end of the bucket" — the last observation inside it —
    never a sum, which would invent counter mass. The input must be sorted by
    day, which every read in this module guarantees; a later observation in the
    same bucket (a re-snapshot the same day, or a later day in the week)
    overwrites the earlier one.
    """
    if bucket not in APP_BUCKETS:
        raise ValueError(f"bucket must be one of {APP_BUCKETS}, got {bucket!r}")
    out: list[tuple[str, int]] = []
    for point in series:
        key = bucket_key(point.day, bucket)
        if out and out[-1][0] == key:
            out[-1] = (key, point.value)
        else:
            out.append((key, point.value))
    return out


def cap_per_category(
    rows: Sequence[RisingAppRow], cap: int | None
) -> list[RisingAppRow]:
    """Keep at most ``cap`` rows per category, preserving the ranking order.

    One pass over the already-ranked list — the grouped-ordering shape the
    roadmap asks for instead of one query per ``sdk``: the candidate pool and
    the series read happen once, ranking happens once, and the cap is a count
    per category while walking the ranked rows. Applied before the ``top``
    truncation, so ``top=10, cap=top1`` shows the leader of each of ten SDKs
    rather than ten leaders of one SDK.
    """
    if cap is None:
        return list(rows)
    if cap < 1:
        raise ValueError("per-category cap must be at least 1")
    kept: dict[str, int] = {}
    out: list[RisingAppRow] = []
    for row in rows:
        count = kept.get(row.category, 0)
        if count < cap:
            kept[row.category] = count + 1
            out.append(row)
    return out


def _app_window_readings(
    series: Sequence[HFDay], *, window_days: int, today: date
) -> tuple[int, int, bool] | None:
    """(baseline, latest, complete) for one Space's series, or None.

    The requested window is mapped onto the available history, never faked:
    when a stored observation brackets the window start (two-day grace, the
    ``_hf_windows_from_rows`` rule) and the latest observation reaches today
    (same grace), the rise is measured baseline → latest across the full
    window and is complete — even when the window holds only that one
    interior point, because the stored pair is exactly a rising measurement
    (a weekly snapshot cadence covers a 7d window this way). The
    ``len(in_window) < 2`` rule only applies when no complete bracket exists:
    fewer than two distinct in-window observations then means no rise is
    measurable — a single day cannot rise — and the Space is left out rather
    than shown with a fabricated flat line.

    Documented divergence from ``_hf_windows_from_rows``: when a baseline
    exists but is staler than the two-day grace, the gain here is measured
    from that stored baseline (what the user's own history observed), while
    the Phase 16 helper measures across the in-window span. ``rising_apps``
    never reaches this shape (its series read starts two days before the
    window), but the helper is module API, so the difference is stated.
    """
    window_start = today - timedelta(days=window_days)
    in_window = [point for point in series if window_start < point.day <= today]
    if not in_window:
        return None
    latest = in_window[-1]
    at_or_before = [point for point in series if point.day <= window_start]
    if at_or_before:
        baseline = at_or_before[-1]
        complete = (window_start - baseline.day).days <= 2 and (
            today - latest.day
        ).days <= 2
        if complete:
            return baseline.value, latest.value, True
        if len(in_window) < 2:
            return None
        return baseline.value, latest.value, False
    if len(in_window) < 2:
        return None
    # No stored baseline before the window: the first in-window day is the
    # observed start. The rise is real but the window is not covered.
    baseline = in_window[0]
    return baseline.value, latest.value, False


def rising_apps(
    db,
    *,
    counter: str = "likes",
    window_days: int = 7,
    sdk: str | None = None,
    top: int = 10,
    per_category_cap: int | None = None,
    today: date | None = None,
) -> dict[str, Any]:
    """Rank rising Spaces by relative counter growth over the window.

    One candidate pool (``hf_repos`` where ``kind='space'``, optionally narrowed
    to one ``sdk``), one series read (``bulk_hf_series``) — the Phase 16
    one-pass rule, kept. Growth is the delta over the window normalized by the
    starting value (a relative rise, so a 40-like app going +30 outranks a
    60,000-like app going +30), with the absolute delta as tiebreaker; only
    positive deltas rank, because "rising" is a direction, not a magnitude.
    A baseline of zero (a brand-new Space's first snapshot) is normalized by
    1 — the convention ``max(baseline_value, 1)`` — so 0 → 3 counts as 300%,
    the same relative treatment every other baseline gets.

    The returned dict carries the honest coverage facts alongside the rows:
    ``available_days`` is every day this counter holds for Spaces (machine-
    readable, so a caller can state exactly what history exists), and
    ``covered_days`` is the part of it inside the requested window. A window
    with no data at all yields an empty-but-valid result — ``rows: []`` with
    ``available_days`` telling the truth about why.
    """
    if counter not in APP_COUNTERS:
        raise ValueError(f"counter must be one of {APP_COUNTERS}, got {counter!r}")
    if window_days not in set(RISING_APP_WINDOWS.values()):
        raise ValueError(
            f"window must be one of {sorted(set(RISING_APP_WINDOWS.values()))}, "
            f"got {window_days!r}"
        )
    if top < 1:
        raise ValueError("top must be at least 1")
    if per_category_cap is not None and per_category_cap < 1:
        raise ValueError("per_category_cap must be at least 1")
    today = _today(today)

    repos = _candidates(db, kind=RISING_APP_KIND, sdk=sdk)
    available_days = db.hf_daily_days(counter, kind=RISING_APP_KIND, today=today)
    window_start = today - timedelta(days=window_days)
    covered_days = [day for day in available_days if window_start < day <= today]
    result: dict[str, Any] = {
        "rows": [],
        "available_days": available_days,
        "covered_days": covered_days,
        "window_days": window_days,
        "counter": counter,
    }
    if not repos:
        return result
    series_by_id = db.bulk_hf_series(
        [repo.repo_id for repo in repos],
        counter,
        kind=RISING_APP_KIND,
        since=window_start - timedelta(days=2),
        until=today,
    )
    rows: list[RisingAppRow] = []
    for repo in repos:
        readings = _app_window_readings(
            series_by_id.get(repo.repo_id, []),
            window_days=window_days,
            today=today,
        )
        if readings is None:
            continue
        baseline_value, latest_value, complete = readings
        gain = latest_value - baseline_value
        if gain <= 0:
            # "Rising" is a direction: a flat or falling Space is honestly
            # absent from a rising-apps ranking rather than ranked at zero.
            continue
        rows.append(
            RisingAppRow(
                repo=repo,
                category=repo.sdk or "(none)",
                baseline=baseline_value,
                latest=latest_value,
                gain=gain,
                relative_pct=round(gain / max(baseline_value, 1) * 100, 2),
                complete=complete,
                series=list(series_by_id.get(repo.repo_id, [])),
            )
        )
    # Complete windows first (the Phase 16 invariant — a partial row's rise
    # is measured over a shorter span, so it must not outrank a complete one
    # by rate alone), then relative rise, the absolute delta as tiebreaker,
    # and the repo id last so equal numbers render in a stable order.
    rows.sort(
        key=lambda row: (
            row.complete,
            row.relative_pct,
            row.gain,
            row.repo.repo_id,
        ),
        reverse=True,
    )
    result["rows"] = cap_per_category(rows, per_category_cap)[:top]
    return result
