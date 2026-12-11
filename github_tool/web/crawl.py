"""Bounded web crawl requests, job lifecycle, and worker orchestration.

Keeping this separate from the FastAPI routes gives the crawl options one typed
owner and lets status semantics live next to the worker that persists them.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timezone
import threading
from typing import Any

from ..config import Settings
from ..crawler import (
    LICENSE_KEYS,
    SLICE_ORDERS,
    Crawler,
    CrawlOptions,
    parse_iso_date,
)
from ..db import Database
from ..github import GitHubClient

WEB_CRAWL_MAX_SLICES = 5
WEB_CRAWL_MAX_PAGES = 3
# Curated subset: leave out `default`, which expands to every keyword and nine
# languages. The web trigger gets bounded, reviewable profiles only.
WEB_CRAWL_ALLOWED_PROFILES = frozenset({"ai", "systems", "web"})
# Steering bounds for the same bounded trigger. A star floor is clamped to this
# range; a ceiling above it is refused rather than clamped, because a ceiling
# below the floor matches nothing and silently returning zero repos would look
# like an empty ecosystem.
WEB_CRAWL_MAX_MIN_STARS = 50_000
WEB_CRAWL_MAX_STAR_CEILING = 1_000_000


@dataclass(frozen=True)
class CrawlRequest:
    """Validated options accepted by the web crawl trigger.

    Every steering field is persisted with the job (``as_dict`` → the JSON on
    ``crawl_jobs.params``) and rebuilt by :meth:`from_dict`, so a resumed or
    still-queued job keeps the qualifiers it was started with instead of
    re-planning unsteered. Fields added later default, so a job row written by
    an older build still rebuilds.
    """

    profile: str
    max_slices: int
    max_pages_per_slice: int
    discovery: str = "rest"
    fetch_readmes: bool = False
    in_readme: bool = False
    include_forks: bool = False
    min_stars: int = 0
    max_stars: int | None = None
    created_after: str | None = None
    pushed_after: str | None = None
    license: str | None = None
    exclude_archived: bool = False
    slice_order: str = SLICE_ORDERS[0]

    @staticmethod
    def _bounded_int(raw: str, cap: int) -> int | None:
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return None
        return max(1, min(value, cap))

    @staticmethod
    def _bounded_floor(raw: str) -> int | None:
        """A star floor clamped into range, or ``None`` when unparseable.

        A non-numeric value is refused rather than read as 0: silently
        substituting the floor's default is the one coercion this class exists
        to prevent, and it contradicts the "Refused, never coerced" contract
        above.
        """
        if raw is None or not str(raw).strip():
            return 0
        try:
            value = int(str(raw).strip())
        except (TypeError, ValueError):
            return None
        if value < 0 or value > WEB_CRAWL_MAX_MIN_STARS:
            return None
        return value

    @staticmethod
    def _optional_date(raw: str) -> str | None:
        """A validated ISO date, or ``None`` for an empty field."""
        if raw is None or not str(raw).strip():
            return None
        return parse_iso_date(str(raw).strip()).isoformat()

    @classmethod
    def from_form(
        cls,
        profile: str,
        max_slices: str,
        max_pages_per_slice: str,
        discovery: str,
        fetch_readmes: str,
        in_readme: str,
        include_forks: str,
        *,
        min_stars: str = "0",
        max_stars: str = "",
        created_after: str = "",
        pushed_after: str = "",
        license: str = "",
        exclude_archived: str = "",
        slice_order: str = SLICE_ORDERS[0],
    ) -> CrawlRequest | None:
        """Return validated options, or ``None`` for an invalid request.

        Refused, never coerced: an unknown profile, a ceiling below the floor, a
        malformed date, a mistyped license key (GitHub would silently turn it
        into a search word) and an unknown order all return ``None`` so the route
        answers 400 instead of crawling something the user did not ask for.
        """
        slices = cls._bounded_int(max_slices, WEB_CRAWL_MAX_SLICES)
        pages = cls._bounded_int(max_pages_per_slice, WEB_CRAWL_MAX_PAGES)
        floor = cls._bounded_floor(min_stars)
        if floor is None:
            return None
        ceiling: int | None = None
        created: str | None = None
        pushed: str | None = None
        license_key: str | None = None
        if max_stars is not None and str(max_stars).strip():
            try:
                ceiling = int(str(max_stars).strip())
            except ValueError:
                return None
            if ceiling < 0 or ceiling > WEB_CRAWL_MAX_STAR_CEILING:
                return None
            if ceiling < floor:
                return None
        try:
            created = cls._optional_date(created_after)
            pushed = cls._optional_date(pushed_after)
        except ValueError:
            return None
        if license is not None and str(license).strip():
            license_key = str(license).strip().lower()
            if license_key not in LICENSE_KEYS:
                return None
        if slice_order not in SLICE_ORDERS:
            return None
        if (
            profile not in WEB_CRAWL_ALLOWED_PROFILES
            or discovery not in {"rest", "graphql"}
            or slices is None
            or pages is None
        ):
            return None
        # The form's own checks above are the cheap ones. The final answer is
        # ``CrawlOptions``': a future recency floor, or a ceiling below the
        # *profile's* floor rather than the form's, are refused here instead of
        # surfacing inside the background worker as a failed job.
        try:
            CrawlOptions(
                min_stars=floor,
                max_stars=ceiling,
                created_after=parse_iso_date(created) if created else None,
                pushed_after=parse_iso_date(pushed) if pushed else None,
                license=license_key,
                exclude_archived=exclude_archived == "1",
                max_pages_per_slice=pages,
                slice_order=slice_order,
                in_readme=in_readme == "1",
                include_forks=include_forks == "1",
            )
        except ValueError:
            return None

        return cls(
            profile=profile,
            max_slices=slices,
            max_pages_per_slice=pages,
            discovery=discovery,
            fetch_readmes=fetch_readmes == "1",
            in_readme=in_readme == "1",
            include_forks=include_forks == "1",
            min_stars=floor,
            max_stars=ceiling,
            created_after=created,
            pushed_after=pushed,
            license=license_key,
            exclude_archived=exclude_archived == "1",
            slice_order=slice_order,
        )

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CrawlRequest:
        """Rebuild a request from the JSON stored on a job row."""
        allowed = {field.name for field in fields(cls)}
        raw = {key: value for key, value in dict(data).items() if key in allowed}
        return cls(
            profile=raw.get("profile", "ai"),
            max_slices=int(raw.get("max_slices") or WEB_CRAWL_MAX_SLICES),
            max_pages_per_slice=int(
                raw.get("max_pages_per_slice") or WEB_CRAWL_MAX_PAGES
            ),
            discovery=raw.get("discovery") or "rest",
            fetch_readmes=bool(raw.get("fetch_readmes")),
            in_readme=bool(raw.get("in_readme")),
            include_forks=bool(raw.get("include_forks")),
            min_stars=int(raw.get("min_stars") or 0),
            max_stars=raw.get("max_stars"),
            created_after=raw.get("created_after"),
            pushed_after=raw.get("pushed_after"),
            license=raw.get("license") or None,
            exclude_archived=bool(raw.get("exclude_archived")),
            slice_order=raw.get("slice_order") or SLICE_ORDERS[0],
        )

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def utc_now() -> str:
    return (
        datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    )


def crawl_job_status(summary_status: str) -> tuple[str, str]:
    """Map a ``CrawlSummary`` status to the job's ``(status, phase)`` pair."""
    mapping = {
        "completed": ("completed", "done"),
        "failed": ("failed", "failed"),
        "paused": ("paused", "paused"),
    }
    return mapping.get(summary_status, ("paused", "paused"))


def resolve_job_run(
    database: Database, job: dict[str, Any] | None
) -> dict[str, Any] | None:
    """Resolve the run belonging to a web job, including while it is starting."""
    if not job:
        return None
    if job.get("run_id"):
        run = database.get_run(job["run_id"])
        if run is not None:
            return run
    if job["status"] in {"queued", "running"}:
        # Crawler.run() creates the run_id after the job is claimed; until it
        # finishes, match runs started after the job rather than an older run.
        return database.latest_run_since(job["created_at"])
    return None


def run_crawl_job(
    settings: Settings,
    job_id: str,
    request: CrawlRequest | Mapping[str, Any],
    database: Database | None = None,
    *,
    crawler_factory: Any = None,
    client_factory: Any = None,
) -> None:
    """Run one bounded web crawl using the crawler's normal DB writer.

    ``crawler_factory`` and ``client_factory`` are injection seams for tests;
    production uses the same ``Crawler``/``GitHubClient`` classes as the CLI.
    Every failure path — including setup — is persisted on the job row so the
    single-flight slot is never stranded.
    """
    params = (
        request
        if isinstance(request, CrawlRequest)
        else CrawlRequest.from_dict(request)
    )
    # The steering travels with the job's stored params, so a resumed web crawl
    # keeps the qualifiers it was started with instead of re-planning unsteered.
    options = CrawlOptions.from_dict(params.as_dict())
    database = database or Database(settings.db_path)
    client: Any = None
    heartbeat_thread: threading.Thread | None = None
    stop_heartbeat = threading.Event()
    current_phase = "planning"
    try:
        database.initialize()
        if client_factory is not None:
            client = client_factory(settings, database)
        else:
            # Multi-account rotation: every stored account contributes its own
            # rate limits, so the default factory hands all stored tokens to
            # the client (which still adds the env token itself and rotates
            # across the union). Only passed when non-empty, so a fresh install
            # with no accounts behaves exactly as before.
            tokens = database.list_github_account_tokens()
            client = GitHubClient(
                settings, cache=database, tokens=tokens if tokens else None
            )
        crawler = (crawler_factory or Crawler)(settings, database, client)
        database.update_crawl_job(job_id, status="running", phase=current_phase)

        def set_phase(phase: str) -> None:
            nonlocal current_phase
            current_phase = phase
            try:
                database.update_crawl_job(job_id, phase=phase)
            except Exception:  # noqa: BLE001 - progress must not fail a crawl
                pass

        def heartbeat() -> None:
            while not stop_heartbeat.wait(60):
                try:
                    database.update_crawl_job(job_id, phase=current_phase)
                except Exception:  # noqa: BLE001 - a failed heartbeat is harmless
                    pass

        heartbeat_thread = threading.Thread(
            target=heartbeat, daemon=True, name=f"crawl-heartbeat-{job_id[:8]}"
        )
        heartbeat_thread.start()

        def on_run_start(run_id: str) -> None:
            database.update_crawl_job(job_id, run_id=run_id)

        summary = crawler.run(
            profile=params.profile,
            options=options,
            fetch_readmes=params.fetch_readmes,
            discovery=params.discovery,
            max_slices=params.max_slices,
            max_pages_per_slice=params.max_pages_per_slice,
            on_run_start=on_run_start,
            on_progress=set_phase,
        )
        data = summary.as_dict()
        job_status, phase = crawl_job_status(str(data.get("status", "failed")))
        database.update_crawl_job(
            job_id,
            status=job_status,
            phase=phase,
            run_id=data.get("run_id"),
            summary=data,
            error=data.get("error"),
            finished_at=utc_now(),
        )
        if job_status == "completed":
            # Phase 22: a finished crawl must never leave the user waiting.
            # Crawler.run() already cleared the view cache; the warmer here
            # re-renders the hot set in a daemon thread inside the server
            # process, so the next clicks are cache hits.
            try:
                from .viewcache import prewarm_in_background

                prewarm_in_background(settings, database)
            except Exception:  # noqa: BLE001 - a failed warm is logged, never raised
                pass
    except Exception as exc:  # noqa: BLE001 - persisted so the UI can show it
        database.update_crawl_job(
            job_id,
            status="failed",
            phase="error",
            error=str(exc),
            finished_at=utc_now(),
        )
    finally:
        stop_heartbeat.set()
        if heartbeat_thread is not None:
            heartbeat_thread.join(timeout=1.0)
        close = getattr(client, "close", None)
        if callable(close):
            close()
