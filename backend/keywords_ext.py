"""Custom-keyword planning merge for the crawler backend.

Per docs/backend-architecture.md the producer plans each run from the builtin
``github_tool.keywords.KEYWORDS`` map PLUS the admin panel's ``custom_keywords``
table rows, so an operator can aim the next crawl without a code change. This
module is the single merge point: it turns every custom row into a
``github_tool.keywords.Keyword`` so the producer's planner only ever sees one
type. It lives under ``backend/admin`` because the admin panel owns the
custom_keywords lifecycle end to end (schema addition, CRUD routes, merge).
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from github_tool.keywords import KEYWORDS, Keyword

if TYPE_CHECKING:  # pragma: no cover - typing only, keeps the import graph light
    from github_tool.db import Database


def _slug_for(label: str) -> str:
    """A stable, URL-safe slug derived from a custom keyword's label.

    Mirrors the slug style the builtin map uses (lowercase, hyphen-separated)
    closely enough that a custom row cannot be confused with a page parameter,
    while the ``custom:`` prefix keeps a custom slug from ever colliding with a
    builtin one even when an operator names a keyword "AI".
    """
    base = re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-") or "custom"
    return f"custom-{base}"


def custom_row_to_keyword(row: dict) -> Keyword:
    """Project one ``custom_keywords`` row into a planner Keyword."""
    return Keyword(
        name=row["label"],
        slug=_slug_for(row["label"]),
        topic=row["topic"] or None,
        phrases=tuple(row["phrases"] or ()),
        description="Custom keyword (admin panel)",
    )


def get_plan_keywords(database: "Database | None" = None) -> list[Keyword]:
    """Builtin KEYWORDS plus the DB's custom rows, as one planning list.

    Custom rows are appended after the builtins (so the builtin crawl order is
    stable across runs) and win slug collisions, since a custom keyword with
    the same slug is an explicit operator override. A None or broken database
    is degraded, not fatal: the builtin map alone still plans a valid run.
    """
    merged: dict[str, Keyword] = {k.slug: k for k in KEYWORDS}
    if database is not None:
        try:
            rows = database.list_custom_keywords()
        except Exception:  # noqa: BLE001 - planning must not die on a bad DB
            rows = []
        for row in rows:
            keyword = custom_row_to_keyword(row)
            merged[keyword.slug] = keyword
    return list(merged.values())
