"""Phase 3 crawler: resumable crawl runs over planned search slices.

A crawl run is a set of query slices (one per keyword variant, language and
star bucket) that is persisted up front. Each page is checkpointed so a run can
be interrupted at any point and resumed without re-planning or losing work.
Repositories are keyed by their numeric GitHub id, so the same repo can appear
in many slices and still be stored once.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, fields
from datetime import date, datetime, timezone
import hashlib
import json
import logging
import time
from typing import Any, Callable

from . import keywords
from .config import Settings
from .db import Database
from .models import utc_today
from .planner import DEFAULT_MAX_SLICES, QuerySlice, plan_slices

MAX_SEARCH_RESULTS = 1000
MAX_PAGES = 10
GRAPHQL_PER_PAGE = 100

# --------------------------------------------------------------------- steering
# Valid --order-by values. ``best-match`` is GitHub's own default: omitting the
# ``sort`` parameter entirely, which is a different request from sorting by
# stars and must stay selectable rather than approximated.
SLICE_ORDERS: tuple[str, ...] = ("stars", "updated", "best-match")

# What each order means on the REST call. The GraphQL search mutation has no
# sort field, so ``None`` means "omit sort/order" and nothing else can.
REST_SORT_BY_ORDER_BY: dict[str, tuple[str | None, str | None]] = {
    "stars": ("stars", "desc"),
    "updated": ("updated", "desc"),
    "best-match": (None, None),
}

# The license keys GitHub's ``license:`` search qualifier actually accepts.
# Verified live against ``GET /search/repositories?q=license:<key>``: a key the
# search index does not know returns HTTP 422 "An invalid license was specified"
# rather than degrading to a text search, so an over-permissive allowlist would
# only push the failure to the first planning request instead of the local flag
# check. Keys GitHub's *license picker* publishes but its *search* rejects are
# deliberately absent (apache-1.1, cdla-permissive-2.0, cdla-sharing-1.0,
# mpl-1.1, noassertion, python-2.0, zpl-2.1 — all confirmed 422 on 2026-11-30).
LICENSE_KEYS: tuple[str, ...] = (
    "afl-3.0",
    "agpl-3.0",
    "apache-2.0",
    "artistic-2.0",
    "bsd-2-clause",
    "bsd-3-clause",
    "bsd-3-clause-clear",
    "bsl-1.0",
    "cc0-1.0",
    "cc-by-4.0",
    "cc-by-sa-4.0",
    "cecill-2.1",
    "ecl-2.0",
    "epl-1.0",
    "epl-2.0",
    "eupl-1.1",
    "eupl-1.2",
    "gpl-2.0",
    "gpl-3.0",
    "isc",
    "lgpl-2.1",
    "lgpl-3.0",
    "lppl-1.3c",
    "mit",
    "mit-0",
    "mpl-2.0",
    "ms-pl",
    "ms-rl",
    "osl-3.0",
    "postgresql",
    "unlicense",
    "upl-1.0",
    "wtfpl",
    "zlib",
)

DEFAULT_COUNT_CALLS_PER_CELL = 24
DEFAULT_KEYWORD_WEIGHT = 1


def parse_iso_date(value: str | date | None) -> date | None:
    """Parse a ``YYYY-MM-DD`` recency floor, refusing anything else.

    A bad date is an error, never a silently ignored qualifier: an ignored
    ``--pushed-after`` would widen the crawl the user asked to narrow.
    """
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        raise ValueError(
            f"Expected a YYYY-MM-DD date, got the timestamp {value.isoformat()}"
        )
    if isinstance(value, date):
        return value
    try:
        parsed = date.fromisoformat(str(value).strip())
    except ValueError:
        raise ValueError(
            f"Invalid date {value!r}; expected YYYY-MM-DD (for example 2026-09-01)"
        ) from None
    # The docstring and the error message both promise YYYY-MM-DD, so the
    # compact ISO spelling (``20260901``) is refused rather than accepted and
    # silently re-formatted into a qualifier the user did not type.
    if str(value).strip() != parsed.isoformat():
        raise ValueError(
            f"Invalid date {value!r}; expected YYYY-MM-DD (for example 2026-09-01)"
        )
    return parsed


@dataclass(frozen=True)
class CrawlOptions:
    """The steering for one crawl run, validated in one place.

    Every option here is forwarded to :func:`github_tool.planner.compose_query`
    (query steering), to the REST/GraphQL slice runner (``slice_order``,
    ``max_pages_per_slice``) or to both. A new option is one field plus one
    clause in ``compose_query`` — there is no second place a qualifier can be
    emitted or forgotten.
    """

    min_stars: int = 0
    max_stars: int | None = None
    created_after: date | None = None
    pushed_after: date | None = None
    license: str | None = None
    exclude_archived: bool = False
    max_pages_per_slice: int | None = None
    slice_order: str = SLICE_ORDERS[0]
    in_readme: bool = False
    include_forks: bool = False

    def __post_init__(self) -> None:
        if self.min_stars < 0:
            raise ValueError(f"min_stars must not be negative, got {self.min_stars}")
        if self.max_stars is not None:
            if self.max_stars < 0:
                raise ValueError(
                    f"max_stars must not be negative, got {self.max_stars}"
                )
            if self.max_stars < self.min_stars:
                raise ValueError(
                    f"max_stars ({self.max_stars}) is below min_stars "
                    f"({self.min_stars}); a ceiling below the floor matches nothing"
                )
        for name in ("created_after", "pushed_after"):
            value = getattr(self, name)
            if value is None:
                continue
            if isinstance(value, datetime) or not isinstance(value, date):
                raise ValueError(f"{name} must be a YYYY-MM-DD date, got {value!r}")
            if value > utc_today():
                raise ValueError(
                    f"{name} {value.isoformat()} is in the future; "
                    "no repo can match a floor that has not arrived yet"
                )
        if self.license is not None:
            key = str(self.license).strip().lower()
            if key not in LICENSE_KEYS:
                raise ValueError(
                    f"Unknown license {self.license!r}; valid license keys: "
                    + ", ".join(LICENSE_KEYS)
                )
            object.__setattr__(self, "license", key)
        if self.slice_order not in SLICE_ORDERS:
            raise ValueError(
                f"Unknown slice order {self.slice_order!r}; valid values: "
                + ", ".join(SLICE_ORDERS)
            )
        if self.max_pages_per_slice is not None and self.max_pages_per_slice < 1:
            raise ValueError(
                f"max_pages_per_slice must be at least 1, got {self.max_pages_per_slice}"
            )

    @property
    def rest_sort(self) -> tuple[str | None, str | None]:
        """The ``(sort, order)`` pair this order means on the REST call."""
        return REST_SORT_BY_ORDER_BY[self.slice_order]

    def as_dict(self) -> dict[str, Any]:
        return {
            "min_stars": self.min_stars,
            "max_stars": self.max_stars,
            "created_after": (
                None if self.created_after is None else self.created_after.isoformat()
            ),
            "pushed_after": (
                None if self.pushed_after is None else self.pushed_after.isoformat()
            ),
            "license": self.license,
            "exclude_archived": self.exclude_archived,
            "max_pages_per_slice": self.max_pages_per_slice,
            "slice_order": self.slice_order,
            "in_readme": self.in_readme,
            "include_forks": self.include_forks,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CrawlOptions:
        """Rebuild options from stored form values, parsing the date strings."""
        known = {f.name for f in fields(cls)}
        raw = {key: value for key, value in dict(data).items() if key in known}
        return cls(
            min_stars=int(raw.get("min_stars") or 0),
            max_stars=(
                None if raw.get("max_stars") in (None, "") else int(raw["max_stars"])
            ),
            created_after=parse_iso_date(raw.get("created_after")),
            pushed_after=parse_iso_date(raw.get("pushed_after")),
            license=raw.get("license") or None,
            exclude_archived=bool(raw.get("exclude_archived")),
            max_pages_per_slice=(
                None
                if raw.get("max_pages_per_slice") in (None, "")
                else int(raw["max_pages_per_slice"])
            ),
            slice_order=raw.get("slice_order") or SLICE_ORDERS[0],
            in_readme=bool(raw.get("in_readme")),
            include_forks=bool(raw.get("include_forks")),
        )

    def summary(self) -> str:
        """One line naming every applied option, for --dry-run/--plan-only."""
        return (
            f"min_stars={self.min_stars} max_stars={self.max_stars} "
            f"created_after={_iso(self.created_after)} pushed_after={_iso(self.pushed_after)} "
            f"license={self.license or '-'} exclude_archived={str(self.exclude_archived).lower()} "
            f"in_readme={str(self.in_readme).lower()} "
            f"include_forks={str(self.include_forks).lower()} "
            f"order_by={self.slice_order} sample_pages={self.max_pages_per_slice or '-'}"
        )


def _iso(value: date | None) -> str:
    return value.isoformat() if value is not None else "-"


class DryRunClient:
    """Stands in for the API client during a request-free plan.

    Any attribute access is a defect: a dry run that reaches the network would
    burn the 30/min search budget on what the user asked to only preview.
    """

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"a dry plan must not call client.{name}()")


def count_call_caps(
    crawl_profile: keywords.CrawlProfile,
    *,
    count_budget: int | None = None,
) -> dict[str, int]:
    """Per-keyword count-call caps that together respect a run-level budget.

    ``Crawler.plan_profile`` used to give every keyword x language x variant
    cell its own 24-call budget, so a wide profile could spend thousands of
    count requests on one run. A run-level budget is split across the profile's
    keywords **by weight** (heavier keywords keep a larger cap), then across
    that keyword's cells, floored at one call so no keyword is starved into
    emitting nothing but overflow slices.
    """
    budget = (
        count_budget if count_budget is not None else crawl_profile.count_call_budget
    )
    languages = max(1, len(crawl_profile.language_budget()))
    weights = crawl_profile.keyword_weights or {}
    total_weight = (
        sum(
            max(1, int(weights.get(slug, DEFAULT_KEYWORD_WEIGHT)))
            for slug in crawl_profile.keywords
        )
        or 1
    )
    caps: dict[str, int] = {}
    for slug in crawl_profile.keywords:
        weight = max(1, int(weights.get(slug, DEFAULT_KEYWORD_WEIGHT)))
        cells = max(1, languages * len(keyword_variants(slug)))
        if budget is None:
            cap = DEFAULT_COUNT_CALLS_PER_CELL
        else:
            share = max(1, budget * weight // total_weight)
            cap = max(1, min(DEFAULT_COUNT_CALLS_PER_CELL, share // cells))
        caps[slug] = cap
    return caps


def keyword_variants(slug: str) -> tuple[str, ...]:
    """The query variants one keyword expands to (topic plus phrases)."""
    keyword = keywords.KEYWORD_BY_SLUG.get(slug) or keywords.get_keyword(slug)
    return tuple(keyword.variants())


def projected_count_calls(
    crawl_profile: keywords.CrawlProfile, *, count_budget: int | None = None
) -> int:
    """Worst-case count calls one run of this profile can spend.

    This is the number ``--dry-run`` reports before any request is made. It is
    an upper bound: shared memoization across variants can only lower it.
    """
    caps = count_call_caps(crawl_profile, count_budget=count_budget)
    languages = max(1, len(crawl_profile.language_budget()))
    return sum(caps[slug] * languages * len(keyword_variants(slug)) for slug in caps)


def projected_slices(
    crawl_profile: keywords.CrawlProfile, *, slice_cap: int | None = None
) -> int:
    """Worst-case slice count for one run: one per query, split up to the cap."""
    languages = max(1, len(crawl_profile.language_budget()))
    cap = slice_cap if slice_cap is not None else DEFAULT_MAX_SLICES
    queries = sum(
        languages * len(keyword_variants(slug)) for slug in crawl_profile.keywords
    )
    return queries * max(1, cap)


def _utc_now() -> str:
    return (
        datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    )


@dataclass
class CrawlSummary:
    run_id: str
    profile: str
    status: str  # completed | paused | failed | already_done
    slices_total: int = 0
    slices_done: int = 0
    pages_fetched: int = 0
    repos_seen: int = 0
    repos_inserted: int = 0
    repos_updated: int = 0
    readmes_fetched: int = 0
    readmes_not_modified: int = 0
    error: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "profile": self.profile,
            "status": self.status,
            "slices_total": self.slices_total,
            "slices_done": self.slices_done,
            "pages_fetched": self.pages_fetched,
            "repos_seen": self.repos_seen,
            "repos_inserted": self.repos_inserted,
            "repos_updated": self.repos_updated,
            "readmes_fetched": self.readmes_fetched,
            "readmes_not_modified": self.readmes_not_modified,
            "error": self.error,
        }


@dataclass
class _Stats:
    pages_fetched: int = 0
    repos_seen: int = 0
    repos_inserted: int = 0
    repos_updated: int = 0
    readmes_fetched: int = 0
    readmes_not_modified: int = 0


class Crawler:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        client,
        *,
        logger: logging.Logger | None = None,
        sleep=time.sleep,
    ):
        self.settings = settings
        self.db = db
        self.client = client
        self.logger = logger or logging.getLogger("github_tool.crawler")
        self._sleep = sleep

    def _on_index_changed(self, *, warm: bool = True) -> None:
        """Phase 22.2/22.3: a crawl just changed the index.

        The rendered-view cache is dropped (its pages now describe stale
        math), and a daemon thread pre-renders the hot set into the shared
        ``view_cache`` table. When the crawl ran outside the server process,
        the cache table still lives in the same SQLite database, so the
        running server picks the warm entries up on its next request.
        Every failure is logged, never raised: a crawl result must never be
        lost to a cache problem.
        """
        try:
            from .viewcache import ViewCache

            cleared = ViewCache(self.db).clear()
            self.logger.info(
                "crawl changed the index; cleared %d cached views", cleared
            )
        except Exception:  # noqa: BLE001 - logged, never raised
            self.logger.exception("clearing the view cache after a crawl failed")
        if not warm:
            return
        try:
            from .viewcache import prewarm_in_background

            prewarm_in_background(self.settings, self.db)
        except Exception:  # noqa: BLE001 - logged, never raised
            self.logger.exception("starting the view prewarm after a crawl failed")

    # ------------------------------------------------------------- planning
    def plan_profile(
        self,
        profile: str,
        *,
        options: CrawlOptions | None = None,
        dry: bool = False,
        count_budget: int | None = None,
        slice_cap: int | None = None,
    ) -> list[QuerySlice]:
        """Plan every keyword variant x language slice for a crawl profile.

        ``options`` carries the steering and is forwarded whole to
        :func:`planner.plan_slices`, which forwards it to ``compose_query`` —
        the only place a qualifier is emitted. ``min_stars`` falls back to the
        profile's own floor when the caller left it at 0, which is how a profile
        keeps its default while ``--min-stars`` still overrides it.

        ``dry=True`` plans without a count function, so no request is made: the
        result is the composed base query per keyword x language x variant.
        ``count_budget``/``slice_cap`` override the profile's run-level count
        budget and per-query slice cap.
        """
        crawl_profile = keywords.PROFILES.get(profile)
        if crawl_profile is None:
            raise ValueError(f"Unknown crawl profile: {profile!r}")
        options = options if options is not None else CrawlOptions()
        floor = options.min_stars if options.min_stars > 0 else crawl_profile.min_stars
        if options.max_stars is not None and options.max_stars < floor:
            raise ValueError(
                f"max_stars ({options.max_stars}) is below the {profile} profile "
                f"floor of {floor} stars; a ceiling below the floor matches nothing"
            )
        if slice_cap is not None and slice_cap < 1:
            raise ValueError(f"slice_cap must be at least 1, got {slice_cap}")

        caps = count_call_caps(crawl_profile, count_budget=count_budget)
        languages = crawl_profile.language_budget()
        count_fn = None if dry else self.client.count_search
        seen: set[str] = set()
        memo: dict[str, int] = {}
        slices: list[QuerySlice] = []
        for slug in crawl_profile.ordered_keywords():
            keyword = keywords.KEYWORD_BY_SLUG.get(slug) or keywords.get_keyword(slug)
            for language in languages:
                for variant in keyword.variants():
                    for sl in plan_slices(
                        slug,
                        language,
                        count_fn,
                        base_query=variant,
                        min_stars=floor,
                        max_stars=options.max_stars,
                        created_after=options.created_after,
                        pushed_after=options.pushed_after,
                        license=options.license,
                        exclude_archived=options.exclude_archived,
                        max_count_calls=caps[slug],
                        max_slices=slice_cap
                        if slice_cap is not None
                        else DEFAULT_MAX_SLICES,
                        memo=memo,
                        in_readme=options.in_readme,
                        include_forks=options.include_forks,
                    ):
                        if sl.query in seen:
                            continue
                        seen.add(sl.query)
                        slices.append(sl)
        self.logger.info(
            "planned %d slices for profile %s (%d keywords x %d languages)",
            len(slices),
            profile,
            len(crawl_profile.ordered_keywords()),
            len(languages),
        )
        return slices

    # ------------------------------------------------------------------ run
    def run(
        self,
        profile: str = "default",
        *,
        options: CrawlOptions | None = None,
        resume: str | None = None,
        fetch_readmes: bool | None = None,
        discovery: str = "rest",
        max_slices: int | None = None,
        max_pages_per_slice: int | None = None,
        count_budget: int | None = None,
        slice_cap: int | None = None,
        on_run_start: Callable[[str], None] | None = None,
        on_progress: Callable[[str], None] | None = None,
    ) -> CrawlSummary:
        """Run (or resume) a crawl profile.

        ``options`` is the steering; on a resume the persisted slice queries
        already carry it, so only ``slice_order``/``max_pages_per_slice`` still
        apply to fetching. An explicit ``max_pages_per_slice`` overrides the
        value inside ``options`` (the web worker passes it separately).
        """
        if discovery not in {"rest", "graphql"}:
            raise ValueError(f"Unknown discovery mode: {discovery!r}")
        options = options if options is not None else CrawlOptions()
        page_cap = (
            options.max_pages_per_slice
            if max_pages_per_slice is None
            else max_pages_per_slice
        )
        if page_cap is not None and page_cap < 1:
            raise ValueError(f"max_pages_per_slice must be at least 1, got {page_cap}")

        stats = _Stats()
        current_slice_id: int | None = None
        if on_progress is not None:
            on_progress("planning")

        if resume is not None:
            run = self.db.get_run(resume)
            if run is None:
                raise ValueError(f"Unknown crawl run: {resume!r}")
            run_id = resume
            if on_run_start is not None:
                on_run_start(run_id)
            profile_name = str(run["profile"])
            crawl_profile = keywords.PROFILES.get(profile_name)
            if fetch_readmes is None:
                fetch_readmes = (
                    crawl_profile.fetch_readmes if crawl_profile is not None else False
                )

            counts = self.db.slice_counts(run_id)
            slices_total = sum(counts.values())
            pending = self.db.pending_slices(run_id)
            # REST and GraphQL pagination state are not interchangeable. If a
            # resumed slice carries state from the other mode, restart it from
            # page 1 rather than silently skipping pages.
            reset_any = False
            for sl in pending:
                pages_done = int(sl.get("pages_done") or 0)
                has_cursor = bool(sl.get("graphql_cursor"))
                if (discovery == "graphql" and pages_done > 0 and not has_cursor) or (
                    discovery == "rest" and has_cursor
                ):
                    self.db.update_slice(
                        int(sl["id"]),
                        pages_done=0,
                        graphql_cursor=None,
                        status="running",
                    )
                    reset_any = True
            if reset_any:
                self.logger.warning(
                    "discovery mode is %s; restarting pagination for slices left by the other mode",
                    discovery,
                )
                pending = self.db.pending_slices(run_id)

            if not pending:
                self.db.update_run(
                    run_id, status="completed", error=None, finished_at=_utc_now()
                )
                self.logger.info("run %s already has no pending slices", run_id)
                self._on_index_changed(warm=False)
                return CrawlSummary(
                    run_id=run_id,
                    profile=profile_name,
                    status="already_done",
                    slices_total=slices_total,
                    slices_done=counts.get("done", 0),
                )
            slices_to_run = pending
        else:
            crawl_profile = keywords.PROFILES.get(profile)
            if crawl_profile is None:
                raise ValueError(f"Unknown crawl profile: {profile!r}")
            if fetch_readmes is None:
                fetch_readmes = crawl_profile.fetch_readmes

            planned = self.plan_profile(
                profile,
                options=options,
                count_budget=count_budget,
                slice_cap=slice_cap,
            )
            run_id = self.db.start_run(profile)
            if on_run_start is not None:
                on_run_start(run_id)
            self.db.add_slices(run_id, [sl.as_dict() for sl in planned])
            profile_name = profile
            slices_total = len(planned)
            slices_to_run = self.db.pending_slices(run_id)

        if max_slices is not None:
            slices_to_run = slices_to_run[: max(1, max_slices)]

        if on_progress is not None:
            on_progress("crawling")

        try:
            for sl in slices_to_run:
                current_slice_id = int(sl["id"])
                self.logger.info(
                    "slice %s/%s start: %s",
                    int(sl.get("idx", 0)) + 1,
                    slices_total,
                    sl["query"],
                )
                if discovery == "graphql":
                    self._run_graphql_slice(
                        run_id,
                        sl,
                        fetch_readmes=bool(fetch_readmes),
                        stats=stats,
                        max_pages=page_cap,
                    )
                else:
                    self._run_rest_slice(
                        run_id,
                        sl,
                        fetch_readmes=bool(fetch_readmes),
                        stats=stats,
                        max_pages=page_cap,
                        slice_order=options.slice_order,
                    )
                self.logger.info(
                    "slice %s done: pages=%d repos_seen=%d inserted=%d",
                    sl["query"],
                    stats.pages_fetched,
                    stats.repos_seen,
                    stats.repos_inserted,
                )
        except KeyboardInterrupt:
            self.db.update_run(run_id, status="paused")
            self.logger.warning("crawl run %s paused by user", run_id)
            return self._summary(run_id, profile_name, "paused", slices_total, stats)
        except Exception as exc:  # noqa: BLE001 - recorded then re-raised
            self.db.update_run(run_id, status="failed", error=str(exc))
            if current_slice_id is not None:
                self.db.update_slice(current_slice_id, status="failed", error=str(exc))
            self.logger.error("crawl run %s failed: %s", run_id, exc)
            raise

        if on_progress is not None:
            on_progress("finalizing")

        if self.db.pending_slices(run_id):
            self.db.update_run(run_id, status="paused")
            return self._summary(run_id, profile_name, "paused", slices_total, stats)

        self.db.update_run(
            run_id, status="completed", error=None, finished_at=_utc_now()
        )
        self._on_index_changed()
        return self._summary(run_id, profile_name, "completed", slices_total, stats)

    # --------------------------------------------------------------- REST path
    def _run_rest_slice(
        self,
        run_id: str,
        sl: dict[str, Any],
        *,
        fetch_readmes: bool,
        stats: _Stats,
        max_pages: int | None,
        slice_order: str = SLICE_ORDERS[0],
    ) -> None:
        """Fetch one slice over REST, in the order the run asked for.

        ``slice_order`` steering lives here and nowhere else: it picks the
        request's ``sort``/``order`` pair and never the query, so a resume of a
        run planned under one order still fetches its own slices.
        """
        slice_id = int(sl["id"])
        query = str(sl["query"])
        keyword = sl.get("keyword")
        per_page = max(int(self.settings.search_per_page or 100), 1)
        page_limit = (
            MAX_PAGES if max_pages is None else min(MAX_PAGES, max(1, max_pages))
        )
        page = int(sl.get("pages_done") or 0) + 1
        truncated = bool(sl.get("overflow"))
        estimated = sl.get("estimated_count")
        if estimated is None:
            estimated = sl.get("total_count")

        if page > page_limit:
            # The process may have died after the final page checkpoint but
            # before the slice was marked done. Finalize instead of wedging.
            self.db.update_slice(
                slice_id,
                status="partial" if truncated else "done",
                overflow=1 if truncated else 0,
            )
            return

        while page <= page_limit:
            sort, order = REST_SORT_BY_ORDER_BY[slice_order]
            result = self.client.search_repositories(
                query, sort=sort, order=order, page=page
            )
            stats.pages_fetched += 1

            for repo in result.items:
                self._store_repo(repo, keyword, fetch_readmes, stats)

            total = int(result.total_count or 0)
            if total > MAX_SEARCH_RESULTS:
                truncated = True
            self.db.update_slice(
                slice_id,
                pages_done=page,
                total_count=total,
                estimated_count=estimated,
                status="running",
            )
            self.db.update_run(
                run_id,
                cursor=json.dumps(
                    {
                        "slice_id": slice_id,
                        "idx": sl.get("idx"),
                        "query": query,
                        "page": page,
                    }
                ),
            )
            self.logger.info(
                "slice %s page %d: %d repos (total=%d)",
                query,
                page,
                len(result.items),
                total,
            )

            if not result.items:
                break
            if page * per_page >= min(total, MAX_SEARCH_RESULTS):
                break
            page += 1

        self.db.update_slice(
            slice_id,
            status="partial" if truncated else "done",
            overflow=1 if truncated else 0,
        )

    # ------------------------------------------------------------ GraphQL path
    def _run_graphql_slice(
        self,
        run_id: str,
        sl: dict[str, Any],
        *,
        fetch_readmes: bool,
        stats: _Stats,
        max_pages: int | None,
    ) -> None:
        """Fetch one slice over GraphQL.

        The GraphQL repository-search mutation has **no sort field** — GitHub
        returns results in its own relevance order and offers no knob — so
        ``--order-by`` is deliberately ignored here rather than approximated.
        Ignoring it keeps the two discovery modes honest: the same query is
        asked, and the ranked order is whatever the API chose, instead of REST
        silently reordering what GraphQL cannot. ``slice_order`` is therefore
        not a parameter of this method.
        """
        slice_id = int(sl["id"])
        query = str(sl["query"])
        keyword = sl.get("keyword")
        page_limit = (
            MAX_PAGES if max_pages is None else min(MAX_PAGES, max(1, max_pages))
        )
        pages_done = int(sl.get("pages_done") or 0)
        page = pages_done + 1
        cursor: str | None = sl.get("graphql_cursor") or None
        truncated = bool(sl.get("overflow"))
        estimated = sl.get("estimated_count")
        if estimated is None:
            estimated = sl.get("total_count")

        if page > page_limit:
            self.db.update_slice(
                slice_id,
                status="partial" if truncated else "done",
                overflow=1 if truncated else 0,
            )
            return

        while page <= page_limit:
            repos, total, next_cursor = self.client.search_graphql(
                query, per_page=GRAPHQL_PER_PAGE, cursor=cursor
            )
            stats.pages_fetched += 1

            for repo in repos:
                self._store_repo(repo, keyword, fetch_readmes, stats)

            total = int(total or 0)
            if total > MAX_SEARCH_RESULTS:
                truncated = True
            self.db.update_slice(
                slice_id,
                pages_done=page,
                total_count=total,
                estimated_count=estimated,
                graphql_cursor=next_cursor,
                status="running",
            )
            self.db.update_run(
                run_id,
                cursor=json.dumps(
                    {
                        "slice_id": slice_id,
                        "idx": sl.get("idx"),
                        "query": query,
                        "page": page,
                        "cursor": next_cursor,
                    }
                ),
            )
            self.logger.info(
                "slice %s graphql page %d: %d repos (total=%d)",
                query,
                page,
                len(repos),
                total,
            )

            if not repos:
                break
            if next_cursor is None:
                break
            if page * GRAPHQL_PER_PAGE >= min(total, MAX_SEARCH_RESULTS):
                break
            cursor = next_cursor
            page += 1

        self.db.update_slice(
            slice_id,
            status="partial" if truncated else "done",
            overflow=1 if truncated else 0,
        )

    # ----------------------------------------------------------------- helpers
    def _store_repo(
        self,
        repo,
        keyword: str | None,
        fetch_readmes: bool,
        stats: _Stats,
    ) -> None:
        existing = self.db.get_repo(repo.id) if fetch_readmes else None
        inserted = self.db.upsert_repo(repo, keyword=keyword)
        stats.repos_seen += 1
        if inserted:
            stats.repos_inserted += 1
        else:
            stats.repos_updated += 1
        if fetch_readmes:
            self._maybe_fetch_readme(repo, existing, stats)

    def _maybe_fetch_readme(self, repo, existing, stats: _Stats) -> None:
        conditional_etag = None
        if existing is not None and existing.readme_text is not None:
            conditional_etag = existing.readme_etag

        result = self.client.get_readme(repo.full_name, etag=conditional_etag)
        if result.not_modified:
            stats.readmes_not_modified += 1
            return
        if result.text is not None:
            digest = hashlib.sha256(result.text.encode("utf-8")).hexdigest()
            self.db.update_readme(repo.id, result.text, result.etag, digest)
            stats.readmes_fetched += 1

    def _summary(
        self,
        run_id: str,
        profile: str,
        status: str,
        slices_total: int,
        stats: _Stats,
    ) -> CrawlSummary:
        counts = self.db.slice_counts(run_id)
        return CrawlSummary(
            run_id=run_id,
            profile=profile,
            status=status,
            slices_total=slices_total,
            slices_done=counts.get("done", 0),
            pages_fetched=stats.pages_fetched,
            repos_seen=stats.repos_seen,
            repos_inserted=stats.repos_inserted,
            repos_updated=stats.repos_updated,
            readmes_fetched=stats.readmes_fetched,
            readmes_not_modified=stats.readmes_not_modified,
        )
