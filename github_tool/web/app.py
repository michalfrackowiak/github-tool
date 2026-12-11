"""Phase 5: local web UI (FastAPI + Jinja2, no external assets).

Design goals: works offline, server-rendered, and every network call is
explicit. If offline mode is on, routes refuse to touch GitHub.
"""

from __future__ import annotations

import os
import re
from contextlib import contextmanager
from datetime import date, datetime, timezone
import html
from pathlib import Path
import threading
from typing import Any, Iterator, Sequence, TYPE_CHECKING
import uuid
from urllib.parse import quote, urlencode

from fastapi import FastAPI, Form, Request
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup

from ..config import Settings
from ..db import Database, UNSET
from ..export import (
    KEYWORD_COLUMNS,
    REPO_COLUMNS,
    TREND_COLUMNS,
    TREND_RATE_FIELDS,
    VIEW_COMPARE_COLUMNS,
    VIEW_LANGUAGE_COLUMNS,
    VIEW_NEW_REPOS_COLUMNS,
    WATCHLIST_COLUMNS,
    to_csv,
    to_markdown,
)
from ..github import GitHubClient, GitHubError, OfflineError
from .. import feeds
from ..keywords import (
    KEYWORD_BY_SLUG,
    KEYWORDS,
    LANGUAGES,
    WINDOW_DAYS,
    WINDOW_LABELS,
    WINDOWS,
    get_keyword,
    resolve_keyword,
)
from ..trends import LEADERBOARD_CATEGORY_KEYS, window_is_complete
from ..links import generate_links, generate_links_for_term
from ..hf_rankings import (
    APP_BUCKETS,
    APP_CAP_KEYS,
    APP_COUNTERS,
    APP_SCALES,
    APP_TOP_OPTIONS,
    RISING_APP_KIND,
    RISING_APP_WINDOWS,
    BOARD_CATEGORY_KEYS,
    HF_BOARD_TOP_OPTIONS,
    HF_COUNTERS,
    HF_COUNTER_LABELS,
    HF_WINDOWS,
    SORTS,
    bucketize,
    hf_boards,
    hf_index_summary,
    hf_trends,
    parse_app_filters,
    rising_apps,
    valid_counters,
)
from ..hf_stats import hf_counter_series
from ..models import Repo, TrendRow, format_signed, utc_today
from ..search_history import normalize_search_params, record_best_effort
from ..viewcache import (
    CACHE_CONTROL_EXPORTS,
    CACHE_CONTROL_VIEWS,
    VIEW_EXPORTS,
    VIEW_HOME,
    VIEW_HF,
    VIEW_KEYWORDS,
    VIEW_LEADERBOARDS,
    VIEW_TRENDS,
    VIEW_VIEWS,
    ViewCache,
    cached_view_response,
    prewarm_in_background,
)
from .crawl import (
    LICENSE_KEYS,
    SLICE_ORDERS,
    WEB_CRAWL_ALLOWED_PROFILES,
    WEB_CRAWL_MAX_MIN_STARS,
    WEB_CRAWL_MAX_PAGES,
    WEB_CRAWL_MAX_STAR_CEILING,
    WEB_CRAWL_MAX_SLICES,
    CrawlRequest,
    resolve_job_run,
    run_crawl_job,
    utc_now,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from ..feeds import TrendFilters

BASE_DIR = Path(__file__).parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))


def _sparkline_svg(
    series: list[tuple[str, int]], width: int = 280, height: int = 64
) -> Markup:
    if len(series) < 2:
        return Markup('<span class="muted">No star history yet.</span>')
    values = [v for _, v in series]
    lo, hi = min(values), max(values)
    span = max(hi - lo, 1)
    step = width / max(len(values) - 1, 1)
    points = []
    for i, value in enumerate(values):
        x = round(i * step, 1)
        y = round(height - ((value - lo) / span) * (height - 4) - 2, 1)
        points.append(f"{x},{y}")
    first, last = values[0], values[-1]
    delta = last - first
    label = f"{series[0][0]} → {series[-1][0]} · {delta:+,} stars"
    safe_label = html.escape(label, quote=True)
    return Markup(
        f'<svg class="sparkline" viewBox="0 0 {width} {height}" width="{width}" height="{height}" '
        f'role="img" aria-label="{safe_label}">'
        f'<polyline fill="none" stroke="currentColor" stroke-width="2" points="{" ".join(points)}"/></svg>'
        f'<div class="muted">{safe_label}</div>'
    )


templates.env.filters["sparkline"] = _sparkline_svg
templates.env.filters["shortdate"] = lambda value: (value or "")[:10]
templates.env.filters["urlencode"] = lambda value: quote(str(value), safe="")
# One signed-gain convention for the templates, the CLI, and the exports, so a
# loss is never printed as "+-70".
templates.env.filters["signed"] = lambda value, digits=0: format_signed(
    value, digits=digits
)


# Phase 23: rising-application charts. Everything here is server-rendered
# inline SVG — no CDN, no chart library, no JS required for correctness. The
# tiny script in the template only highlights a series on legend hover; with
# JavaScript off, the ranked table with its sparklines is the fallback.

# Cycle of series colors readable on the dark theme; a Space keeps its color
# by rank, so the legend and the chart agree without per-render state. Hues
# alternate so adjacent ranks (which often crowd together in the lower band
# of an absolute chart) never share a color family, and the cycle is long
# enough that top=25/100 does not visibly repeat within one chart.
APP_SERIES_COLORS: tuple[str, ...] = (
    "#4fd1c5",  # teal
    "#f6ad55",  # orange
    "#c084fc",  # purple
    "#60a5fa",  # blue
    "#f472b6",  # pink
    "#a3e635",  # lime
    "#fbbf24",  # amber
    "#34d399",  # emerald
    "#7dd3fc",  # sky
    "#fb923c",  # tangerine
    "#a78bfa",  # violet
    "#f87171",  # red
    "#2dd4bf",  # turquoise
    "#e879f9",  # fuchsia
    "#84cc16",  # grass
    "#facc15",  # yellow
    "#38bdf8",  # cerulean
    "#fb7185",  # rose
    "#818cf8",  # indigo
    "#4ade80",  # green
    "#fdba74",  # peach
    "#67e8f9",  # cyan
    "#d8b4fe",  # lilac
    "#fca5a5",  # salmon
    "#bef264",  # chartreuse
)

# Above this many plotted points the per-point hover circles are dropped and
# each polyline carries a single <title> tooltip instead: 100 series × 365
# days of circles would be a 36k-element DOM for one hover affordance.
APP_CHART_POINT_BUDGET = 1_500


def _app_sparkline_svg(
    series: Sequence[tuple[str, int]],
    *,
    counter: str,
    width: int = 140,
    height: int = 36,
) -> Markup:
    """One row's bucketed history as a tiny inline SVG (the no-JS fallback).

    Same shape as ``_sparkline_svg`` but counter-aware: a Space's history is
    likes or trending score, never stars, so the label cannot say "stars".
    Fewer than two bucket points means no trend is drawable and the cell says
    so rather than drawing a dot.
    """
    label_word = HF_COUNTER_LABELS.get(counter, counter).lower()
    if len(series) < 2:
        return Markup('<span class="muted">—</span>')
    values = [value for _, value in series]
    lo, hi = min(values), max(values)
    span = max(hi - lo, 1)
    step = width / max(len(values) - 1, 1)
    points = []
    for i, value in enumerate(values):
        x = round(i * step, 1)
        y = round(height - ((value - lo) / span) * (height - 4) - 2, 1)
        points.append(f"{x},{y}")
    delta = values[-1] - values[0]
    label = f"{series[0][0]} → {series[-1][0]} · {delta:+,} {label_word}"
    safe_label = html.escape(label, quote=True)
    return Markup(
        f'<svg class="sparkline" viewBox="0 0 {width} {height}" width="{width}" height="{height}" '
        f'role="img" aria-label="{safe_label}">'
        f'<polyline fill="none" stroke="currentColor" stroke-width="2" points="{" ".join(points)}"/></svg>'
        f'<span class="muted app-spark-label">{safe_label}</span>'
    )


templates.env.filters["app_sparkline"] = _app_sparkline_svg


def _apps_chart_svg(
    plotted: Sequence[tuple[str, str, Sequence[tuple[str, float]]]],
    *,
    counter: str,
    scale: str = "absolute",
    width: int = 760,
    height: int = 320,
) -> Markup:
    """The multi-series chart: one polyline per selected Space, inline SVG.

    ``plotted`` carries ``(repo_id, color, bucketed points)`` per series. The
    x domain is the sorted union of every series' bucket labels, so series
    that start on different days still land on the same calendar grid; the y
    scale spans every displayed value, so no series is drawn on a flattered
    private axis. With ``scale='indexed'`` the caller has already re-expressed
    each series in percent of its own baseline (start = 100) — the honest
    escape hatch for an absolute range dominated by the biggest app — and the
    axis is labelled to say so. Hover affordance is native SVG ``<title>``
    tooltips — no JavaScript — and the whole thing is one ``<svg>`` a screen
    reader gets an aria-label for.
    """
    label_word = HF_COUNTER_LABELS.get(counter, counter).lower()
    indexed = scale == "indexed"

    def fmt(value: float) -> str:
        # Indexed values are percentages with decimals; absolute counters are
        # integers. One formatter, honest at both scales.
        if indexed:
            return f"{value:,.1f}" if abs(value) < 100 else f"{value:,.0f}"
        return f"{value:,}"

    usable = [(repo_id, color, list(points)) for repo_id, color, points in plotted]
    usable = [(r, c, p) for r, c, p in usable if len(p) >= 2]
    if not usable:
        return Markup("")
    labels = sorted({label for _r, _c, points in usable for label, _v in points})
    values = [value for _r, _c, points in usable for _label, value in points]
    lo, hi = min(values), max(values)
    if indexed:
        lo = min(lo, 100.0)  # the baseline itself is part of the story
        hi = max(hi, 100.0)
    span = max(hi - lo, 1)
    pad_left, pad_right, pad_top, pad_bottom = 56, 16, 14, 34
    inner_w = width - pad_left - pad_right
    inner_h = height - pad_top - pad_bottom
    x_of = {
        label: pad_left + (i * inner_w / max(len(labels) - 1, 1))
        for i, label in enumerate(labels)
    }

    def y_of(value: float) -> float:
        return round(pad_top + inner_h - ((value - lo) / span) * inner_h, 1)

    def x_str(label: str) -> str:
        return f"{x_of[label]:.1f}"

    total_points = sum(len(points) for _r, _c, points in usable)
    show_points = total_points <= APP_CHART_POINT_BUDGET
    scale_note = ", indexed to start = 100" if indexed else ""
    parts = [
        f'<svg class="apps-chart" viewBox="0 0 {width} {height}" '
        f'width="{width}" height="{height}" role="img" '
        f'aria-label="Rising applications: {html.escape(label_word, quote=True)}'
        f'{scale_note}">',
        # Intermediate gridlines plus the axis extremes: enough grid to read
        # a value off the chart without a JS axis library.
    ]
    for fraction in (0.25, 0.5, 0.75):
        level = lo + span * fraction
        y = y_of(level)
        parts.append(
            f'<line class="chart-grid" x1="{pad_left}" y1="{y:.1f}" '
            f'x2="{width - pad_right}" y2="{y:.1f}"/>'
        )
    parts.extend(
        [
            f'<text class="chart-tick" x="4" y="{y_of(hi) + 4}">{fmt(hi)}</text>',
            f'<text class="chart-tick" x="4" y="{y_of(lo) + 4}">{fmt(lo)}</text>',
            f'<text class="chart-tick" x="{pad_left}" y="{height - 8}">{html.escape(labels[0])}</text>',
            f'<text class="chart-tick" x="{width - pad_right}" y="{height - 8}" '
            f'text-anchor="end">{html.escape(labels[-1])}</text>',
        ]
    )
    for index, (repo_id, color, points) in enumerate(usable):
        coords = " ".join(f"{x_str(label)},{y_of(value)}" for label, value in points)
        safe_id = html.escape(repo_id, quote=True)
        series_class = f"app-series s{index}"
        parts.append(
            f'<polyline class="{series_class}" data-series="{index}" fill="none" '
            f'stroke="{color}" stroke-width="2" points="{coords}" '
            f'"><title>{safe_id}</title></polyline>'
        )
        if show_points:
            for label, value in points:
                parts.append(
                    f'<circle class="app-point" data-series="{index}" '
                    f'cx="{x_str(label)}" cy="{y_of(value)}" r="2.5" '
                    f'fill="{color}"><title>{safe_id} · {html.escape(label)}: '
                    f"{fmt(value)} {label_word}</title></circle>"
                )
    parts.append("</svg>")
    return Markup("".join(parts))


def _parse_iso_timestamp(text: str) -> datetime | None:
    """Best-effort ISO-8601 parse, treating a naive stamp as UTC."""
    raw = text.strip()
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _plural(count: int, unit: str) -> str:
    return f"{count} {unit}{'' if count == 1 else 's'}"


def _relative_time(value: Any) -> str:
    """Age of a stored ISO timestamp: "3 hours ago", "yesterday", else the date."""
    text = str(value or "").strip()
    if not text:
        return ""
    parsed = _parse_iso_timestamp(text)
    if parsed is None:
        return text
    seconds = (datetime.now(timezone.utc) - parsed).total_seconds()
    if seconds < 0:  # clock skew or a future stamp: show the date, not a guess
        return text[:10]
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{_plural(int(seconds // 60), 'minute')} ago"
    if seconds < 86_400:
        return f"{_plural(int(seconds // 3600), 'hour')} ago"
    if seconds < 172_800:
        return "yesterday"
    if seconds < 7 * 86_400:
        return f"{_plural(int(seconds // 86_400), 'day')} ago"
    return text[:10]


templates.env.filters["relativetime"] = _relative_time

# Upper bound for local full-text scans. Bounded so a broad query cannot turn
# into an unbounded fetch; it matches the export row cap.
FTS_SCAN_LIMIT = 5000


@contextmanager
def _client(app: FastAPI) -> Iterator[GitHubClient | None]:
    injected = getattr(app.state, "client", None)
    if injected is not None:
        yield injected
        return
    # Page reads use the settings token only: stored accounts are a crawler
    # concern (multiplied limits), wired in web/crawl.py's run_crawl_job.
    client = GitHubClient(app.state.settings, cache=app.state.db)
    try:
        yield client
    finally:
        client.close()


def _langs(request: Request) -> list[str]:
    return [lang for lang in request.query_params.getlist("language") if lang]


def _int_param(
    request: Request,
    key: str,
    default: int,
    minimum: int = 0,
    maximum: int = 10_000_000,
) -> int:
    raw = request.query_params.get(key, "")
    try:
        value = int(raw) if raw != "" else default
    except ValueError:
        value = default
    return max(minimum, min(value, maximum))


def _readme_query(request: Request, keyword_slug: str) -> str:
    text = request.query_params.get("readme_q", "").strip()
    if not text:
        text = request.query_params.get("q", "").strip()
    if not text:
        try:
            text = get_keyword(keyword_slug).name
        except KeyError:
            text = keyword_slug
    return text


def _readme_match_repos(database, text: str, limit: int) -> list[Repo]:
    """Repos whose README contains every term of ``text`` (local approximation)."""
    terms = [t.lower() for t in re.findall(r"\w+", text) if len(t) > 1]
    if not terms:
        return []
    return [
        repo
        for repo in database.search_fts(text, limit=limit)
        if all(term in (repo.readme_text or "").lower() for term in terms)
    ]


def _readme_matches(database, text: str, limit: int) -> set[int]:
    """Local README-only approximation of GitHub's ``in:readme`` qualifier."""
    return {repo.id for repo in _readme_match_repos(database, text, limit)}


def _visible_repo(
    repo: Repo,
    *,
    min_stars: int = 0,
    license_name: str | None = None,
    include_archived: bool = False,
    include_forks: bool = False,
) -> bool:
    """Client-side half of the /search filters, applied after any listing."""
    if repo.stars < min_stars:
        return False
    if license_name and (repo.license or "").strip().lower() != license_name:
        return False
    if not include_archived and repo.archived:
        return False
    if not include_forks and repo.fork:
        return False
    return True


def _optional_int_param(request: Request, key: str) -> int | None:
    raw = request.query_params.get(key, "")
    try:
        value = int(raw) if raw else None
    except ValueError:
        return None
    return value if value is not None and value >= 0 else None


def _ratio_param(request: Request, key: str = "max_fork_ratio") -> float | None:
    raw = request.query_params.get(key, "")
    try:
        value = float(raw) if raw else None
    except ValueError:
        return None
    return value if value is not None and value >= 0 else None


def _qs(params: dict[str, Any]) -> str:
    return urlencode(
        [
            (k, vv)
            for k, v in params.items()
            for vv in (v if isinstance(v, list) else [v])
            if vv != ""
        ]
    )


def _context(request: Request, **extra: Any) -> dict[str, Any]:
    app = request.app
    return {
        "request": request,
        "keywords": KEYWORDS,
        "languages": LANGUAGES,
        "windows": WINDOWS,
        "window_labels": WINDOW_LABELS,
        "offline": app.state.settings.offline,
        "db_path": str(app.state.settings.db_path),
        "saved": app.state.db.list_saved_searches(),
        "watched": app.state.db.watched_ids(),
        "view_links": VIEW_LINKS,
        "nav": extra.pop("nav", ""),
        **extra,
    }


def _sort_repos(repos: list[Repo], sort: str) -> list[Repo]:
    key = {
        "stars": lambda r: r.stars,
        "forks": lambda r: r.forks,
        "updated": lambda r: r.updated_at or r.pushed_at or "",
    }.get(sort)
    if key is None:
        key = lambda r: r.stars  # noqa: E731
    return sorted(repos, key=key, reverse=True)


def _fts_pool(limit: int) -> int:
    """Candidate pool for a full-text search, wide enough to fill ``limit``.

    Scaling with ``limit`` (instead of always scanning the index) keeps a broad
    query from loading thousands of READMEs just to show one page, and it gives
    the page and its export the same candidate set by construction.
    """
    return min(FTS_SCAN_LIMIT, max(int(limit) * 10, 200))


def _local_search_repos(
    database,
    *,
    query: str,
    langs: list[str],
    in_readme: bool,
    readme_text: str,
    limit: int,
    min_stars: int,
    license_name: str | None,
    include_archived: bool,
    include_forks: bool,
    sort: str,
    keyword: str | None = None,
) -> list[Repo]:
    """Repos a local /search shows, and the ones its export must contain.

    One owner of the local pipeline, so the export button cannot return a
    different set or order than the page above it.
    """
    pool = _fts_pool(limit)
    if query:
        repos = database.repos_by_ids(database.search_fts_ids(query, limit=pool))
        if in_readme:
            keep = _readme_matches(database, readme_text, limit=pool)
            repos = [repo for repo in repos if repo.id in keep]
    elif in_readme:
        repos = _readme_match_repos(database, readme_text, limit=pool)
    else:
        repos = []
        for lang in langs or [None]:
            repos.extend(
                database.list_repos(
                    language=lang,
                    limit=pool,
                    include_archived=include_archived,
                    include_forks=include_forks,
                    keyword=keyword,
                    with_readme=False,
                )
            )
    if langs:
        repos = [repo for repo in repos if repo.language in langs]
    unique: dict[int, Repo] = {}
    for repo in repos:
        unique.setdefault(repo.id, repo)
    visible = [
        repo
        for repo in unique.values()
        if _visible_repo(
            repo,
            min_stars=min_stars,
            license_name=license_name,
            include_archived=include_archived,
            include_forks=include_forks,
        )
    ]
    return _sort_repos(visible, sort)[:limit]


def _local_match_count(
    database,
    *,
    query: str,
    langs: list[str],
    min_stars: int,
    license_name: str | None,
    include_archived: bool,
    include_forks: bool,
    in_readme: bool,
    readme_text: str,
    keyword: str | None = None,
) -> int:
    """How many indexed repos match the active local /search filters.

    Used for the honest "N shown of M indexed matches" wording, so the count is
    independent of the page's ``limit``. Browsing and full-text queries are
    answered in SQL; only the opt-in README filter needs the text, so it walks a
    bounded candidate pool with the same visibility rules the page applies.
    """
    if in_readme:
        if query:
            candidates = database.repos_by_ids(
                database.search_fts_ids(query, limit=FTS_SCAN_LIMIT)
            )
            keep = _readme_matches(database, readme_text, limit=FTS_SCAN_LIMIT)
            candidates = [repo for repo in candidates if repo.id in keep]
        else:
            candidates = _readme_match_repos(
                database, readme_text, limit=FTS_SCAN_LIMIT
            )
        if langs:
            candidates = [repo for repo in candidates if repo.language in langs]
        return len(
            [
                repo
                for repo in candidates
                if _visible_repo(
                    repo,
                    min_stars=min_stars,
                    license_name=license_name,
                    include_archived=include_archived,
                    include_forks=include_forks,
                )
            ]
        )
    if query:
        return database.count_fts_matches(
            query,
            languages=langs,
            min_stars=min_stars,
            license=license_name,
            include_archived=include_archived,
            include_forks=include_forks,
        )
    return sum(
        database.count_repos(
            language=lang,
            min_stars=min_stars,
            include_archived=include_archived,
            include_forks=include_forks,
            keyword=keyword,
        )
        for lang in langs or [None]
    )


def _trend_export_rows(
    rows: list[TrendRow], window: int, rates: bool = False
) -> list[dict[str, Any]]:
    """Rows for the trend exports.

    ``rates`` adds the per-day columns for the fixed 1d/7d/30d reference
    windows, mirroring the rate columns the page shows; an incomplete window
    exports an empty string instead of a guess.
    """
    out: list[dict[str, Any]] = []
    for i, r in enumerate(rows, start=1):
        row: dict[str, Any] = {
            "rank": i,
            "full_name": r.repo.full_name,
            "url": r.repo.url,
            "language": r.repo.language or "",
            "stars": r.repo.stars,
            "forks": r.repo.forks,
            "gain": r.gain(window),
            "fork_ratio": round(r.repo.forks / max(r.repo.stars, 1), 3),
            "relative_growth": (
                ""
                if r.relative_growth_for(window) is None
                else r.relative_growth_for(window)
            ),
            "acceleration": (
                "" if r.acceleration_for(window) is None else r.acceleration_for(window)
            ),
            # The engine ranks the whole pool before ``limit``, so the export
            # reports the same percentile the page shows; an empty string keeps
            # the meaning of "no measured position" rather than a 0.
            "language_percentile": (
                "" if r.language_percentile is None else r.language_percentile
            ),
            "is_new": r.is_new,
            "license": r.repo.license or "",
        }
        if rates:
            for key, days in TREND_RATE_FIELDS:
                velocity = r.velocity_for(days)
                row[key] = "" if velocity is None else velocity
        out.append(row)
    return out


# Leaderboards are ranked by the same ``trends.leaderboards()`` call the page
# renders, so the two cannot drift. The column tuple lives here, next to the
# imports from export.py, which owns only the shared repo/trend column tuples.
LEADERBOARD_COLUMNS = (
    "category",
    "period",
    "rank",
    "full_name",
    "url",
    "language",
    "stars",
    "gain",
    "complete",
)

# The plural form of ``/trends``' window: several boards per page instead of
# one ranking. Keys map to WINDOW_DAYS values exactly like ``/trends`` does.
LEADERBOARD_PERIOD_KEYS: dict[str, int] = dict(WINDOW_DAYS)
LEADERBOARD_TOP_OPTIONS: tuple[int, ...] = (5, 10, 25, 50)

# One-click filter presets above the ``/trends`` toolbar. Every value comes from
# the keyword map, so a chip can never name a keyword or language the form does
# not offer; a preset only fills keyword, language, and window, which the
# existing filters and export URLs already implement.
TREND_PRESETS: tuple[dict[str, str], ...] = (
    {
        "label": "AI · Python · 7d",
        "keyword": "llm",
        "language": "Python",
        "window": "7d",
    },
    {
        "label": "Systems · Rust · 30d",
        "keyword": "db",
        "language": "Rust",
        "window": "30d",
    },
    {
        "label": "Web · TypeScript · 30d",
        "keyword": "api",
        "language": "TypeScript",
        "window": "30d",
    },
    {"label": "All · All · today", "keyword": "", "language": "", "window": "today"},
)

# Window-only shortcuts, so a user can jump between today/this week/this month
# without re-picking the keyword and language they just chose.
WINDOW_SHORTCUTS: tuple[tuple[str, str], ...] = (
    ("today", "Today"),
    ("7d", "This week"),
    ("30d", "This month"),
)


def _split_csv_param(request: Request, key: str) -> list[str]:
    """Query values for ``key``, accepting repeats and comma-separated lists.

    Both spellings mean the same thing (``?periods=7d&periods=30d`` and
    ``?periods=7d,30d``), so the form can use whichever reads better.
    """
    values: list[str] = []
    for raw in request.query_params.getlist(key):
        for part in raw.split(","):
            part = part.strip()
            if part:
                values.append(part)
    return values


def _window_keys(
    request: Request,
    *,
    strict: bool,
    default: Sequence[str] = ("today", "7d", "30d"),
) -> list[str] | None:
    """Valid ``periods`` keys, or ``None`` when one is unknown and strict.

    Shared by the boards and the language matrix so one spelling of "which
    windows" is parsed one way everywhere.
    """
    keys = _split_csv_param(request, "periods")
    if not keys:
        return list(default)
    valid: list[str] = []
    for key in keys:
        if key in LEADERBOARD_PERIOD_KEYS:
            if key not in valid:
                valid.append(key)
        elif strict:
            return None
    return valid or list(default)


def _leaderboard_period_keys(request: Request, *, strict: bool) -> list[str] | None:
    return _window_keys(request, strict=strict)


def _leaderboard_category_keys(request: Request, *, strict: bool) -> list[str] | None:
    """Valid ``categories`` keys, or ``None`` when one is unknown and strict."""
    keys = _split_csv_param(request, "categories")
    if not keys:
        return ["languages"]
    valid: list[str] = []
    for key in keys:
        if key in LEADERBOARD_CATEGORY_KEYS:
            if key not in valid:
                valid.append(key)
        elif strict:
            return None
    return valid or ["languages"]


def _invalid_choice_message(
    *,
    kind: str,
    param: str,
    unknown: Sequence[str],
    valid: Sequence[str],
) -> str:
    """The 400 text for a value the form cannot produce.

    Kept separate from the response so a page and its own export can raise the
    same sentence: a user who pastes a bad URL into the CSV button should read
    the same words as on the page that produced the button.
    """
    return (
        f"Unknown {kind} {param}: "
        f"{', '.join(repr(value) for value in unknown)}. "
        f"Valid values: {', '.join(valid)}."
    )


def _invalid_choice(
    request: Request,
    *,
    kind: str,
    param: str,
    unknown: Sequence[str],
    valid: Sequence[str],
) -> HTMLResponse:
    """400 for a value the form cannot produce.

    The no-silent-coercion rule from ``/trends?window=60d``: a ranking built
    from a window or dimension the form does not show would be a lie, so the
    valid values are listed instead. ``kind`` names the page, so the message
    says "leaderboard period" or "view window" rather than a generic error.
    """
    return templates.TemplateResponse(
        request,
        "error.html",
        _context(
            request,
            message=_invalid_choice_message(
                kind=kind, param=param, unknown=unknown, valid=valid
            ),
        ),
        status_code=400,
    )


def _invalid_leaderboard_param(
    request: Request,
    *,
    param: str,
    unknown: Sequence[str],
    valid: Sequence[str],
) -> HTMLResponse:
    return _invalid_choice(
        request, kind="leaderboard", param=param, unknown=unknown, valid=valid
    )


class InvalidExportParam(ValueError):
    """An export URL carried a value its own page would refuse.

    The Phase 14 view exports parse with the same strict helpers their pages
    use, so an unknown window surfaces as a 400 with the valid list instead of
    a silently coerced ranking. The older trend/board export paths keep their
    documented "never a 500" behaviour, pinned by earlier rounds' tests.
    """


class InvalidTrendParam(ValueError):
    """A /trends or /feeds/trends.xml URL carried a value the form cannot produce.

    Raised by the one parse helper both routes share, so an unknown window,
    sort, or keyword is refused with the page's own sentence wherever it
    arrives — a feed reader must never receive a silently coerced ranking.
    """


def _safe_back(back: str) -> str:
    """A posted back-link only ever redirects within this app.

    An off-site ``back`` value would turn the watch buttons into an open
    redirect, so anything that is not a site-absolute path (or is a
    protocol-relative ``//host`` URL) falls back to the watchlist.
    """
    if back.startswith("/") and not back.startswith("//") and "\\" not in back:
        return back
    return "/watchlist"


def _trend_param_error(request: Request, message: str) -> HTMLResponse:
    """The 400 page for a refused trend param, shared by /trends and the feed."""
    return templates.TemplateResponse(
        request,
        "error.html",
        _context(request, message=message),
        status_code=400,
    )


def parse_trend_filters(request: Request) -> "TrendFilters":
    """Parse the /trends filters: one owner for the page, its feed, and the CLI
    vocabulary in ``feeds.TrendFilters``.

    An unknown window, sort, or keyword raises ``InvalidTrendParam`` with the
    same sentence the page used to print inline — never a silent coercion.
    """
    from ..feeds import TrendFilters
    from ..trends import SORTS as TREND_SORTS

    window_key = request.query_params.get("window", "7d")
    if window_key not in WINDOW_DAYS:
        # Silently coercing an unknown window (e.g. "60d") to 7 days would
        # rank repos by a window the form does not show, so refuse instead.
        raise InvalidTrendParam(
            f"Unknown trend window: {window_key!r}. "
            f"Valid windows: {', '.join(WINDOW_DAYS)}."
        )
    sort = request.query_params.get("sort", "most_gained")
    if sort not in TREND_SORTS:
        # The same rule for the ranking itself: a sort the select does not
        # offer would be answered as "most gained" while the URL claimed
        # otherwise, so list the valid values instead.
        raise InvalidTrendParam(
            _invalid_choice_message(
                kind="trend", param="sort", unknown=[sort], valid=TREND_SORTS
            )
        )
    keyword = request.query_params.get("keyword") or None
    if keyword is not None:
        # The keyword filter narrows ``repo_keywords`` by its stored label
        # (a crawl slug), so a typo — or a display name the select never
        # emits — silently ranks an empty board. ``/search`` already refuses
        # an unknown keyword with the valid list; this filter must answer
        # the same way instead of rendering nothing.
        try:
            keyword = get_keyword(keyword).slug
        except KeyError:
            raise InvalidTrendParam(
                _invalid_choice_message(
                    kind="trend",
                    param="keyword",
                    unknown=[request.query_params.get("keyword") or ""],
                    valid=KEYWORD_BY_SLUG,
                )
            ) from None
    return TrendFilters(
        window_key=window_key,
        window=WINDOW_DAYS[window_key],
        sort=sort,
        language=request.query_params.get("language") or None,
        min_stars=_int_param(request, "min_stars", 50, 0),
        max_stars=_optional_int_param(request, "max_stars"),
        license_name=request.query_params.get("license") or None,
        keyword=keyword,
        include_archived=request.query_params.get("archived") == "1",
        include_forks=request.query_params.get("forks") == "1",
        # Growth per day/week/month are fixed reference windows, so they mean
        # the same thing whatever window the user ranked by.
        rates=request.query_params.get("rates") == "1",
        max_fork_ratio=_ratio_param(request),
        active_within=_optional_int_param(request, "active_within"),
        min_gain=_optional_int_param(request, "min_gain"),
        limit=_int_param(request, "limit", 100, 1, 500),
        # Opt-in, exactly like the rate columns: an incomplete window still
        # shows its observed gain, it just is not a full window's worth.
        complete_only=request.query_params.get("complete") == "1",
    )


def _export_view_error(
    request: Request, *, param: str, unknown: Sequence[str]
) -> InvalidExportParam:
    """The page's own 400 sentence, raised so the export 400s the same way.

    Uses ``_invalid_choice_message`` rather than a second wording so a user who
    sends a bad URL to the CSV button reads exactly what the page said.
    """
    return InvalidExportParam(
        _invalid_choice_message(
            kind="view", param=param, unknown=unknown, valid=WINDOW_DAYS
        )
    )


def _leaderboard_sections(
    database: Database,
    *,
    period_keys: Sequence[str],
    category_keys: Sequence[str],
    top: int,
    filters: dict[str, Any],
) -> list[dict[str, Any]]:
    """Render model for every requested leaderboard section.

    One owner of the ``leaderboards()`` call, so the export cannot rank a
    different set, order, or grouping than the page above it. Each dimension
    makes its own engine call (one candidate pool plus one bulk window read
    each), which is the price of the page and the export sharing exactly one
    ranking path. Categories are ordered by their pool, biggest first, so a
    category the user cannot fill comes last instead of pushing real ones off
    the screen.
    """
    from ..trends import leaderboards, window_is_complete

    periods = [LEADERBOARD_PERIOD_KEYS[key] for key in period_keys]
    sections: list[dict[str, Any]] = []
    for key in ("languages", "keywords"):
        if key not in category_keys:
            continue
        dimension = LEADERBOARD_CATEGORY_KEYS[key]
        boards = leaderboards(
            database,
            periods=periods,
            category=dimension,
            top=top,
            **filters,
        )
        by_category: dict[str, dict[int, dict[str, Any]]] = {}
        for board in boards:
            by_category.setdefault(board["category"], {})[board["period"]] = board
        names = set(by_category)
        # A keyword the index knows about but that matches no repo is still
        # listed, rather than vanishing. The unfiltered counts stay with the
        # section so the empty state can tell "nothing crawled under this
        # keyword" from "your filters excluded every repo that was": the two
        # need different words, and only one of them is a crawl problem.
        indexed: dict[str, int] = {}
        if dimension == "keyword":
            indexed = database.keyword_counts()
            names |= set(indexed)

        def pool_of(name: str) -> int:
            boards_for_name = by_category.get(name)
            if not boards_for_name:
                return 0
            return next(iter(boards_for_name.values()))["pool"]

        def entries_for(name: str, days: int) -> list[dict[str, Any]]:
            board = by_category.get(name, {}).get(days)
            return [
                {
                    "rank": rank,
                    "repo": row.repo,
                    "gain": row.gain(days),
                    "complete": window_is_complete(row, days),
                }
                for rank, row in (board["entries"] if board else [])
            ]

        ordered = [
            {
                "category": name,
                "pool": pool_of(name),
                # How many repos the index holds under this group before the
                # applied filters, so an empty board can say which of the two
                # truths it is. Language boards never merge an unfiltered set,
                # so they carry 0 and always mean "nothing indexed".
                "indexed": indexed.get(name, 0),
                "periods": [
                    {
                        "key": period_key,
                        "label": WINDOW_LABELS[period_key],
                        "days": LEADERBOARD_PERIOD_KEYS[period_key],
                        "entries": entries_for(
                            name, LEADERBOARD_PERIOD_KEYS[period_key]
                        ),
                    }
                    for period_key in period_keys
                ],
            }
            for name in sorted(names, key=lambda n: (-pool_of(n), n))
        ]
        sections.append(
            {
                "key": key,
                "title": "Languages" if dimension == "language" else "Keywords",
                # Language is the grouping dimension for language boards, so it
                # is only a column where it is not already the section title.
                "show_language": dimension == "keyword",
                "boards": ordered,
            }
        )
    return sections


def _leaderboard_export_rows(
    sections: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Export rows for every rendered board, in the page's own order."""
    rows: list[dict[str, Any]] = []
    for section in sections:
        for board in section["boards"]:
            for period in board["periods"]:
                for entry in period["entries"]:
                    repo = entry["repo"]
                    rows.append(
                        {
                            "category": board["category"],
                            "period": period["days"],
                            "rank": entry["rank"],
                            "full_name": repo.full_name,
                            "url": repo.url,
                            "language": repo.language or "",
                            "stars": repo.stars,
                            "gain": entry["gain"],
                            "complete": entry["complete"],
                        }
                    )
    return rows


# The keyword hub ranks the same crawled-keyword membership and the same
# star-gain windows the boards page uses, so /keywords, its export, and the CLI
# cannot answer a different question than /leaderboards?categories=keywords does.


def _keyword_period_keys(request: Request, *, strict: bool) -> list[str] | None:
    """Valid ``periods`` keys for the keyword hub, defaulting to 7d and 30d.

    The one question this hub answers is "which of my keywords is hottest this
    week / this month", so those two windows are the default rather than the
    boards' today/7d/30d. Everything else — comma-separated or repeated
    spellings, and the strict refusal of an unknown key — is ``_window_keys``'s
    own parsing, shared with the boards and the language matrix, so one
    spelling of a window means one thing everywhere.
    """
    return _window_keys(request, strict=strict, default=("7d", "30d"))


def _keyword_filters(request: Request) -> dict[str, Any]:
    """The trend filters the keyword ranking shares, parsed once per caller.

    ``_leaderboard_sections`` owns the boards' engine call; this owns the
    keyword ranking's, so the CSV button cannot rank a different pool than the
    page above it. The values are exactly what ``keyword_rankings`` accepts,
    and an unset ``min_gain`` stays the engine's own default of 0 rather than
    becoming a second opinion about which rows survive.
    """
    return {
        "min_stars": _int_param(request, "min_stars", 50, 0),
        "license": request.query_params.get("license") or None,
        "include_archived": request.query_params.get("archived") == "1",
        "include_forks": request.query_params.get("forks") == "1",
        "max_fork_ratio": _ratio_param(request),
        "active_within_days": _optional_int_param(request, "active_within"),
        "min_gain": _optional_int_param(request, "min_gain") or 0,
    }


def _keyword_sections(
    rows: Sequence[dict[str, Any]], period_keys: Sequence[str]
) -> list[dict[str, Any]]:
    """Display shape for the ranking rows: one section per requested period.

    The rows arrive already ranked, so a section is a label plus the rows in
    the engine's own order and the rank is a row's position inside its period.
    A label the index knows but that is not one of the twelve predefined
    keywords (a discovery ``hint``, say) is still ranked — it just carries no
    slug, because there is no keyword filter for it to link to.
    """
    by_days: dict[int, list[dict[str, Any]]] = {}
    for row in rows:
        by_days.setdefault(row["period"], []).append(row)
    sections: list[dict[str, Any]] = []
    for key in period_keys:
        period_rows = by_days.get(LEADERBOARD_PERIOD_KEYS[key], [])
        sections.append(
            {
                "key": key,
                "label": WINDOW_LABELS[key],
                "days": LEADERBOARD_PERIOD_KEYS[key],
                "rows": [
                    {
                        **row,
                        "rank": rank,
                        "slug": row["keyword"]
                        if row["keyword"] in KEYWORD_BY_SLUG
                        else "",
                    }
                    for rank, row in enumerate(period_rows, start=1)
                ],
            }
        )
    return sections


# A job that will never advance again: the outcome sentence replaces the live
# phase badge for these statuses, so /crawl stops describing progress and starts
# describing the result.
CRAWL_FINISHED_STATUSES = frozenset({"completed", "failed", "paused"})


# The three Phase 14 views, linked from each other so a reader can move between
# the cuts of the index without going back to the top nav. The matrix is the
# entry point, so "Views" in the nav points at it.
VIEW_LINKS: tuple[tuple[str, str, str], ...] = (
    ("languages", "Languages", "/views/languages"),
    ("compare", "Gainers & decliners", "/views/compare"),
    ("new", "New repos", "/views/new"),
)

# Column per period is capped so a wide screen never turns into a horizontal
# scroll of empty cells; the period picker decides which ones.
VIEW_LANGUAGE_MAX_PERIODS = 5
VIEW_TOP_OPTIONS: tuple[int, ...] = (1, 3, 5, 10)
VIEW_COMPARE_TOP_OPTIONS: tuple[int, ...] = (5, 10, 25, 50)
VIEW_NEW_LIMIT_OPTIONS: tuple[int, ...] = (10, 25, 50, 100)


def _view_window_key(request: Request, name: str, default: str) -> str | None:
    """A single valid window key, or ``None`` when it is unknown.

    Shared by the single-window views so "unknown window" is refused the same
    way everywhere instead of being coerced to a window nobody selected.
    """
    key = request.query_params.get(name, default)
    return key if key in WINDOW_DAYS else None


def _crawl_outcome(
    job: dict[str, Any] | None, database: Database
) -> dict[str, Any] | None:
    """What a finished crawl produced, or ``None`` while it is still running.

    The counts come from the job summary the worker persists on finish, and the
    index size is read fresh so the sentence can say where the index stands
    now rather than when the crawl started.
    """
    if not job or job.get("status") not in CRAWL_FINISHED_STATUSES:
        return None
    summary = job.get("summary") or {}
    return {
        "inserted": int(summary.get("repos_inserted") or 0),
        "updated": int(summary.get("repos_updated") or 0),
        "readmes": int(summary.get("readmes_fetched") or 0),
        "index_size": database.count_repos(),
    }


# ---------------------------------------------------------------------------
# Phase 14 view exports. One owner per view, matching the page's own parse so
# the CSV/Markdown/JSON buttons cannot return a different ranking.
# ---------------------------------------------------------------------------


# One owner of the board dimension spellings and their labels, so the page,
# the export, and the 400 message cannot disagree about them.
HF_BOARD_CATEGORY_OPTIONS: dict[str, str] = {
    "pipeline_tags": "Pipeline tag",
    "libraries": "Library",
    "sdks": "SDK",
    "kinds": "Kind",
}


def _hf_view_error(
    request: Request, *, param: str, unknown: Sequence[str]
) -> HTMLResponse:
    """400 for a board dimension the form cannot produce.

    Uses ``_invalid_choice_message`` so a page and its own export raise the same
    sentence, exactly like the three Phase 14 views do.
    """
    return templates.TemplateResponse(
        request,
        "error.html",
        _context(
            request,
            message=_invalid_choice_message(
                kind="HF",
                param=param,
                unknown=unknown,
                valid=HF_BOARD_CATEGORY_OPTIONS if param == "category" else WINDOW_DAYS,
            ),
        ),
        status_code=400,
    )


def _parse_hf_date(value: str | None) -> date | None:
    """Parse a stored HF ISO stamp to a date, or ``None`` when unusable."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).date()
    except ValueError:
        return None


def _hf_counter_param(
    request: Request, *, kind: str | None = None, default: str | None = None
) -> str | None:
    """One valid counter for this kind, or ``None`` when it is unknown.

    ``downloads`` and ``trendingScore`` do not exist for spaces, so the accepted
    set depends on the kind the reader picked: passing the wrong one must be
    refused rather than coerced to a counter that can never move.
    """
    raw = request.query_params.get("counter") or default
    if raw is None:
        # No preference and no default: the first counter this kind actually has.
        return valid_counters(kind or "model")[0]
    if raw not in valid_counters(kind or "model"):
        return None
    return raw


def _export_hf_view(
    request: Request, database: Database
) -> tuple[list[dict[str, Any]], str, tuple[str, ...]]:
    """The three HF exports, parsed strictly like their pages."""
    from ..hf_rankings import window_label

    view = request.query_params.get("view") or "index"
    if view == "index":
        summary = hf_index_summary(database)
        rows = [
            {"kind": kind, "repos": count}
            for kind, count in sorted(summary["counts"].items())
        ]
        return rows, "Hugging Face index", ("kind", "repos")

    if view == "repo":
        repo_id = request.query_params.get("repo_id") or ""
        repo = database.get_hf_repo(repo_id) if repo_id else None
        if repo is None:
            raise InvalidExportParam(f"No Hugging Face repo indexed as {repo_id!r}.")
        today = utc_today()
        rows = []
        for counter, windows in database.hf_windows(
            repo.repo_id, repo.kind, HF_WINDOWS, today
        ).items():
            for days, (gain, complete) in windows.items():
                rows.append(
                    {
                        "repo_id": repo.repo_id,
                        "url": repo.url,
                        "kind": repo.kind,
                        "counter": counter,
                        "window": days,
                        "window_label": window_label(days),
                        "gain": gain,
                        "complete": complete,
                    }
                )
        return (
            rows,
            f"Hugging Face {repo.repo_id}",
            (
                "repo_id",
                "url",
                "kind",
                "counter",
                "window",
                "window_label",
                "gain",
                "complete",
            ),
        )

    if view == "boards":
        keys = _split_csv_param(request, "periods") or ["7d"]
        valid = []
        for key in keys:
            if key not in LEADERBOARD_PERIOD_KEYS:
                raise InvalidExportParam(
                    _invalid_choice_message(
                        kind="view", param="period", unknown=[key], valid=WINDOW_DAYS
                    )
                )
            if key not in valid:
                valid.append(key)
        category = request.query_params.get("categories") or "pipeline_tags"
        if category not in HF_BOARD_CATEGORY_OPTIONS:
            raise InvalidExportParam(
                _invalid_choice_message(
                    kind="HF",
                    param="category",
                    unknown=[category],
                    valid=HF_BOARD_CATEGORY_OPTIONS,
                )
            )
        kind = request.query_params.get("kind") or None
        counter = _hf_counter_param(request, kind=kind, default="likes")
        if counter is None:
            raise InvalidExportParam(
                f"counter {request.query_params.get('counter')!r} is not a counter this kind has."
            )
        boards = hf_boards(
            database,
            counter=counter,
            periods=[LEADERBOARD_PERIOD_KEYS[key] for key in valid],
            category=BOARD_CATEGORY_KEYS[category],
            top=_int_param(request, "top", 10, 1, 50),
            kind=kind,
            pipeline_tag=request.query_params.get("pipeline_tag") or None,
            library_name=request.query_params.get("library") or None,
            sdk=request.query_params.get("sdk") or None,
            min_likes=_int_param(request, "min_likes", 0, 0),
            keyword=request.query_params.get("keyword") or None,
            min_gain=_optional_int_param(request, "min_gain") or 0,
        )
        rows = []
        for board in boards:
            for rank, row in board["entries"]:
                rows.append(
                    {
                        "category": board["category"],
                        "period": board["period"],
                        "period_label": window_label(board["period"]),
                        "rank": rank,
                        "repo_id": row.repo.repo_id,
                        "url": row.repo.url,
                        "kind": row.repo.kind,
                        "counter": counter,
                        "value": row.value(counter),
                        "gain": row.gain(counter, board["period"]),
                        "complete": row.is_complete(counter, board["period"]),
                    }
                )
        return (
            rows,
            "Hugging Face boards",
            (
                "category",
                "period",
                "period_label",
                "rank",
                "repo_id",
                "url",
                "kind",
                "counter",
                "value",
                "gain",
                "complete",
            ),
        )

    # view == "trends"
    window_key = _view_window_key(request, "window", "7d")
    if window_key is None:
        raise InvalidExportParam(
            _invalid_choice_message(
                kind="view",
                param="window",
                unknown=[request.query_params.get("window", "")],
                valid=WINDOW_DAYS,
            )
        )
    window = WINDOW_DAYS[window_key]
    kind = request.query_params.get("kind") or None
    counter = _hf_counter_param(request, kind=kind, default="likes")
    if counter is None:
        raise InvalidExportParam(
            f"counter {request.query_params.get('counter')!r} is not a counter this kind has."
        )
    sort = request.query_params.get("sort") or "most_gained"
    if sort not in SORTS:
        raise InvalidExportParam(f"sort must be one of {SORTS}, got {sort!r}")
    rows_out = hf_trends(
        database,
        counter=counter,
        kind=kind,
        window=window,
        sort=sort,
        pipeline_tag=request.query_params.get("pipeline_tag") or None,
        library_name=request.query_params.get("library") or None,
        sdk=request.query_params.get("sdk") or None,
        min_likes=_int_param(request, "min_likes", 0, 0),
        keyword=request.query_params.get("keyword") or None,
        min_gain=_optional_int_param(request, "min_gain") or 0,
        complete_only=request.query_params.get("complete") == "1",
        max_value=_optional_int_param(request, "max_value"),
        limit=_int_param(request, "limit", 1000, 1, 5000),
    )
    rows = []
    for rank, row in enumerate(rows_out, start=1):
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
        rows.append(entry)
    return (
        rows,
        f"Hugging Face trending {window_key}",
        (
            "rank",
            "repo_id",
            "url",
            "kind",
            "author",
            "pipeline_tag",
            "library_name",
            "sdk",
            "counter",
            "window",
            "value",
            "gain",
            "complete",
            "velocity",
            "relative",
            "is_new",
        ),
    )


def _export_languages_view(
    request: Request, database: Database
) -> tuple[list[dict[str, Any]], str]:
    from ..trends import language_matrix

    # Strict, exactly like /views/languages: an unrecognised window in an export
    # URL must fail loudly rather than silently rank a window nobody asked for.
    period_keys = _window_keys(request, strict=True)
    if period_keys is None:
        raise _export_view_error(
            request,
            param="period",
            unknown=[
                key
                for key in _split_csv_param(request, "periods")
                if key not in LEADERBOARD_PERIOD_KEYS
            ],
        )
    matrix = language_matrix(
        database,
        periods=[LEADERBOARD_PERIOD_KEYS[key] for key in period_keys],
        top=_int_param(request, "top", 1, 1, 50),
        min_stars=_int_param(request, "min_stars", 50, 0),
        license=request.query_params.get("license") or None,
        include_archived=request.query_params.get("archived") == "1",
        include_forks=request.query_params.get("forks") == "1",
        max_fork_ratio=_ratio_param(request),
        active_within_days=_optional_int_param(request, "active_within"),
        min_gain=_optional_int_param(request, "min_gain") or 0,
    )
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
    return rows, "Language matrix"


def _export_compare_view(
    request: Request, database: Database
) -> tuple[list[dict[str, Any]], str]:
    from ..trends import compare_window

    window_key = _view_window_key(request, "window", "7d")
    if window_key is None:
        raise _export_view_error(
            request, param="window", unknown=[request.query_params.get("window", "")]
        )
    window = WINDOW_DAYS[window_key]
    sides = compare_window(
        database,
        window=window,
        top=_int_param(request, "top", 10, 1, 50),
        min_stars=_int_param(request, "min_stars", 50, 0),
        license=request.query_params.get("license") or None,
        keyword=request.query_params.get("keyword") or None,
        include_archived=request.query_params.get("archived") == "1",
        include_forks=request.query_params.get("forks") == "1",
        max_stars=_optional_int_param(request, "max_stars"),
        max_fork_ratio=_ratio_param(request),
        active_within_days=_optional_int_param(request, "active_within"),
    )
    rows: list[dict[str, Any]] = []
    for side, entries in sides.items():
        for rank, row in enumerate(entries, start=1):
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
    return rows, "Gainers and decliners"


def _export_new_repos_view(
    request: Request, database: Database
) -> tuple[list[dict[str, Any]], str]:
    from ..trends import new_repos

    window_key = _view_window_key(request, "window", "30d")
    if window_key is None:
        raise _export_view_error(
            request, param="window", unknown=[request.query_params.get("window", "")]
        )
    window = WINDOW_DAYS[window_key]
    repos = new_repos(
        database,
        window=window,
        limit=_int_param(request, "limit", 25, 1, 100),
        min_stars=_int_param(request, "min_stars", 0, 0),
        language=request.query_params.get("language") or None,
        license=request.query_params.get("license") or None,
        include_archived=request.query_params.get("archived") == "1",
        include_forks=request.query_params.get("forks") == "1",
    )
    rows = [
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
    return rows, "New repos"


def _export_keywords_view(
    request: Request, database: Database
) -> tuple[list[dict[str, Any]], str]:
    """The keyword hub's own rows: the same parse, the same call, the same order.

    The page and this function parse through the same ``_keyword_period_keys``
    and ``_keyword_filters`` helpers and each call ``keyword_rankings`` once,
    so the file can only hold the page's rows. An unknown period refuses with
    the page's own sentence rather than coercing to 7d/30d, exactly like the
    other Phase 14 view exports.
    """
    from ..trends import keyword_rankings

    period_keys = _keyword_period_keys(request, strict=True)
    if period_keys is None:
        raise _export_view_error(
            request,
            param="period",
            unknown=[
                key
                for key in _split_csv_param(request, "periods")
                if key not in LEADERBOARD_PERIOD_KEYS
            ],
        )
    rows = keyword_rankings(
        database,
        periods=[LEADERBOARD_PERIOD_KEYS[key] for key in period_keys],
        top=_int_param(request, "top", 12, 1, 50),
        **_keyword_filters(request),
    )
    return rows, "Keyword rankings"


def _export_watchlist_view(
    request: Request, database: Database
) -> tuple[list[dict[str, Any]], str]:
    """The watchlist's own rows: the same call, the same order as the page.

    The only parameter is ``baseline`` — an ISO date the digest reports gains
    since, the same override the page offers. An unparseable one is refused
    with a 400 rather than silently ignored: an export that reports gains
    from a different baseline than the page above it would not be the page's
    export. With no ``baseline`` in the URL, ``watchlist_digest`` reads the
    stored one itself, so the export and the page always agree.
    """
    from ..trends import watchlist_digest

    baseline_text = (request.query_params.get("baseline") or "").strip()
    baseline: date | None = None
    if baseline_text:
        try:
            baseline = date.fromisoformat(baseline_text)
        except ValueError:
            raise InvalidExportParam(
                f"Unknown view baseline: {baseline_text!r}. "
                "Valid values: an ISO date (YYYY-MM-DD)."
            ) from None
    return watchlist_digest(database, baseline=baseline), "Watchlist digest"


def _language_matrix_display(
    matrix: Sequence[dict[str, Any]],
    periods: Sequence[dict[str, Any]],
    top: int,
) -> list[dict[str, Any]]:
    """Page shape for the language matrix: exactly ``top`` cells per period.

    Padding a language that has fewer repos than ``top`` keeps the columns
    aligned, so a short cell reads as "nobody ranked here" instead of shifting
    the rest of the row to the left.
    """
    rows: list[dict[str, Any]] = []
    for language in matrix:
        cells: list[list[dict[str, Any]]] = []
        for cell, period in zip(language["cells"], periods):
            by_rank = {rank: row for rank, row in cell["entries"]}
            cells.append(
                [
                    {
                        "repo": by_rank[rank].repo if rank in by_rank else None,
                        "gain": (
                            by_rank[rank].gain(period["days"])
                            if rank in by_rank
                            else None
                        ),
                        "complete": (
                            window_is_complete(by_rank[rank], period["days"])
                            if rank in by_rank
                            else True
                        ),
                    }
                    for rank in range(1, top + 1)
                ]
            )
        rows.append(
            {
                "language": language["language"],
                "pool": language["pool"],
                "cells": cells,
            }
        )
    return rows


def create_app(
    settings: Settings | None = None,
    db: Database | None = None,
    client: Any | None = None,
    start_prewarm: bool = True,
) -> FastAPI:
    settings = settings or Settings()
    database = db or Database(settings.db_path)
    database.initialize()
    database.reap_stale_crawl_jobs()

    app = FastAPI(title="GitHub-Tool", docs_url=None, redoc_url=None)
    app.state.settings = settings
    app.state.db = database
    app.state.client = client
    app.state.crawl_lock = threading.Lock()
    app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")

    def _cached_view(
        request: Request,
        view: str,
        render: Any,
        *,
        cache_control: str = CACHE_CONTROL_VIEWS,
        cacheable: bool = True,
    ) -> Response:
        """Read-through view cache (Phase 22): hit, miss, or ?refresh=1 bypass."""
        return cached_view_response(
            request,
            database,
            view,
            render,
            cache_control=cache_control,
            cacheable=cacheable,
        )

    if start_prewarm and os.environ.get("GITHUB_TOOL_SKIP_PREWARM") != "1":
        # Phase 22.3: warm the hot set without blocking startup. A 2 s delay
        # lets the server answer its first requests first; the thread is a
        # daemon, so it never holds a shutdown, and every failure inside is
        # logged, never raised. The test suite sets GITHUB_TOOL_SKIP_PREWARM=1
        # (tests/conftest.py) so apps built there start cold and deterministic;
        # prewarm tests call viewcache.prewarm directly.
        prewarm_in_background(settings, database)

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request) -> HTMLResponse:
        def render() -> Response:
            latest = database.latest_run()
            stats = {
                "repos": database.count_repos(),
                "keywords": len(database.keyword_counts()),
                "latest_run": latest,
            }
            return templates.TemplateResponse(
                request,
                "index.html",
                _context(
                    request,
                    nav="home",
                    stats=stats,
                    keyword="rag",
                    language="Python",
                    window="30d",
                    # Autodiscovery reflects the page's own selections, so the
                    # reader a user subscribes to matches the chips they picked.
                    feed_url=feeds.TrendFilters(
                        window_key="30d",
                        window=WINDOW_DAYS["30d"],
                        sort="most_gained",
                        language="Python",
                        keyword="rag",
                    ).feed_url(),
                ),
            )

        return _cached_view(request, VIEW_HOME, render)

    @app.get("/links", response_class=HTMLResponse)
    def links_page(request: Request) -> HTMLResponse:
        window = request.query_params.get("window", "30d")
        langs = _langs(request) or [None]
        keyword = request.query_params.get("keyword") or ""
        term = request.query_params.get("q", "").strip()
        if not keyword and term:
            # A typed term: the raw text is the documented fallback, so "vector
            # database" is a search URL rather than an error. Only an absent or
            # empty keyword reaches here, so the select's own unknown-keyword
            # 400 is untouched.
            try:
                groups = [
                    {
                        "language": lang,
                        "views": generate_links_for_term(term, lang, window),
                    }
                    for lang in langs
                ]
            except ValueError as exc:
                return templates.TemplateResponse(
                    request,
                    "error.html",
                    _context(request, message=str(exc)),
                    status_code=400,
                )
            resolved = resolve_keyword(term)
            return templates.TemplateResponse(
                request,
                "links.html",
                _context(
                    request,
                    nav="home",
                    keyword="",
                    heading=resolved.name if resolved else term,
                    term=term,
                    term_predefined=resolved is not None,
                    window=window,
                    langs=langs,
                    groups=groups,
                ),
            )
        keyword = keyword or "rag"
        try:
            groups = [
                {"language": lang, "views": generate_links(keyword, lang, window)}
                for lang in langs
            ]
        except (KeyError, ValueError) as exc:
            return templates.TemplateResponse(
                request,
                "error.html",
                _context(request, message=str(exc)),
                status_code=400,
            )
        return templates.TemplateResponse(
            request,
            "links.html",
            _context(
                request,
                nav="home",
                keyword=keyword,
                heading=keyword,
                term="",
                term_predefined=False,
                window=window,
                langs=langs,
                groups=groups,
            ),
        )

    @app.get("/search", response_class=HTMLResponse)
    def search_page(request: Request) -> HTMLResponse:
        keyword_slug = request.query_params.get("keyword", "rag")
        window = request.query_params.get("window", "30d")
        sort = request.query_params.get("sort", "stars")
        if sort not in {"stars", "forks", "updated"}:
            sort = "stars"
        source = request.query_params.get("source", "api")
        query_override = request.query_params.get("q", "").strip()
        langs = _langs(request)
        limit = _int_param(request, "limit", 50, 1, 100)
        min_stars = _int_param(request, "min_stars", 0, 0)
        license_name = request.query_params.get("license", "").strip().lower() or None
        include_archived = request.query_params.get("archived") == "1"
        include_forks = request.query_params.get("forks") == "1"
        in_readme = request.query_params.get("in_readme") == "1"
        readme_query = _readme_query(request, keyword_slug) if in_readme else ""
        if source not in {"api", "local"}:
            source = "api"
        try:
            kw = get_keyword(keyword_slug)
        except KeyError as exc:
            return templates.TemplateResponse(
                request,
                "error.html",
                _context(request, message=str(exc)),
                status_code=400,
            )

        if settings.offline and source == "api":
            source = "local"
        repos: list[Repo] = []
        total = 0
        error = None
        language_counts: list[dict[str, Any]] = []
        if source == "local":
            repos = _local_search_repos(
                database,
                query=query_override,
                langs=langs,
                in_readme=in_readme,
                readme_text=readme_query,
                limit=limit,
                min_stars=min_stars,
                license_name=license_name,
                include_archived=include_archived,
                include_forks=include_forks,
                sort=sort,
                # The export forwards the keyword, so the page must too: one
                # owner of the local pipeline, one answer. Dropping it here
                # showed every indexed repo under a keyword the URL named.
                keyword=keyword_slug,
            )
            total = _local_match_count(
                database,
                query=query_override,
                langs=langs,
                min_stars=min_stars,
                license_name=license_name,
                include_archived=include_archived,
                include_forks=include_forks,
                in_readme=in_readme,
                readme_text=readme_query,
                # The count describes the filters the page applied, so the
                # keyword belongs there too: otherwise "1 shown of 2 indexed
                # matches" overstates what the keyword matched.
                keyword=keyword_slug,
            )
        else:
            try:
                with _client(app) as client:
                    assert client is not None
                    seen: dict[int, Repo] = {}
                    for lang in langs or [None]:
                        query = query_override or kw.link_query(lang)
                        if window and not query_override:
                            from ..cli import (
                                _window_qualifier,
                            )  # local helper, no side effects

                            qualifier = _window_qualifier(window)
                            if qualifier:
                                query = f"{query} {qualifier}"
                        if in_readme and "in:readme" not in query:
                            query = f"{query} in:readme"
                        if include_forks and "fork:" not in query:
                            query = f"{query} fork:true"
                        result = client.search_repositories(
                            query, sort=sort, order="desc", per_page=min(limit, 100)
                        )
                        total += result.total_count
                        if len(langs) > 1:
                            language_counts.append(
                                {"language": lang, "count": result.total_count}
                            )
                        for repo in result.items:
                            seen.setdefault(repo.id, repo)
                    repos = _sort_repos(list(seen.values()), sort)[:limit]
                    for repo in repos:
                        database.upsert_repo(repo, keyword=kw.slug)
            except (GitHubError, OfflineError) as exc:
                error = str(exc)
                repos = []

        def visible(repo: Repo) -> bool:
            return _visible_repo(
                repo,
                min_stars=min_stars,
                license_name=license_name,
                include_archived=include_archived,
                include_forks=include_forks,
            )

        repos = [r for r in repos if visible(r)]

        history_params = normalize_search_params(
            {
                "keyword": keyword_slug,
                "q": query_override,
                "window": window,
                "source": source,
                "language": langs,
                "sort": sort,
                "limit": limit,
                "min_stars": min_stars,
                "license": license_name,
                "archived": "1" if include_archived else "",
                "forks": "1" if include_forks else "",
                "in_readme": "1" if in_readme else "",
                "readme_q": readme_query,
            }
        )
        # Record every executed search, including a failed API call with zero
        # results, so /saved always has a replayable definition to show.
        # The return value tells the template whether to say so out loud.
        history_saved = record_best_effort(database, history_params, source, len(repos))

        # Everything this page advertises. ``window`` and ``source`` are page-only
        # navigation state: the export rows come from the local index, so they
        # would be silently dropped there and the export could disagree with
        # what is on screen.
        filter_params: dict[str, Any] = {
            "window": window,
            "source": source,
            "language": langs,
        }
        # Local results are filtered by the same keyword the page applied (see the
        # ``_local_search_repos`` call above), so the keyword has to ride along:
        # dropping it would let the export return rows the page never showed.
        filter_params["keyword"] = keyword_slug
        if query_override:
            filter_params["q"] = query_override
        if min_stars:
            filter_params["min_stars"] = min_stars
        if license_name:
            filter_params["license"] = license_name
        if include_archived:
            filter_params["archived"] = "1"
        if include_forks:
            filter_params["forks"] = "1"
        if in_readme:
            filter_params["in_readme"] = "1"
            filter_params["readme_q"] = readme_query

        sort_urls = {}
        for option in ("stars", "forks", "updated"):
            sort_urls[option] = f"/search?{_qs({**filter_params, 'sort': option})}"
        # Only params the export implements, so CSV/JSON cannot drop a filter.
        export_params = {
            k: v for k, v in filter_params.items() if k not in {"window", "source"}
        }
        export_url = (
            f"/export.csv?{_qs({**export_params, 'sort': sort, 'limit': limit})}"
        )
        export_json_url = (
            f"/export.json?{_qs({**export_params, 'sort': sort, 'limit': limit})}"
        )
        return templates.TemplateResponse(
            request,
            "search.html",
            _context(
                request,
                nav="search",
                keyword=kw,
                keyword_slug=keyword_slug,
                window=window,
                source=source,
                sort=sort,
                langs=langs,
                repos=repos,
                total=total,
                error=error,
                q=query_override,
                sort_urls=sort_urls,
                export_url=export_url,
                export_json_url=export_json_url,
                min_stars=min_stars,
                license_name=license_name,
                include_archived=include_archived,
                include_forks=include_forks,
                in_readme=in_readme,
                readme_query=readme_query,
                limit=limit,
                language_counts=language_counts,
                history_saved=history_saved,
            ),
        )

    @app.get("/trends", response_class=HTMLResponse)
    def trends_page(request: Request) -> HTMLResponse:
        from ..trends import get_trending

        # One parse shared with /feeds/trends.xml, so the feed and the page can
        # never disagree about what a filter value means — or about refusing an
        # unknown one instead of silently coercing it.
        try:
            filters = parse_trend_filters(request)
        except InvalidTrendParam as exc:
            return _trend_param_error(request, str(exc))
        window_key = filters.window_key
        window = filters.window
        sort = filters.sort
        language = filters.language
        min_stars = filters.min_stars
        max_stars = filters.max_stars
        license_name = filters.license_name
        keyword = filters.keyword
        include_archived = filters.include_archived
        include_forks = filters.include_forks
        rates = filters.rates
        max_fork_ratio = filters.max_fork_ratio
        active_within = filters.active_within
        min_gain = filters.min_gain
        limit = filters.limit
        complete_only = filters.complete_only
        error = None
        rows: list[TrendRow] = []
        params: dict[str, Any] = {
            "window": window_key,
            "sort": sort,
            "language": language or "",
            "min_stars": min_stars,
            "license": license_name or "",
            "keyword": keyword or "",
            "limit": limit,
        }
        # ``max_stars`` only rides along when the user set it: the breakout
        # ceiling is a real filter, so carrying an unset one would advertise a
        # ceiling nobody applied.
        if max_stars is not None:
            params["max_stars"] = max_stars
        # ``min_gain`` only rides along when the user set it: 0 is the export's
        # own default, so carrying an unset one advertised a filter nobody
        # applied. ``min_stars`` is different: dropping 0 there would silently
        # reinstate the export's default of 50, so it always travels.
        if min_gain is not None:
            params["min_gain"] = min_gain
        # The rate columns are opt-in, so they only ride along when the page
        # actually shows them: the export must not advertise a filter nobody
        # applied, and must not drop one that was.
        if rates:
            params["rates"] = "1"
        if include_archived:
            params["archived"] = "1"
        if include_forks:
            params["forks"] = "1"
        if complete_only:
            params["complete"] = "1"
        if max_fork_ratio is not None:
            params["max_fork_ratio"] = max_fork_ratio
        if active_within is not None:
            params["active_within"] = active_within
        qs = _qs(params)
        export_csv = f"/export.csv?trends=1&{qs}"
        export_md = f"/export.md?trends=1&{qs}"
        export_json = f"/export.json?trends=1&{qs}"
        # The feed echoes the same filters; its URL vocabulary is owned by
        # TrendFilters, so the CLI's --feed-url prints exactly this link.
        feed_url = filters.feed_url()
        # Quick picks are plain links over the same filters, so they cost no
        # extra ranking work and no extra export logic. A preset is "active"
        # when the current selection is exactly what it sets.
        presets = [
            {
                "label": preset["label"],
                "url": "/trends?"
                + _qs(
                    {
                        "keyword": preset["keyword"],
                        "language": preset["language"],
                        "window": preset["window"],
                    }
                ),
                "active": (
                    (keyword or "") == preset["keyword"]
                    and (language or "") == preset["language"]
                    and window_key == preset["window"]
                ),
            }
            for preset in TREND_PRESETS
        ]
        window_links = [
            {
                "key": key,
                "label": label,
                "url": "/trends?" + _qs({**params, "window": key}),
                "active": window_key == key,
            }
            for key, label in WINDOW_SHORTCUTS
        ]

        # Phase 22: the ranking is the expensive part, so only it (plus the
        # template render that shows it) sits inside the read-through cache.
        # The cheap parsing and link building above ran once and is closed
        # over. An engine refusal renders a 200 page with the error shown and
        # is cached only briefly (the view's short max-age), never served as
        # new math after a version bump.
        def render() -> Response:
            nonlocal error, rows
            try:
                rows = get_trending(database, **filters.query_kwargs())
            except ValueError as exc:
                error = str(exc)
            return templates.TemplateResponse(
                request,
                "trends.html",
                _context(
                    request,
                    nav="trends",
                    rows=rows,
                    window=window,
                    window_key=window_key,
                    sort=sort,
                    rates=rates,
                    complete_only=complete_only,
                    presets=presets,
                    window_links=window_links,
                    language=language,
                    min_stars=min_stars,
                    max_stars=max_stars,
                    license_name=license_name,
                    include_archived=include_archived,
                    include_forks=include_forks,
                    max_fork_ratio=max_fork_ratio,
                    active_within=active_within,
                    keyword=keyword,
                    min_gain=min_gain if min_gain is not None else 0,
                    limit=limit,
                    error=error,
                    export_csv=export_csv,
                    export_md=export_md,
                    export_json=export_json,
                    feed_url=feed_url,
                ),
            )

        return _cached_view(request, VIEW_TRENDS, render)

    @app.get("/feeds/trends.xml", response_class=Response)
    def trends_feed(request: Request) -> Response:
        """Atom feed over the same trend rows the /trends page renders.

        Same parse (so unknown enum params are refused exactly as the page
        refuses them, never coerced), same ``get_trending`` call (so the feed
        can never rank differently than the page), one extra out-param for the
        snapshot days the ``updated`` timestamps need. Reads only the local
        index, so it serves offline exactly like the page does.
        """
        from ..feeds import trends_feed_xml
        from ..trends import get_trending

        try:
            filters = parse_trend_filters(request)
        except InvalidTrendParam as exc:
            return _trend_param_error(request, str(exc))
        # Filled from the one bulk read the ranking already makes — the
        # ``daily_by_id`` precedent — so per-repo observation days cost no
        # second query.
        latest_snapshot_by_id: dict[int, date] = {}
        try:
            rows = get_trending(
                database,
                **filters.query_kwargs(),
                latest_snapshot_by_id=latest_snapshot_by_id,
            )
        except ValueError as exc:
            # The page surfaces an engine refusal the same way, so the feed
            # never quietly renders an empty ranking the page would refuse.
            return _trend_param_error(request, str(exc))
        xml = trends_feed_xml(
            rows,
            filters=filters,
            self_url=filters.feed_url(),
            latest_snapshot_by_id=latest_snapshot_by_id,
        )
        return Response(content=xml, media_type="application/atom+xml")

    @app.get("/leaderboards", response_class=HTMLResponse)
    def leaderboards_page(request: Request) -> HTMLResponse:
        # Periods and categories are plural here, and an unknown value is
        # refused exactly like /trends?window=60d: silently coercing it would
        # rank by a window (or a dimension) the form does not show.
        period_keys = _leaderboard_period_keys(request, strict=True)
        if period_keys is None:
            return _invalid_leaderboard_param(
                request,
                param="period",
                unknown=[
                    key
                    for key in _split_csv_param(request, "periods")
                    if key not in LEADERBOARD_PERIOD_KEYS
                ],
                valid=WINDOW_DAYS,
            )
        category_keys = _leaderboard_category_keys(request, strict=True)
        if category_keys is None:
            return _invalid_leaderboard_param(
                request,
                param="category",
                unknown=[
                    key
                    for key in _split_csv_param(request, "categories")
                    if key not in LEADERBOARD_CATEGORY_KEYS
                ],
                valid=LEADERBOARD_CATEGORY_KEYS,
            )
        top = _int_param(request, "top", 10, 1, 50)
        min_stars = _int_param(request, "min_stars", 50, 0)
        license_name = request.query_params.get("license") or None
        include_archived = request.query_params.get("archived") == "1"
        include_forks = request.query_params.get("forks") == "1"
        max_fork_ratio = _ratio_param(request)
        active_within = _optional_int_param(request, "active_within")
        min_gain = _optional_int_param(request, "min_gain")
        params: dict[str, Any] = {
            "periods": period_keys,
            "categories": category_keys,
            "top": top,
            # ``min_stars`` always travels: dropping 0 would reinstate the
            # engine's default of 50 and silently drop small repos.
            "min_stars": min_stars,
            "license": license_name or "",
            "archived": "1" if include_archived else "",
            "forks": "1" if include_forks else "",
            "max_fork_ratio": max_fork_ratio if max_fork_ratio is not None else "",
            "active_within": active_within if active_within is not None else "",
            # Opt-in like on /trends: an unset min_gain is the engine default.
            "min_gain": min_gain if min_gain is not None else "",
        }
        qs = _qs(params)
        export_csv = f"/export.csv?leaderboards=1&{qs}"
        export_md = f"/export.md?leaderboards=1&{qs}"
        export_json = f"/export.json?leaderboards=1&{qs}"

        # Phase 22: the boards are one `_trend_pool` read per period/category,
        # so the sections (not the cheap link math above) sit in the cache.
        def render() -> Response:
            # Keyword is the grouping dimension when categories=keywords, so it
            # is not also a filter here: using it for both would double-narrow.
            sections = _leaderboard_sections(
                database,
                period_keys=period_keys,
                category_keys=category_keys,
                top=top,
                filters={
                    "min_stars": min_stars,
                    "license": license_name,
                    "include_archived": include_archived,
                    "include_forks": include_forks,
                    "max_fork_ratio": max_fork_ratio,
                    "active_within_days": active_within,
                    "min_gain": min_gain if min_gain is not None else 0,
                },
            )
            boards = sum(len(section["boards"]) for section in sections)
            return templates.TemplateResponse(
                request,
                "leaderboards.html",
                _context(
                    request,
                    nav="leaderboards",
                    sections=sections,
                    boards=boards,
                    period_keys=period_keys,
                    category_keys=category_keys,
                    period_options=WINDOWS,
                    category_options=LEADERBOARD_CATEGORY_KEYS,
                    top=top,
                    top_options=LEADERBOARD_TOP_OPTIONS,
                    min_stars=min_stars,
                    license_name=license_name,
                    include_archived=include_archived,
                    include_forks=include_forks,
                    max_fork_ratio=max_fork_ratio,
                    active_within=active_within,
                    min_gain=min_gain,
                    export_csv=export_csv,
                    export_md=export_md,
                    export_json=export_json,
                ),
            )

        return _cached_view(request, VIEW_LEADERBOARDS, render)

    @app.get("/keywords", response_class=HTMLResponse)
    def keywords_page(request: Request) -> HTMLResponse:
        """The keyword hub: which keyword moved, plus a free-text bar.

        Both halves answer a question the keyword picker cannot: the tables rank
        the crawled-keyword membership by star gain per window from one
        ``keyword_rankings`` call (the boards' cost rule, reused), and the bar
        hands a typed term to the local index search or the link-out views,
        predefined or not.
        """
        from ..trends import keyword_rankings

        period_keys = _keyword_period_keys(request, strict=True)
        if period_keys is None:
            # Strict, exactly like the boards: coercing an unknown window would
            # rank by a window the form does not show.
            return _invalid_choice(
                request,
                kind="view",
                param="period",
                unknown=[
                    key
                    for key in _split_csv_param(request, "periods")
                    if key not in LEADERBOARD_PERIOD_KEYS
                ],
                valid=WINDOW_DAYS,
            )
        top = _int_param(request, "top", 12, 1, 50)
        filters = _keyword_filters(request)
        term = request.query_params.get("q", "").strip()
        window = request.query_params.get("window", "30d")
        params: dict[str, Any] = {
            "periods": period_keys,
            "top": top,
            # ``min_stars`` always travels: dropping 0 would reinstate the
            # engine default of 50 and silently drop small repos.
            "min_stars": filters["min_stars"],
            "license": filters["license"] or "",
            "archived": "1" if filters["include_archived"] else "",
            "forks": "1" if filters["include_forks"] else "",
            "max_fork_ratio": (
                filters["max_fork_ratio"]
                if filters["max_fork_ratio"] is not None
                else ""
            ),
            "active_within": (
                filters["active_within_days"]
                if filters["active_within_days"] is not None
                else ""
            ),
            # Opt-in, exactly like /leaderboards: an unset min_gain is the
            # engine's own default, so carrying one would advertise a filter
            # nobody applied.
            "min_gain": _optional_int_param(request, "min_gain") or "",
        }
        qs = _qs(params)
        export_csv = f"/export.csv?view=keywords&{qs}"
        export_md = f"/export.md?view=keywords&{qs}"
        export_json = f"/export.json?view=keywords&{qs}"

        # Phase 22: the keyword rankings reuse the boards' cost rule (one pool
        # read plus one membership read), so the ranking call sits in the
        # cache; the typed-term bar and link math above are cheap.
        def render() -> Response:
            rows = keyword_rankings(
                database,
                periods=[LEADERBOARD_PERIOD_KEYS[key] for key in period_keys],
                top=top,
                **filters,
            )
            return templates.TemplateResponse(
                request,
                "keywords.html",
                _context(
                    request,
                    nav="keywords",
                    sections=_keyword_sections(rows, period_keys),
                    rows=rows,
                    term=term,
                    # A typed term that resolves to a predefined keyword keeps its
                    # topic-tested queries; anything else is the raw text, which is
                    # what the link-out views will search for.
                    typed_keyword=resolve_keyword(term) if term else None,
                    # The search bar's own language pick, kept so the select shows
                    # what was submitted even though the ranking ignores it.
                    bar_langs=_langs(request),
                    window=window,
                    period_keys=period_keys,
                    top=top,
                    # The star floor rides along for the empty state's backfill
                    # command; the other filters travel in the export URLs above.
                    min_stars=filters["min_stars"],
                    indexed_counts=database.keyword_counts(),
                    # The unfiltered index size, so the empty state can tell "nothing
                    # crawled" from "nothing crawled under a keyword" from "nothing
                    # passed your filters" — three different truths, and only the
                    # first is a crawl problem. /leaderboards and both CLI commands
                    # learned this in F2/F4/F5; this page starts with it.
                    indexed_repos=database.count_repos(),
                    export_csv=export_csv,
                    export_md=export_md,
                    export_json=export_json,
                ),
            )

        return _cached_view(request, VIEW_KEYWORDS, render)

    # ------------------------------------------------------------- watchlist
    # Phase 19. The watch surfaces write one row each and bounce back where
    # the user came from; the digest page and its exports call the same
    # ``watchlist_digest`` the CLI calls, so the numbers cannot disagree.

    @app.post("/watch")
    def watch_repo(
        repo: str = Form(...), back: str = Form("/watchlist")
    ) -> RedirectResponse:
        """Watch a repo by full name, keeping whatever back-link was posted.

        An unknown name is surfaced, not swallowed: the CLI prints "not in the
        local index", so the UI redirects back with a flag the watchlist page
        shows as an error.
        """
        full_name = repo.strip().strip("/")
        target = database.get_repo(full_name)
        if target is None:
            return RedirectResponse(
                f"/watchlist?watch_error={quote(full_name)}", status_code=303
            )
        database.add_watch(target.id)
        # Watched state is baked into every cached page's nav context, so the
        # whole view cache is dropped (Phase 22 invalidation rule).
        ViewCache(database).clear()
        return RedirectResponse(_safe_back(back), status_code=303)

    @app.post("/unwatch")
    def unwatch_repo(
        repo: str = Form(...), back: str = Form("/watchlist")
    ) -> RedirectResponse:
        full_name = repo.strip().strip("/")
        target = database.get_repo(full_name)
        if target is not None:
            database.remove_watch(target.id)
            ViewCache(database).clear()
        return RedirectResponse(_safe_back(back), status_code=303)

    def _watchlist_response(
        request: Request,
        *,
        rows: list[dict] | None = None,
        baseline: date | None = None,
        digest_ran: str | None = None,
        watch_error: str | None = None,
    ) -> HTMLResponse:
        """Render the watchlist page, shared by GET and the digest POST.

        The digest table is the same ``watchlist_digest`` call the exports
        and ``github-tool watch digest`` make, and the export links carry the
        page's baseline override so the files cannot quietly report gains
        from a different date than the table above them.
        """
        from ..trends import watchlist_digest

        if rows is None:
            rows = watchlist_digest(database, baseline=baseline)
        state = database.watchlist_state()
        params: dict[str, Any] = {"baseline": baseline.isoformat() if baseline else ""}
        qs = _qs(params)
        export_csv = f"/export.csv?view=watchlist&{qs}"
        export_md = f"/export.md?view=watchlist&{qs}"
        export_json = f"/export.json?view=watchlist&{qs}"
        return templates.TemplateResponse(
            request,
            "watchlist.html",
            _context(
                request,
                nav="watchlist",
                rows=rows,
                baseline=state["baseline"],
                last_digest=state["last_digest"],
                override_baseline=baseline.isoformat() if baseline else "",
                digest_ran=digest_ran,
                watch_error=watch_error,
                export_csv=export_csv,
                export_md=export_md,
                export_json=export_json,
            ),
        )

    @app.get("/watchlist", response_class=HTMLResponse)
    def watchlist_page(request: Request) -> HTMLResponse:
        """Watched repos with per-window gains plus the digest state."""
        baseline_text = (request.query_params.get("baseline") or "").strip()
        baseline: date | None = None
        if baseline_text:
            try:
                baseline = date.fromisoformat(baseline_text)
            except ValueError:
                return _invalid_choice(
                    request,
                    kind="view",
                    param="baseline",
                    unknown=[baseline_text],
                    valid=["YYYY-MM-DD"],
                )
        return _watchlist_response(
            request,
            baseline=baseline,
            watch_error=request.query_params.get("watch_error") or None,
        )

    @app.post("/watchlist/digest")
    def run_watchlist_digest(request: Request) -> HTMLResponse:
        """Run a digest now: show the gains since the baseline, then re-baseline.

        "Run digest now" is the button form of ``github-tool watch digest``:
        the gains it shows next are the ones since this run, which is what
        makes consecutive digests report only new gains. The computed rows are
        rendered before the re-baseline, exactly like the CLI prints them
        before it records one — redirecting after the reset would show an
        all-zeros table and hide the gains just measured.
        """
        from ..trends import watchlist_digest

        prior = database.watchlist_state()["baseline"]
        rows = watchlist_digest(database)
        ran_at = utc_now()
        database.set_watchlist_state(baseline=utc_today(), last_digest=ran_at)
        # The rows are rendered, not recomputed: the baseline just moved to
        # today, so recomputing would show the all-zeros table of a digest
        # that already ran.
        # The export links must report the same window the table above them
        # does — the pre-reset baseline — even though the stored one has just
        # moved to today.
        return _watchlist_response(
            request,
            rows=rows,
            baseline=date.fromisoformat(prior) if prior else None,
            digest_ran=ran_at,
        )

    @app.post("/watchlist/reset")
    def reset_watchlist_digest() -> RedirectResponse:
        """Re-baseline: forget the stored baseline so the next digest reports
        the ordinary full 1/7/30-day windows again."""
        database.set_watchlist_state(baseline=None, last_digest=None)
        return RedirectResponse("/watchlist", status_code=303)

    # ------------------------------------------------------------------ views
    # Phase 14. Every /views/* page is one ranking shape over the same engine
    # functions the CLI calls, so the terminal and the UI cannot disagree, and
    # every filter it advertises is one its export implements.

    @app.get("/views/languages", response_class=HTMLResponse)
    def languages_view(request: Request) -> HTMLResponse:
        from ..trends import language_matrix

        period_keys = _window_keys(request, strict=True)
        if period_keys is None:
            return _invalid_choice(
                request,
                kind="view",
                param="period",
                unknown=[
                    key
                    for key in _split_csv_param(request, "periods")
                    if key not in LEADERBOARD_PERIOD_KEYS
                ],
                valid=WINDOW_DAYS,
            )
        if len(period_keys) > VIEW_LANGUAGE_MAX_PERIODS:
            period_keys = period_keys[:VIEW_LANGUAGE_MAX_PERIODS]
        top = _int_param(request, "top", 1, 1, 50)
        min_stars = _int_param(request, "min_stars", 50, 0)
        license_name = request.query_params.get("license") or None
        include_archived = request.query_params.get("archived") == "1"
        include_forks = request.query_params.get("forks") == "1"
        max_fork_ratio = _ratio_param(request)
        active_within = _optional_int_param(request, "active_within")
        min_gain = _optional_int_param(request, "min_gain")
        params: dict[str, Any] = {
            "periods": period_keys,
            "top": top,
            # min_stars always travels: dropping 0 would reinstate the engine
            # default of 50 and silently drop small repos.
            "min_stars": min_stars,
            "license": license_name or "",
            "archived": "1" if include_archived else "",
            "forks": "1" if include_forks else "",
            "max_fork_ratio": max_fork_ratio if max_fork_ratio is not None else "",
            "active_within": active_within if active_within is not None else "",
            "min_gain": min_gain if min_gain is not None else "",
        }
        qs = _qs(params)
        export_csv = f"/export.csv?view=languages&{qs}"
        export_md = f"/export.md?view=languages&{qs}"
        export_json = f"/export.json?view=languages&{qs}"
        periods = [
            {
                "key": key,
                "label": WINDOW_LABELS[key],
                "days": LEADERBOARD_PERIOD_KEYS[key],
            }
            for key in period_keys
        ]

        # Phase 22: the language percentiles are the expensive read, so the
        # matrix computation sits in the cache; the link math above is cheap.
        def render() -> Response:
            matrix = language_matrix(
                database,
                periods=[LEADERBOARD_PERIOD_KEYS[key] for key in period_keys],
                top=top,
                min_stars=min_stars,
                license=license_name,
                include_archived=include_archived,
                include_forks=include_forks,
                max_fork_ratio=max_fork_ratio,
                active_within_days=active_within,
                # Forwarded, not re-filtered: the engine owns the floor so the
                # page, the export, and the CLI drop the same rows in the same
                # place.
                min_gain=min_gain if min_gain is not None else 0,
            )
            return templates.TemplateResponse(
                request,
                "languages.html",
                _context(
                    request,
                    nav="views",
                    view="languages",
                    matrix=_language_matrix_display(matrix, periods, top),
                    periods=periods,
                    period_keys=period_keys,
                    top=top,
                    top_options=VIEW_TOP_OPTIONS,
                    min_stars=min_stars,
                    license_name=license_name,
                    include_archived=include_archived,
                    include_forks=include_forks,
                    max_fork_ratio=max_fork_ratio,
                    active_within=active_within,
                    min_gain=min_gain,
                    export_csv=export_csv,
                    export_md=export_md,
                    export_json=export_json,
                ),
            )

        return _cached_view(request, VIEW_VIEWS, render)

    @app.get("/views/compare", response_class=HTMLResponse)
    def compare_view(request: Request) -> HTMLResponse:
        from ..trends import compare_window, window_is_complete

        window_key = _view_window_key(request, "window", "7d")
        if window_key is None:
            return _invalid_choice(
                request,
                kind="view",
                param="window",
                unknown=[request.query_params.get("window", "")],
                valid=WINDOW_DAYS,
            )
        window = WINDOW_DAYS[window_key]
        top = _int_param(request, "top", 10, 1, 50)
        min_stars = _int_param(request, "min_stars", 50, 0)
        license_name = request.query_params.get("license") or None
        keyword = request.query_params.get("keyword") or None
        include_archived = request.query_params.get("archived") == "1"
        include_forks = request.query_params.get("forks") == "1"
        max_stars = _optional_int_param(request, "max_stars")
        max_fork_ratio = _ratio_param(request)
        active_within = _optional_int_param(request, "active_within")
        params: dict[str, Any] = {
            "window": window_key,
            "top": top,
            "min_stars": min_stars,
            "license": license_name or "",
            "keyword": keyword or "",
            "archived": "1" if include_archived else "",
            "forks": "1" if include_forks else "",
            "max_stars": max_stars if max_stars is not None else "",
            "max_fork_ratio": max_fork_ratio if max_fork_ratio is not None else "",
            "active_within": active_within if active_within is not None else "",
        }
        qs = _qs(params)
        export_csv = f"/export.csv?view=compare&{qs}"
        export_md = f"/export.md?view=compare&{qs}"
        export_json = f"/export.json?view=compare&{qs}"

        # Phase 22: the two window rankings are the expensive read, so the
        # compare computation sits in the cache.
        def render() -> Response:
            raw = compare_window(
                database,
                window=window,
                top=top,
                min_stars=min_stars,
                license=license_name,
                keyword=keyword,
                include_archived=include_archived,
                include_forks=include_forks,
                max_stars=max_stars,
                max_fork_ratio=max_fork_ratio,
                active_within_days=active_within,
            )
            sides: dict[str, Any] = {
                side: [
                    {
                        "rank": rank,
                        "repo": row.repo,
                        "gain": row.gain(window),
                        "complete": window_is_complete(row, window),
                        "relative": row.relative_growth_for(window),
                    }
                    for rank, row in enumerate(rows, start=1)
                ]
                for side, rows in raw.items()
            }
            return templates.TemplateResponse(
                request,
                "compare.html",
                _context(
                    request,
                    nav="views",
                    view="compare",
                    sides=sides,
                    window=window,
                    window_key=window_key,
                    top=top,
                    top_options=VIEW_COMPARE_TOP_OPTIONS,
                    min_stars=min_stars,
                    license_name=license_name,
                    keyword=keyword,
                    include_archived=include_archived,
                    include_forks=include_forks,
                    max_stars=max_stars,
                    max_fork_ratio=max_fork_ratio,
                    active_within=active_within,
                    export_csv=export_csv,
                    export_md=export_md,
                    export_json=export_json,
                ),
            )

        return _cached_view(request, VIEW_VIEWS, render)

    @app.get("/views/new", response_class=HTMLResponse)
    def new_repos_view(request: Request) -> HTMLResponse:
        from ..trends import new_repos

        window_key = _view_window_key(request, "window", "30d")
        if window_key is None:
            return _invalid_choice(
                request,
                kind="view",
                param="window",
                unknown=[request.query_params.get("window", "")],
                valid=WINDOW_DAYS,
            )
        window = WINDOW_DAYS[window_key]
        limit = _int_param(request, "limit", 25, 1, 100)
        min_stars = _int_param(request, "min_stars", 0, 0)
        language = request.query_params.get("language") or None
        license_name = request.query_params.get("license") or None
        include_archived = request.query_params.get("archived") == "1"
        include_forks = request.query_params.get("forks") == "1"
        params: dict[str, Any] = {
            "window": window_key,
            "limit": limit,
            "min_stars": min_stars,
            "language": language or "",
            "license": license_name or "",
            "archived": "1" if include_archived else "",
            "forks": "1" if include_forks else "",
        }
        qs = _qs(params)
        export_csv = f"/export.csv?view=new&{qs}"
        export_md = f"/export.md?view=new&{qs}"
        export_json = f"/export.json?view=new&{qs}"

        # Phase 22: the new-repo scan is the expensive read, so it sits in the
        # cache.
        def render() -> Response:
            repos = new_repos(
                database,
                window=window,
                limit=limit,
                min_stars=min_stars,
                language=language,
                license=license_name,
                include_archived=include_archived,
                include_forks=include_forks,
            )
            return templates.TemplateResponse(
                request,
                "new_repos.html",
                _context(
                    request,
                    nav="views",
                    view="new",
                    repos=repos,
                    window=window,
                    window_key=window_key,
                    limit=limit,
                    limit_options=VIEW_NEW_LIMIT_OPTIONS,
                    min_stars=min_stars,
                    language=language,
                    license_name=license_name,
                    include_archived=include_archived,
                    include_forks=include_forks,
                    export_csv=export_csv,
                    export_md=export_md,
                    export_json=export_json,
                ),
            )

        return _cached_view(request, VIEW_VIEWS, render)

    @app.get("/repo/{owner}/{name}", response_class=HTMLResponse)
    def repo_page(request: Request, owner: str, name: str) -> HTMLResponse:
        full_name = f"{owner}/{name}"
        repo = database.get_repo(full_name)
        if repo is None and not settings.offline:
            try:
                with _client(app) as client:
                    assert client is not None
                    result = client.search_repositories(f"repo:{full_name}", per_page=1)
                    if result.items:
                        repo = result.items[0]
                        database.upsert_repo(repo)
            except (GitHubError, OfflineError):
                repo = None
        if repo is None:
            return templates.TemplateResponse(
                request,
                "error.html",
                _context(
                    request,
                    message=f"{full_name} is not in the local index. Crawl it or search online.",
                ),
                status_code=404,
            )

        readme_error = None
        if not settings.offline:
            try:
                with _client(app) as client:
                    assert client is not None
                    result = client.get_readme(repo.full_name, etag=repo.readme_etag)
                    if result.text:
                        import hashlib

                        database.update_readme(
                            repo.id,
                            result.text,
                            result.etag,
                            hashlib.sha256(result.text.encode()).hexdigest(),
                        )
                        repo = database.get_repo(repo.id) or repo
            except (GitHubError, OfflineError) as exc:
                readme_error = str(exc)

        if repo.readme_text:
            try:
                from ..extraction import extract_for_repo

                extract_for_repo(database, repo.id, repo.readme_text)
            except Exception:
                pass
        commands = database.get_install_commands(repo.id)
        hardware = database.get_hw_requirements(repo.id)
        manifest = database.get_manifest_hints(repo.id)
        hardware_primary = [
            h
            for h in hardware
            if h.get("gpu") is not None
            or any(h.get(k) is not None for k in ("vram_gb", "ram_gb", "disk_gb"))
        ]
        hardware_other = [h for h in hardware if h not in hardware_primary]

        from ..trends import star_series

        series = (
            star_series(database, repo.id, days=90)
            if database.snapshot_count(repo.id) or database.get_star_days(repo.id)
            else []
        )
        return templates.TemplateResponse(
            request,
            "repo.html",
            _context(
                request,
                # No nav item is active on a detail page: highlighting Search
                # here implied the repo list was still on screen.
                nav="",
                repo=repo,
                commands=commands,
                hardware=hardware,
                hardware_primary=hardware_primary,
                hardware_other=hardware_other,
                manifest=manifest,
                series=series,
                readme_error=readme_error,
                readme_excerpt=(repo.readme_text or "")[:80_000],
            ),
        )

    @app.get("/saved", response_class=HTMLResponse)
    def saved_page(request: Request) -> HTMLResponse:
        saved_links = []
        for item in database.list_saved_searches():
            params = item["params"]
            saved_links.append(
                {
                    **item,
                    "search_url": "/search?" + _qs(params),
                    "trends_url": "/trends?"
                    + _qs(
                        {
                            k: v
                            for k, v in params.items()
                            if k
                            in {
                                "window",
                                "sort",
                                "language",
                                "min_stars",
                                "license",
                                "forks",
                                "archived",
                                "active_within",
                                "max_fork_ratio",
                            }
                        }
                    ),
                }
            )
        history_links = [
            {
                **item,
                "replay_url": "/search?" + _qs(item["params"]),
            }
            for item in database.list_search_history(limit=20)
        ]
        return templates.TemplateResponse(
            request,
            "saved.html",
            _context(
                request,
                nav="saved",
                saved_links=saved_links,
                history_links=history_links,
            ),
        )

    @app.post("/saved")
    def save_search(
        name: str = Form(...),
        keyword: str = Form("rag"),
        window: str = Form("30d"),
        source: str = Form("api"),
        sort: str = Form("stars"),
        language: str = Form(""),
        q: str = Form(""),
        min_stars: int = Form(0),
        license: str = Form(""),
        archived: str = Form(""),
        forks: str = Form(""),
        in_readme: str = Form(""),
        readme_q: str = Form(""),
        limit: int = Form(50),
    ) -> RedirectResponse:
        params: dict[str, Any] = {
            "keyword": keyword,
            "window": window,
            "source": source,
            "sort": sort,
        }
        if language:
            params["language"] = [line for line in language.split(",") if line]
        if q:
            params["q"] = q
        if limit:
            params["limit"] = limit
        if min_stars:
            params["min_stars"] = min_stars
        if license:
            params["license"] = license
        if archived == "1":
            params["archived"] = "1"
        if forks == "1":
            params["forks"] = "1"
        if in_readme == "1":
            params["in_readme"] = "1"
            if readme_q.strip():
                params["readme_q"] = readme_q.strip()
        database.save_search(name.strip() or "unnamed", params)
        ViewCache(database).clear()
        return RedirectResponse("/saved", status_code=303)

    @app.post("/saved/delete")
    def delete_saved(name: str = Form(...)) -> RedirectResponse:
        database.delete_saved_search(name)
        ViewCache(database).clear()
        return RedirectResponse("/saved", status_code=303)

    @app.post("/saved/history/clear")
    def clear_history() -> RedirectResponse:
        database.clear_search_history()
        ViewCache(database).clear()
        return RedirectResponse("/saved", status_code=303)

    @app.get("/crawl", response_class=HTMLResponse)
    def crawl_page(request: Request) -> HTMLResponse:
        latest = database.latest_run()
        slices = database.slice_counts(latest["id"]) if latest else {}
        active_job = database.active_crawl_job()
        job_id = request.query_params.get("job")
        job = database.get_crawl_job(job_id) if job_id else active_job
        run = resolve_job_run(database, job)
        if run:
            latest = run
            slices = database.slice_counts(run["id"])
        return templates.TemplateResponse(
            request,
            "crawl.html",
            _context(
                request,
                nav="crawl",
                latest=latest,
                slices=slices,
                active_job=active_job,
                job=job,
                outcome=_crawl_outcome(job, database),
                profiles=sorted(WEB_CRAWL_ALLOWED_PROFILES),
                max_slices=WEB_CRAWL_MAX_SLICES,
                # The steering bounds come from web.crawl, not from the template,
                # so a copy in HTML cannot drift from the value that validates.
                max_min_stars=WEB_CRAWL_MAX_MIN_STARS,
                max_star_ceiling=WEB_CRAWL_MAX_STAR_CEILING,
                max_pages=WEB_CRAWL_MAX_PAGES,
                slice_orders=SLICE_ORDERS,
                license_keys=LICENSE_KEYS,
                # Multi-account support: the page owns add/remove/refresh for
                # stored tokens, so it renders the rows (never raw tokens —
                # list_github_accounts only exposes token_tail).
                accounts=database.list_github_accounts(),
            ),
        )

    @app.post("/crawl")
    def start_crawl(
        request: Request,
        profile: str = Form("ai"),
        max_slices: str = Form("1"),
        max_pages_per_slice: str = Form("1"),
        discovery: str = Form("rest"),
        fetch_readmes: str = Form(""),
        in_readme: str = Form(""),
        include_forks: str = Form(""),
        min_stars: str = Form("0"),
        max_stars: str = Form(""),
        created_after: str = Form(""),
        pushed_after: str = Form(""),
        license: str = Form(""),
        exclude_archived: str = Form(""),
        slice_order: str = Form("stars"),
    ):
        if settings.offline:
            return templates.TemplateResponse(
                request,
                "error.html",
                _context(request, message="Crawls are disabled in offline mode."),
                status_code=503,
            )
        crawl_request = CrawlRequest.from_form(
            profile,
            max_slices,
            max_pages_per_slice,
            discovery,
            fetch_readmes,
            in_readme,
            include_forks,
            min_stars=min_stars,
            max_stars=max_stars,
            created_after=created_after,
            pushed_after=pushed_after,
            license=license,
            exclude_archived=exclude_archived,
            slice_order=slice_order,
        )
        if crawl_request is None:
            return templates.TemplateResponse(
                request,
                "error.html",
                _context(request, message="Invalid crawl options."),
                status_code=400,
            )
        params = crawl_request.as_dict()
        with app.state.crawl_lock:
            job = database.claim_crawl_job(
                uuid.uuid4().hex, crawl_request.profile, params
            )
        if job is None:
            return templates.TemplateResponse(
                request,
                "error.html",
                _context(request, message="A crawl is already running. Please wait."),
                status_code=409,
            )
        runner = getattr(app.state, "crawl_runner", None)
        if runner is not None:
            try:
                runner(job["id"], params)
            except Exception as exc:  # noqa: BLE001 - do not strand the slot
                database.update_crawl_job(
                    job["id"],
                    status="failed",
                    phase="error",
                    error=str(exc),
                    finished_at=utc_now(),
                )
        else:
            threading.Thread(
                target=run_crawl_job,
                args=(settings, job["id"], params, database),
                daemon=True,
            ).start()
        return RedirectResponse(f"/crawl?job={job['id']}", status_code=303)

    # ----------------------------------------------------------------------
    # Multi-account management: stored tokens multiply the crawler's rate
    # limits (each authenticated account gets its own 5,000 core requests per
    # hour and 30 searches per minute). The raw token is never echoed back —
    # the DB layer only exposes token_tail, and these routes keep it that way.
    # ----------------------------------------------------------------------

    @app.post("/crawl/accounts/add")
    def add_account(request: Request, label: str = Form(""), token: str = Form("")):
        label = (label or "").strip()
        token = (token or "").strip()
        # Refused, never coerced: an empty or oversized field is the user's
        # typo, so it comes back as a 400 instead of being silently trimmed.
        if not label or not token or len(label) > 64 or len(token) > 255:
            return templates.TemplateResponse(
                request,
                "error.html",
                _context(
                    request,
                    message=(
                        "Could not add account: a label (1-64 characters) and a "
                        "token (1-255 characters) are both required."
                    ),
                ),
                status_code=400,
            )
        try:
            database.add_github_account(label, token)
        except ValueError as exc:
            # Duplicate label or token: 409, with the DB layer's own sentence
            # (it never repeats the token back, only its tail).
            return templates.TemplateResponse(
                request,
                "error.html",
                _context(request, message=f"Could not add account: {exc}"),
                status_code=409,
            )
        return RedirectResponse("/crawl#accounts", status_code=303)

    @app.post("/crawl/accounts/delete")
    def delete_account(request: Request, account_id: str = Form("")):
        try:
            parsed = int(account_id)
        except (TypeError, ValueError):
            parsed = None
        # Unknown id (or a non-numeric one) is a 404: the row is gone either
        # way, and a friendly error page beats a traceback for a stale tab.
        if parsed is None or not database.delete_github_account(parsed):
            return templates.TemplateResponse(
                request,
                "error.html",
                _context(request, message="No such account to remove."),
                status_code=404,
            )
        return RedirectResponse("/crawl#accounts", status_code=303)

    @app.post("/crawl/accounts/refresh")
    def refresh_accounts(request: Request):
        if settings.offline:
            return templates.TemplateResponse(
                request,
                "error.html",
                _context(
                    request,
                    message="Rate-limit checks are disabled in offline mode.",
                ),
                status_code=503,
            )
        # Same seam as the other routes: an injected client (tests, embedding
        # hosts) wins; otherwise a short-lived client carrying every stored
        # token — it also adds the env token itself, and its /rate_limit rows
        # come back keyed by token_tail.
        injected = getattr(app.state, "client", None)
        try:
            if injected is not None:
                rows = injected.refresh_rate_limits()
            else:
                tokens = database.list_github_account_tokens(include_invalid=True)
                client = GitHubClient(
                    settings, cache=database, tokens=tokens if tokens else None
                )
                try:
                    rows = client.refresh_rate_limits()
                finally:
                    client.close()
        except Exception as exc:  # noqa: BLE001 - network failures get a page
            return templates.TemplateResponse(
                request,
                "error.html",
                _context(
                    request,
                    message=(
                        "Could not check rate limits with GitHub: "
                        f"{exc}. Try again later."
                    ),
                ),
                status_code=502,
            )
        # Persist one row per account, matched by token_tail. An env-only
        # token has no DB row and is skipped; a collision of two identical
        # 4-char tails is not distinguishable from the API response and would
        # update both — acceptable for a local single-user tool.
        by_tail = {
            account["token_tail"]: account["id"]
            for account in database.list_github_accounts()
        }
        for row in rows:
            account_id = by_tail.get(row.get("token_tail"))
            if account_id is None:
                continue
            ok = bool(row.get("ok"))
            # The DB layer's sentinel protocol: None means "leave the stored
            # value alone", UNSET means "write NULL". A good check clears the
            # stale error; a 401 clears the stale counters (a rejected token
            # has no meaningful remaining/limit numbers) and keeps GitHub's
            # own error message.
            database.update_github_account_status(
                account_id,
                status="ok" if ok else "invalid",
                error=UNSET if ok else (row.get("error") or "Token rejected by GitHub."),
                core_remaining=row.get("core_remaining") if ok else UNSET,
                core_limit=row.get("core_limit") if ok else UNSET,
                core_reset=row.get("core_reset") if ok else UNSET,
                search_remaining=row.get("search_remaining") if ok else UNSET,
                search_limit=row.get("search_limit") if ok else UNSET,
                search_reset=row.get("search_reset") if ok else UNSET,
                checked_at=utc_now(),
            )
        return RedirectResponse("/crawl#accounts", status_code=303)

    @app.get("/crawl/status/{job_id}")
    def crawl_status(job_id: str) -> JSONResponse:
        job = database.get_crawl_job(job_id)
        if job is None:
            return JSONResponse({"error": "Unknown crawl job"}, status_code=404)
        run = resolve_job_run(database, job)
        return JSONResponse(
            {
                **job,
                "run": run,
                "slices": database.slice_counts(run["id"]) if run else {},
            }
        )

    def _export_rows(
        request: Request,
    ) -> tuple[list[dict[str, Any]], str, tuple[str, ...]]:
        include_archived = request.query_params.get("archived") == "1"
        include_forks = request.query_params.get("forks") == "1"
        license_name = (
            request.query_params.get("license") or ""
        ).strip().lower() or None
        if request.query_params.get("trends") == "1":
            from ..trends import SORTS, get_trending

            window_key = request.query_params.get("window", "7d")
            window = WINDOW_DAYS.get(window_key, 7)
            sort = request.query_params.get("sort", "most_gained")
            if sort not in SORTS:
                sort = "most_gained"
            rows = get_trending(
                database,
                window=window,
                sort=sort,
                language=request.query_params.get("language") or None,
                min_stars=_int_param(request, "min_stars", 50, 0),
                license=license_name,
                include_archived=include_archived,
                include_forks=include_forks,
                max_fork_ratio=_ratio_param(request),
                active_within_days=_optional_int_param(request, "active_within"),
                keyword=request.query_params.get("keyword") or None,
                min_gain=_optional_int_param(request, "min_gain") or 0,
                limit=_int_param(request, "limit", 1000, 1, 5000),
                complete_only=request.query_params.get("complete") == "1",
                # The breakout ceiling the page applied: without it the export
                # would rank a different pool than the page above it.
                max_stars=_optional_int_param(request, "max_stars"),
            )
            # Whatever the page's export links carry, this implements: with
            # rates=1 the per-day columns are populated, without it they stay
            # empty rather than guessed; with complete=1 the same incomplete
            # rows the page drops are dropped here too.
            rates = request.query_params.get("rates") == "1"
            return (
                _trend_export_rows(rows, window, rates),
                f"Trending {window_key}",
                TREND_COLUMNS,
            )
        if request.query_params.get("leaderboards") == "1":
            # Same parse, same ranking call, same shaping as the page: an
            # unrecognised value is dropped here (never a 500) and the page
            # refuses it, so the export links can only ever carry valid ones.
            period_keys = _leaderboard_period_keys(request, strict=False)
            category_keys = _leaderboard_category_keys(request, strict=False)
            assert period_keys is not None and category_keys is not None
            top = _int_param(request, "top", 10, 1, 50)
            sections = _leaderboard_sections(
                database,
                period_keys=period_keys,
                category_keys=category_keys,
                top=top,
                filters={
                    "min_stars": _int_param(request, "min_stars", 50, 0),
                    "license": license_name,
                    "include_archived": include_archived,
                    "include_forks": include_forks,
                    "max_fork_ratio": _ratio_param(request),
                    "active_within_days": _optional_int_param(request, "active_within"),
                    "min_gain": _optional_int_param(request, "min_gain") or 0,
                },
            )
            return (
                _leaderboard_export_rows(sections),
                "Leaderboards",
                LEADERBOARD_COLUMNS,
            )
        if request.query_params.get("hf") == "1":
            return _export_hf_view(request, database)
        view = request.query_params.get("view") or ""
        # Each view export re-parses the same params the page parsed and calls
        # the same engine function, so the file cannot hold a different ranking
        # than the page above it.
        if view == "languages":
            rows, title = _export_languages_view(request, database)
            return rows, title, VIEW_LANGUAGE_COLUMNS
        if view == "compare":
            rows, title = _export_compare_view(request, database)
            return rows, title, VIEW_COMPARE_COLUMNS
        if view == "new":
            rows, title = _export_new_repos_view(request, database)
            return rows, title, VIEW_NEW_REPOS_COLUMNS
        if view == "keywords":
            rows, title = _export_keywords_view(request, database)
            return rows, title, KEYWORD_COLUMNS
        if view == "watchlist":
            rows, title = _export_watchlist_view(request, database)
            return rows, title, WATCHLIST_COLUMNS
        langs = [lang for lang in request.query_params.getlist("language") if lang]
        row_limit = _int_param(request, "limit", 1000, 1, 5000)
        min_stars = _int_param(request, "min_stars", 0, 0)
        keyword = request.query_params.get("keyword") or None
        query = (request.query_params.get("q") or "").strip()
        in_readme_export = request.query_params.get("in_readme") == "1"
        readme_text = (
            _readme_query(request, request.query_params.get("keyword", "rag"))
            if in_readme_export
            else ""
        )
        # Same pipeline as /search, so the export cannot disagree with the page.
        repos = _local_search_repos(
            database,
            query=query,
            langs=langs,
            in_readme=in_readme_export,
            readme_text=readme_text,
            limit=row_limit,
            min_stars=min_stars,
            license_name=license_name,
            include_archived=include_archived,
            include_forks=include_forks,
            sort=request.query_params.get("sort") or "stars",
            keyword=keyword,
        )
        return (
            database.export_rows_by_ids([repo.id for repo in repos]),
            "Repository index",
            REPO_COLUMNS,
        )

    # ------------------------------------------------------------------
    # Hugging Face: the same questions, asked of a different host. Likes,
    # downloads, and trendingScore replace stars, and growth comes from our
    # own daily snapshots rather than any HF endpoint.
    # ------------------------------------------------------------------
    HF_PAGE_KIND_TABS: tuple[tuple[str, str], ...] = (
        ("model", "Models"),
        ("dataset", "Datasets"),
        ("space", "Spaces"),
    )

    @app.get("/hf", response_class=HTMLResponse)
    def hf_index(request: Request) -> HTMLResponse:
        # Phase 22: the summary counts the whole HF index, so it is read
        # through the cache like the other hub pages.
        def render() -> Response:
            summary = hf_index_summary(database)
            return templates.TemplateResponse(
                request,
                "hf.html",
                _context(
                    request,
                    nav="hf",
                    summary=summary,
                    kind_tabs=HF_PAGE_KIND_TABS,
                    export_csv="/export.csv?hf=1&view=index",
                    export_md="/export.md?hf=1&view=index",
                    export_json="/export.json?hf=1&view=index",
                ),
            )

        return _cached_view(request, VIEW_HF, render)

    @app.get("/hf/trends", response_class=HTMLResponse)
    def hf_trends_page(request: Request) -> HTMLResponse:
        window_key = _view_window_key(request, "window", "7d")
        if window_key is None:
            return _invalid_choice(
                request,
                kind="view",
                param="window",
                unknown=[request.query_params.get("window", "")],
                valid=WINDOW_DAYS,
            )
        window = WINDOW_DAYS[window_key]
        kind = request.query_params.get("kind") or None
        counter = _hf_counter_param(request, kind=kind)
        if counter is None:
            return _invalid_choice(
                request,
                kind="HF",
                param="counter",
                unknown=[request.query_params.get("counter", "")],
                valid=valid_counters(kind or "model"),
            )
        sort = request.query_params.get("sort") or "most_gained"
        if sort not in SORTS:
            return _invalid_choice(
                request,
                kind="view",
                param="sort",
                unknown=[sort],
                valid=SORTS,
            )
        rates = request.query_params.get("rates") == "1"
        complete_only = request.query_params.get("complete") == "1"
        params: dict[str, Any] = {
            "window": window_key,
            "counter": counter,
            "sort": sort,
        }
        if kind:
            params["kind"] = kind
        for name in ("pipeline_tag", "library", "sdk", "keyword"):
            if request.query_params.get(name):
                params[name] = request.query_params[name]
        for name in ("min_likes", "min_gain", "max_value", "limit"):
            if request.query_params.get(name):
                params[name] = request.query_params[name]
        for flag in ("rates", "complete"):
            if request.query_params.get(flag) == "1":
                params[flag] = "1"
        qs = _qs(params)

        # Phase 22: the window differences over hf_daily are the expensive
        # read, so the hf_trends call sits in the cache.
        def render() -> Response:
            rows = hf_trends(
                database,
                counter=counter,
                kind=kind,
                window=window,
                sort=sort,
                pipeline_tag=request.query_params.get("pipeline_tag") or None,
                library_name=request.query_params.get("library") or None,
                sdk=request.query_params.get("sdk") or None,
                min_likes=_int_param(request, "min_likes", 0, 0),
                keyword=request.query_params.get("keyword") or None,
                min_gain=_optional_int_param(request, "min_gain") or 0,
                complete_only=complete_only,
                max_value=_optional_int_param(request, "max_value"),
                limit=_int_param(request, "limit", 50, 1, 200),
            )
            return templates.TemplateResponse(
                request,
                "hf_trends.html",
                _context(
                    request,
                    nav="hf",
                    rows=rows,
                    window=window,
                    window_key=window_key,
                    counter=counter,
                    counter_labels=HF_COUNTER_LABELS,
                    valid_counters_for_kind=valid_counters(kind or "model"),
                    kind=kind or "",
                    sort=sort,
                    sorts=SORTS,
                    rates=rates,
                    complete_only=complete_only,
                    period_options=WINDOWS,
                    kind_options=HF_PAGE_KIND_TABS,
                    export_csv=f"/export.csv?hf=1&view=trends&{qs}",
                    export_md=f"/export.md?hf=1&view=trends&{qs}",
                    export_json=f"/export.json?hf=1&view=trends&{qs}",
                ),
            )

        return _cached_view(request, VIEW_HF, render)

    @app.get("/hf/boards", response_class=HTMLResponse)
    def hf_boards_page(request: Request) -> HTMLResponse:
        keys = _split_csv_param(request, "periods")
        if not keys:
            keys = ["7d"]
        valid = []
        for key in keys:
            if key not in LEADERBOARD_PERIOD_KEYS:
                return _hf_view_error(request, param="period", unknown=[key])
            if key not in valid:
                valid.append(key)
        periods = [LEADERBOARD_PERIOD_KEYS[key] for key in valid]
        category = request.query_params.get("categories") or "pipeline_tags"
        if category not in HF_BOARD_CATEGORY_OPTIONS:
            return _hf_view_error(request, param="category", unknown=[category])
        kind = request.query_params.get("kind") or None
        counter = _hf_counter_param(request, kind=kind)
        if counter is None:
            return _invalid_choice(
                request,
                kind="HF",
                param="counter",
                unknown=[request.query_params.get("counter", "")],
                valid=HF_COUNTERS,
            )
        top = _int_param(request, "top", 10, 1, 50)
        params: dict[str, Any] = {
            "periods": valid,
            "categories": category,
            "counter": counter,
            "top": top,
            "min_likes": _int_param(request, "min_likes", 0, 0),
        }
        for name in ("kind", "pipeline_tag", "library", "sdk", "keyword", "min_gain"):
            if request.query_params.get(name):
                params[name] = request.query_params[name]
        qs = _qs(params)

        # Phase 22: the per-period board rankings are the expensive read, so
        # the hf_boards call sits in the cache.
        def render() -> Response:
            boards = hf_boards(
                database,
                counter=counter,
                periods=periods,
                category=BOARD_CATEGORY_KEYS[category],
                top=top,
                kind=kind,
                pipeline_tag=request.query_params.get("pipeline_tag") or None,
                library_name=request.query_params.get("library") or None,
                sdk=request.query_params.get("sdk") or None,
                min_likes=_int_param(request, "min_likes", 0, 0),
                keyword=request.query_params.get("keyword") or None,
                min_gain=_optional_int_param(request, "min_gain") or 0,
            )
            return templates.TemplateResponse(
                request,
                "hf_boards.html",
                _context(
                    request,
                    nav="hf",
                    boards=boards,
                    counter=counter,
                    counter_labels=HF_COUNTER_LABELS,
                    period_keys=valid,
                    period_days={key: LEADERBOARD_PERIOD_KEYS[key] for key in valid},
                    period_options=WINDOWS,
                    category_keys=[category],
                    category_options=HF_BOARD_CATEGORY_OPTIONS,
                    top=top,
                    top_options=HF_BOARD_TOP_OPTIONS,
                    show_language=category == "kinds",
                    export_csv=f"/export.csv?hf=1&view=boards&{qs}",
                    export_md=f"/export.md?hf=1&view=boards&{qs}",
                    export_json=f"/export.json?hf=1&view=boards&{qs}",
                ),
            )

        return _cached_view(request, VIEW_HF, render)

    @app.get("/hf/repo/{owner}/{name}", response_class=HTMLResponse)
    def hf_repo_page(request: Request, owner: str, name: str) -> HTMLResponse:
        repo_id = f"{owner}/{name}"
        repo = database.get_hf_repo(repo_id)
        if repo is None:
            return templates.TemplateResponse(
                request,
                "error.html",
                _context(
                    request, message=f"No Hugging Face repo indexed as {repo_id!r}."
                ),
                status_code=404,
            )
        today = utc_today()
        counters = valid_counters(repo.kind)
        windows = database.hf_windows(
            repo.repo_id,
            counters,
            HF_WINDOWS,
            today=today,
            created=_parse_hf_date(repo.created_at),
        )
        # One read per counter, oldest first: the Hub reports cumulative values,
        # so the series is the raw evidence behind every window gain above. It is
        # merged into (day, {counter: value}) rows so the template stays a plain
        # loop instead of doing a join.
        raw = {
            counter: hf_counter_series(database, repo.repo_id, counter, today=today)
            for counter in counters
        }
        merged: dict[date, dict[str, int]] = {}
        for counter, days in raw.items():
            for point in days:
                merged.setdefault(point.day, {})[counter] = point.value
        series = sorted(merged.items())[-30:]
        return templates.TemplateResponse(
            request,
            "hf_repo.html",
            _context(
                request,
                nav="",
                repo=repo,
                windows=windows,
                series=series,
                counters=valid_counters(repo.kind),
                counter_labels=HF_COUNTER_LABELS,
                github_repos=[repo.github_full_name] if repo.github_full_name else [],
                window_labels=WINDOW_LABELS,
                export_csv=f"/export.csv?hf=1&view=repo&repo_id={quote(repo.repo_id, safe='')}",
                export_md=f"/export.md?hf=1&view=repo&repo_id={quote(repo.repo_id, safe='')}",
                export_json=f"/export.json?hf=1&view=repo&repo_id={quote(repo.repo_id, safe='')}",
            ),
        )

    # ------------------------------------------------------------------
    # Phase 23: rising applications. "Applications" are Hugging Face
    # Spaces; the category is the Space's sdk; the rise is the counter's
    # relative delta over the window. Both routes parse the same filters
    # through the same helper and render through the same view cache, so the
    # page, the JSON endpoint, and the cache can never disagree about what a
    # request asked for.
    # ------------------------------------------------------------------

    def _apps_filters(
        request: Request, valid_categories: Sequence[str]
    ) -> tuple[Any, str | None]:
        """Parse /apps/trends filters, refusing malformed values with the
        valid list (the same sentence both routes raise)."""
        return parse_app_filters(
            request.query_params, valid_categories=valid_categories
        )

    def _apps_result(filters: Any) -> dict[str, Any]:
        return rising_apps(database, **filters.query_kwargs())

    def _indexed_points(
        row: Any, points: list[tuple[str, int]]
    ) -> list[tuple[str, float]]:
        """Re-express one series in percent of its own window-start baseline.

        The indexed scale's one owner: every value is ``value / baseline``,
        with the zero-baseline convention (denominator at least 1) the engine
        documents, so the chart, the legend, and series.json agree to the
        decimal.
        """
        denominator = max(row.baseline, 1)
        return [(label, round(value / denominator * 100, 2)) for label, value in points]

    @app.get("/apps/trends", response_class=HTMLResponse)
    def apps_trends_page(request: Request) -> HTMLResponse:
        sdk_values = database.hf_sdk_values(kind=RISING_APP_KIND)
        filters, error = _apps_filters(request, sdk_values)
        if filters is None or error is not None:
            return templates.TemplateResponse(
                request,
                "error.html",
                _context(
                    request,
                    message=error or "Invalid filters.",
                    back_url="/apps/trends",
                    back_label="Back to rising apps",
                ),
                status_code=400,
            )
        qs = _qs(filters.url_params())

        def render() -> Response:
            result = _apps_result(filters)
            rows = result["rows"]
            plotted = [
                {
                    "row": row,
                    "color": APP_SERIES_COLORS[index % len(APP_SERIES_COLORS)],
                    "points": bucketize(row.series, filters.bucket),
                }
                for index, row in enumerate(rows)
            ]
            if filters.scale == "indexed":
                plotted = [
                    {
                        "row": entry["row"],
                        "color": entry["color"],
                        "points": _indexed_points(entry["row"], entry["points"]),
                    }
                    for entry in plotted
                ]
            chart = _apps_chart_svg(
                [
                    (entry["row"].repo.repo_id, entry["color"], entry["points"])
                    for entry in plotted
                ],
                counter=filters.counter,
                scale=filters.scale,
            )
            return templates.TemplateResponse(
                request,
                "apps_trends.html",
                _context(
                    request,
                    nav="apps",
                    rows=rows,
                    plotted=plotted,
                    chart=chart,
                    filters=filters,
                    window_options=RISING_APP_WINDOWS,
                    bucket_options=APP_BUCKETS,
                    top_options=APP_TOP_OPTIONS,
                    cap_options=APP_CAP_KEYS,
                    cap_labels={
                        "all": "All per category",
                        "top1": "Top 1",
                        "top3": "Top 3",
                        "top10": "Top 10",
                    },
                    counter_options=APP_COUNTERS,
                    counter_labels=HF_COUNTER_LABELS,
                    scale_options=APP_SCALES,
                    categories=[""] + sdk_values,
                    available_days=result["available_days"],
                    covered_days=result["covered_days"],
                    series_json=f"/apps/trends/series.json?{qs}",
                ),
            )

        return _cached_view(request, VIEW_HF, render)

    @app.get("/apps/trends/series.json")
    def apps_trends_series(request: Request) -> Response:
        filters, error = _apps_filters(
            request, database.hf_sdk_values(kind=RISING_APP_KIND)
        )
        if filters is None or error is not None:
            # Same refusal sentence the page raises, as plain text: parity is
            # the contract, only the response shape differs.
            return PlainTextResponse(error or "Invalid filters.", status_code=400)

        def render() -> Response:
            result = _apps_result(filters)
            payload = {
                "window": filters.window_key,
                "window_days": filters.window,
                "bucket": filters.bucket,
                "top": filters.top,
                "cap": filters.cap_key,
                "counter": filters.counter,
                "category": filters.category,
                "scale": filters.scale,
                "available_days": [day.isoformat() for day in result["available_days"]],
                "covered_days": [day.isoformat() for day in result["covered_days"]],
                "series": [
                    {
                        "repo_id": row.repo.repo_id,
                        "url": row.repo.url,
                        "sdk": row.category,
                        "baseline": row.baseline,
                        "latest": row.latest,
                        "gain": row.gain,
                        "relative_pct": row.relative_pct,
                        "complete": row.complete,
                        "points": [
                            {"bucket": label, "value": value}
                            for label, value in (
                                _indexed_points(
                                    row, bucketize(row.series, filters.bucket)
                                )
                                if filters.scale == "indexed"
                                else bucketize(row.series, filters.bucket)
                            )
                        ],
                    }
                    for row in result["rows"]
                ],
            }
            return JSONResponse(payload)

        return _cached_view(request, VIEW_HF, render)

    @app.get("/export.csv")
    def export_csv(request: Request) -> Response:
        def render() -> Response:
            rows, _, columns = _export_rows(request)
            return PlainTextResponse(
                to_csv(rows, columns=columns),
                media_type="text/csv",
                headers={"Content-Disposition": "attachment; filename=github-tool.csv"},
            )

        return _cached_view(
            request,
            VIEW_EXPORTS,
            render,
            cache_control=CACHE_CONTROL_EXPORTS,
            cacheable=request.query_params.get("view") != "watchlist",
        )

    @app.get("/export.md")
    def export_md(request: Request) -> Response:
        def render() -> Response:
            rows, title, columns = _export_rows(request)
            return PlainTextResponse(
                to_markdown(rows, columns=columns, title=title),
                media_type="text/markdown",
                headers={"Content-Disposition": "attachment; filename=github-tool.md"},
            )

        return _cached_view(
            request,
            VIEW_EXPORTS,
            render,
            cache_control=CACHE_CONTROL_EXPORTS,
            cacheable=request.query_params.get("view") != "watchlist",
        )

    @app.get("/export.json")
    def export_json(request: Request) -> Response:
        def render() -> Response:
            rows, title, _columns = _export_rows(request)
            return JSONResponse(
                {"title": title, "rows": rows},
                headers={
                    "Content-Disposition": "attachment; filename=github-tool.json"
                },
            )

        return _cached_view(
            request,
            VIEW_EXPORTS,
            render,
            cache_control=CACHE_CONTROL_EXPORTS,
            cacheable=request.query_params.get("view") != "watchlist",
        )

    @app.get("/health")
    def health() -> JSONResponse:
        return JSONResponse(
            {
                "status": "ok",
                "repos": database.count_repos(),
                "offline": settings.offline,
                "authenticated": settings.authenticated,
            }
        )

    @app.exception_handler(GitHubError)
    def handle_github_error(request: Request, exc: GitHubError) -> HTMLResponse:
        return templates.TemplateResponse(
            request, "error.html", _context(request, message=str(exc)), status_code=502
        )

    @app.exception_handler(InvalidExportParam)
    def handle_invalid_export_param(
        request: Request, exc: InvalidExportParam
    ) -> HTMLResponse:
        return templates.TemplateResponse(
            request, "error.html", _context(request, message=str(exc)), status_code=400
        )

    return app


app = create_app()
