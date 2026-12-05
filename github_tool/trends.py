"""Trend engine: star-history backfill, snapshots, gains, and rankings.

The star-history endpoint gives exact daily gains but is young; own snapshots
are the fallback.  Every ranking is computed from those two local sources, so
trend views work offline once data has been collected.
"""

from __future__ import annotations

import math
from datetime import date, datetime, timedelta
from typing import Callable, Mapping, Sequence

from .github import GitHubError, OssInsightResult
from .keywords import KEYWORD_BY_SLUG
from .models import Repo, StarDay, TrendRow, parse_datetime, utc_today


WINDOWS_DAYS: tuple[int, ...] = (1, 7, 30, 90, 365)

SORTS = (
    "most_gained",
    "fastest_growth",
    "accelerating",
    "new_rising",
    "hot_new",
    "stars",
    "updated",
    # Phase 14: the mirror of most_gained (losing stars is signal too), the
    # relative-growth ranking with a star ceiling, and the one that needs
    # per-day shape.
    "decaying",
    "breakout",
    "cooling",
)

# The one sort whose comparator reads per-day rows rather than window totals.
# Kept next to SORTS so a new daily-shape ranking is one name in one place.
_DAILY_SHAPE_SORTS = frozenset({"cooling"})

# Rankings about momentum that has stopped or reversed. ``min_gain`` is a floor
# on the gain column, so applying it to these would delete every row they exist
# to surface: a repo that is losing stars is below the default floor of 0 by
# definition. They are listed together so the exception is one decision, not a
# special case per sort.
_NO_GAIN_FLOOR_SORTS = frozenset({"decaying", "cooling"})

_UNBOUNDED = 1_000_000


def _today(today: date | None) -> date:
    return today or utc_today()


def _parse_date(value: str | None) -> date | None:
    """Parse an ISO timestamp (or date) to a UTC date, returning None safely."""
    if not value:
        return None
    normalised = parse_datetime(value)
    if not normalised:
        return None
    try:
        return datetime.fromisoformat(normalised.replace("Z", "+00:00")).date()
    except ValueError:
        try:
            return date.fromisoformat(normalised[:10])
        except ValueError:
            return None


def _candidates(
    db,
    *,
    min_stars: int = 50,
    include_archived: bool = False,
    include_forks: bool = False,
    language: str | None = None,
    license: str | None = None,
    keyword: str | None = None,
    limit: int | None = None,
    max_fork_ratio: float | None = None,
) -> list[Repo]:
    repos = db.list_repos(
        language=language,
        min_stars=min_stars,
        limit=limit if limit is not None else _UNBOUNDED,
        include_archived=include_archived,
        include_forks=include_forks,
        keyword=keyword,
        # Ranking only needs stars, forks, language, license, and timestamps;
        # skipping README text keeps candidate selection cheap on large indexes.
        with_readme=False,
    )
    if license:
        wanted = license.strip().lower()
        repos = [r for r in repos if (r.license or "").strip().lower() == wanted]
    if max_fork_ratio is not None:
        repos = [r for r in repos if r.forks / max(r.stars, 1) <= max_fork_ratio]
    return repos


def candidate_repos(
    db,
    *,
    min_stars: int = 50,
    include_archived: bool = False,
    include_forks: bool = False,
    limit: int | None = None,
) -> list[Repo]:
    """Eligible repos for trend collection, newest-star order."""
    return _candidates(
        db,
        min_stars=min_stars,
        include_archived=include_archived,
        include_forks=include_forks,
        limit=limit,
    )


def _ineligible(repo: Repo | None, min_stars: int) -> bool:
    return repo is None or repo.archived or repo.fork or repo.stars < min_stars


def backfill_star_history(
    db,
    client,
    repo_ids: Sequence[int] | None = None,
    *,
    weeks_back: int = 53,
    min_stars: int = 50,
    today: date | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> dict[str, int]:
    """Fetch daily star gains for candidates and store them.

    Explicit ``repo_ids`` are still filtered: archived repos, forks, and repos
    below ``min_stars`` are skipped.  A per-repo API failure is counted and does
    not stop the run.  ``progress(done, total)`` is called after every eligible
    repo, where ``total`` is the number of eligible repos.
    """
    today = _today(today)

    if repo_ids is not None:
        requested_repos: list[Repo | None] = [db.get_repo(rid) for rid in repo_ids]
    else:
        requested_repos = list(candidate_repos(db, min_stars=min_stars))

    requested = len(requested_repos)
    eligible = [r for r in requested_repos if not _ineligible(r, min_stars)]
    skipped = requested - len(eligible)

    result = {
        "requested": requested,
        "fetched": 0,
        "skipped": skipped,
        "days_stored": 0,
        "errors": 0,
    }

    total = len(eligible)
    for done, repo in enumerate(eligible, start=1):
        assert repo is not None
        try:
            days: list[StarDay] = client.star_history(
                repo.id, weeks_back=weeks_back, today=today
            )
            db.save_star_days(repo.id, days)
            result["fetched"] += 1
            result["days_stored"] += len(days)
        except Exception:  # noqa: BLE001 - keep the backfill going
            result["errors"] += 1
        if progress is not None:
            progress(done, total)

    return result


def take_snapshots(
    db,
    client,
    repo_ids: Sequence[int] | None = None,
    *,
    today: date | None = None,
    batch_size: int = 100,
) -> int:
    """Store today's stars/forks for candidates via batched GraphQL calls."""
    today = _today(today)

    if repo_ids is not None:
        repos = [db.get_repo(rid) for rid in repo_ids]
    else:
        repos = list(candidate_repos(db))

    full_names: list[str] = []
    seen: set[str] = set()
    for repo in repos:
        if repo is None:
            continue
        if repo.full_name not in seen:
            seen.add(repo.full_name)
            full_names.append(repo.full_name)

    stored = 0
    size = max(1, min(batch_size, 100))
    for start in range(0, len(full_names), size):
        chunk = full_names[start : start + size]
        for repo in _snapshot_repos(client, chunk):
            db.save_snapshot(repo.id, repo.stars, repo.forks, today)
            stored += 1
    return stored


def _snapshot_repos(client, chunk: list[str]) -> list[Repo]:
    """Batched repo stats, dropping names GitHub can no longer resolve.

    A batch is one GraphQL query, so a single renamed or deleted repo fails the
    whole 100-name request. Split the batch until the missing name is isolated
    and skipped. Only "NOT_FOUND" is split: a rate-limit or transport error
    would mean retrying forever, so it still propagates.
    """
    try:
        return list(client.repo_stats(chunk))
    except GitHubError as exc:
        if "NOT_FOUND" not in str(exc):
            raise
        if len(chunk) == 1:
            # Isolated the vanished repo itself: skip it rather than fail the run.
            return []
        middle = len(chunk) // 2
        return _snapshot_repos(client, chunk[:middle]) + _snapshot_repos(
            client, chunk[middle:]
        )


def star_gain(
    db,
    repo_id: int,
    days: int,
    *,
    today: date | None = None,
    created: date | None = None,
) -> tuple[int, bool]:
    """Star gain over ``days`` plus whether the window is fully covered.

    A single stored day must not be presented as a seven-day gain, so daily
    data is trusted only when it reaches the start of the window (or the repo
    was created inside the window, in which case all of its history fits).
    """
    today = _today(today)

    rows, total = db.sum_star_days(repo_id, days, today)
    if rows > 0:
        first, _ = db.star_day_bounds(repo_id, days, today)
        start = today - timedelta(days=max(days - 1, 0))
        complete = first is not None and (
            first <= start + timedelta(days=2)
            or (created is not None and created >= start)
        )
        if complete:
            return total, True
        # Partial daily history still shows the observed gain, but it is not
        # treated as a complete window (no relative growth / acceleration).
        snapped = db.snapshot_gain(repo_id, days, today)
        if snapped is not None:
            return snapped, True
        return total, False

    gain = db.snapshot_gain(repo_id, days, today)
    if gain is None:
        return 0, False
    return gain, True


def compute_trend_row(
    db,
    repo: Repo,
    *,
    today: date | None = None,
    windows: dict[int, tuple[int, bool]] | None = None,
    daily: Sequence[StarDay] | None = None,
) -> TrendRow:
    """Compute all window gains and derived metrics for one repo.

    ``windows`` may be supplied by a bulk query so a ranked view can avoid
    opening one database connection per candidate repo. ``daily`` accepts the
    matching per-day rows from that same read; they are kept as offsets from
    today, which is the only shape ``TrendRow.cooling_for`` needs, and the row
    carries them only when the caller asked for them.
    """
    today = _today(today)
    created = _parse_date(repo.created_at)

    gains: dict[int, int] = {}
    has_data: dict[int, bool] = {}
    windows = (
        windows
        if windows is not None
        else db.trend_windows(repo.id, WINDOWS_DAYS, today, created)
    )
    for window in WINDOWS_DAYS:
        gains[window], has_data[window] = windows[window]
    daily_gains: dict[int, int] | None = None
    if daily is not None:
        daily_gains = {(today - point.day).days: point.gained for point in daily}

    if has_data[7]:
        relative_growth = round(gains[7] / max(repo.stars - gains[7], 1) * 100, 2)
    else:
        relative_growth = None

    if has_data[7] and has_data[30] and gains[30] > 0:
        acceleration = round((gains[7] / 7) / (gains[30] / 30), 3)
    else:
        acceleration = None

    is_new = False
    if created is not None:
        age = (today - created).days
        is_new = 0 <= age <= 90

    return TrendRow(
        repo=repo,
        gains=gains,
        relative_growth=relative_growth,
        acceleration=acceleration,
        is_new=is_new,
        has_data=has_data,
        daily_gains=daily_gains,
    )


def window_is_complete(row: TrendRow, window: int) -> bool:
    """Whether a window is backed by complete star history.

    This is ``TrendRow``'s own rule (``has_data`` when the caller tracked it,
    otherwise any window present in ``gains``), kept here so the engine, the web
    page, its export, and the CLI all agree on which gains are partial rather
    than a full window's worth.
    """
    if row.has_data is None:
        return window in row.gains
    return bool(row.has_data.get(window, False))


def _sorted_rows(rows: list[TrendRow], sort: str, window: int) -> list[TrendRow]:
    if sort == "most_gained":
        return sorted(
            rows,
            key=lambda r: (r.gain(window), r.repo.stars),
            reverse=True,
        )
    if sort == "fastest_growth":
        return sorted(
            rows,
            key=lambda r: (
                r.relative_growth_for(window) is not None,
                r.relative_growth_for(window) or 0,
                r.gain(window),
            ),
            reverse=True,
        )
    if sort == "accelerating":
        return sorted(
            rows,
            key=lambda r: (
                r.acceleration_for(window) is not None,
                r.acceleration_for(window) or 0,
            ),
            reverse=True,
        )
    if sort == "new_rising":
        rising = [r for r in rows if r.is_new]
        return sorted(
            rising,
            key=lambda r: (
                r.gain(window),
                r.relative_growth_for(window) is not None,
                r.relative_growth_for(window) or 0,
            ),
            reverse=True,
        )
    if sort == "hot_new":
        hot = [r for r in rows if r.is_new]
        return sorted(
            hot,
            key=lambda r: (
                r.relative_growth_for(window) is not None,
                r.relative_growth_for(window) or 0,
                r.gain(window),
            ),
            reverse=True,
        )
    if sort == "stars":
        return sorted(rows, key=lambda r: r.repo.stars, reverse=True)
    if sort == "updated":
        return sorted(
            rows,
            key=lambda r: (
                r.repo.pushed_at is not None,
                parse_datetime(r.repo.pushed_at) or "",
            ),
            reverse=True,
        )
    if sort == "decaying":
        # The exact mirror of most_gained, restricted to repos that actually
        # lost stars. A repo that gained nothing has not "lost the most stars",
        # so ranking every non-negative row here would let the page claim a
        # loss it never measured — and the decline side of /views/compare
        # already applies this guard, so both surfaces must agree.
        # ``star_daily.stars_gained`` can be negative, so the gain is signed.
        losers = [r for r in rows if r.gain(window) < 0]
        return sorted(
            losers,
            key=lambda r: (
                window_is_complete(r, window),
                -r.gain(window),
                r.repo.stars,
            ),
            reverse=True,
        )
    if sort == "breakout":
        # Relative growth among repos below ``max_stars``. The ceiling is a
        # candidate filter in ``get_trending``, so this comparator is
        # ``fastest_growth``'s; without a ceiling it is the same ranking, which
        # is the documented difference rather than a hidden default.
        return sorted(
            rows,
            key=lambda r: (
                r.relative_growth_for(window) is not None,
                r.relative_growth_for(window) or 0,
                r.gain(window),
            ),
            reverse=True,
        )
    if sort == "cooling":
        # ``cooling_for`` is None for a repo that never reversed, and reverse
        # sorting puts that (False) last, so incomplete-data-last is inherited.
        return sorted(
            rows,
            key=lambda r: (
                r.cooling_for(window) is not None,
                r.cooling_for(window) or 0.0,
                r.gain(window),
            ),
            reverse=True,
        )
    raise ValueError(f"Unknown trend sort: {sort!r}")


def _language_percentiles(rows: list[TrendRow]) -> list[TrendRow]:
    """Percentile of each row inside its own language for the applied sort.

    Rows arrive already ranked, so a row's position inside its language group
    is its rank under the applied sort: a 400-star repo growing 33% is the top
    of Rust without leaving the one ranking the caller asked for. Computed
    before ``limit`` so a page that shows ten rows and a page that shows a
    hundred report the same position for the same repo. Repos with no language
    are grouped with the other unlabelled ones rather than dropped —
    "unlabelled" is a position, not a missing value.
    """
    groups: dict[str, list[TrendRow]] = {}
    for row in rows:
        groups.setdefault(row.repo.language or "", []).append(row)
    for group in groups.values():
        pool = len(group)
        for rank, row in enumerate(group, start=1):
            row.language_percentile = (
                100.0 if pool < 2 else round(100 * (pool - rank) / (pool - 1), 1)
            )
    return rows


def _trend_pool(
    db,
    *,
    today: date,
    min_stars: int = 50,
    include_archived: bool = False,
    include_forks: bool = False,
    language: str | None = None,
    license: str | None = None,
    keyword: str | None = None,
    max_stars: int | None = None,
    max_fork_ratio: float | None = None,
    active_within_days: int | None = None,
    with_daily: bool = False,
    latest_snapshot_by_id: dict[int, date] | None = None,
) -> list[TrendRow]:
    """One candidate pool, one bulk window read, one ``TrendRow`` per repo.

    Every ranking in this module is a slice of what this returns, so a page
    costs one candidate query plus one bulk read — never one connection per
    repo. ``with_daily`` additionally carries the per-day rows from that same
    read, which only the ``cooling`` ranking needs.
    """
    repos = _candidates(
        db,
        min_stars=min_stars,
        include_archived=include_archived,
        include_forks=include_forks,
        language=language,
        license=license,
        keyword=keyword,
        max_fork_ratio=max_fork_ratio,
    )
    if max_stars is not None:
        repos = [r for r in repos if r.stars <= max_stars]
    if active_within_days is not None:
        cutoff = today - timedelta(days=active_within_days)
        repos = [
            r
            for r in repos
            if (pushed := _parse_date(r.pushed_at)) is not None and pushed >= cutoff
        ]
    daily_by_id: dict[int, list[StarDay]] | None = {} if with_daily else None
    by_id = db.bulk_trend_windows(
        [r.id for r in repos],
        WINDOWS_DAYS,
        today,
        {r.id: _parse_date(r.created_at) for r in repos},
        daily_by_id=daily_by_id,
        latest_snapshot_by_id=latest_snapshot_by_id,
    )
    return [
        compute_trend_row(
            db,
            repo,
            today=today,
            windows=by_id.get(repo.id),
            daily=daily_by_id.get(repo.id) if daily_by_id is not None else None,
        )
        for repo in repos
    ]


def get_trending(
    db,
    *,
    window: int = 7,
    sort: str = "most_gained",
    language: str | None = None,
    min_stars: int = 50,
    license: str | None = None,
    include_archived: bool = False,
    include_forks: bool = False,
    limit: int | None = 50,
    today: date | None = None,
    max_fork_ratio: float | None = None,
    active_within_days: int | None = None,
    keyword: str | None = None,
    min_gain: int = 0,
    complete_only: bool = False,
    max_stars: int | None = None,
    latest_snapshot_by_id: dict[int, date] | None = None,
) -> list[TrendRow]:
    """Rank candidate repos by recent star activity.

    ``complete_only`` drops rows whose selected window is not backed by
    complete star history. It is applied after ranking and before
    ``min_gain``/``limit``, so the survivors keep their order and the counts the
    caller shows stay honest.

    ``max_stars`` is the ceiling the ``breakout`` ranking exists for: repos
    above it never enter the candidate pool, so a 400-star repo growing 33%
    can outrank a 60,000-star repo growing 1%. It is a filter, applied to the
    pool, so it also narrows every other sort — unlike ``limit``, which must
    never pre-filter (see the note in ``_trend_pool`` callers).

    ``latest_snapshot_by_id`` is an optional out-param (the ``daily_by_id``
    precedent): the most recent snapshot day per ranked repo, filled from the
    one bulk read this call already makes. The Atom feed uses it for its
    ``updated`` timestamps so a second observation query is never needed.
    """
    if window not in WINDOWS_DAYS:
        raise ValueError(f"window must be one of {WINDOWS_DAYS}, got {window!r}")
    if sort not in SORTS:
        raise ValueError(f"sort must be one of {SORTS}, got {sort!r}")
    if max_fork_ratio is not None and (
        not math.isfinite(max_fork_ratio) or max_fork_ratio < 0
    ):
        raise ValueError("max_fork_ratio must be a finite non-negative number")
    if active_within_days is not None and active_within_days < 0:
        raise ValueError("active_within_days must be non-negative")
    if min_gain < 0:
        raise ValueError("min_gain must be non-negative")
    if max_stars is not None and max_stars < 0:
        raise ValueError("max_stars must be non-negative")

    today = _today(today)
    rows = _trend_pool(
        db,
        today=today,
        min_stars=min_stars,
        include_archived=include_archived,
        include_forks=include_forks,
        language=language,
        license=license,
        keyword=keyword,
        max_stars=max_stars,
        max_fork_ratio=max_fork_ratio,
        active_within_days=active_within_days,
        with_daily=sort in _DAILY_SHAPE_SORTS,
        latest_snapshot_by_id=latest_snapshot_by_id,
    )
    rows = _sorted_rows(rows, sort, window)
    if complete_only:
        rows = [r for r in rows if window_is_complete(r, window)]
    # ``min_gain`` is a floor on the gain column, so the momentum rankings are
    # exempt: their rows are all below the default floor of 0 by definition.
    if sort not in _NO_GAIN_FLOOR_SORTS:
        rows = [r for r in rows if r.gain(window) >= min_gain]
    rows = _language_percentiles(rows)
    if limit is not None:
        rows = rows[:limit]
    return rows


LEADERBOARD_CATEGORIES: tuple[str, ...] = ("language", "keyword")

# The plural spellings the UI and the CLI accept for ``category``. One owner, so
# the form, the 400 message, and the CLI flag cannot disagree about them.
LEADERBOARD_CATEGORY_KEYS: dict[str, str] = {
    "languages": "language",
    "keywords": "keyword",
}


def _leaderboard_groups(
    rows: list[TrendRow],
    category: str,
    keyword_members: Mapping[int, Sequence[str]],
) -> dict[str, list[TrendRow]]:
    """Bucket ranked rows by the requested leaderboard dimension.

    A repo without a language lands in "(none)" rather than being dropped, and
    a repo crawled under several keywords appears under each of them: the group
    is the grouping dimension, not a filter.
    """
    groups: dict[str, list[TrendRow]] = {}
    if category == "language":
        for row in rows:
            groups.setdefault(row.repo.language or "(none)", []).append(row)
        return groups
    for row in rows:
        for slug in keyword_members.get(row.repo.id) or ():
            groups.setdefault(slug, []).append(row)
    return groups


def leaderboards(
    db,
    *,
    periods: Sequence[int] = (1, 7, 30),
    category: str = "language",
    top: int = 10,
    min_stars: int = 50,
    include_archived: bool = False,
    include_forks: bool = False,
    license: str | None = None,
    max_fork_ratio: float | None = None,
    active_within_days: int | None = None,
    min_gain: int = 0,
    today: date | None = None,
    keyword_members: Mapping[int, Sequence[str]] | None = None,
) -> list[dict]:
    """Top-``top`` most-gained boards per category and per period.

    One candidate pool, one bulk window read, one ``compute_trend_row`` per
    repo: every board on the page shares that work instead of re-querying per
    group. Ranking reuses ``_sorted_rows(..., "most_gained", period)`` and then
    caps at ``top`` — the same order as ``get_trending``, so the incomplete-data
    invariant is inherited rather than reimplemented. ``top`` is applied after
    ranking for the same reason ``get_trending``'s ``limit`` is: capping the
    candidate pool first would rank by star count and drop a fast-growing small
    repo.

    ``category="language"`` groups by ``repo.language or "(none)"``;
    ``category="keyword"`` groups by the keywords a repo was crawled under, so a
    repo can appear in several keyword boards. Returns one dict per
    (category, period): ``category``, ``period``, ``pool`` (how many repos are
    in that group), and ``entries`` as ``(rank, TrendRow)`` pairs.
    """
    if category not in LEADERBOARD_CATEGORIES:
        raise ValueError(
            f"category must be one of {LEADERBOARD_CATEGORIES}, got {category!r}"
        )
    wanted_periods = list(dict.fromkeys(int(p) for p in periods))
    if not wanted_periods:
        raise ValueError(f"periods must list at least one of {WINDOWS_DAYS}")
    for period in wanted_periods:
        if period not in WINDOWS_DAYS:
            raise ValueError(f"period must be one of {WINDOWS_DAYS}, got {period!r}")
    if top < 1:
        raise ValueError("top must be at least 1")
    if min_gain < 0:
        raise ValueError("min_gain must be non-negative")
    if max_fork_ratio is not None and (
        not math.isfinite(max_fork_ratio) or max_fork_ratio < 0
    ):
        raise ValueError("max_fork_ratio must be a finite non-negative number")
    if active_within_days is not None and active_within_days < 0:
        raise ValueError("active_within_days must be non-negative")

    today = _today(today)
    # The same one-pass pool ``get_trending`` uses, so a board and a ranking can
    # never disagree about which repos were eligible.
    rows = _trend_pool(
        db,
        today=today,
        min_stars=min_stars,
        include_archived=include_archived,
        include_forks=include_forks,
        license=license,
        max_fork_ratio=max_fork_ratio,
        active_within_days=active_within_days,
    )
    # Keyword grouping needs every (repo, keyword) pair, which is a different
    # question from the single-keyword candidate filter; the caller may already
    # hold that map, so it can be injected instead of re-read. Language boards
    # never read it.
    members = keyword_members
    if members is None and category == "keyword":
        members = db.keyword_membership()
    groups = _leaderboard_groups(rows, category, members or {})

    boards: list[dict] = []
    for name in sorted(groups, key=lambda group: (-len(groups[group]), group)):
        group_rows = groups[name]
        for period in wanted_periods:
            ranked = _sorted_rows(group_rows, "most_gained", period)
            ranked = [r for r in ranked if r.gain(period) >= min_gain]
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


def keyword_rankings(
    db,
    *,
    periods: Sequence[int] = (7, 30),
    top: int = 12,
    min_stars: int = 50,
    include_archived: bool = False,
    include_forks: bool = False,
    license: str | None = None,
    max_fork_ratio: float | None = None,
    active_within_days: int | None = None,
    min_gain: int = 0,
    today: date | None = None,
    keyword_members: Mapping[int, Sequence[str]] | None = None,
) -> list[dict]:
    """Which crawled keyword gained the most, per period, from one pass.

    The question the keyword picker cannot answer is "which of my keywords is
    hottest this week", and the answer is already in the index: the
    ``repo_keywords`` membership plus the star-gain windows the trend engine
    computes. It reuses the ``leaderboards()`` cost rule rather than re-deriving
    it — one ``_trend_pool`` call (one candidate query plus one
    ``bulk_trend_windows`` read) and one ``keyword_membership()`` read feed
    every period and every keyword, so a keyword row and a keyword board can
    never disagree about which repos were eligible. A caller that already holds
    the membership map can inject it through ``keyword_members`` and pays
    nothing twice; per-keyword ``get_trending`` calls are never made.

    A repo crawled under several keywords contributes to each of them, because
    the keyword is the grouping dimension and not a filter: the same repo's
    ``rag`` and ``llm`` gains both belong to those two rows.

    Returns one dict per ``(period, keyword)``: periods in the requested order
    (a repeated period is ranked once, in first-requested order) and, inside a
    period, ranked by total gain, then pool size, then keyword name. ``top``
    caps the keywords per period and is applied *after* ranking, for the same
    reason ``leaderboards`` caps its entries after ranking: capping the pool
    first would rank by star count.

    The honesty rules, each one deliberate:

    ``min_gain`` is a per-row floor applied exactly as ``leaderboards`` applies
    it, so a row below it is left out of the gain columns. ``pool`` still counts
    every repo the pool contributed, so "3 repos, +41 total" stays an honest
    description of the group's size.
    A keyword the index knows (any label in ``repo_keywords``, not just the
    twelve predefined ones) but that matched no repo is still emitted, with
    zeros, and ranks after every keyword that moved. It is information: nobody
    crawled that keyword this round.
    ``avg_gain`` divides the total by the number of repos that cleared the floor,
    never by the pool: once ``min_gain > 0`` the floor has already removed rows,
    and dividing the survivors' total by every repo in the group would average
    numbers that no longer describe the repos they came from. ``pool`` stays the
    group's size, so "3 repos, +41 total" still describes the group honestly
    while the average describes what contributed. ``complete`` counts the pool's
    fully covered windows, so a window that is not complete for the whole pool is
    counted rather than dropped or averaged away.
    """
    wanted_periods = list(dict.fromkeys(int(p) for p in periods))
    if not wanted_periods:
        raise ValueError(f"periods must list at least one of {WINDOWS_DAYS}")
    for period in wanted_periods:
        if period not in WINDOWS_DAYS:
            raise ValueError(f"period must be one of {WINDOWS_DAYS}, got {period!r}")
    if top < 1:
        raise ValueError("top must be at least 1")
    if min_gain < 0:
        raise ValueError("min_gain must be non-negative")
    if max_fork_ratio is not None and (
        not math.isfinite(max_fork_ratio) or max_fork_ratio < 0
    ):
        raise ValueError("max_fork_ratio must be a finite non-negative number")
    if active_within_days is not None and active_within_days < 0:
        raise ValueError("active_within_days must be non-negative")

    today = _today(today)
    rows = _trend_pool(
        db,
        today=today,
        min_stars=min_stars,
        include_archived=include_archived,
        include_forks=include_forks,
        license=license,
        max_fork_ratio=max_fork_ratio,
        active_within_days=active_within_days,
    )
    # One membership read answers both questions this ranking has: which
    # keyword groups the candidate pool falls into, and which keywords the
    # index knows at all. The second is what keeps a keyword whose repos are
    # all filtered out visible instead of silently dropping it.
    members = keyword_members
    if members is None:
        members = db.keyword_membership()
    groups: dict[str, list[TrendRow]] = {}
    for row in rows:
        for slug in members.get(row.repo.id) or ():
            groups.setdefault(slug, []).append(row)
    names = set(groups) | {slug for keywords in members.values() for slug in keywords}

    rankings: list[dict] = []
    for period in wanted_periods:
        created_after = today - timedelta(days=period)
        per_keyword: list[dict] = []
        for name in names:
            group_rows = groups.get(name, [])
            # ``most_gained`` is the board's own ordering, so the top mover here
            # is the one the keyword board would show first.
            counted = [
                row
                for row in _sorted_rows(group_rows, "most_gained", period)
                if row.gain(period) >= min_gain
            ]
            pool = len(group_rows)
            total_gain = sum(row.gain(period) for row in counted)
            best = counted[0] if counted else None
            per_keyword.append(
                {
                    "period": period,
                    "keyword": name,
                    # A predefined keyword shows its display name; an arbitrary
                    # label (a discovery ``hint``, say) shows itself.
                    "name": (
                        KEYWORD_BY_SLUG[name].name if name in KEYWORD_BY_SLUG else name
                    ),
                    "pool": pool,
                    "total_gain": total_gain,
                    "avg_gain": (
                        round(total_gain / len(counted), 1) if counted else 0.0
                    ),
                    "rising": sum(1 for row in counted if row.gain(period) >= 1),
                    # The same rule ``new_repos`` applies: a stored creation
                    # date inside the window, never a guessed one.
                    "new_repos": sum(
                        1
                        for row in group_rows
                        if (created := _parse_date(row.repo.created_at)) is not None
                        and created >= created_after
                    ),
                    "complete": sum(
                        1 for row in group_rows if window_is_complete(row, period)
                    ),
                    "best_repo": best.repo.full_name if best is not None else None,
                    "best_gain": best.gain(period) if best is not None else 0,
                }
            )
        per_keyword.sort(
            key=lambda row: (-row["total_gain"], -row["pool"], row["keyword"])
        )
        rankings.extend(per_keyword[:top])
    return rankings


def language_matrix(
    db,
    *,
    periods: Sequence[int] = (1, 7, 30),
    top: int = 1,
    min_stars: int = 50,
    include_archived: bool = False,
    include_forks: bool = False,
    license: str | None = None,
    max_fork_ratio: float | None = None,
    active_within_days: int | None = None,
    min_gain: int = 0,
    today: date | None = None,
) -> list[dict]:
    """Language × window matrix of the top movers, one row per language.

    It pivots ``leaderboards(category="language")`` rather than re-deriving its
    cost rule, so the matrix and the Boards page rank the same mover for the
    same filters by construction. One candidate pool and one bulk window read
    feed every cell; the only added work is the pivot. Each row carries
    ``language``, ``pool`` (how many repos that language contributed), and
    ``cells`` as one ``{"days", "entries"}`` per period in the order asked for.

    ``top`` is applied after ranking, for the same reason ``get_trending``'s
    ``limit`` is: capping the candidate pool first would rank by star count.
    """
    boards = leaderboards(
        db,
        periods=periods,
        category="language",
        top=top,
        min_stars=min_stars,
        include_archived=include_archived,
        include_forks=include_forks,
        license=license,
        max_fork_ratio=max_fork_ratio,
        active_within_days=active_within_days,
        min_gain=min_gain,
        today=today,
    )
    by_language: dict[str, dict[int, dict]] = {}
    for board in boards:
        by_language.setdefault(board["category"], {})[board["period"]] = board
    wanted = list(dict.fromkeys(int(period) for period in periods))
    return [
        {
            "language": name,
            "pool": next(iter(cells.values()))["pool"],
            "cells": [
                {
                    "days": period,
                    "entries": cells[period]["entries"] if period in cells else [],
                }
                for period in wanted
            ],
        }
        for name, cells in by_language.items()
    ]


def compare_window(
    db,
    *,
    window: int = 7,
    top: int = 10,
    min_stars: int = 50,
    include_archived: bool = False,
    include_forks: bool = False,
    language: str | None = None,
    license: str | None = None,
    keyword: str | None = None,
    max_stars: int | None = None,
    max_fork_ratio: float | None = None,
    active_within_days: int | None = None,
    today: date | None = None,
) -> dict[str, list[TrendRow]]:
    """Top gainers beside top decliners for one window, from a single pass.

    Two rankings over one candidate pool and one bulk window read, so the two
    halves of the page cannot disagree about which repos were eligible. No
    ``min_gain`` floor is applied: a decliner's gain is below any floor by
    definition, and filtering it would empty the worse half of the page.
    Returns ``{"gainers": [...], "decliners": [...]}`` in ranking order. Each
    side is additionally restricted to repos that really moved in that
    direction, so the two headings are true: without it the default ranking
    is "sorted by gain", and a repo that lost stars would sit in a list headed
    "gainers".
    """
    if window not in WINDOWS_DAYS:
        raise ValueError(f"window must be one of {WINDOWS_DAYS}, got {window!r}")
    if top < 1:
        raise ValueError("top must be at least 1")
    if max_stars is not None and max_stars < 0:
        raise ValueError("max_stars must be non-negative")

    rows = _trend_pool(
        db,
        today=_today(today),
        min_stars=min_stars,
        include_archived=include_archived,
        include_forks=include_forks,
        language=language,
        license=license,
        keyword=keyword,
        max_stars=max_stars,
        max_fork_ratio=max_fork_ratio,
        active_within_days=active_within_days,
    )
    return {
        "gainers": [
            r for r in _sorted_rows(rows, "most_gained", window) if r.gain(window) > 0
        ][:top],
        "decliners": [
            r for r in _sorted_rows(rows, "decaying", window) if r.gain(window) < 0
        ][:top],
    }


def new_repos(
    db,
    *,
    window: int = 30,
    limit: int = 20,
    min_stars: int = 0,
    language: str | None = None,
    license: str | None = None,
    include_archived: bool = False,
    include_forks: bool = False,
    max_fork_ratio: float | None = None,
    today: date | None = None,
) -> list[Repo]:
    """Repos created inside the window, ranked by their own star count.

    The one view that needs no star history: "what appeared this month" is a
    candidate question, not a trend one, so it costs a single candidate query.
    A repo GitHub never gave a creation date for is left out rather than
    guessed into the window, and ``limit`` caps the answer after sorting.
    """
    if window <= 0:
        raise ValueError("window must be positive")
    if max_fork_ratio is not None and (
        not math.isfinite(max_fork_ratio) or max_fork_ratio < 0
    ):
        raise ValueError("max_fork_ratio must be a finite non-negative number")

    today = _today(today)
    cutoff = today - timedelta(days=window)
    fresh = [
        repo
        for repo in _candidates(
            db,
            min_stars=min_stars,
            include_archived=include_archived,
            include_forks=include_forks,
            language=language,
            license=license,
            max_fork_ratio=max_fork_ratio,
        )
        if (created := _parse_date(repo.created_at)) is not None and created >= cutoff
    ]
    fresh.sort(key=lambda repo: (-repo.stars, repo.full_name))
    return fresh[:limit] if limit is not None else fresh


def discover_hints(
    client,
    db,
    *,
    language: str | None = None,
    period: str = "past_week",
    today: date | None = None,
    source: str = "all",
) -> list[Repo]:
    """Pull discovery hints from OSS Insight and/or GitHub Trending.

    Both sources are third-party hints, never ranked results: OSS Insight has a
    graceful unavailability mode, and GitHub Trending has no stable API so its
    HTML is parsed. Any failure yields an empty contribution rather than an
    exception, so discovery can never break the caller.
    """
    if source not in {"all", "oss", "trending"}:
        raise ValueError(f"Unknown hint source: {source!r}")
    names: list[str] = []
    seen: set[str] = set()

    def collect(values: list[str]) -> None:
        for value in values:
            name = value.strip()
            if "/" in name and name not in seen:
                seen.add(name)
                names.append(name)

    if source in {"all", "oss"}:
        try:
            result: OssInsightResult = client.oss_insight_trends(
                period=period, language=language
            )
            if result and result.available:
                for row in result.rows:
                    if not isinstance(row, dict):
                        continue
                    for key in ("repo_name", "full_name", "name"):
                        value = row.get(key)
                        if isinstance(value, str) and "/" in value:
                            collect([value])
                            break
        except Exception:  # noqa: BLE001 - OSS Insight must never break the caller
            pass

    if source in {"all", "trending"}:
        try:
            trending_period = {
                "past_24_hours": "daily",
                "past_week": "weekly",
                "past_month": "monthly",
                "past_3_months": "monthly",
            }.get(period, "weekly")
            collect(client.github_trending_repos(language, trending_period))
        except Exception:  # noqa: BLE001 - HTML layout may change; stay graceful
            pass

    hints: list[Repo] = []
    for start in range(0, len(names), 100):
        try:
            batch = client.repo_stats(names[start : start + 100])
        except Exception:  # noqa: BLE001 - discovery must never break the caller
            break
        for repo in batch or []:
            db.upsert_repo(repo, keyword="hint")
            hints.append(repo)
    return hints


def star_series(
    db, repo_id: int, *, days: int = 90, today: date | None = None
) -> list[tuple[str, int]]:
    """Cumulative star series for a sparkline (display-only).

    Walks backwards from the repo's current star count, subtracting gains that
    happened after each day, then forwards again.  Gaps are treated as zero
    gain.  Values never go below zero.
    """
    today = _today(today)
    if days <= 0:
        return []

    repo = db.get_repo(repo_id)
    if repo is None:
        return []

    start = today - timedelta(days=days - 1)
    daily = db.get_star_days(repo_id, since=start, until=today)
    if not daily:
        snapshots = db.get_snapshots(repo_id, since=start, until=today)
        if snapshots:
            return [(str(row["day"]), int(row["stars"])) for row in snapshots]
        return [(today.isoformat(), repo.stars)]

    gains = {point.day: point.gained for point in daily}
    value = repo.stars - sum(gains.values())

    series: list[tuple[str, int]] = []
    current = start
    while current <= today:
        value += gains.get(current, 0)
        series.append((current.isoformat(), max(0, value)))
        current += timedelta(days=1)
    return series


# ------------------------------------------------- Phase 19: repo watchlist
# The digest windows are the three short ones: the watchlist is a "what moved
# since I last looked" surface, and 90/365-day windows would report mostly
# gains older than the previous digest.
WATCH_WINDOWS: tuple[int, ...] = (1, 7, 30)


def _digest_gain(
    daily: Sequence[tuple[date, int]],
    snapshots: Sequence[tuple[date, int]],
    since: date,
    today: date,
    created: date | None = None,
) -> tuple[int, bool]:
    """Gain over ``since < day <= today`` plus whether the range is covered.

    The same honesty rules ``_windows_from_rows`` applies, clamped to a
    digest baseline instead of a fixed window start: a daily series that
    reaches both ends of the range is a complete gain, snapshot rows that
    bracket both ends are a complete gain, and anything else is the observed
    change across the days actually stored with ``complete=False`` — never a
    fabricated zero presented as real data. A repo created inside the range
    is exempt, exactly like there: its stored history covers its whole
    lifetime, so there is no earlier data to be missing.
    """
    if since >= today:
        # A digest re-run the same day has no time to report on: zero new
        # gains is the true answer, not missing data, so the window counts
        # as complete rather than flagging the repo stale.
        return 0, True
    created_exempt = created is not None and created >= since
    in_window = [(d, g) for d, g in daily if since < d <= today]
    if in_window:
        complete = (
            (min(d for d, _ in in_window) - since).days <= 2
            and (today - max(d for d, _ in in_window)).days <= 2
        ) or created_exempt
        if complete:
            return sum(g for _, g in in_window), True
    latest = snapshots[-1] if snapshots and snapshots[-1][0] <= today else None
    baseline = next(((d, s) for d, s in reversed(snapshots) if d <= since), None)
    if latest is not None and baseline is not None:
        bracketed = (today - latest[0]).days <= 2 and (since - baseline[0]).days <= 2
        observed = latest[1] - baseline[1]
        return observed, bracketed or created_exempt
    if in_window:
        return sum(g for _, g in in_window), created_exempt
    return 0, created_exempt


def watchlist_digest(
    db,
    *,
    baseline: date | None = None,
    today: date | None = None,
    series_by_id: Mapping[
        int, tuple[Sequence[tuple[date, int]], Sequence[tuple[date, int]]]
    ]
    | None = None,
    created_by_id: Mapping[int, date | None] | None = None,
) -> list[dict]:
    """Per-window star gains for every watched repo, one row per repo.

    The digest question is "what changed since I last looked", so each window
    gain covers ``max(today - window, baseline)`` through today: with a stored
    baseline the 7-day column reports only the *new* gain of the last 7 days,
    and with no baseline it is the ordinary last-7-days gain. The baseline
    itself comes from ``db.watchlist_state()`` unless passed explicitly.

    Data sources and honesty rules are the existing ones, not new ones: the
    same bulk shape ``bulk_trend_windows`` reads (per-day gains plus
    snapshots), the same two-day bracketing ``db.snapshot_gain`` applies, and
    the same incomplete-data rule the whole trend engine follows — a repo
    whose stored data does not cover a window reports the observed change with
    ``complete_<n>`` false and ``stale`` true, never a quiet zero.

    ``series_by_id`` accepts the ``(daily, snapshots)`` pair per repo id, the
    same injection ``keyword_rankings`` offers for its membership map: a test
    or a caller that already holds the series pays nothing twice, and the
    engine's math is pinned without a database. Repos absent from the mapping
    read as stale with a zero gain, which is the honest description of "no
    data", not a lie about the stars.

    ``created_by_id`` carries each repo's creation day so ``_digest_gain`` can
    grant the new-repo exemption ``_windows_from_rows`` grants: a repo whose
    whole lifetime fits inside a window cannot have missing earlier data. The
    digest's threshold is one day looser at the exact boundary — a repo
    created on ``since`` itself qualifies, because the digest window is
    ``(since, today]`` while the trend window starts a day later. It is read
    from the bulk series call when that runs; an injected ``series_by_id`
    pairs with an explicitly passed map.
    """
    today = _today(today)
    if baseline is None:
        stored = db.watchlist_state().get("baseline")
        try:
            baseline = date.fromisoformat(stored) if stored else None
        except ValueError:
            baseline = None

    watched = db.list_watchlist()
    if not watched:
        return []

    series = series_by_id
    if series is None:
        # The bulk read must reach two days past every window's start, because
        # a snapshot that brackets a window may sit just before it (the same
        # two-day tolerance ``db.snapshot_gain`` applies to both ends).
        earliest = min(
            today - timedelta(days=max(WATCH_WINDOWS)), baseline or today
        ) - timedelta(days=2)
        created_dates: dict[int, date | None] = {}
        series = db.bulk_star_series(
            [row["repo_id"] for row in watched],
            since=earliest,
            today=today,
            created_by_id=created_dates,
        )
        created_by_id = created_dates if created_dates else created_by_id

    rows: list[dict] = []
    for entry in watched:
        repo_id = entry["repo_id"]
        daily, snapshots = series.get(repo_id, ((), ()))  # type: ignore[assignment]
        row: dict = {
            "full_name": entry["full_name"],
            "url": entry["url"],
            "language": entry["language"] or "",
            "stars": entry["stars"],
            "note": entry["note"] or "",
            "stale": False,
        }
        repo_created = (created_by_id or {}).get(repo_id)
        for window in WATCH_WINDOWS:
            since = today - timedelta(days=window)
            if baseline is not None and baseline > since:
                since = baseline
            gain, complete = _digest_gain(daily, snapshots, since, today, repo_created)
            row[f"gain_{window}d"] = gain
            row[f"complete_{window}d"] = complete
            row["stale"] = row["stale"] or not complete
        rows.append(row)
    rows.sort(key=lambda row: (-row["gain_7d"], row["full_name"]))
    return rows
