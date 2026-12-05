"""Phase 20: Atom feeds for the trend rankings.

One builder, used by the web route; the CLI prints the feed URL and never
renders the XML. The rows come from ``trends.get_trending`` — the same owner
the page and its exports use — so a feed can never rank differently than the
page whose filters produced its URL. ``TrendFilters`` is the one owner of the
feed's URL vocabulary: the web autodiscovery link and the CLI's
``trends --feed-url`` both go through it, so they can never name different
params for the same filters.

Honesty rules carried over from the rest of the trend engine:

- Entry IDs are derived from the repo's HTML URL plus the window key, so two
  renders over unchanged data produce identical XML and a reader treats the
  same repo in the same window as the same entry across refreshes. The URL
  portion is percent-encoded so the ID stays legal under the stricter
  RFC 2141 reading and never trips a naive URN parser on the ``/``'s NSS).
- ``updated`` comes from the snapshot data the ranking already read (the
  ``latest_snapshot_by_id`` out-param), never from wall-clock render time: a
  re-render with unchanged data changes nothing. When the ranking holds no
  snapshots at all, ``updated`` falls back to the newest ``pushed_at`` the
  ranked repos carry — stored data again, never the clock — and is omitted
  only when nothing is stored to derive it from (no rows, no snapshots),
  where any day would be a fabrication.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any, Mapping
from urllib.parse import quote, urlencode
from xml.etree import ElementTree as ET

from .trends import TrendRow, window_is_complete

ATOM_NS = "http://www.w3.org/2005/Atom"

# The one place the entry URN is spelled out, so the feed, the tests, and any
# future consumer agree on what "stable" means. The URL is the repo's HTML URL
# (stable across our re-crawls), the window key pins the ranking window: the
# same repo in the same window is always the same entry.
ENTRY_ID_PREFIX = "urn:github-tool:trends"

FEED_PATH = "/feeds/trends.xml"


def trend_entry_id(window_key: str, repo_url: str) -> str:
    # The URL portion is percent-encoded: while RFC 8141's NSS grammar does
    # admit ``/``, RFC 2141 does not and naive URN parsers choke on it, so
    # encoding (with ``:`` kept) keeps the ID stable and universally safe.
    return f"{ENTRY_ID_PREFIX}:{window_key}:{quote(repo_url, safe=':')}"


def _stored_day(value: str | None) -> date | None:
    """The date part of a stored ISO timestamp, or None when undated."""
    if not value:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


@dataclass(frozen=True)
class TrendFilters:
    """The parsed /trends filter set, shared by the page and the feed.

    The values are exactly what ``trends.get_trending`` accepts; ``window_key``
    travels next to ``window`` because the URL (and the entry IDs) spell the
    window as a key, not a day count.
    """

    window_key: str
    window: int
    sort: str
    language: str | None = None
    min_stars: int = 50
    max_stars: int | None = None
    license_name: str | None = None
    keyword: str | None = None
    include_archived: bool = False
    include_forks: bool = False
    rates: bool = False
    max_fork_ratio: float | None = None
    active_within: int | None = None
    min_gain: int | None = None
    limit: int = 100
    complete_only: bool = False

    def query_kwargs(self) -> dict[str, Any]:
        """Keyword arguments for ``trends.get_trending`` — one call owner."""
        return {
            "window": self.window,
            "sort": self.sort,
            "language": self.language,
            "min_stars": self.min_stars,
            "license": self.license_name,
            "include_archived": self.include_archived,
            "include_forks": self.include_forks,
            "max_fork_ratio": self.max_fork_ratio,
            "active_within_days": self.active_within,
            "keyword": self.keyword,
            "min_gain": self.min_gain if self.min_gain is not None else 0,
            "limit": self.limit,
            "complete_only": self.complete_only,
            "max_stars": self.max_stars,
        }

    def url_params(self) -> dict[str, str]:
        """The URL vocabulary: the same names the /trends page puts in links."""
        params: dict[str, str] = {
            "window": self.window_key,
            "sort": self.sort,
            # ``min_stars`` always travels: dropping 0 would silently reinstate
            # the engine's default of 50, the same rule the export links use.
            "min_stars": str(self.min_stars),
        }
        if self.language:
            params["language"] = self.language
        if self.max_stars is not None:
            params["max_stars"] = str(self.max_stars)
        if self.license_name:
            params["license"] = self.license_name
        if self.keyword:
            params["keyword"] = self.keyword
        if self.include_archived:
            params["archived"] = "1"
        if self.include_forks:
            params["forks"] = "1"
        if self.rates:
            params["rates"] = "1"
        if self.complete_only:
            params["complete"] = "1"
        if self.max_fork_ratio is not None:
            params["max_fork_ratio"] = str(self.max_fork_ratio)
        if self.active_within is not None:
            params["active_within"] = str(self.active_within)
        # Opt-in like on the page: an unset min_gain is the engine default, so
        # the URL must not advertise a filter nobody applied (0 is that same
        # default, so it is dropped rather than carried).
        if self.min_gain:
            params["min_gain"] = str(self.min_gain)
        params["limit"] = str(self.limit)
        return params

    def _query(self) -> str:
        return urlencode([(k, v) for k, v in self.url_params().items() if v != ""])

    def feed_url(self) -> str:
        """The feed URL for these filters — pure string work, no fetch, no DB."""
        return f"{FEED_PATH}?{self._query()}"

    def page_url(self) -> str:
        """The HTML page with the same filters, for the feed's alternate link."""
        return f"/trends?{self._query()}"


def _atom(tag: str) -> str:
    return f"{{{ATOM_NS}}}{tag}"


def trends_feed_xml(
    rows: list[TrendRow],
    *,
    filters: TrendFilters,
    self_url: str,
    latest_snapshot_by_id: Mapping[int, date] | None = None,
) -> str:
    """Render ranked trend rows as an Atom feed document.

    ``self_url`` must be the feed's own path plus the query it was requested
    with, so a reader subscribed to a filtered feed re-requests exactly the
    ranking that URL names.
    """
    snapshots = dict(latest_snapshot_by_id or {})
    # The feed's own updated is the day the index last observed any ranked
    # repo — not the render time, which would mark every poll as an update.
    # With no snapshots at all, the newest pushed_at the ranked rows carry is
    # the same kind of stored observation; only when nothing is stored is the
    # element omitted, because any day would be invented.
    observed = sorted(snapshots.values()) if snapshots else []
    if not observed:
        observed = [
            day
            for day in (_stored_day(row.repo.pushed_at) for row in rows)
            if day is not None
        ]
    feed_updated = observed[-1] if observed else None

    ET.register_namespace("", ATOM_NS)
    feed = ET.Element(_atom("feed"))
    ET.SubElement(feed, _atom("title")).text = (
        f"GitHub-Tool trending repos — {filters.window_key} window, "
        f"sorted by {filters.sort}"
    )
    ET.SubElement(
        feed, _atom("id")
    ).text = f"{ENTRY_ID_PREFIX}:feed:{filters.window_key}:{filters.sort}"
    if feed_updated is not None:
        ET.SubElement(feed, _atom("updated")).text = feed_updated.isoformat()
    ET.SubElement(
        feed,
        _atom("link"),
        {"rel": "self", "type": "application/atom+xml", "href": self_url},
    )
    ET.SubElement(
        feed,
        _atom("link"),
        {"rel": "alternate", "type": "text/html", "href": filters.page_url()},
    )
    ET.SubElement(feed, _atom("generator")).text = "GitHub-Tool"
    # RFC 4287 §4.1.1: a feed-level author for the software that rendered it,
    # so entries without their own author still have an authoritative one.
    feed_author = ET.SubElement(feed, _atom("author"))
    ET.SubElement(feed_author, _atom("name")).text = "GitHub-Tool"

    for row in rows:
        repo = row.repo
        entry = ET.SubElement(feed, _atom("entry"))
        ET.SubElement(entry, _atom("title")).text = repo.full_name
        ET.SubElement(entry, _atom("id")).text = trend_entry_id(
            filters.window_key, repo.url
        )
        ET.SubElement(
            entry,
            _atom("link"),
            {"rel": "alternate", "type": "text/html", "href": repo.url},
        )
        # An entry the index holds no snapshot for shares the feed's updated:
        # the honest statement is "last observed when the index last looked",
        # not a fabricated per-repo day.
        entry_updated = snapshots.get(repo.id, feed_updated)
        if entry_updated is not None:
            # RFC 4287 §4.2.2 requires a non-empty entry updated; when nothing
            # stored can date the repo, the element is omitted — an invented
            # day would be worse than an omitted one.
            ET.SubElement(entry, _atom("updated")).text = entry_updated.isoformat()
        complete = window_is_complete(row, filters.window)
        ET.SubElement(entry, _atom("summary")).text = (
            f"{row.gain(filters.window):+d} stars over {filters.window_key} "
            f"({'complete' if complete else 'incomplete'} history), "
            f"{repo.stars:,} total"
        )
        if repo.language:
            ET.SubElement(entry, _atom("category"), {"term": repo.language})

    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        + ET.tostring(feed, encoding="unicode")
        + "\n"
    )
