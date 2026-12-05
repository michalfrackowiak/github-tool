"""Domain models shared by the client, store, and UI."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any


def parse_datetime(value: str | None) -> str | None:
    """Normalise GitHub ISO timestamps to UTC ISO strings, or None."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return value
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (
        dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    )


def utc_today() -> date:
    return datetime.now(timezone.utc).date()


def format_signed(
    value: int | float | None, *, digits: int = 0, dash: str = "—"
) -> str:
    """Signed number with thousands separators, or ``dash`` when unknown.

    Shared by the CLI tables, the web templates, and the exports so "+1,234"
    and "-70" are spelled the same wherever a gain appears. It exists because
    of the ``decaying`` ranking: a hardcoded "+" printed "+-70" on three
    screens, which reads as a positive gain that is not one.
    """
    if value is None:
        return dash
    if digits:
        return f"{value:+,.{digits}f}"
    return f"{value:+,}"


@dataclass
class RateLimit:
    limit: int | None = None
    remaining: int | None = None
    reset: int | None = None
    resource: str | None = None

    @classmethod
    def from_headers(cls, headers: Any) -> "RateLimit":
        def _int(name: str) -> int | None:
            raw = headers.get(name) if headers else None
            try:
                return int(raw) if raw is not None else None
            except (TypeError, ValueError):
                return None

        return cls(
            limit=_int("X-RateLimit-Limit"),
            remaining=_int("X-RateLimit-Remaining"),
            reset=_int("X-RateLimit-Reset"),
            resource=headers.get("X-RateLimit-Resource") if headers else None,
        )


@dataclass
class Repo:
    id: int
    full_name: str
    url: str
    description: str | None = None
    language: str | None = None
    topics: list[str] = field(default_factory=list)
    created_at: str | None = None
    pushed_at: str | None = None
    updated_at: str | None = None
    archived: bool = False
    fork: bool = False
    stars: int = 0
    forks: int = 0
    license: str | None = None
    homepage: str | None = None
    default_branch: str | None = None
    readme_text: str | None = None
    readme_etag: str | None = None
    readme_hash: str | None = None
    fetched_at: str | None = None

    @classmethod
    def from_rest(cls, item: dict[str, Any]) -> "Repo":
        license_info = item.get("license") or {}
        return cls(
            id=int(item["id"]),
            full_name=item["full_name"],
            url=item.get("html_url") or f"https://github.com/{item['full_name']}",
            description=item.get("description"),
            language=item.get("language"),
            topics=list(item.get("topics") or []),
            created_at=parse_datetime(item.get("created_at")),
            pushed_at=parse_datetime(item.get("pushed_at")),
            updated_at=parse_datetime(item.get("updated_at")),
            archived=bool(item.get("archived", False)),
            fork=bool(item.get("fork", False)),
            stars=int(item.get("stargazers_count") or 0),
            forks=int(item.get("forks_count") or 0),
            license=license_info.get("spdx_id") or license_info.get("name"),
            homepage=item.get("homepage"),
            default_branch=item.get("default_branch"),
        )

    @classmethod
    def from_graphql(cls, node: dict[str, Any]) -> "Repo":
        language = node.get("primaryLanguage") or {}
        license_info = node.get("licenseInfo") or {}
        return cls(
            id=int(node.get("databaseId") or 0)
            or _graphql_id_to_int(node.get("id", "")),
            full_name=node["nameWithOwner"],
            url=node.get("url") or f"https://github.com/{node['nameWithOwner']}",
            description=node.get("description"),
            language=language.get("name") if isinstance(language, dict) else None,
            topics=[
                t["topic"]["name"] if isinstance(t, dict) else str(t)
                for t in (node.get("repositoryTopics", {}) or {}).get("nodes", [])
            ],
            created_at=parse_datetime(node.get("createdAt")),
            pushed_at=parse_datetime(node.get("pushedAt")),
            updated_at=parse_datetime(node.get("updatedAt")),
            archived=bool(node.get("isArchived", False)),
            fork=bool(node.get("isFork", False)),
            stars=int(node.get("stargazerCount") or 0),
            forks=int(node.get("forkCount") or 0),
            license=license_info.get("spdxId") or license_info.get("name"),
            homepage=node.get("homepageUrl"),
            default_branch=node.get("defaultBranchRef", {}).get("name")
            if node.get("defaultBranchRef")
            else None,
        )


def _graphql_id_to_int(node_id: str) -> int:
    """GraphQL node ids are base64("R_kgDO..."); parse the numeric suffix.

    Search results normally include ``databaseId``; this is only a fallback
    used by fixtures that omit it.
    """
    import base64

    try:
        decoded = base64.b64decode(node_id + "===").decode("utf-8", "ignore")
    except Exception:
        return 0
    digits = "".join(ch for ch in decoded if ch.isdigit())
    return int(digits) if digits else 0


@dataclass
class SearchPage:
    items: list[Repo]
    total_count: int
    rate_limit: RateLimit = field(default_factory=RateLimit)
    etag: str | None = None
    from_cache: bool = False


@dataclass
class ReadmeResult:
    text: str | None
    etag: str | None = None
    not_modified: bool = False
    rate_limit: RateLimit = field(default_factory=RateLimit)


# ------------------------------------------------------------------ Hugging Face
# Phase 16. The Hub is not GitHub: popularity is likes/downloads/trendingScore
# rather than stars, and the payload shape is per kind. What is copied exactly is
# the *rule* that a counter is stored, snapshotted daily, and never turned into
# a window it did not measure.


def _int_or_none(value: Any) -> int | None:
    """An integer, or ``None`` when the Hub did not report the key at all."""
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _int_or_zero(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


@dataclass
class HFRepo:
    """One indexed Hugging Face repo (model, dataset, or space).

    ``repo_id`` is the user-controlled ``owner/name`` string the Hub uses as its
    key. It is never safe for SQL interpolation, so every query that stores or
    reads one binds it as a parameter, and every template escapes it.

    ``downloads`` is 0 for spaces: the Hub does not report a download count for
    a space, so the per-kind column sets (``HF_SPACE_COLUMNS``) simply have no
    downloads column rather than printing a fabricated 0. ``trending_score`` is
    ``None`` unless a per-repo detail fetch read it, because a sorted listing
    does not carry it.
    """

    repo_id: str
    kind: str
    author: str | None = None
    likes: int = 0
    downloads: int = 0
    trending_score: float | None = None
    pipeline_tag: str | None = None
    library_name: str | None = None
    sdk: str | None = None
    tags: list[str] = field(default_factory=list)
    description: str | None = None
    gated: str | None = None
    private: bool = False
    created_at: str | None = None
    last_modified: str | None = None
    # Explicit cross-source link (Phase 16.7): the GitHub repo named on the model
    # card or in its ``repo:`` front-matter key. Empty means "no explicit link",
    # which is never guessed at from a similar-looking name.
    github_full_name: str | None = None

    @property
    def url(self) -> str:
        return f"https://huggingface.co/{self.repo_id}"

    @classmethod
    def from_api(cls, item: dict[str, Any], kind: str) -> "HFRepo":
        """Map one ``/api/{kind}`` listing entry.

        ``kind`` is passed explicitly rather than inferred from the payload: the
        caller already knows which endpoint it called, and an inference from
        ``sdk``/``pipeline_tag`` would mislabel a space that happens to carry a
        pipeline tag. Fields the Hub does not return for a kind stay absent
        instead of being invented.
        """
        tags = item.get("tags")
        return cls(
            repo_id=str(item.get("id") or item.get("modelId") or item.get("_id") or ""),
            kind=kind,
            author=item.get("author"),
            likes=_int_or_zero(item.get("likes")),
            # Absent for spaces; stored as 0 and never displayed for them.
            downloads=_int_or_zero(item.get("downloads")),
            pipeline_tag=item.get("pipeline_tag"),
            library_name=item.get("library_name"),
            sdk=item.get("sdk"),
            tags=[str(tag) for tag in (tags or []) if isinstance(tag, (str, int))],
            description=item.get("description"),
            gated=_gated_value(item.get("gated")),
            private=bool(item.get("private", False)),
            created_at=parse_datetime(item.get("createdAt")),
            last_modified=parse_datetime(item.get("lastModified")),
        )

    @classmethod
    def from_counters(cls, repo: "HFRepo", counters: "HFCounters") -> "HFRepo":
        """A copy of ``repo`` with the three counters a detail fetch reported."""
        return cls(
            **{
                **repo.__dict__,
                "likes": counters.likes,
                "downloads": counters.downloads,
                "trending_score": counters.trending_score,
            }
        )


def _gated_value(value: Any) -> str | None:
    """``gated`` is ``False`` or a gate name (``auto``/``manual``) on the Hub."""
    if value is None or value is False:
        return None
    return str(value)


@dataclass
class HFCounters:
    """The three counters a per-repo detail fetch returns, and nothing else.

    ``GET /api/{kind}/{repo_id}?expand[]=downloads&expand[]=likes&expand[]=trendingScore``
    answers with exactly these keys, which is why one detail call is the only way
    to read all three for a single repo: a ``sort=likes`` listing carries
    ``likes`` and ``downloads`` but not ``trendingScore``.
    """

    repo_id: str
    likes: int = 0
    # ``None`` when the Hub answered without it: a space has no download count,
    # and a stored 0 would look like a real series that never moves.
    downloads: int | None = 0
    trending_score: float | None = None

    @classmethod
    def from_api(cls, item: dict[str, Any]) -> "HFCounters":
        score = item.get("trendingScore")
        try:
            trend: float | None = None if score is None else float(score)
        except (TypeError, ValueError):
            trend = None
        return cls(
            repo_id=str(item.get("id") or item.get("modelId") or item.get("_id") or ""),
            likes=_int_or_zero(item.get("likes")),
            downloads=_int_or_none(item.get("downloads")),
            trending_score=trend,
        )


@dataclass
class HFListPage:
    """One ``/api/{kind}`` listing: the Hub returns a bare array, no total."""

    items: list[HFRepo] = field(default_factory=list)
    rate_limit: RateLimit = field(default_factory=RateLimit)
    etag: str | None = None
    from_cache: bool = False


@dataclass
class HFDay:
    """One stored counter observation: the cumulative value on ``day``.

    Unlike ``StarDay`` (which GitHub's star-history endpoint reports as a daily
    *gain*), the Hub exposes only cumulative counters, so a day holds the value
    and a window gain is a difference. See ``github_tool/hf_stats.py``.
    """

    day: date
    value: int


@dataclass
class HFTrendRow:
    """A ranked HF repo with its counter gains over every window.

    ``gains``/``complete`` are keyed by counter then window, because the three
    counters are independent series: a repo can have complete 7-day like history
    and no download history at all. ``velocity_for`` refuses an incomplete or
    non-positive window exactly like ``TrendRow.velocity_for`` does.
    """

    repo: HFRepo
    gains: dict[str, dict[int, int]] = field(default_factory=dict)
    complete: dict[str, dict[int, bool]] = field(default_factory=dict)
    is_new: bool = False

    def gain(self, counter: str, window: int) -> int:
        return self.gains.get(counter, {}).get(window, 0)

    def is_complete(self, counter: str, window: int) -> bool:
        return self.complete.get(counter, {}).get(window, False)

    def value(self, counter: str) -> int:
        if counter == "likes":
            return self.repo.likes
        if counter == "downloads":
            return self.repo.downloads
        return int(self.repo.trending_score or 0)

    def velocity_for(self, counter: str, window: int) -> float | None:
        """Counter gained per day across an arbitrary, fully covered window."""
        if window <= 0 or not self.is_complete(counter, window):
            return None
        return round(self.gain(counter, window) / window, 2)

    def relative_for(self, counter: str, window: int) -> float | None:
        """Growth as a percentage of the counter at the start of the window."""
        if not self.is_complete(counter, window):
            return None
        gain = self.gain(counter, window)
        if gain <= 0:
            return 0.0
        return round(gain / max(self.value(counter) - gain, 1) * 100, 2)

    def acceleration_for(self, counter: str, window: int) -> float | None:
        """Recent per-day gain against the next longer window's per-day gain.

        ``7`` compares against 30 days (the historical definition). Windows
        without a longer baseline, or with incomplete history, or whose baseline
        never grew, have no acceleration and return ``None`` — exactly like
        ``TrendRow.acceleration_for``.
        """
        baseline = ACCELERATION_BASELINES.get(window)
        if (
            baseline is None
            or not self.is_complete(counter, window)
            or not self.is_complete(counter, baseline)
            or self.gain(counter, baseline) <= 0
        ):
            return None
        return round(
            (self.gain(counter, window) / window)
            / (self.gain(counter, baseline) / baseline),
            3,
        )


@dataclass
class StarDay:
    day: date
    gained: int


# Longer comparison window used to compute acceleration for a given window.
ACCELERATION_BASELINES: dict[int, int] = {1: 7, 7: 30, 30: 90, 90: 365}


@dataclass
class TrendRow:
    repo: Repo
    gains: dict[int, int]
    relative_growth: float | None
    acceleration: float | None
    is_new: bool
    # Whether each window is backed by a complete history. ``None`` means the
    # caller did not track completeness (e.g. a hand-built row); in that case
    # any window present in ``gains`` is assumed complete.
    has_data: dict[int, bool] | None = None
    # Per-day star gains inside the selected ranking window, keyed by days
    # before today (0 is today). ``None`` means the caller never loaded daily
    # rows — a hand-built row, or a sort that does not need per-day shape.
    daily_gains: dict[int, int] | None = None
    # This row's percentile inside its own language for the applied sort, 0–100
    # with 100 first. ``None`` until the engine ranks a whole pool: a single
    # row has no position, and a guessed one would be a lie.
    language_percentile: float | None = None

    def gain(self, window: int) -> int:
        return self.gains.get(window, 0)

    def _complete(self, window: int) -> bool:
        if self.has_data is None:
            return window in self.gains
        return self.has_data.get(window, False)

    def relative_growth_for(self, window: int) -> float | None:
        """Relative growth for an arbitrary, fully covered window."""
        if not self._complete(window):
            return None
        if window == 7:
            return self.relative_growth
        gain = self.gain(window)
        if gain <= 0:
            return 0.0
        return round(gain / max(self.repo.stars - gain, 1) * 100, 2)

    def velocity_for(self, window: int) -> float | None:
        """Stars gained per day across an arbitrary, fully covered window.

        Unlike ``relative_growth_for``/``acceleration_for``, this is also
        offered for reference windows that are not the selected one, so a
        partial window must report ``None`` rather than a plausible-looking
        number. It works for hand-built rows exactly like ``_complete`` does.
        """
        if not self._complete(window) or window <= 0:
            return None
        return round(self.gain(window) / window, 2)

    def acceleration_for(self, window: int) -> float | None:
        """Recent daily gain vs the next longer standard window's daily gain.

        ``7`` compares against 30 days (the historical definition). Windows
        without a longer baseline, or with incomplete history, have no
        acceleration and return ``None``.
        """
        baseline = ACCELERATION_BASELINES.get(window)
        if (
            baseline is None
            or not self._complete(window)
            or not self._complete(baseline)
            or self.gain(baseline) <= 0
        ):
            return None
        return round((self.gain(window) / window) / (self.gain(baseline) / baseline), 3)

    def cooling_for(self, window: int) -> float | None:
        """Daily-rate drop between the older and the newer half of the window.

        Only computed when the repo really peaked inside the window and has
        since turned negative: momentum that reversed, not merely a low total
        gain, which is what ``decaying`` already reports. ``None`` for an
        incomplete window, a window shorter than two days, or a repo that never
        rose — a partial window must not be laundered into a plausible number.
        """
        if self.daily_gains is None or window < 2 or not self._complete(window):
            return None
        split = window // 2
        # Offsets count backwards from today, so the older half is the larger
        # offsets; a day with no stored row is a zero-gain day, exactly as
        # ``star_series`` treats a gap.
        older = [
            self.daily_gains.get(offset, 0)
            for offset in range(window - 1, split - 1, -1)
        ]
        recent = [
            self.daily_gains.get(offset, 0) for offset in range(split - 1, -1, -1)
        ]
        if max(older) <= 0 or sum(recent) >= 0:
            return None
        return round(sum(older) / len(older) - sum(recent) / len(recent), 2)
