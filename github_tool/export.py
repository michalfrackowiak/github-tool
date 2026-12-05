"""Phase 5: CSV and Markdown export."""

from __future__ import annotations

import csv
import io
from pathlib import Path
from typing import Any, Iterable


REPO_COLUMNS = (
    "id",
    "full_name",
    "url",
    "description",
    "language",
    "stars",
    "forks",
    "license",
    "created_at",
    "pushed_at",
    "archived",
    "fork",
)

# Fixed reference windows behind the per-day rate columns. They do NOT follow
# the selected ranking window, so "per_day_7d" means the same thing on every
# screen and in every export. Shared by the web and CLI export builders so the
# two cannot drift apart.
TREND_RATE_FIELDS: tuple[tuple[str, int], ...] = (
    ("per_day_1d", 1),
    ("per_day_7d", 7),
    ("per_day_30d", 30),
)

TREND_COLUMNS = (
    "rank",
    "full_name",
    "url",
    "language",
    "stars",
    "forks",
    "gain",
    "fork_ratio",
    "relative_growth",
    "acceleration",
    # This row's percentile inside its own language for the applied sort, so a
    # rank means something relative to the language rather than to the page.
    "language_percentile",
    *(name for name, _days in TREND_RATE_FIELDS),
    "is_new",
    "license",
)

# Phase 14 views. They live here, next to TREND_COLUMNS, because the web export
# and the CLI --json output both emit them and a test pins the two together.
VIEW_LANGUAGE_COLUMNS = (
    "language",
    "window",
    "rank",
    "full_name",
    "url",
    "stars",
    "gain",
    "complete",
)

VIEW_COMPARE_COLUMNS = (
    "side",
    "window",
    "rank",
    "full_name",
    "url",
    "language",
    "stars",
    "gain",
    "complete",
)

VIEW_NEW_REPOS_COLUMNS = (
    "rank",
    "full_name",
    "url",
    "language",
    "stars",
    "forks",
    "created_at",
    "license",
)

# Phase 17: one row per (period, keyword) from ``trends.keyword_rankings()``.
# The keys and their order are exactly what that function returns, so the web
# page, its CSV/Markdown/JSON exports, and ``github-tool keyword-rankings
# --json`` emit the same rows in the same order without a second shaping step.
KEYWORD_COLUMNS = (
    "period",
    "keyword",
    "name",
    "pool",
    "total_gain",
    "avg_gain",
    "rising",
    "new_repos",
    "complete",
    "best_repo",
    "best_gain",
)

# Phase 19: one row per watched repo from ``trends.watchlist_digest()``. Same
# rule as KEYWORD_COLUMNS: the keys and their order are exactly what the engine
# returns, so the /watchlist page, its CSV/Markdown/JSON exports, and
# ``github-tool watch digest --json`` emit the same rows without reshaping.
WATCHLIST_COLUMNS = (
    "full_name",
    "url",
    "language",
    "stars",
    "note",
    "gain_1d",
    "gain_7d",
    "gain_30d",
    "complete_1d",
    "complete_7d",
    "complete_30d",
    "stale",
)


def _clean(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "yes" if value else "no"
    return str(value).replace("\r", " ").replace("\n", " ").strip()


def _csv_safe(value: Any) -> str:
    text = _clean(value)
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text
    return text


def to_csv(rows: Iterable[dict[str, Any]], columns: Iterable[str] | None = None) -> str:
    rows = list(rows)
    if columns is None:
        columns = REPO_COLUMNS if not rows else tuple(rows[0].keys())
    columns = list(columns)
    buffer = io.StringIO()
    writer = csv.DictWriter(
        buffer, fieldnames=columns, extrasaction="ignore", lineterminator="\n"
    )
    writer.writeheader()
    for row in rows:
        writer.writerow({c: _csv_safe(row.get(c)) for c in columns})
    return buffer.getvalue()


def _md_cell(value: Any) -> str:
    return _clean(value).replace("|", "\\|")


def to_markdown(
    rows: Iterable[dict[str, Any]],
    columns: Iterable[str] | None = None,
    title: str = "GitHub-Tool export",
) -> str:
    rows = list(rows)
    if columns is None:
        columns = REPO_COLUMNS if not rows else tuple(rows[0].keys())
    columns = list(columns)
    lines = [f"# {title}", ""]
    if not rows:
        lines.append("_No rows._")
        return "\n".join(lines) + "\n"
    lines.append("| " + " | ".join(c.replace("_", " ").title() for c in columns) + " |")
    lines.append("|" + "|".join("---" for _ in columns) + "|")
    for row in rows:
        cells = []
        for c in columns:
            value = _clean(row.get(c))
            if c == "url" and value:
                value = f"[link]({value})"
            cells.append(_md_cell(value))
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"


def write_export(
    rows: Iterable[dict[str, Any]], path: str | Path, fmt: str = "csv", **kwargs: Any
) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if fmt == "csv":
        text = to_csv(rows, **kwargs)
    elif fmt in {"md", "markdown"}:
        text = to_markdown(rows, **kwargs)
    else:
        raise ValueError(f"Unsupported export format: {fmt!r}")
    path.write_text(text, encoding="utf-8")
    return path
