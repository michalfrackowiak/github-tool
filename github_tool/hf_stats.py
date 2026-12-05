"""Hugging Face snapshot owner: today's counters, gain windows, and series.

Phase 16, and the direct equivalent of ``trends.take_snapshots`` plus
``trends.star_gain``. The Hub reports cumulative counters only, so this module
owns two things:

* ``snapshot_hf_counters`` — read the three counters for the indexed set (one
  detail request per repo) and store one row per counter per day. Running it
  twice on the same day overwrites the same rows, so it is safe to re-run.
* ``hf_gain`` — the window gain plus completeness flag, mirroring
  ``trends.star_gain``'s rule exactly: complete only when the stored series
  reaches the start of the window (two-day grace) or the repo was created inside
  it. A partial window reports what it observed and refuses to claim the rest.
"""

from __future__ import annotations

import logging
from datetime import date, timedelta
from typing import Any, Iterable, Sequence

from .hf import HuggingFaceClient
from .models import HFCounters, HFDay, HFRepo, utc_today
from .hf_rankings import HF_WINDOWS


logger = logging.getLogger(__name__)


def _today(today: date | None) -> date:
    return today or utc_today()


def _parse_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def _update_current_counters(db, repo: HFRepo, counters: HFCounters) -> None:
    """Write the freshly read counters back onto the indexed row.

    A separate ``upsert`` of the derived copy keeps ``hf_repos.likes`` honest for
    listing and ranking without a second request per repo.
    """
    db.upsert_hf_repo(HFRepo.from_counters(repo, counters))


def _counter_payload(counters: HFCounters) -> dict[str, int]:
    """The counter map one detail fetch answers with, ready for storage.

    Only counters the Hub actually reported are stored: a space answers with
    likes alone, and writing a downloads row of 0 for it would invent a series.
    """
    payload = {"likes": counters.likes}
    if counters.downloads is not None:
        payload["downloads"] = counters.downloads
    if counters.trending_score is not None:
        payload["trending_score"] = int(counters.trending_score)
    return payload


def snapshot_hf_counters(
    db,
    client: HuggingFaceClient,
    repo_ids: Sequence[str] | None = None,
    *,
    kind: str | None = None,
    limit: int | None = None,
    today: date | None = None,
    progress: Any | None = None,
) -> dict[str, int]:
    """Store today's counters for the indexed set; one request per repo.

    ``repo_ids`` narrows to an explicit set (the CLI's positional ids); otherwise
    the whole indexed kind (or all kinds) is snapshotted, most-liked first.
    ``limit`` caps how many repos are read, which is how a caller stays inside the
    anonymous budget of 500 requests per five minutes.

    A per-repo failure — a rate limit, a renamed repo, a transport error — is
    counted and logged rather than raised, so one bad repo does not abort the
    rest of the snapshot. ``OfflineError`` is the exception: it is raised by the
    client before any transport call and must surface, never be swallowed.
    """
    today = _today(today)
    if repo_ids is not None:
        repos = db.get_hf_repos(repo_ids, kind)
    else:
        repos = db.list_hf_repos(
            kind=kind, limit=limit if limit is not None else 1_000_000
        )
    if limit is not None and repo_ids is None:
        repos = repos[:limit]

    result = {"requested": len(repos), "fetched": 0, "stored": 0, "errors": 0}
    for done, repo in enumerate(repos, start=1):
        try:
            counters: HFCounters = client.repo_detail(repo.kind, repo.repo_id)
        except Exception as exc:  # noqa: BLE001 - one bad repo must not stop the run
            result["errors"] += 1
            logger.warning(
                "HF counter read failed for %s (%s): %s", repo.repo_id, repo.kind, exc
            )
            if progress is not None:
                progress(done, len(repos))
            continue
        db.save_hf_counters(repo.repo_id, repo.kind, _counter_payload(counters), today)
        _update_current_counters(db, repo, counters)
        result["fetched"] += 1
        result["stored"] += len(_counter_payload(counters))
        if progress is not None:
            progress(done, len(repos))
    return result


def hf_gain(
    db,
    repo_id: str,
    counter: str,
    days: int,
    *,
    kind: str | None = None,
    today: date | None = None,
) -> tuple[int, bool]:
    """Counter gain over ``days`` plus whether the window is fully covered.

    The completeness rule is ``trends.star_gain``'s, applied to the stored
    ``hf_daily`` series: a window is complete only when the series reaches its
    start (two-day grace) or the repo was created inside it. Otherwise the
    observed gain is returned with ``False``, so no partial window is ever
    laundered into a plausible number.
    """
    today = _today(today)
    repo = db.get_hf_repo(repo_id, kind)
    created = _parse_date(repo.created_at) if repo else None
    windows = db.hf_windows(repo_id, (counter,), (days,), today=today, created=created)
    if counter not in windows:
        return 0, False
    return windows[counter][days]


def hf_counter_series(
    db, repo_id: str, counter: str, *, days: int = 90, today: date | None = None
) -> list[HFDay]:
    """Stored counter observations inside the window, oldest first."""
    today = _today(today)
    return db.hf_daily_rows(repo_id, counter, days, today=today)


def hf_counter_gains(
    db, repo_id: str, counters: Iterable[str], *, today: date | None = None
) -> dict[str, dict[int, tuple[int, bool]]]:
    """Every counter's window map for one repo, from a single read."""
    today = _today(today)
    repo = db.get_hf_repo(repo_id)
    created = _parse_date(repo.created_at) if repo else None
    return db.hf_windows(
        repo_id, tuple(counters), HF_WINDOWS, today=today, created=created
    )


def hf_day_bounds(
    db, repo_id: str, counter: str, *, days: int, today: date | None = None
) -> tuple[date | None, date | None]:
    """First and last stored day inside the window, for the detail page."""
    today = _today(today)
    since = today - timedelta(days=max(days - 1, 0))
    rows = db.hf_daily_rows(repo_id, counter, days, today=today)
    if not rows:
        return None, None
    return min(rows[0].day, since), rows[-1].day
