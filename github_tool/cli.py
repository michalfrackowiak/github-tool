"""Command-line interface for GitHub-Tool."""

from __future__ import annotations

import argparse
from dataclasses import replace
from datetime import date, timedelta
import json
from pathlib import Path
import re
import sys
from typing import TYPE_CHECKING, Any, Sequence

if TYPE_CHECKING:  # the crawler is imported lazily to keep CLI startup light
    from .crawler import CrawlOptions

from .config import Settings
from .db import Database
from .export import KEYWORD_COLUMNS, TREND_RATE_FIELDS
from .github import GitHubClient, GitHubError, OfflineError
from .hf import HuggingFaceClient
from .hf_rankings import hf_boards, hf_trends
from .keywords import (
    KEYWORDS,
    PROFILES,
    WINDOW_DAYS,
    WINDOW_LABELS,
    get_keyword,
    write_keyword_map,
)
from .links import generate_links
from .models import Repo, format_signed, utc_today
from .search_history import normalize_search_params, record_best_effort


def _window_days(value: str | int) -> int:
    if isinstance(value, int):
        return value
    raw = str(value).strip().lower()
    if raw.isdigit():
        return int(raw)
    mapping = {
        "today": 1,
        "day": 1,
        "7d": 7,
        "30d": 30,
        "90d": 90,
        "365d": 365,
        "year": 365,
    }
    if raw not in mapping:
        raise ValueError(f"Unknown window: {value!r}")
    return mapping[raw]


def _window_qualifier(window: str | None, today: date | None = None) -> str | None:
    if not window:
        return None
    today = today or utc_today()
    try:
        days = _window_days(window)
    except ValueError:
        return None
    cutoff = today - timedelta(days=days)
    qualifier = "created" if days >= 365 else "pushed"
    return f"{qualifier}:>={cutoff.isoformat()}"


def _settings(args: argparse.Namespace) -> Settings:
    settings = Settings()
    changes: dict[str, Any] = {}
    if getattr(args, "db", None):
        changes["db_path"] = Path(args.db)
    if getattr(args, "offline", False):
        changes["offline"] = True
    return replace(settings, **changes) if changes else settings


def _db(settings: Settings) -> Database:
    db = Database(settings.db_path)
    db.initialize()
    return db


def _client(settings: Settings, db: Database) -> GitHubClient:
    # CLI crawls rotate across the stored accounts exactly like the web worker
    # (multiplied limits, per-account search throttle). Non-crawl CLI paths
    # that never hit the API simply carry tokens they never use.
    tokens = db.list_github_account_tokens()
    return GitHubClient(settings, cache=db, tokens=tokens if tokens else None)


def _clip(value: Any, width: int) -> str:
    text = "" if value is None else str(value)
    text = text.replace("\n", " ")
    return text if len(text) <= width else text[: max(width - 1, 0)] + "…"


def _table(
    headers: list[str], rows: list[list[Any]], widths: list[int] | None = None
) -> str:
    widths = widths or [
        max(len(h), *(len(_clip(r[i], 60)) for r in rows)) if rows else len(h)
        for i, h in enumerate(headers)
    ]
    widths = [min(w, 60) for w in widths]
    lines = [
        "  ".join(_clip(h, widths[i]).ljust(widths[i]) for i, h in enumerate(headers))
    ]
    lines.append("  ".join("-" * widths[i] for i in range(len(headers))))
    for row in rows:
        lines.append(
            "  ".join(
                _clip(row[i], widths[i]).ljust(widths[i]) for i in range(len(headers))
            )
        )
    return "\n".join(lines)


def _velocity_cell(velocity: float | None) -> str:
    """Signed per-day rate, or an em dash when the window is incomplete."""
    return format_signed(velocity, digits=2)


def _trend_export_rows(
    rows: list[Any], window: int = 7, rates: bool = False
) -> list[dict[str, Any]]:
    out = []
    for rank, row in enumerate(rows, start=1):
        exported: dict[str, Any] = {
            "rank": rank,
            "full_name": row.repo.full_name,
            "url": row.repo.url,
            "language": row.repo.language or "",
            "stars": row.repo.stars,
            "forks": row.repo.forks,
            "gain": row.gain(window),
            "fork_ratio": round(row.repo.forks / max(row.repo.stars, 1), 3),
            "relative_growth": (
                ""
                if row.relative_growth_for(window) is None
                else row.relative_growth_for(window)
            ),
            "acceleration": (
                ""
                if row.acceleration_for(window) is None
                else row.acceleration_for(window)
            ),
            "language_percentile": (
                "" if row.language_percentile is None else row.language_percentile
            ),
            "is_new": row.is_new,
            "license": row.repo.license or "",
        }
        if rates:
            for key, days in TREND_RATE_FIELDS:
                velocity = row.velocity_for(days)
                exported[key] = "" if velocity is None else velocity
        out.append(exported)
    return out


# --------------------------------------------------------------------- commands
def cmd_init_db(args: argparse.Namespace) -> int:
    settings = _settings(args)
    db = _db(settings)
    print(f"Database ready: {settings.db_path} ({db.count_repos()} repos)")
    return 0


def cmd_keywords(args: argparse.Namespace) -> int:
    if args.json:
        path = write_keyword_map(args.json)
        print(f"Wrote {path}")
        return 0
    rows = [[k.name, k.topic or "-", "; ".join(k.phrases)] for k in KEYWORDS]
    print(_table(["Keyword", "Topic", "Phrases"], rows, [14, 20, 60]))
    print("\nProfiles:")
    for name, profile in PROFILES.items():
        print(
            f"  {name}: {len(profile.keywords)} keywords × {len(profile.languages)} languages"
        )
    return 0


def cmd_links(args: argparse.Namespace) -> int:
    try:
        views = generate_links(args.keyword, args.language, args.window)
    except KeyError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    for view in views:
        flag = "" if view.available else " (unavailable)"
        print(f"{view.label}{flag}\n  {view.url}")
        if view.note:
            print(f"  note: {view.note}")
    return 0


def cmd_search(args: argparse.Namespace) -> int:
    if args.limit < 1:
        print("error: --limit must be at least 1", file=sys.stderr)
        return 1
    settings = _settings(args)
    db = _db(settings)
    keyword = get_keyword(args.keyword)
    query = args.query or keyword.link_query(args.language)
    qualifier = _window_qualifier(args.window)
    if qualifier:
        query = f"{query} {qualifier}"
    if getattr(args, "in_readme", False) and "in:readme" not in query:
        query = f"{query} in:readme"
    if getattr(args, "include_forks", False) and "fork:" not in query:
        query = f"{query} fork:true"
    search_params = normalize_search_params(
        {
            "keyword": keyword.slug,
            # Local CLI search uses the keyword's display name as its FTS query
            # when no explicit --query is given. An explicit API --query is
            # stored with its window/README/fork qualifiers so web replay does
            # not silently drop the window (it skips that qualifier with `q`).
            "q": (
                (args.query or keyword.name)
                if args.local
                else (query if args.query else None)
            ),
            "window": args.window,
            "source": "local" if args.local else "api",
            # Local CLI search does not apply --language; recording it would
            # make a replay filter out rows the original command displayed.
            "language": []
            if args.local
            else ([args.language] if args.language else []),
            "sort": args.sort,
            "limit": args.limit,
            "in_readme": args.in_readme,
            "forks": args.include_forks,
            "readme_q": (args.query or keyword.name) if args.in_readme else "",
        }
    )
    if args.local:
        rows = db.search_fts(args.query or keyword.name, limit=args.limit)
        record_best_effort(db, search_params, "local", len(rows))
        if not rows:
            print("No local matches. Run a crawl first.")
            return 0
        _print_repos(rows)
        return 0
    try:
        with _client(settings, db) as client:
            per_page = min(max(args.limit, 1), 100)
            collected = []
            page = 1
            while len(collected) < args.limit and page <= 10:
                result = client.search_repositories(
                    query,
                    sort=args.sort,
                    order=args.order,
                    per_page=per_page,
                    page=page,
                )
                collected.extend(result.items)
                if len(result.items) < per_page or len(collected) >= min(
                    result.total_count, 1000
                ):
                    break
                page += 1
                per_page = min(100, args.limit - len(collected))
                if per_page <= 0:
                    break
            collected = collected[: args.limit]
    except GitHubError:
        record_best_effort(db, search_params, "api", 0)
        raise
    record_best_effort(db, search_params, "api", len(collected))
    if args.save:
        for repo in collected:
            db.upsert_repo(repo, keyword=keyword.slug)
    _print_repos(collected)
    print(f"\n{len(collected)} shown · GitHub total {result.total_count:,}")
    if result.rate_limit.remaining is not None:
        print(
            f"search rate limit remaining: {result.rate_limit.remaining}/{result.rate_limit.limit}"
        )
    return 0


def _print_repos(repos: list[Any]) -> None:
    rows = [
        [
            r.full_name,
            r.language or "-",
            f"{r.stars:,}",
            f"{r.forks:,}",
            r.license or "-",
            _clip(r.description, 70),
        ]
        for r in repos
    ]
    print(
        _table(
            ["Repository", "Language", "Stars", "Forks", "License", "Description"],
            rows,
            [42, 14, 10, 9, 14, 60],
        )
    )


def _crawl_options(args: argparse.Namespace) -> CrawlOptions:
    """Build the validated steering for one crawl run.

    Every refusal here is a ``ValueError`` carrying the valid list, so the CLI
    exits 1 with a readable message instead of silently coercing a value.
    """
    from .crawler import CrawlOptions, parse_iso_date
    from .keywords import PROFILES

    profile = PROFILES.get(args.profile)
    floor = (
        args.min_stars
        if args.min_stars is not None
        else (profile.min_stars if profile is not None else 0)
    )
    return CrawlOptions(
        min_stars=floor,
        max_stars=args.max_stars,
        created_after=parse_iso_date(args.created_after),
        pushed_after=parse_iso_date(args.pushed_after),
        license=args.license,
        exclude_archived=args.exclude_archived,
        max_pages_per_slice=args.sample,
        slice_order=args.order_by or CrawlOptions().slice_order,
        in_readme=args.in_readme,
        include_forks=args.include_forks,
    )


def _print_crawl_plan(
    profile: str,
    slices: list,
    *,
    options: CrawlOptions,
    count_calls: int,
    slice_cap: int | None,
    max_slices: int | None = None,
) -> None:
    from .crawler import projected_slices
    from .keywords import PROFILES
    from .planner import DEFAULT_MAX_SLICES

    crawl_profile = PROFILES.get(profile)
    print(
        f"Crawl plan for profile {profile} — no count, search or README request was made"
    )
    print(f"Steering: {options.summary()}")
    print(
        f"Slice cap: {slice_cap if slice_cap is not None else DEFAULT_MAX_SLICES} per query"
    )
    if crawl_profile is not None:
        cap_total = projected_slices(crawl_profile, slice_cap=slice_cap)
        print(
            f"Queries: {len(slices)} composed (one per keyword x language x variant); "
            f"at most {cap_total} if every one of them has to be split"
        )
    print(f"Projected count calls: at most {count_calls} ({len(slices)} at best)")
    if max_slices:
        # The run cuts the executed list, not the plan, so a preview that showed
        # all of them would describe a crawl that will not happen.
        print(
            f"--max-slices {max_slices}: this run would execute the first "
            f"{max_slices} slice(s) and leave the rest pending (resumable)"
        )
    for i, sl in enumerate(slices, start=1):
        print(f"{i:>4}  {sl.query}")


def cmd_crawl(args: argparse.Namespace) -> int:
    from .crawler import Crawler, DryRunClient, projected_count_calls
    from .keywords import PROFILES

    settings = _settings(args)
    options = _crawl_options(args)
    db = _db(settings)

    if args.plan_only or args.dry_run:
        # A preview makes no request at all: the plan is composed from the
        # profile's keyword x language x variant matrix, so --dry-run and
        # --plan-only behave identically with and without --offline.
        crawler = Crawler(settings, db, DryRunClient())
        slices = crawler.plan_profile(
            args.profile,
            options=options,
            dry=True,
            slice_cap=args.slice_cap,
        )
        crawl_profile = PROFILES.get(args.profile)
        count_calls = (
            0 if crawl_profile is None else projected_count_calls(crawl_profile)
        )
        _print_crawl_plan(
            args.profile,
            slices,
            options=options,
            count_calls=count_calls,
            slice_cap=args.slice_cap,
            max_slices=args.max_slices,
        )
        return 0

    with _client(settings, db) as client:
        crawler = Crawler(settings, db, client)
        summary = crawler.run(
            args.profile,
            options=options,
            resume=args.resume,
            fetch_readmes=not args.no_readmes,
            discovery=args.discovery,
            max_slices=args.max_slices,
            max_pages_per_slice=args.sample,
            slice_cap=args.slice_cap,
        )
    print(json.dumps(summary.as_dict(), indent=2))
    return 1 if summary.status == "failed" else 0


def cmd_trends(args: argparse.Namespace) -> int:
    from .trends import get_trending

    if args.feed_url:
        # Pure URL construction: the printed URL must be reachable offline, so
        # no database is opened and no network call is even possible. The
        # vocabulary is owned by feeds.TrendFilters, the same object the web
        # autodiscovery link and the feed's self link go through.
        from .feeds import TrendFilters

        filters = TrendFilters(
            window_key=args.window,
            window=_window_days(args.window),
            sort=args.sort,
            language=args.language,
            min_stars=args.min_stars,
            max_stars=args.max_stars,
            license_name=args.license,
            keyword=args.keyword,
            include_archived=args.include_archived,
            include_forks=args.include_forks,
            max_fork_ratio=args.max_fork_ratio,
            active_within=args.active_within,
            min_gain=args.min_gain,
            limit=args.limit,
            complete_only=args.complete,
        )
        print(filters.feed_url())
        return 0

    settings = _settings(args)
    db = _db(settings)
    window = _window_days(args.window)
    rows = get_trending(
        db,
        window=window,
        sort=args.sort,
        language=args.language,
        min_stars=args.min_stars,
        license=args.license,
        include_archived=args.include_archived,
        include_forks=args.include_forks,
        max_fork_ratio=args.max_fork_ratio,
        active_within_days=args.active_within,
        limit=args.limit,
        keyword=args.keyword,
        min_gain=args.min_gain,
        complete_only=args.complete,
        max_stars=args.max_stars,
    )
    if args.json:
        print(json.dumps(_trend_export_rows(rows, window, rates=args.rates), indent=2))
        return 0
    # The rate columns are fixed 1d/7d/30d reference windows, independent of the
    # window the user ranked by.
    rate_windows = (1, 7, 30) if args.rates else ()
    table_rows = []
    for i, r in enumerate(rows, start=1):
        cells: list[Any] = [
            i,
            r.repo.full_name,
            r.repo.language or "-",
            f"{r.repo.stars:,}",
            # One signed-gain convention, so the decay ranking does not print
            # "+-70" as if a loss were a gain.
            format_signed(r.gain(window)),
            "-"
            if r.relative_growth_for(window) is None
            else f"{r.relative_growth_for(window):.1f}%",
            "-"
            if r.acceleration_for(window) is None
            else f"{r.acceleration_for(window):.2f}",
        ]
        cells.extend(_velocity_cell(r.velocity_for(days)) for days in rate_windows)
        cells.append("new" if r.is_new else "")
        table_rows.append(cells)
    headers = [
        "#",
        "Repository",
        "Language",
        "Stars",
        f"Gain {window}d",
        "Growth",
        "Accel",
    ]
    widths = [4, 42, 14, 10, 12, 9, 7]
    if args.rates:
        headers += ["+/day (1d)", "+/week (7d)", "+/month (30d)"]
        widths += [11, 13, 14]
    headers.append("")
    widths.append(5)
    print(_table(headers, table_rows, widths))
    if not rows:
        print(
            "\nNo rows. Crawl/backfill first: python -m github_tool crawl && python -m github_tool backfill"
        )
    return 0


# Day count -> the key the matrix printer and the page spell it with. Built
# from WINDOW_DAYS so the CLI and the web name the same window the same way; a
# plain day count (``--periods 3``) has no key and keeps its own spelling.
_period_keys: dict[int, str] = {days: key for key, days in WINDOW_DAYS.items()}


def _period_key(days: int) -> str:
    return _period_keys.get(days, str(days))


def _period_label(days: int) -> str:
    """Display label for a ranking window, using the same words as the web UI."""
    key = next((key for key, value in WINDOW_DAYS.items() if value == days), None)
    return WINDOW_LABELS.get(key, f"{days}d") if key else f"{days}d"


def _leaderboard_periods(value: str) -> list[int]:
    """``--periods`` keys as day counts, in the order given, deduplicated.

    Uses ``_window_days`` so the CLI accepts the same spellings as
    ``trends --window`` (``today``, ``7d``, or a plain day count) and rejects
    anything else instead of silently defaulting.
    """
    periods: list[int] = []
    for raw in value.split(","):
        raw = raw.strip()
        if not raw:
            continue
        days = _window_days(raw)
        if days not in periods:
            periods.append(days)
    if not periods:
        raise ValueError(
            f"--periods must list at least one window ({', '.join(WINDOW_DAYS)})"
        )
    return periods


def _keyword_ranking_periods(value: str) -> list[int]:
    """``--periods`` keys as day counts, in the order given, deduplicated.

    The web page parses the same keys strictly and answers a 400; the CLI
    refuses the same way — with the valid list — instead of silently falling
    back to 7d and 30d. ``_leaderboard_periods`` owns the spellings a CLI
    window may take (the five keys, and a bare day count such as ``60``), so a
    key spelling is refused there and this loop refuses the one spelling
    ``_window_days`` accepts but no ranking window supports: ``60``. Without it
    the engine would answer with its own sentence and the valid list would read
    as the engine's tuple instead of the same list every other CLI refusal
    gives.
    """
    try:
        periods = _leaderboard_periods(value)
    except ValueError as exc:
        raise ValueError(f"{exc} Valid windows: {', '.join(WINDOW_DAYS)}.") from exc
    for days in periods:
        if days not in WINDOW_DAYS.values():
            raise ValueError(
                f"Unknown ranking window: {days!r}. "
                f"Valid windows: {', '.join(WINDOW_DAYS)}."
            )
    return periods


def _leaderboard_export_rows(boards: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rows for ``leaderboards --json``, identical to the web export's rows.

    Same keys, same order, same values as ``/export.json?leaderboards=1``, so
    the two cannot drift apart.
    """
    from .trends import window_is_complete

    rows: list[dict[str, Any]] = []
    for board in boards:
        for rank, row in board["entries"]:
            rows.append(
                {
                    "category": board["category"],
                    "period": board["period"],
                    "rank": rank,
                    "full_name": row.repo.full_name,
                    "url": row.repo.url,
                    "language": row.repo.language or "",
                    "stars": row.repo.stars,
                    "gain": row.gain(board["period"]),
                    "complete": window_is_complete(row, board["period"]),
                }
            )
    return rows


def _indent(text: str, prefix: str = "  ") -> str:
    return "\n".join(prefix + line for line in text.splitlines())


def _keyword_ranking_export_rows(
    rankings: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Rows for ``keyword-rankings --json``, identical to the web export's rows.

    Same keys, same order, same values as ``/export.json?view=keywords``, so
    the two cannot drift apart.
    """
    return [{column: row[column] for column in KEYWORD_COLUMNS} for row in rankings]


def _print_keyword_rankings(
    rankings: list[dict[str, Any]], periods: Sequence[int], *, indexed_repos: int = 0
) -> None:
    """One block per period, one table per window, like the page renders.

    ``indexed_repos`` is what the index holds before any filter, so an empty
    answer names the right reason: nothing crawled yet, or nothing that
    survived ``--min-stars`` and the other trend filters. The crawl advice is
    only true for the first one.
    """
    if not rankings:
        if indexed_repos > 0:
            print(
                f"\nNo keyword rankings match these filters. {indexed_repos:,} repos "
                "are indexed, but none passed --min-stars or the other trend "
                "filters — relax them and try again."
            )
            return
        print(
            "\nNo keyword rankings. Crawl/backfill first: "
            "python -m github_tool crawl && python -m github_tool backfill"
        )
        return
    by_period: dict[int, list[dict[str, Any]]] = {}
    for row in rankings:
        by_period.setdefault(row["period"], []).append(row)
    for days in periods:
        rows = by_period.get(days, [])
        print(
            f"\n{_period_label(days)} — {len(rows)} keyword{'' if len(rows) == 1 else 's'}"
        )
        table_rows = []
        for rank, row in enumerate(rows, start=1):
            table_rows.append(
                [
                    rank,
                    row["name"],
                    f"{row['pool']:,}",
                    format_signed(row["total_gain"]),
                    format_signed(row["avg_gain"], digits=1),
                    row["rising"],
                    row["new_repos"],
                    # How many of the pool's windows are complete: a partial
                    # window is counted, never laundered into a plausible number.
                    f"{row['complete']}/{row['pool']}",
                    row["best_repo"] or "-",
                ]
            )
        print(
            _indent(
                _table(
                    [
                        "#",
                        "Keyword",
                        "Repos",
                        "Gain",
                        "Avg",
                        "Rising",
                        "New",
                        "Complete",
                        "Best mover",
                    ],
                    table_rows,
                ),
                "  ",
            )
        )


def _language_matrix_export_rows(matrix: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rows for ``languages --json``, identical to the web export's rows.

    Same keys, same order, same values as
    ``/export.json?view=languages&periods=...&top=...``, so the two cannot drift
    apart.
    """
    from .trends import window_is_complete

    rows: list[dict[str, Any]] = []
    for language in matrix:
        for cell in language["cells"]:
            for rank, row in cell["entries"]:
                rows.append(
                    {
                        "language": language["language"],
                        "window": cell["days"],
                        "rank": rank,
                        "full_name": row.repo.full_name,
                        "url": row.repo.url,
                        "stars": row.repo.stars,
                        "gain": row.gain(cell["days"]),
                        "complete": window_is_complete(row, cell["days"]),
                    }
                )
    return rows


def _print_language_matrix(
    matrix: list[dict[str, Any]], period_keys: Sequence[str], *, indexed_repos: int = 0
) -> None:
    """One table per language, one column per period: the page's matrix.

    ``indexed_repos`` is the unfiltered index size, so the empty answer can
    distinguish "nothing crawled" from "nothing survived the filters" instead
    of recommending a crawl for an index that is already populated.
    """
    from .trends import window_is_complete

    if not matrix:
        if indexed_repos > 0:
            print(
                f"\nNo languages match these filters. {indexed_repos:,} repos "
                "are indexed, but none passed --min-stars or the other trend "
                "filters — relax them and try again."
            )
            return
        print(
            "\nNo languages indexed yet. Crawl/backfill first: "
            "python -m github_tool crawl && python -m github_tool backfill"
        )
        return
    for language in matrix:
        pool = language["pool"]
        print(f"{language['language']} · {pool} repo{'' if pool == 1 else 's'} indexed")
        rows = []
        for rank in range(
            1, max((len(cell["entries"]) for cell in language["cells"]), default=0) + 1
        ):
            cells: list[Any] = [rank]
            for cell, key in zip(language["cells"], period_keys):
                entry = next((e for r, e in cell["entries"] if r == rank), None)
                if entry is None:
                    cells.append("—")
                    continue
                gain = format_signed(entry.gain(cell["days"]))
                if not window_is_complete(entry, cell["days"]):
                    gain += " (partial)"
                cells.append(f"{entry.repo.full_name} {gain}")
            rows.append(cells)
        headers = ["#"] + [_period_label(_window_days(key)) for key in period_keys]
        print(_indent(_table(headers, rows), "  "))
        print()


def _compare_export_rows(
    sides: dict[str, list[Any]], window: int
) -> list[dict[str, Any]]:
    """Rows for ``compare --json``, identical to the web export's rows."""
    from .trends import window_is_complete

    rows: list[dict[str, Any]] = []
    for side in ("gainers", "decliners"):
        for rank, row in enumerate(sides[side], start=1):
            rows.append(
                {
                    "side": side,
                    "window": window,
                    "rank": rank,
                    "full_name": row.repo.full_name,
                    "url": row.repo.url,
                    "language": row.repo.language or "",
                    "stars": row.repo.stars,
                    "gain": row.gain(window),
                    "complete": window_is_complete(row, window),
                }
            )
    return rows


def _print_compare(sides: dict[str, list[Any]], window: int) -> None:
    from .trends import window_is_complete

    period = _period_label(window)
    for side, title in (("gainers", "Gainers"), ("decliners", "Decliners")):
        print(f"{title} — {period}")
        rows = sides[side]
        if not rows:
            print("  No repos moved in this direction.")
            print()
            continue
        table_rows = []
        for rank, row in enumerate(rows, start=1):
            gain = format_signed(row.gain(window))
            if not window_is_complete(row, window):
                gain += " (partial)"
            table_rows.append(
                [
                    rank,
                    row.repo.full_name,
                    row.repo.language or "-",
                    f"{row.repo.stars:,}",
                    gain,
                ]
            )
        print(
            _indent(
                _table(["#", "Repository", "Language", "Stars", "Gain"], table_rows),
                "  ",
            )
        )
        print()


def _new_repos_export_rows(repos: Sequence[Repo]) -> list[dict[str, Any]]:
    """Rows for ``new --json``, identical to the web export's rows."""
    return [
        {
            "rank": rank,
            "full_name": repo.full_name,
            "url": repo.url,
            "language": repo.language or "",
            "stars": repo.stars,
            "forks": repo.forks,
            # The stored stamp is ISO; the page and the file both show the day.
            "created_at": (repo.created_at or "")[:10],
            "license": repo.license or "",
        }
        for rank, repo in enumerate(repos, start=1)
    ]


def cmd_languages(args: argparse.Namespace) -> int:
    from .trends import language_matrix

    settings = _settings(args)
    db = _db(settings)
    periods = _leaderboard_periods(args.periods)
    matrix = language_matrix(
        db,
        periods=periods,
        top=args.top,
        min_stars=args.min_stars,
        license=args.license,
        include_archived=args.include_archived,
        include_forks=args.include_forks,
        max_fork_ratio=args.max_fork_ratio,
        active_within_days=args.active_within,
        min_gain=args.min_gain,
    )
    if args.json:
        print(json.dumps(_language_matrix_export_rows(matrix), indent=2))
        return 0
    # The table's period columns come from the same deduplicated, validated list
    # the engine ranked with. Re-splitting the raw string here would give a
    # repeated window (``--periods 7d,7d``) two header columns and one body
    # column, which `_table` turns into an IndexError instead of an error line.
    _print_language_matrix(
        matrix, [_period_key(p) for p in periods], indexed_repos=db.count_repos()
    )
    return 0


def cmd_compare(args: argparse.Namespace) -> int:
    from .trends import compare_window

    settings = _settings(args)
    db = _db(settings)
    window = _window_days(args.window)
    sides = compare_window(
        db,
        window=window,
        top=args.top,
        min_stars=args.min_stars,
        license=args.license,
        include_archived=args.include_archived,
        include_forks=args.include_forks,
        max_fork_ratio=args.max_fork_ratio,
        active_within_days=args.active_within,
        keyword=args.keyword,
        max_stars=args.max_stars,
    )
    if args.json:
        print(json.dumps(_compare_export_rows(sides, window), indent=2))
        return 0
    _print_compare(sides, window)
    return 0


def cmd_new(args: argparse.Namespace) -> int:
    from .trends import new_repos

    settings = _settings(args)
    db = _db(settings)
    window = _window_days(args.window)
    repos = new_repos(
        db,
        window=window,
        limit=args.limit,
        min_stars=args.min_stars,
        language=args.language,
        license=args.license,
        include_archived=args.include_archived,
        include_forks=args.include_forks,
    )
    if args.json:
        print(json.dumps(_new_repos_export_rows(repos), indent=2))
        return 0
    if not repos:
        print(f"\nNo repos created in the last {window} days match these filters.")
        return 0
    rows = [
        [
            rank,
            repo.full_name,
            repo.language or "-",
            (repo.created_at or "")[:10],
            f"{repo.stars:,}",
            f"{repo.forks:,}",
        ]
        for rank, repo in enumerate(repos, start=1)
    ]
    print(_table(["#", "Repository", "Language", "Created", "Stars", "Forks"], rows))
    return 0


def _print_leaderboards(
    boards: list[dict[str, Any]], *, indexed_repos: int = 0
) -> None:
    """One block per category, one table per period, like the page renders.

    ``indexed_repos`` is what the index holds before any filter, so an empty
    answer can name the right reason: nothing crawled yet, or nothing that
    survived ``--min-stars`` and the other trend filters. The crawl advice is
    only true for the first one.
    """
    from .trends import window_is_complete

    groups: dict[str, list[dict[str, Any]]] = {}
    for board in boards:
        groups.setdefault(board["category"], []).append(board)
    if not groups:
        if indexed_repos > 0:
            print(
                f"\nNo boards match these filters. {indexed_repos:,} repos are "
                "indexed, but none passed --min-stars or the other trend "
                "filters — relax them and try again."
            )
            return
        print(
            "\nNo boards. Crawl/backfill first: "
            "python -m github_tool crawl && python -m github_tool backfill"
        )
        return
    for name, category_boards in groups.items():
        pool = category_boards[0]["pool"]
        print(f"{name} — {pool} repo{'' if pool == 1 else 's'} indexed")
        for board in category_boards:
            print(f"\n  {_period_label(board['period'])}")
            rows = []
            for rank, row in board["entries"]:
                gain = format_signed(row.gain(board["period"]))
                if not window_is_complete(row, board["period"]):
                    gain += " (partial)"
                rows.append(
                    [
                        rank,
                        row.repo.full_name,
                        row.repo.language or "-",
                        f"{row.repo.stars:,}",
                        gain,
                    ]
                )
            if rows:
                print(
                    _indent(
                        _table(["#", "Repository", "Language", "Stars", "Gain"], rows),
                        "  ",
                    )
                )
            else:
                print("  No repos qualify for this period.")


def _indent(text: str, prefix: str = "  ") -> str:
    return "\n".join(prefix + line for line in text.splitlines())


def cmd_leaderboards(args: argparse.Namespace) -> int:
    from .trends import LEADERBOARD_CATEGORY_KEYS, leaderboards

    if args.categories not in LEADERBOARD_CATEGORY_KEYS:
        # Never silently default: a board nobody asked for is a wrong answer.
        raise ValueError(
            f"--categories must be one of {', '.join(LEADERBOARD_CATEGORY_KEYS)}, "
            f"got {args.categories!r}"
        )
    settings = _settings(args)
    db = _db(settings)
    boards = leaderboards(
        db,
        periods=_leaderboard_periods(args.periods),
        category=LEADERBOARD_CATEGORY_KEYS[args.categories],
        top=args.top,
        min_stars=args.min_stars,
        license=args.license,
        include_archived=args.include_archived,
        include_forks=args.include_forks,
        max_fork_ratio=args.max_fork_ratio,
        active_within_days=args.active_within,
        min_gain=args.min_gain,
    )
    if args.json:
        print(json.dumps(_leaderboard_export_rows(boards), indent=2))
        return 0
    _print_leaderboards(boards, indexed_repos=db.count_repos())
    return 0


def cmd_keyword_rankings(args: argparse.Namespace) -> int:
    from .trends import keyword_rankings

    settings = _settings(args)
    db = _db(settings)
    periods = _keyword_ranking_periods(args.periods)
    rankings = keyword_rankings(
        db,
        periods=periods,
        top=args.top,
        min_stars=args.min_stars,
        license=args.license,
        include_archived=args.include_archived,
        include_forks=args.include_forks,
        max_fork_ratio=args.max_fork_ratio,
        active_within_days=args.active_within,
        min_gain=args.min_gain,
    )
    if args.json:
        print(json.dumps(_keyword_ranking_export_rows(rankings), indent=2))
        return 0
    _print_keyword_rankings(rankings, periods, indexed_repos=db.count_repos())
    return 0


def _watch_digest_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rows for ``watch digest --json``, identical to the web export's rows.

    The engine already returns exactly ``WATCHLIST_COLUMNS``' keys, so the
    shaping is a projection: the same rule ``_keyword_ranking_export_rows``
    follows, so the CLI and ``/export.json?view=watchlist`` cannot drift.
    """
    from .export import WATCHLIST_COLUMNS

    return [{column: row[column] for column in WATCHLIST_COLUMNS} for row in rows]


def _print_watch_digest(rows: list[dict[str, Any]]) -> None:
    """The digest table, one row per watched repo, honest data column last."""
    if not rows:
        print(
            "\nNothing watched yet. Watch a repo from the web UI or:\n"
            "  python -m github_tool watch add owner/name"
        )
        return
    table_rows = []
    for row in rows:
        table_rows.append(
            [
                row["full_name"],
                f"{row['stars']:,}",
                row["note"] or "-",
                format_signed(row["gain_1d"]),
                format_signed(row["gain_7d"]),
                format_signed(row["gain_30d"]),
                "stale" if row["stale"] else "complete",
            ]
        )
    print(
        _indent(
            _table(
                ["Repository", "Stars", "Note", "+1d", "+7d", "+30d", "Data"],
                table_rows,
            ),
            "  ",
        )
    )
    stale = [row["full_name"] for row in rows if row["stale"]]
    if stale:
        print(
            f"\nStale data: {len(stale)} repo{'' if len(stale) == 1 else 's'} "
            f"({', '.join(stale)}) lack star history covering every window — "
            "their gains are the observed change across the days stored, "
            "not complete windows. Run `github-tool backfill` / `snapshot`."
        )


def cmd_watch(args: argparse.Namespace) -> int:
    from .trends import watchlist_digest

    settings = _settings(args)
    db = _db(settings)
    action = args.watch_command

    if action == "add":
        target = db.get_repo(args.repo)
        if target is None:
            print(
                f"Repo {args.repo!r} is not in the local index. "
                "Search or crawl for it first."
            )
            return 1
        added = db.add_watch(target.id, note=args.note)
        if added:
            print(f"Watching {target.full_name}.")
        else:
            print(f"Already watching {target.full_name}; note updated.")
        return 0

    if action == "remove":
        target = db.get_repo(args.repo)
        removed = db.remove_watch(target.id if target is not None else args.repo)
        if removed:
            print(f"No longer watching {args.repo}.")
            return 0
        print(f"{args.repo} was not watched.")
        return 1

    if action == "list":
        watched = db.list_watchlist()
        if not watched:
            print(
                "\nNothing watched yet. Watch a repo from the web UI or:\n"
                "  python -m github_tool watch add owner/name"
            )
            return 0
        table_rows = [
            [
                row["full_name"],
                f"{row['stars']:,}",
                row["note"] or "-",
                row["created_at"],
            ]
            for row in watched
        ]
        print(
            _indent(
                _table(["Repository", "Stars", "Note", "Watched since"], table_rows),
                "  ",
            )
        )
        return 0

    # digest
    if args.reset:
        # Re-baseline: forget the stored baseline first, so this digest
        # reports the ordinary full 1/7/30-day windows, then start counting
        # from today for the next one.
        db.set_watchlist_state(baseline=None, last_digest=None)
    rows = watchlist_digest(db)
    if args.json:
        print(json.dumps(_watch_digest_rows(rows), indent=2))
    else:
        state = db.watchlist_state()
        if state["baseline"]:
            print(f"Digest baseline: {state['baseline']}")
        _print_watch_digest(rows)
    db.record_digest(utc_today())
    return 0


def cmd_backfill(args: argparse.Namespace) -> int:
    from .trends import backfill_star_history

    settings = _settings(args)
    db = _db(settings)
    with _client(settings, db) as client:
        stats = backfill_star_history(
            db,
            client,
            repo_ids=args.ids or None,
            weeks_back=args.weeks,
            min_stars=args.min_stars,
            progress=lambda done, total: print(
                f"  backfill {done}/{total}", file=sys.stderr
            ),
        )
    print(json.dumps(stats, indent=2))
    # A backfill updates star history in place, so the view cache's data
    # version may not move for days already stored — clear explicitly, like
    # the crawler does on completion.
    from .viewcache import ViewCache

    cleared = ViewCache(db).clear()
    if cleared:
        print(f"cleared {cleared} cached view(s)", file=sys.stderr)
    return 1 if stats.get("errors") and stats.get("fetched", 0) == 0 else 0


# Command name to repo kind, so the browse commands and the fetch path spell
# "model" once instead of three times each.
HF_KIND_BY_COMMAND: dict[str, str] = {
    "hf-models": "model",
    "hf-datasets": "dataset",
    "hf-spaces": "space",
}


def _hf_client(settings: Settings, db: Database) -> HuggingFaceClient:
    return HuggingFaceClient(settings, cache=db)


def _hf_trend_rows(
    rows: list[Any], counter: str, window: int, rates: bool = False
) -> list[dict[str, Any]]:
    """Flat trend rows for --json, one owner for the CLI and the web export."""
    from .hf_rankings import HF_RATE_FIELDS, HF_WINDOWS

    out: list[dict[str, Any]] = []
    for rank, row in enumerate(rows, start=1):
        entry: dict[str, Any] = {
            "rank": rank,
            "repo_id": row.repo.repo_id,
            "url": row.repo.url,
            "kind": row.repo.kind,
            "author": row.repo.author or "",
            "pipeline_tag": row.repo.pipeline_tag or "",
            "library_name": row.repo.library_name or "",
            "sdk": row.repo.sdk or "",
            "counter": counter,
            "window": window,
            "value": row.value(counter),
            "gain": row.gain(counter, window),
            "complete": row.is_complete(counter, window),
            "velocity": row.velocity_for(counter, window),
            "relative": row.relative_for(counter, window),
            "is_new": row.is_new,
        }
        if rates:
            for name, days in HF_RATE_FIELDS:
                entry[name] = row.velocity_for(counter, days)
            entry["windows"] = list(HF_WINDOWS)
        out.append(entry)
    return out


def _hf_board_rows(boards: list[dict[str, Any]], counter: str) -> list[dict[str, Any]]:
    """Flat board rows, identical to the web export so the two cannot drift."""
    from .hf_rankings import window_label

    out: list[dict[str, Any]] = []
    for board in boards:
        for rank, row in board["entries"]:
            out.append(
                {
                    "category": board["category"],
                    "period": board["period"],
                    "period_label": window_label(board["period"]),
                    "rank": rank,
                    "repo_id": row.repo.repo_id,
                    "url": row.repo.url,
                    "kind": row.repo.kind,
                    "pipeline_tag": row.repo.pipeline_tag or "",
                    "library_name": row.repo.library_name or "",
                    "sdk": row.repo.sdk or "",
                    "counter": counter,
                    "value": row.value(counter),
                    "gain": row.gain(counter, board["period"]),
                    "complete": row.is_complete(counter, board["period"]),
                }
            )
    return out


def cmd_hf_list(args: argparse.Namespace) -> int:
    """hf-models / hf-datasets / hf-spaces.

    Two modes, one command: without `--fetch` it ranks the local index (which
    works offline); with `--fetch` it queries the Hub, stores what it returns,
    and reports how much was new. Keeping them together means a user who asks for
    models does not have to remember a second command name.
    """
    from .hf_rankings import SORTS

    kind = HF_KIND_BY_COMMAND[args.command]
    if args.fetch:
        return _hf_fetch_into_index(args, kind)

    if args.rank_sort not in SORTS:
        raise ValueError(
            f"--rank-sort must be one of {', '.join(SORTS)}, got {args.rank_sort!r}"
        )
    settings = _settings(args)
    db = _db(settings)
    rows = hf_trends(
        db,
        counter=args.counter,
        kind=kind,
        window=_window_days(args.window),
        sort=args.rank_sort,
        pipeline_tag=args.pipeline_tag,
        library_name=args.library,
        sdk=args.sdk,
        min_likes=args.min_likes,
        keyword=args.keyword,
        min_gain=args.min_gain,
        complete_only=args.complete,
        max_value=args.max_value,
        limit=args.limit,
    )
    if args.json:
        print(
            json.dumps(
                _hf_trend_rows(
                    rows, args.counter, _window_days(args.window), rates=args.rates
                ),
                indent=2,
            )
        )
        return 0
    _print_hf_trends(
        rows,
        counter=args.counter,
        window=_window_days(args.window),
        rates=args.rates,
        kind=kind,
    )
    return 0


def _hf_fetch_into_index(args: argparse.Namespace, kind: str) -> int:
    """Query the Hub and store the listing; reports how many were new."""
    from .hf import HuggingFaceClient, validate_kind

    settings = _settings(args)
    db = _db(settings)
    validate_kind(kind)
    with HuggingFaceClient(settings, cache=db) as client:
        page = client.list(
            kind,
            search=args.query or None,
            sort=args.sort,
            direction="-1" if not args.asc else "1",
            limit=args.limit,
            full=args.full,
        )
        stored = sum(1 for repo in page.items if db.upsert_hf_repo(repo))
    print(
        json.dumps(
            {
                "kind": kind,
                "fetched": len(page.items),
                "new": stored,
                "query": args.query or "",
            },
            indent=2,
        )
    )
    return 0


def cmd_hf_fetch_generic(args: argparse.Namespace) -> int:
    from .hf import validate_kind

    validate_kind(args.kind)
    return _hf_fetch_into_index(args, args.kind)


def cmd_hf_links(args: argparse.Namespace) -> int:
    """Link indexed HF repos to their GitHub repository from the card.

    A card that names no GitHub repo is counted as unlinked, never guessed at:
    inventing a match is the failure mode this exists to prevent.
    """
    from .hf import HuggingFaceClient
    from .hf_links import link_indexed_repos

    settings = _settings(args)
    db = _db(settings)
    with HuggingFaceClient(settings, cache=db) as client:
        stats = link_indexed_repos(
            db,
            client,
            repo_ids=args.ids or None,
            kind=args.kind,
            limit=args.limit,
            progress=lambda done, total: print(
                f"  linked {done}/{total}", file=sys.stderr
            ),
        )
    print(json.dumps(stats, indent=2))
    return 0


def _print_hf_trends(
    rows, *, counter: str, window: int, rates: bool = False, kind: str = "model"
) -> None:
    from .hf_rankings import HF_RATE_FIELDS, window_label

    if not rows:
        print(
            f"No Hugging Face {kind}s indexed yet. Run 'github-tool hf-models --fetch' first."
        )
        return
    gain_header = f"Gain {window_label(window)}"
    headers = ["#", "Repo", "Value", gain_header]
    widths = [4, 46, 12, 12]
    if rates:
        headers += [f"+/day ({days}d)" for _name, days in HF_RATE_FIELDS]
        widths += [11, 13, 14]
    headers.append("complete")
    widths.append(10)
    lines = [
        "  ".join(_clip(h, widths[i]).ljust(widths[i]) for i, h in enumerate(headers))
    ]
    lines.append("  ".join("-" * w for w in widths))
    for rank, row in enumerate(rows, start=1):
        cells: list[Any] = [
            rank,
            row.repo.repo_id,
            format_signed(row.value(counter)),
            format_signed(row.gain(counter, window)),
        ]
        if rates:
            for _name, days in HF_RATE_FIELDS:
                cells.append(format_signed(row.velocity_for(counter, days), digits=2))
        cells.append("complete" if row.is_complete(counter, window) else "(partial)")
        lines.append(
            "  ".join(
                _clip(cells[i], widths[i]).ljust(widths[i]) for i in range(len(headers))
            )
        )
    print(chr(10).join(lines))


def cmd_hf_snapshot(args: argparse.Namespace) -> int:
    from .hf_stats import snapshot_hf_counters

    # --kind is the repo kind itself, already constrained by the parser.
    kind = args.kind or None
    settings = _settings(args)
    db = _db(settings)
    with _hf_client(settings, db) as client:
        stats = snapshot_hf_counters(
            db,
            client,
            repo_ids=args.ids or None,
            kind=kind,
            limit=args.limit,
            progress=lambda done, total: print(
                f"  snapshot {done}/{total}", file=sys.stderr
            ),
        )
    print(json.dumps(stats, indent=2))
    # Phase 22.2: hf-daily writes stale the cached HF pages, so they are
    # dropped (the prewarm on the next server request/start rebuilds them).
    from .viewcache import VIEW_HF, ViewCache

    cleared = ViewCache(db).clear(view=VIEW_HF)
    if cleared:
        print(f"Cleared {cleared} cached HF view(s).")
    return 1 if stats.get("errors") and stats.get("fetched", 0) == 0 else 0


def cmd_hf_daily(args: argparse.Namespace) -> int:
    """Phase 23.0.1: the scheduler-friendly daily snapshot.

    The same counters path ``hf-snapshot`` runs — one owner of the write, so
    the daily job and the manual command can never store different rows — with
    a ``--quiet`` mode a cron line or Windows Task Scheduler task can call
    without producing output on success. Re-running the same day is safe:
    ``save_hf_counters`` upserts the same (repo, kind, counter, day) rows, so a
    retried or doubled run overwrites rather than duplicates.
    """
    from .hf_stats import snapshot_hf_counters

    kind = args.kind or None
    settings = _settings(args)
    db = _db(settings)
    quiet = getattr(args, "quiet", False)
    with _hf_client(settings, db) as client:
        stats = snapshot_hf_counters(
            db,
            client,
            repo_ids=args.ids or None,
            kind=kind,
            limit=args.limit,
            progress=None
            if quiet
            else lambda done, total: print(
                f"  snapshot {done}/{total}", file=sys.stderr
            ),
        )
    if not quiet:
        print(json.dumps(stats, indent=2))
    # The hf-daily write stales the cached HF pages exactly like hf-snapshot's
    # does (and the data-version fingerprint catches it either way).
    from .viewcache import VIEW_HF, ViewCache

    cleared = ViewCache(db).clear(view=VIEW_HF)
    if cleared and not quiet:
        print(f"Cleared {cleared} cached HF view(s).")
    # The same exit rule as hf-snapshot: per-repo failures are tolerated and
    # counted, a run that read nothing at all is a failure.
    failed = bool(stats.get("errors")) and stats.get("fetched", 0) == 0
    if failed and quiet:
        # A silent failure is the one thing --quiet may not do: a cron job
        # that only watches stderr would never learn the day was skipped.
        print(json.dumps(stats, indent=2), file=sys.stderr)
    return 1 if failed else 0


def cmd_hf_trends(args: argparse.Namespace) -> int:
    window = _window_days(args.window)
    settings = _settings(args)
    db = _db(settings)
    rows = hf_trends(
        db,
        counter=args.counter,
        kind=args.kind,
        window=window,
        sort=args.sort,
        pipeline_tag=args.pipeline_tag,
        library_name=args.library,
        sdk=args.sdk,
        min_likes=args.min_likes,
        keyword=args.keyword,
        min_gain=args.min_gain,
        complete_only=args.complete,
        max_value=args.max_value,
        limit=args.limit,
    )
    if args.json:
        print(
            json.dumps(
                _hf_trend_rows(rows, args.counter, window, rates=args.rates), indent=2
            )
        )
        return 0
    _print_hf_trends(
        rows,
        counter=args.counter,
        window=window,
        rates=args.rates,
        kind=args.kind or "model",
    )
    return 0


def cmd_hf_boards(args: argparse.Namespace) -> int:
    from .hf_rankings import BOARD_CATEGORY_KEYS

    if args.categories not in BOARD_CATEGORY_KEYS:
        raise ValueError(
            f"--categories must be one of {', '.join(BOARD_CATEGORY_KEYS)}, got {args.categories!r}"
        )
    periods = _hf_periods(args.periods)
    settings = _settings(args)
    db = _db(settings)
    boards = hf_boards(
        db,
        counter=args.counter,
        periods=periods,
        category=BOARD_CATEGORY_KEYS[args.categories],
        top=args.top,
        kind=args.kind,
        pipeline_tag=args.pipeline_tag,
        library_name=args.library,
        sdk=args.sdk,
        min_likes=args.min_likes,
        keyword=args.keyword,
        min_gain=args.min_gain,
    )
    if args.json:
        print(json.dumps(_hf_board_rows(boards, args.counter), indent=2))
        return 0
    _print_hf_boards(boards, counter=args.counter)
    return 0


def _hf_periods(value: str) -> list[int]:
    """--periods spellings as day counts, deduplicated, refusing the unknown.

    Reuses `_window_days` so the HF boards accept exactly the same spellings as
        rends --window and leaderboards --periods (`today`, `7d`, `30d`,
    or a plain day count) instead of a second vocabulary for one concept.
    """
    from .hf_rankings import HF_WINDOWS

    periods: list[int] = []
    for raw in value.split(","):
        raw = raw.strip()
        if not raw:
            continue
        try:
            days = _window_days(raw)
        except ValueError as exc:
            raise ValueError(
                f"{exc} Valid values: {', '.join(WINDOW_DAYS)} (or "
                + ", ".join(str(w) for w in HF_WINDOWS)
                + " days)"
            ) from exc
        if days not in HF_WINDOWS:
            raise ValueError(
                f"Unknown window {raw!r}; valid values: {', '.join(WINDOW_DAYS)} "
                + ("or " + ", ".join(str(w) for w in HF_WINDOWS) + " days")
            )
        if days not in periods:
            periods.append(days)
    if not periods:
        raise ValueError(f"--periods must list at least one of {HF_WINDOWS}")
    return periods


def _print_hf_boards(boards: list[dict[str, Any]], *, counter: str) -> None:
    from .hf_rankings import window_label

    if not boards:
        print(
            "No Hugging Face repos indexed yet. Run 'github-tool hf-models --fetch' first."
        )
        return
    groups: dict[str, list[dict[str, Any]]] = {}
    for board in boards:
        groups.setdefault(board["category"], []).append(board)
    for name in sorted(groups):
        rows = groups[name]
        print(f"{name} — {rows[0].get('pool', 0)} repos indexed")
        for board in rows:
            print(f"  {window_label(board['period'])}")
            if not board["entries"]:
                print("    No repos qualify for this period.")
                continue
            table = _table(
                ["#", "Repo", "Value", "Gain"],
                [
                    [
                        rank,
                        row.repo.repo_id,
                        format_signed(row.value(counter)),
                        format_signed(row.gain(counter, board["period"])),
                    ]
                    for rank, row in board["entries"]
                ],
                widths=[4, 44, 12, 12],
            )
            print(_indent(table, "    "))


def cmd_snapshot(args: argparse.Namespace) -> int:
    from .trends import take_snapshots
    from .viewcache import ViewCache

    settings = _settings(args)
    db = _db(settings)
    with _client(settings, db) as client:
        count = take_snapshots(db, client, repo_ids=args.ids or None)
    # Phase 22.2: new snapshots stale every trend ranking, so the whole view
    # cache is dropped; the next server request/start rewarms it.
    cleared = ViewCache(db).clear()
    if cleared:
        print(f"Cleared {cleared} cached view(s).")
    print(f"Stored {count} snapshots for {utc_today().isoformat()}.")
    return 0


def cmd_cache_clear(args: argparse.Namespace) -> int:
    """Phase 22.2: drop cached web views, all of them or one view class."""
    from .viewcache import CACHE_VIEWS, ViewCache

    if args.all and args.view:
        valid = ", ".join(CACHE_VIEWS)
        print(f"Pass either --all or --view NAME, not both. Valid views: {valid}")
        return 2
    if not args.all and not args.view:
        valid = "\n  ".join(CACHE_VIEWS)
        print("Nothing cleared: pass --all or --view NAME. Valid views:")
        print(f"  {valid}")
        return 2
    if args.view is not None and args.view not in CACHE_VIEWS:
        valid = ", ".join(CACHE_VIEWS)
        print(f"Unknown view {args.view!r}. Valid views: {valid}")
        return 2
    settings = _settings(args)
    db = _db(settings)
    cleared = ViewCache(db).clear(None if args.all else args.view)
    noun = "entrie" if cleared != 1 else "y"
    print(f"Cleared {cleared} cached view {noun}s.")
    return 0


def _llm_complete(settings: Settings):
    import httpx

    def complete(prompt: str) -> str:
        response = httpx.post(
            settings.llm_url or "",
            headers={
                "Authorization": f"Bearer {settings.llm_key}",
                "Content-Type": "application/json",
            },
            json={
                "model": settings.llm_model,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0,
            },
            timeout=120,
        )
        response.raise_for_status()
        payload = response.json()
        return payload["choices"][0]["message"]["content"]

    return complete


def cmd_extract(args: argparse.Namespace) -> int:
    from .extraction import LLMExtractor, extract_for_repo

    settings = _settings(args)
    db = _db(settings)
    repos = db.list_repos(
        language=args.language, min_stars=args.min_stars, limit=args.limit
    )
    llm = None
    if args.use_llm:
        if not (settings.llm_url and settings.llm_key and settings.llm_model):
            print(
                "error: LLM settings are incomplete (GITHUB_TOOL_LLM_URL/KEY/MODEL)",
                file=sys.stderr,
            )
            return 1
        llm = LLMExtractor(_llm_complete(settings))
    client = None
    want_manifests = bool(args.manifests) and not settings.offline
    if (args.fetch_missing or want_manifests) and not settings.offline:
        client = _client(settings, db)
    processed = skipped = commands = hw = 0
    try:
        for repo in repos:
            text = repo.readme_text
            if text is None and client is not None:
                result = client.get_readme(repo.full_name)
                if result.text:
                    import hashlib

                    text = result.text
                    db.update_readme(
                        repo.id,
                        text,
                        result.etag,
                        hashlib.sha256(text.encode()).hexdigest(),
                    )
            if not text:
                skipped += 1
                continue
            manifests: dict[str, str] = {}
            if want_manifests and client is not None:
                try:
                    root_files = client.repo_root_files(repo.full_name)
                except (GitHubError, RuntimeError, ValueError):
                    root_files = []
                wanted = [
                    name
                    for name in root_files
                    if re.fullmatch(r"requirements.*\.txt", name, re.IGNORECASE)
                    or name.lower() in {"pyproject.toml", "dockerfile"}
                ][:12]
                for path in wanted:
                    content = client.get_file(repo.full_name, path)
                    if content:
                        manifests[path] = content
            result = extract_for_repo(
                db,
                repo.id,
                text,
                force=args.force,
                llm=llm,
                manifests=manifests or None,
            )
            if result is None:
                skipped += 1
                continue
            processed += 1
            commands += len(result.commands)
            hw += len(result.hardware)
    finally:
        if client is not None:
            client.close()
    print(
        f"Extracted {processed} repos ({commands} install commands, {hw} hardware rows); skipped {skipped}."
    )
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    from .export import write_export

    settings = _settings(args)
    db = _db(settings)
    columns: Any = None
    if args.trends:
        from .export import TREND_COLUMNS
        from .trends import get_trending

        window = _window_days(args.window)
        rows = _trend_export_rows(
            get_trending(
                db,
                window=window,
                sort=args.sort,
                language=args.language,
                min_stars=args.min_stars,
                limit=args.limit,
                max_stars=args.max_stars,
            ),
            window,
        )
        title = f"Trending {args.language or 'all languages'} · {WINDOW_LABELS.get(args.window, str(window) + 'd')}"
        columns = TREND_COLUMNS
    else:
        rows = db.export_rows(
            language=args.language, min_stars=args.min_stars, limit=args.limit
        )
        title = "Repository index"
    if args.output:
        if args.format in {"md", "markdown"}:
            path = write_export(
                rows, args.output, fmt=args.format, columns=columns, title=title
            )
        else:
            path = write_export(rows, args.output, fmt=args.format, columns=columns)
        print(f"Wrote {len(rows)} rows to {path}")
    else:
        from .export import to_csv, to_markdown

        if args.format == "csv":
            print(to_csv(rows, columns=columns))
        else:
            print(to_markdown(rows, columns=columns, title=title))
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    import os
    import uvicorn

    settings = _settings(args)
    _db(settings)
    os.environ["GITHUB_TOOL_DB"] = str(settings.db_path)
    if settings.offline:
        os.environ["GITHUB_TOOL_OFFLINE"] = "1"
    print(
        f"Serving GitHub-Tool at http://{args.host}:{args.port}"
        + (" (offline)" if settings.offline else "")
    )
    uvicorn.run(
        "github_tool.web.app:app", host=args.host, port=args.port, reload=args.reload
    )
    return 0


def cmd_schedule(args: argparse.Namespace) -> int:
    from .scheduler import render_schedule

    print(render_schedule(args.format, root=args.root, python=args.python))
    return 0


def cmd_hints(args: argparse.Namespace) -> int:
    from .trends import discover_hints

    settings = _settings(args)
    db = _db(settings)
    with _client(settings, db) as client:
        repos = discover_hints(
            client,
            db,
            language=args.language,
            period=args.period,
            source=args.source,
        )
    print(f"Added {len(repos)} hint repositories.")
    for repo in repos[:20]:
        print(f"  {repo.full_name}  {repo.stars:,} stars")
    return 0


def cmd_rate_limit(args: argparse.Namespace) -> int:
    settings = _settings(args)
    with _client(settings, Database(settings.db_path)) as client:
        print(json.dumps(client.rate_limit(), indent=2))
    return 0


# ----------------------------------------------------------------------- parser
def build_parser() -> argparse.ArgumentParser:
    # Sort choices and window keys come from the engine's own tuples, so a new
    # ranking cannot exist in one place and not the other.
    from .crawler import SLICE_ORDERS
    from .trends import SORTS
    from .viewcache import CACHE_VIEWS

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--db", default=argparse.SUPPRESS, help="Path to the SQLite database"
    )
    common.add_argument(
        "--offline",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Never make network calls",
    )

    parser = argparse.ArgumentParser(
        prog="github-tool",
        description="Discover GitHub repos by keyword and recent star growth.",
    )
    parser.add_argument(
        "--db", default=argparse.SUPPRESS, help="Path to the SQLite database"
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Never make network calls",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser(
        "init-db", parents=[common], help="Create/upgrade the local database"
    )
    p.set_defaults(func=cmd_init_db)

    p = sub.add_parser("keywords", parents=[common], help="List the keyword map")
    p.add_argument("--json", help="Write the keyword map JSON here")
    p.set_defaults(func=cmd_keywords)

    p = sub.add_parser(
        "links", parents=[common], help="Generate link-out views (no token needed)"
    )
    p.add_argument("keyword", help="Keyword name or slug")
    p.add_argument("--language", help="Limit links to a GitHub language (e.g. Python)")
    p.add_argument(
        "--window",
        default="30d",
        choices=["today", "7d", "30d", "90d", "365d"],
        help="Time window used in the generated search links",
    )
    p.set_defaults(func=cmd_links)

    p = sub.add_parser("search", parents=[common], help="On-demand GitHub search")
    p.add_argument("keyword", help="Keyword name or slug")
    p.add_argument("--query", help="Override the generated query")
    p.add_argument("--language", help="Limit to a GitHub language (e.g. Python)")
    p.add_argument(
        "--window",
        choices=["today", "7d", "30d", "90d", "365d"],
        help="Restrict to a recent activity window",
    )
    p.add_argument(
        "--sort",
        default="stars",
        choices=["stars", "forks", "updated"],
        help="Sort field",
    )
    p.add_argument(
        "--order", default="desc", choices=["asc", "desc"], help="Sort direction"
    )
    p.add_argument("--limit", type=int, default=30, help="Maximum results to show")
    p.add_argument(
        "--save", action="store_true", help="Store results in the local index"
    )
    p.add_argument(
        "--local",
        action="store_true",
        help="Search the local FTS index instead of the API",
    )
    p.add_argument(
        "--in-readme",
        action="store_true",
        help="Also match keywords inside README text",
    )
    p.add_argument(
        "--include-forks", action="store_true", help="Include forks in API results"
    )
    p.set_defaults(func=cmd_search)

    p = sub.add_parser("crawl", parents=[common], help="Run or resume a crawl profile")
    p.add_argument(
        "--profile",
        default="default",
        choices=sorted(PROFILES),
        help="Crawl profile to run",
    )
    p.add_argument("--resume", help="Resume this run id")
    p.add_argument("--no-readmes", action="store_true", help="Skip README fetching")
    p.add_argument(
        "--discovery",
        default="rest",
        choices=["rest", "graphql"],
        help="Discovery API for repository search",
    )
    p.add_argument(
        "--max-slices", type=int, help="Pause after this many slices (resume later)"
    )
    p.add_argument(
        "--plan-only",
        action="store_true",
        help="Print the composed plan without making any request",
    )
    p.add_argument(
        "--in-readme",
        action="store_true",
        help="Match keywords inside README text while discovering",
    )
    p.add_argument(
        "--include-forks", action="store_true", help="Include forks while discovering"
    )
    p.add_argument(
        "--min-stars",
        type=int,
        help="Minimum stars for discovered repos (default: the profile's floor)",
    )
    p.add_argument(
        "--max-stars",
        type=int,
        help="Ceiling on repo stars; refused when it is below the floor",
    )
    p.add_argument(
        "--created-after", help="Only repos created on or after this date (YYYY-MM-DD)"
    )
    p.add_argument(
        "--pushed-after", help="Only repos pushed to on or after this date (YYYY-MM-DD)"
    )
    p.add_argument(
        "--license",
        help="License key qualifier such as mit or apache-2.0; an unknown key is refused, never ignored",
    )
    p.add_argument(
        "--exclude-archived",
        action="store_true",
        help="Add archived:false to every slice query",
    )
    p.add_argument(
        "--order-by",
        help="Slice result order: "
        + ", ".join(SLICE_ORDERS)
        + " (GraphQL discovery cannot sort and ignores it)",
    )
    p.add_argument(
        "--slice-cap",
        type=int,
        help="Maximum slices the planner may emit per keyword x language x variant query",
    )
    p.add_argument(
        "--sample",
        type=int,
        help="Maximum pages fetched per slice, to sample each slice instead of paging to its end",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the projected plan and count-call total without making any request",
    )
    p.set_defaults(func=cmd_crawl)

    p = sub.add_parser(
        "trends", parents=[common], help="Show trending repos from the local index"
    )
    p.add_argument(
        "--window",
        default="7d",
        choices=["today", "7d", "30d", "90d", "365d"],
        help="Ranking window",
    )
    p.add_argument(
        "--sort", default="most_gained", choices=list(SORTS), help="Ranking strategy"
    )
    p.add_argument("--language", help="Limit to a GitHub language")
    p.add_argument("--min-stars", type=int, default=50, help="Minimum stars")
    p.add_argument(
        "--max-stars",
        type=int,
        help="Ceiling on repo stars; the breakout ranking only considers repos below it",
    )
    p.add_argument("--license", help="Filter by license name")
    p.add_argument(
        "--include-archived", action="store_true", help="Include archived repos"
    )
    p.add_argument("--include-forks", action="store_true", help="Include forks")
    p.add_argument(
        "--max-fork-ratio",
        type=float,
        help="Exclude repos whose forks/stars ratio exceeds this value",
    )
    p.add_argument(
        "--active-within",
        type=int,
        help="Only include repos pushed to within this many days",
    )
    p.add_argument("--keyword", help="Restrict ranking to a keyword slug")
    p.add_argument(
        "--min-gain",
        type=int,
        default=0,
        help="Minimum star gain for the selected window (ignored by decaying and cooling, which rank the opposite direction)",
    )
    p.add_argument("--limit", type=int, default=30, help="Maximum rows to show")
    p.add_argument(
        "--rates",
        action="store_true",
        help="Add stars-per-day columns for the fixed 1d, 7d and 30d windows",
    )
    p.add_argument(
        "--complete",
        action="store_true",
        help="Only show repos whose star history covers the whole selected window",
    )
    p.add_argument("--json", action="store_true", help="Emit JSON instead of a table")
    p.add_argument(
        "--feed-url",
        action="store_true",
        help="Print the /feeds/trends.xml Atom feed URL for these filters and exit "
        "(pure URL construction: no database open, no network)",
    )
    p.set_defaults(func=cmd_trends)

    p = sub.add_parser(
        "leaderboards",
        parents=[common],
        help="Show top-N most-gained repos per category, per period",
    )
    p.add_argument(
        "--periods",
        default="7d",
        help="Comma-separated ranking windows: today, 7d, 30d, 90d, 365d",
    )
    p.add_argument(
        "--categories",
        default="languages",
        help="Board dimension: languages (group by language) or keywords (group by crawled keyword)",
    )
    p.add_argument("--top", type=int, default=10, help="Rows per board")
    p.add_argument("--min-stars", type=int, default=50, help="Minimum stars")
    p.add_argument("--license", help="Filter by license name")
    p.add_argument(
        "--include-archived", action="store_true", help="Include archived repos"
    )
    p.add_argument("--include-forks", action="store_true", help="Include forks")
    p.add_argument(
        "--max-fork-ratio",
        type=float,
        help="Exclude repos whose forks/stars ratio exceeds this value",
    )
    p.add_argument(
        "--active-within",
        type=int,
        help="Only include repos pushed to within this many days",
    )
    p.add_argument(
        "--min-gain", type=int, default=0, help="Minimum star gain for each period"
    )
    p.add_argument("--json", action="store_true", help="Emit JSON instead of tables")
    p.set_defaults(func=cmd_leaderboards)

    p = sub.add_parser(
        "keyword-rankings",
        parents=[common],
        help="Which crawled keyword gained the most, per period",
    )
    p.add_argument(
        "--periods",
        default="7d,30d",
        help="Comma-separated ranking windows: today, 7d, 30d, 90d, 365d",
    )
    p.add_argument("--top", type=int, default=12, help="Keywords per period")
    p.add_argument("--min-stars", type=int, default=50, help="Minimum stars")
    p.add_argument("--license", help="Filter by license name")
    p.add_argument(
        "--include-archived", action="store_true", help="Include archived repos"
    )
    p.add_argument("--include-forks", action="store_true", help="Include forks")
    p.add_argument(
        "--max-fork-ratio",
        type=float,
        help="Exclude repos whose forks/stars ratio exceeds this value",
    )
    p.add_argument(
        "--active-within",
        type=int,
        help="Only include repos pushed to within this many days",
    )
    p.add_argument(
        "--min-gain", type=int, default=0, help="Minimum star gain in each period"
    )
    p.add_argument("--json", action="store_true", help="Emit JSON instead of tables")
    p.set_defaults(func=cmd_keyword_rankings)

    p = sub.add_parser(
        "watch",
        parents=[common],
        help="Watch repos and print star-change digests",
    )
    watch_cmds = p.add_subparsers(
        dest="watch_command",
        required=True,
        help="Watch subcommands: add, remove, list, digest",
    )
    # Each sub-subcommand carries ``common`` too, so ``--db`` keeps working
    # before or after the whole command like every other subcommand's flags.
    p_add = watch_cmds.add_parser(
        "add", parents=[common], help="Watch a repo by full name or id"
    )
    p_add.add_argument("repo", help="Full name (owner/name) or numeric repo id")
    p_add.add_argument("--note", help="Optional note stored with the watch")
    p_remove = watch_cmds.add_parser(
        "remove", parents=[common], help="Stop watching a repo"
    )
    p_remove.add_argument("repo", help="Full name (owner/name) or numeric repo id")
    watch_cmds.add_parser("list", parents=[common], help="List watched repos")
    p_digest = watch_cmds.add_parser(
        "digest",
        parents=[common],
        help="Per-window star gains for every watched repo",
    )
    p_digest.add_argument(
        "--json", action="store_true", help="Emit exactly the /watchlist export rows"
    )
    p_digest.add_argument(
        "--reset",
        action="store_true",
        help="Re-baseline: report the ordinary 1/7/30-day windows this run, then count from today",
    )
    p.set_defaults(func=cmd_watch)

    p = sub.add_parser(
        "languages",
        parents=[common],
        help="Top mover per language, per window (matrix view)",
    )
    p.add_argument(
        "--periods",
        default="today,7d,30d",
        help="Comma-separated ranking windows: today, 7d, 30d, 90d, 365d",
    )
    p.add_argument("--top", type=int, default=1, help="Rows per language and period")
    p.add_argument("--min-stars", type=int, default=50, help="Minimum stars")
    p.add_argument("--license", help="Filter by license name")
    p.add_argument(
        "--include-archived", action="store_true", help="Include archived repos"
    )
    p.add_argument("--include-forks", action="store_true", help="Include forks")
    p.add_argument(
        "--max-fork-ratio",
        type=float,
        help="Exclude repos whose forks/stars ratio exceeds this value",
    )
    p.add_argument(
        "--active-within",
        type=int,
        help="Only include repos pushed to within this many days",
    )
    p.add_argument(
        "--min-gain", type=int, default=0, help="Minimum star gain in each period"
    )
    p.add_argument("--json", action="store_true", help="Emit JSON instead of tables")
    p.set_defaults(func=cmd_languages)

    p = sub.add_parser(
        "compare",
        parents=[common],
        help="Top gainers beside top decliners for one window",
    )
    p.add_argument(
        "--window",
        default="7d",
        choices=["today", "7d", "30d", "90d", "365d"],
        help="Ranking window",
    )
    p.add_argument("--top", type=int, default=10, help="Rows per side")
    p.add_argument("--min-stars", type=int, default=50, help="Minimum stars")
    p.add_argument("--max-stars", type=int, help="Ceiling on repo stars")
    p.add_argument("--license", help="Filter by license name")
    p.add_argument("--keyword", help="Restrict ranking to a keyword slug")
    p.add_argument(
        "--include-archived", action="store_true", help="Include archived repos"
    )
    p.add_argument("--include-forks", action="store_true", help="Include forks")
    p.add_argument(
        "--max-fork-ratio",
        type=float,
        help="Exclude repos whose forks/stars ratio exceeds this value",
    )
    p.add_argument(
        "--active-within",
        type=int,
        help="Only include repos pushed to within this many days",
    )
    p.add_argument("--json", action="store_true", help="Emit JSON instead of tables")
    p.set_defaults(func=cmd_compare)

    p = sub.add_parser(
        "new", parents=[common], help="Repos created inside a window, ranked by stars"
    )
    p.add_argument(
        "--window",
        default="30d",
        choices=["today", "7d", "30d", "90d", "365d"],
        help="How recently the repo was created",
    )
    p.add_argument("--language", help="Limit to a GitHub language")
    p.add_argument("--min-stars", type=int, default=0, help="Minimum stars")
    p.add_argument("--license", help="Filter by license name")
    p.add_argument(
        "--include-archived", action="store_true", help="Include archived repos"
    )
    p.add_argument("--include-forks", action="store_true", help="Include forks")
    p.add_argument("--limit", type=int, default=20, help="Maximum rows to show")
    p.add_argument("--json", action="store_true", help="Emit JSON instead of a table")
    p.set_defaults(func=cmd_new)

    p = sub.add_parser(
        "backfill", parents=[common], help="Backfill star history for indexed repos"
    )
    p.add_argument("ids", nargs="*", help="Repo ids (default: candidates)")
    p.add_argument(
        "--weeks", type=int, default=53, help="Weeks of star history to backfill"
    )
    p.add_argument(
        "--min-stars", type=int, default=50, help="Minimum stars for candidate repos"
    )
    p.set_defaults(func=cmd_backfill)

    # ---- Hugging Face -------------------------------------------------
    from .hf_rankings import (
        BOARD_CATEGORY_KEYS,
        HF_COUNTERS,
        HF_KINDS,
        SORTS as HF_SORTS,
    )

    def _hf_browse_parser(name: str, help_text: str):
        q = sub.add_parser(name, parents=[common], help=help_text)
        q.add_argument(
            "query", nargs="?", help="Free-text search over ids, authors and cards"
        )
        q.add_argument(
            "--sort",
            choices=(
                "downloads",
                "likes",
                "trendingScore",
                "createdAt",
                "lastModified",
            ),
            default="likes",
            help="Live listing order (fetch mode only)",
        )
        q.add_argument(
            "--asc",
            action="store_true",
            help="Ascending instead of descending order (fetch mode only)",
        )
        q.add_argument(
            "--limit", type=int, default=30, help="How many repos to fetch or show"
        )
        q.add_argument(
            "--full",
            action="store_true",
            help="Fetch the full listing body (fetch mode only)",
        )
        q.add_argument(
            "--fetch",
            action="store_true",
            help="Query the HF Hub and store the results (online only)",
        )
        # Ranking over the local index.
        q.add_argument(
            "--counter",
            choices=HF_COUNTERS,
            default="likes",
            help="Which counter to rank by",
        )
        q.add_argument(
            "--window", choices=WINDOW_DAYS, default="7d", help="Growth window"
        )
        q.add_argument(
            "--rank-sort",
            choices=HF_SORTS,
            default="most_gained",
            help="Local ranking order",
        )
        q.add_argument("--pipeline-tag", help="Only this pipeline tag")
        q.add_argument("--library", help="Only this library")
        q.add_argument("--sdk", help="Only this Space SDK")
        q.add_argument(
            "--min-likes", type=int, default=0, help="Minimum current counter value"
        )
        q.add_argument("--keyword", help="Only repos crawled under this keyword slug")
        q.add_argument(
            "--min-gain", type=int, default=0, help="Drop rows below this window gain"
        )
        q.add_argument("--max-value", type=int, help="Ceiling for the breakout ranking")
        q.add_argument(
            "--complete", action="store_true", help="Only fully covered windows"
        )
        q.add_argument(
            "--rates",
            action="store_true",
            help="Add per-day rate columns for the fixed 1d/7d/30d windows",
        )
        q.add_argument(
            "--json", action="store_true", help="Emit JSON instead of a table"
        )
        # One handler for all three: the command name decides the kind.
        q.set_defaults(func=cmd_hf_list)
        return q

    _hf_browse_parser("hf-models", "Browse Hugging Face models")
    _hf_browse_parser("hf-datasets", "Browse Hugging Face datasets")
    _hf_browse_parser("hf-spaces", "Browse Hugging Face spaces")

    p = sub.add_parser(
        "hf-fetch",
        parents=[common],
        help="Query the Hugging Face Hub and store what it returns",
    )
    p.add_argument(
        "--kind",
        choices=tuple(HF_KINDS),
        default="model",
        help="Which repo kind to fetch",
    )
    p.add_argument(
        "query", nargs="?", help="Free-text search over ids, authors and cards"
    )
    p.add_argument(
        "--sort",
        choices=("downloads", "likes", "trendingScore", "createdAt", "lastModified"),
        default="likes",
        help="Listing order",
    )
    p.add_argument("--asc", action="store_true", help="Ascending instead of descending")
    p.add_argument("--limit", type=int, default=30, help="How many repos to fetch")
    p.add_argument("--full", action="store_true", help="Fetch the full listing body")
    p.set_defaults(func=cmd_hf_fetch_generic)

    p = sub.add_parser(
        "hf-snapshot", parents=[common], help="Store today's Hugging Face counters"
    )
    p.add_argument("ids", nargs="*", help="Repo ids (default: the indexed set)")
    p.add_argument("--kind", choices=tuple(HF_KINDS), help="Only snapshot this kind")
    p.add_argument(
        "--limit",
        type=int,
        help="Cap how many repos are read (the anonymous budget is 500/5min)",
    )
    p.set_defaults(func=cmd_hf_snapshot)

    p = sub.add_parser(
        "hf-daily",
        parents=[common],
        help="Store today's HF counters (idempotent daily snapshot job)",
    )
    p.add_argument("ids", nargs="*", help="Repo ids (default: the indexed set)")
    p.add_argument("--kind", choices=tuple(HF_KINDS), help="Only snapshot this kind")
    p.add_argument(
        "--limit",
        type=int,
        help="Cap how many repos are read (the anonymous budget is 500/5min)",
    )
    p.add_argument(
        "--quiet",
        action="store_true",
        help="Print nothing on success; exit code only (for cron / Task Scheduler)",
    )
    p.set_defaults(func=cmd_hf_daily)

    p = sub.add_parser(
        "hf-trends",
        parents=[common],
        help="Rank indexed Hugging Face repos by counter growth",
    )
    p.add_argument(
        "--counter",
        choices=HF_COUNTERS,
        default="likes",
        help="Which counter to rank by",
    )
    p.add_argument("--window", choices=WINDOW_DAYS, default="7d", help="Growth window")
    p.add_argument(
        "--sort", choices=HF_SORTS, default="most_gained", help="Local ranking order"
    )
    p.add_argument("--kind", choices=tuple(HF_KINDS), help="Only this kind")
    p.add_argument("--pipeline-tag", help="Only this pipeline tag")
    p.add_argument("--library", help="Only this library")
    p.add_argument("--sdk", help="Only this Space SDK")
    p.add_argument(
        "--min-likes", type=int, default=0, help="Minimum current counter value"
    )
    p.add_argument("--keyword", help="Only repos crawled under this keyword slug")
    p.add_argument(
        "--min-gain", type=int, default=0, help="Drop rows below this window gain"
    )
    p.add_argument("--max-value", type=int, help="Ceiling for the breakout ranking")
    p.add_argument("--complete", action="store_true", help="Only fully covered windows")
    p.add_argument(
        "--rates",
        action="store_true",
        help="Add per-day rate columns for the fixed 1d/7d/30d windows",
    )
    p.add_argument("--limit", type=int, default=30, help="How many rows to show")
    p.add_argument("--json", action="store_true", help="Emit JSON instead of a table")
    p.set_defaults(func=cmd_hf_trends)

    p = sub.add_parser(
        "hf-boards",
        parents=[common],
        help="Top-N most-gained Hugging Face repos per category, per period",
    )
    p.add_argument(
        "--counter",
        choices=HF_COUNTERS,
        default="likes",
        help="Which counter to rank by",
    )
    p.add_argument(
        "--periods", default="7d", help="Comma-separated windows in days (today is 1)"
    )
    p.add_argument(
        "--categories",
        choices=tuple(BOARD_CATEGORY_KEYS),
        default="pipeline_tags",
        help="How to group the boards",
    )
    p.add_argument("--top", type=int, default=10, help="Rows per board")
    p.add_argument("--kind", choices=tuple(HF_KINDS), help="Only this kind")
    p.add_argument("--pipeline-tag", help="Only this pipeline tag")
    p.add_argument("--library", help="Only this library")
    p.add_argument("--sdk", help="Only this Space SDK")
    p.add_argument(
        "--min-likes", type=int, default=0, help="Minimum current counter value"
    )
    p.add_argument("--keyword", help="Only repos crawled under this keyword slug")
    p.add_argument(
        "--min-gain", type=int, default=0, help="Drop rows below this window gain"
    )
    p.add_argument("--json", action="store_true", help="Emit JSON instead of a table")
    p.set_defaults(func=cmd_hf_boards)

    p = sub.add_parser(
        "hf-links",
        parents=[common],
        help="Link indexed Hugging Face repos to their GitHub repository from the card",
    )
    p.add_argument("ids", nargs="*", help="Repo ids (default: the indexed set)")
    p.add_argument("--kind", choices=tuple(HF_KINDS), help="Only link this kind")
    p.add_argument("--limit", type=int, help="Cap how many cards are read")
    p.set_defaults(func=cmd_hf_links)

    p = sub.add_parser(
        "snapshot", parents=[common], help="Take today's star snapshots via GraphQL"
    )
    p.add_argument("ids", nargs="*", help="Repo ids (default: all indexed repos)")
    p.set_defaults(func=cmd_snapshot)

    p = sub.add_parser(
        "extract",
        parents=[common],
        help="Extract install commands and hardware requirements",
    )
    p.add_argument("--limit", type=int, default=100, help="Maximum repos to process")
    p.add_argument(
        "--min-stars", type=int, default=0, help="Minimum stars for candidate repos"
    )
    p.add_argument("--language", help="Limit to a GitHub language")
    p.add_argument(
        "--force", action="store_true", help="Re-extract even unchanged READMEs"
    )
    p.add_argument(
        "--fetch-missing",
        action="store_true",
        help="Fetch READMEs that are not in the DB",
    )
    p.add_argument(
        "--manifests",
        action="store_true",
        help="Also fetch requirements/pyproject/Dockerfile hints",
    )
    p.add_argument(
        "--use-llm", action="store_true", help="Run the optional LLM extraction pass"
    )
    p.set_defaults(func=cmd_extract)

    p = sub.add_parser("export", parents=[common], help="Export CSV or Markdown")
    p.add_argument(
        "--format",
        default="csv",
        choices=["csv", "md", "markdown"],
        help="Output format",
    )
    p.add_argument("--output", help="Write to this file instead of stdout")
    p.add_argument("--language", help="Limit to a GitHub language")
    p.add_argument("--min-stars", type=int, default=0, help="Minimum stars")
    p.add_argument("--limit", type=int, default=1000, help="Maximum rows to export")
    p.add_argument(
        "--trends",
        action="store_true",
        help="Export the trend ranking instead of the repo index",
    )
    p.add_argument(
        "--window",
        default="7d",
        choices=["today", "7d", "30d", "90d", "365d"],
        help="Ranking window for trend exports",
    )
    p.add_argument(
        "--sort",
        default="most_gained",
        choices=list(SORTS),
        help="Ranking strategy for trend exports",
    )
    p.add_argument(
        "--max-stars", type=int, help="Ceiling on repo stars for trend exports"
    )
    p.set_defaults(func=cmd_export)

    p = sub.add_parser("serve", parents=[common], help="Run the local web UI")
    p.add_argument("--host", default="127.0.0.1", help="Bind address")
    p.add_argument("--port", type=int, default=8000, help="Bind port")
    p.add_argument(
        "--reload",
        action="store_true",
        help="Auto-reload on source changes (development only)",
    )
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser(
        "cache-clear",
        parents=[common],
        help="Drop cached web views (Phase 22 view cache)",
    )
    p.add_argument(
        "--all", action="store_true", help="Clear every cached view (default)"
    )
    p.add_argument(
        "--view",
        metavar="VIEW",
        help="Clear one view class (one of: " + ", ".join(CACHE_VIEWS) + ")",
    )
    p.set_defaults(func=cmd_cache_clear)

    p = sub.add_parser("schedule", parents=[common], help="Print scheduler snippets")
    p.add_argument(
        "--format",
        default="cron",
        choices=["cron", "systemd", "github-actions"],
        help="Snippet format",
    )
    p.add_argument(
        "--root", default=".", help="Installed project path on the target host"
    )
    p.add_argument(
        "--python", default="python", help="Python executable on the target host"
    )
    p.set_defaults(func=cmd_schedule)

    p = sub.add_parser(
        "hints",
        parents=[common],
        help="Discover hint repos from OSS Insight and GitHub Trending",
    )
    p.add_argument("--language", help="Limit Trending to a GitHub language")
    p.add_argument(
        "--period",
        default="past_week",
        choices=("past_24_hours", "past_week", "past_month", "past_3_months"),
        help="Trending period",
    )
    p.add_argument(
        "--source",
        default="all",
        choices=("all", "oss", "trending"),
        help="Hint source",
    )
    p.set_defaults(func=cmd_hints)

    p = sub.add_parser("rate-limit", parents=[common], help="Show GitHub rate limits")
    p.set_defaults(func=cmd_rate_limit)
    return parser


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except AttributeError:
            pass
    parser = build_parser()
    args = parser.parse_args(argv)
    from .logging import configure_logging

    configure_logging()
    try:
        return int(args.func(args))
    except (GitHubError, OfflineError, ValueError, KeyError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
