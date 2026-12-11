"""Producer: turns a crawl.plan task into per-page crawl.pages tasks.

Planning reuses the library's own concepts instead of inventing a second
vocabulary: a profile resolves through ``github_tool.keywords.PROFILES``
(plus custom keywords from the local DB's ``custom_keywords`` table), and the
cells mirror what ``Crawler.plan_profile`` walks — keyword variants x
languages, deduplicated by query, one crawl.pages task per (cell, page).

Page depth per cell is capped by ``max_pages`` (default
``config.worker_max_pages``) so a single hot query cannot monopolize the
search quota the workers share.
"""

from __future__ import annotations

import argparse
import logging
import uuid
from dataclasses import dataclass
from typing import Any

from backend import broker
from backend.config import BackendConfig, load
from backend.keywords_ext import get_plan_keywords
from backend.store import Store
from github_tool.crawler import CrawlOptions
from github_tool.db import Database
from github_tool.keywords import CrawlProfile, Keyword, PROFILES
import github_tool.keywords as keyword_map_module


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PlanCell:
    """One deduplicated (query, page-depth) cell of a plan.

    ``keyword`` is the slug that produced the query — carried into every page
    task so the worker can stamp payloads with it and the exporter can wire
    ``repo_keywords`` (a query alone doesn't say which keyword matched).
    """

    query: str
    pages: int
    keyword: str = ""


def resolve_profile(name: str) -> CrawlProfile:
    profile = PROFILES.get(name.strip())
    if profile is None:
        raise ValueError(
            f"Unknown crawl profile: {name!r}; known profiles: "
            + ", ".join(sorted(PROFILES))
        )
    return profile


def profile_with_customs(
    profile: CrawlProfile, custom: list[Keyword]
) -> tuple[CrawlProfile, dict[str, Keyword]]:
    """A profile extended with the custom keywords, plus the slug->Keyword map.

    The custom slugs are appended (never reordered ahead of the profile's
    weighted order) so a run cut short still spends its quota on the profile's
    own priorities first.
    """
    keywords = {k.slug: k for k in custom}
    for slug in profile.ordered_keywords():
        if slug in keywords:
            continue
        keywords[slug] = _lookup_keyword(slug)
    extended = CrawlProfile(
        profile.name,
        tuple(profile.ordered_keywords()) + tuple(k.slug for k in custom),
        profile.languages,
        min_stars=profile.min_stars,
        fetch_readmes=profile.fetch_readmes,
        description=profile.description,
        keyword_weights=profile.keyword_weights,
        max_languages=profile.max_languages,
        count_call_budget=profile.count_call_budget,
    )
    return extended, keywords


def _lookup_keyword(slug: str) -> Keyword:
    return (
        keyword_map_module.KEYWORD_BY_SLUG.get(slug)
        or keyword_map_module.get_keyword(slug)
    )


def build_cells(
    profile: CrawlProfile,
    keyword_map: dict[str, Keyword],
    *,
    max_pages: int,
    min_stars: int | None = None,
) -> list[PlanCell]:
    """The plan: keyword variant x language cells, deduplicated, page-capped.

    Mirrors ``Crawler.plan_profile``'s walk (ordered keywords heaviest first,
    the profile's language budget, every variant) but stops after composing
    the query — no count calls, no network. Queries duplicate across keywords
    (two keywords can expand to the same variant) collapse here, exactly as
    the crawler's ``seen`` set collapses them.
    """
    if max_pages < 1:
        raise ValueError(f"max_pages must be at least 1, got {max_pages}")
    floor = profile.min_stars if min_stars is None else min_stars
    seen: set[str] = set()
    cells: list[PlanCell] = []
    for slug in profile.ordered_keywords():
        keyword = keyword_map.get(slug)
        if keyword is None:
            raise ValueError(f"profile references unknown keyword {slug!r}")
        for language in profile.language_budget():
            for query in keyword.search_queries(language, floor):
                if query in seen:
                    continue
                seen.add(query)
                cells.append(PlanCell(query, max_pages, keyword=slug))
    return cells


def page_tasks(run_id: str, cells: list[PlanCell], *, sort: str, order: str) -> list[dict[str, Any]]:
    """One crawl.pages task per (cell, page), bodies exactly per contract."""
    tasks: list[dict[str, Any]] = []
    for cell in cells:
        for page in range(1, cell.pages + 1):
            tasks.append({
                "run_id": run_id,
                "query": cell.query,
                "keyword": cell.keyword,
                "page": page,
                "max_pages": cell.pages,
                "sort": sort,
                "order": order,
            })
    return tasks


def handle_plan(
    config: BackendConfig, store: Store, message: dict[str, Any]
) -> list[dict[str, Any]]:
    """Process one crawl.plan message; return the enqueued page tasks.

    Pure enough to unit-test without a broker: the caller (Producer) does the
    actual publishing.
    """
    run_id = message["run_id"]
    profile = resolve_profile(message["profile"])
    # One merge point with the admin panel (the contract's get_plan_keywords):
    # builtin + custom keywords, custom slugs namespaced with custom- so they
    # can never silently shadow a builtin.
    try:
        database = Database(config.local_db)
        database.initialize()
    except Exception:  # noqa: BLE001 - a broken local DB plans builtins only
        logger.exception("custom keyword DB unavailable; planning builtins")
        database = None
    keyword_map = {k.slug: k for k in get_plan_keywords(database)}
    custom = [
        k for slug, k in keyword_map.items()
        if slug not in profile.ordered_keywords()
    ]
    extended, keyword_map = profile_with_customs(profile, custom)
    sort, order = CrawlOptions().rest_sort
    cells = build_cells(extended, keyword_map, max_pages=config.worker_max_pages)
    tasks = page_tasks(run_id, cells, sort=sort, order=order)

    store.init_run(run_id, profile=extended.name, planned_cells=len(cells))
    store.set_pages_total(run_id, len(tasks))
    logger.info(
        "run %s: profile %s planned %d cells (%d custom keywords) -> %d page task(s)",
        run_id, extended.name, len(cells), len(custom), len(tasks),
    )
    return tasks


class Producer:
    """Consumes crawl.plan, enqueues crawl.pages; optionally seeds plans."""

    def __init__(self, config: BackendConfig, *, store: Store | None = None):
        self.config = config
        self.store = store or Store(config.redis_url)

    def handle(self, channel: Any, method: Any, properties: Any, body: bytes | str) -> None:
        """Broker callback: decode, plan, publish, ack — permanent failure nacks
        to the DLQ (a malformed body will never succeed on redelivery)."""
        try:
            message = broker.decode(body)
            if "run_id" not in message or "profile" not in message:
                raise KeyError("crawl.plan body must carry run_id and profile")
            tasks = handle_plan(self.config, self.store, message)
        except Exception:
            logger.exception("crawl.plan task failed permanently: %r", body[:200])
            channel.basic_nack(
                delivery_tag=method.delivery_tag, requeue=False
            )
            return
        for task in tasks:
            broker.publish(channel, broker.PAGES_QUEUE, task)
        channel.basic_ack(delivery_tag=method.delivery_tag)

    def seed(self, profile: str) -> str:
        """Publish a crawl.plan task for ``profile``; returns the run id."""
        run_id = uuid.uuid4().hex
        connection = broker.connect(self.config)
        try:
            channel = connection.channel()
            broker.declare_topology(channel)
            broker.publish(
                channel, broker.PLAN_QUEUE, {"run_id": run_id, "profile": profile}
            )
        finally:
            connection.close()
        logger.info("seeded crawl.plan for profile %s as run %s", profile, run_id)
        return run_id

    def run(self, seed_profiles: list[str] | None = None) -> None:
        """Seed optional ``--profile`` plans, then consume crawl.plan."""
        for profile in seed_profiles or []:
            self.seed(profile)
        broker.consume(
            self.config, broker.PLAN_QUEUE, self.handle, prefetch=1,
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m backend producer",
        description="Plan crawl profiles into page tasks (consumes crawl.plan).",
    )
    parser.add_argument(
        "--profile",
        action="append",
        help="seed a crawl.plan task for this profile before consuming "
        "(repeatable, e.g. --profile ai); consumes crawl.plan afterwards",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    Producer(load()).run(seed_profiles=args.profile)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
