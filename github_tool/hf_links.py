"""Cross-source link: match an HF repo to a GitHub repo, explicitly or not at all.

Phase 16, subtask 9.7. The only accepted evidence is written on the model card
itself:

1. the card's YAML front matter ``repo:`` key (the Hub convention), which may be
   a full URL or a bare ``owner/name``;
2. a GitHub URL inside a markdown *link* (``[label](https://github.com/o/r)``)
   or an HTML anchor;
3. a bare GitHub URL in the card body.

Nothing else counts. A model called ``generative-models`` by an organisation that
also owns a GitHub repo of a nearby name is **not** a match: name similarity is
exactly the kind of guess that would put the wrong star count next to the wrong
model, so the card must say so. When it does not, no link is stored and the UI
says "no GitHub link on the card".
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit


# A GitHub repo URL, with or without scheme, and with or without ``www.``.
# The path is truncated to two segments wherever it appears, so
# ``.../owner/repo/blob/main/README.md`` still resolves to ``owner/repo``.
GITHUB_URL_RE = re.compile(
    r"(?:https?://)?(?:www\.)?github\.com/([A-Za-z0-9._-]+)/([A-Za-z0-9._-]+)",
    re.IGNORECASE,
)

# The front matter ``repo:`` key, which Hub cards write as either a URL or the
# bare ``owner/name`` pair.
FRONT_MATTER_REPO_RE = re.compile(
    r"^\s*repo:\s*[\"']?(?:https?://(?:www\.)?github\.com/)?"
    r"([A-Za-z0-9._-]+)/([A-Za-z0-9._-]+?)[\"']?\s*$",
    re.IGNORECASE | re.MULTILINE,
)

# Markdown links (``[label](url)``) and HTML anchors (``<a href="url">``). Image
# syntax is deliberately excluded: a card's badge images routinely point at
# another repository's assets, and a logo is not a declaration of where the code
# lives. The negative lookbehind skips ``![...](...)``.
MARKDOWN_LINK_RE = re.compile(r"(?<!\!)\[[^\]]*\]\(\s*<?([^)\s>]+)>?[^)]*\)")
HTML_ANCHOR_RE = re.compile(
    r"<a\b[^>]*\bhref\s*=\s*[\"']([^\"']+)[\"'][^>]*>", re.IGNORECASE
)

# Front matter delimiters, so a ``repo:`` key is only read from the card header.
_FRONT_MATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---", re.DOTALL)

# Paths that are not repositories, so a link to ``github.com/orgs/foo`` or a
# bare ``github.com/foo`` is never mistaken for one.
_NON_REPO_OWNERS = frozenset(
    {
        "orgs",
        "organizations",
        "sponsors",
        "settings",
        "marketplace",
        "features",
        "topics",
    }
)
_BARE_OWNER_PATHS = frozenset({"blob", "tree", "raw", "commit", "releases", "issues"})


@dataclass(frozen=True)
class CardLink:
    """The one GitHub repo a card names, and why it is believed."""

    github_full_name: str
    source: str  # "repo key" | "markdown link" | "html anchor" | "bare url"


def normalise_github_url(value: str) -> str | None:
    """``owner/name`` for a GitHub URL, or None when it is not a repo link.

    Strips the scheme, ``www.``, any trailing slash or ``.git``, and everything
    after the second path segment, so a deep link and a repo root agree. A URL
    with fewer than two path segments, or whose first segment is a GitHub
    non-repo namespace, is not a repo link.
    """
    raw = (value or "").strip().strip("<>").rstrip(".,);")
    if not raw:
        return None
    if "://" not in raw:
        raw = "https://" + raw.lstrip("/")
    parts = urlsplit(raw)
    host = (parts.netloc or "").lower()
    if not (host == "github.com" or host.endswith(".github.com")):
        return None
    if host.endswith(".github.com") and host not in {"www.github.com", "github.com"}:
        # A subdomain such as gist.github.com is not a repository.
        return None
    segments = [unquote(segment) for segment in parts.path.split("/") if segment]
    segments = [seg[:-4] if seg.endswith(".git") else seg for seg in segments]
    if len(segments) < 2:
        return None
    owner, name = segments[0], segments[1]
    if not owner or not name:
        return None
    if owner.lower() in _NON_REPO_OWNERS or name.lower() in _BARE_OWNER_PATHS:
        return None
    return f"{owner}/{name}"


def _front_matter(card: str) -> str:
    match = _FRONT_MATTER_RE.match(card or "")
    return match.group(1) if match else ""


# ``![alt](url)`` and ``<img src="url" ...>``: images are removed before the
# bare-URL tier, because a card's badges routinely point at another repository's
# assets and a logo is not a declaration of where the code lives.
_MARKDOWN_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_HTML_IMAGE_RE = re.compile(r"<img\b[^>]*>", re.IGNORECASE)


def _without_images(card: str) -> str:
    return _HTML_IMAGE_RE.sub(" ", _MARKDOWN_IMAGE_RE.sub(" ", card or ""))


def parse_github_repo(card: str | None) -> CardLink | None:
    """The GitHub repo a model card names, or ``None`` when it names none.

    Precedence is deliberate: the ``repo:`` key is the Hub's own convention and
    wins outright; then markdown/HTML links, which are declarations the card
    author wrote as links; then bare URLs, which are the weakest evidence. The
    first match in document order wins within a tier, so the same card always
    yields the same answer.
    """

    if not card:
        return None
    front_matter = _front_matter(card)
    if front_matter:
        for key, value in re.findall(
            r"^\s*([A-Za-z_][\w-]*):\s*(.*?)\s*$", front_matter, re.M
        ):
            if key.lower() != "repo":
                continue
            cleaned = value.strip().strip("'\"")
            if not cleaned:
                continue
            pair = normalise_github_url(cleaned) or _bare_pair(cleaned)
            if pair:
                return CardLink(github_full_name=pair, source="repo key")

    body = _without_images(card)
    for pattern in (MARKDOWN_LINK_RE, HTML_ANCHOR_RE):
        for match in pattern.finditer(body):
            pair = normalise_github_url(match.group(1))
            if pair:
                return CardLink(
                    github_full_name=pair,
                    source="markdown link"
                    if pattern is MARKDOWN_LINK_RE
                    else "html anchor",
                )

    for match in GITHUB_URL_RE.finditer(body):
        pair = normalise_github_url(
            f"https://github.com/{match.group(1)}/{match.group(2)}"
        )
        if pair:
            return CardLink(github_full_name=pair, source="bare url")
    return None


def _bare_pair(value: str) -> str | None:
    """A bare ``owner/name`` (the ``repo:`` shorthand), or None."""
    candidate = value.strip().strip("'\"")
    if candidate.count("/") != 1:
        return None
    owner, _, name = candidate.partition("/")
    if not owner or not name or "/" in name:
        return None
    if any(part.startswith((".", "-")) for part in (owner, name)):
        return None
    return f"{owner}/{name}"


def link_repo_from_card(
    db, client, repo, *, card_text: str | None = None
) -> CardLink | None:
    """Read the card for one indexed HF repo and store the link it declares.

    ``card_text`` lets a caller that already fetched the card avoid a second
    request. The card is a resolver read (public repos), so an offline run raises
    before any transport call rather than silently skipping.
    """
    from .hf import validate_kind  # local import: keeps the module import-light

    validate_kind(repo.kind)
    text = card_text if card_text is not None else client.model_card(repo.repo_id)
    link = parse_github_repo(text)
    if link is None:
        return None
    stored = db.link_hf_repo_github(repo.repo_id, link.github_full_name, repo.kind)
    return link if stored else None


def link_indexed_repos(
    db,
    client,
    repo_ids: list[str] | None = None,
    *,
    kind: str | None = None,
    limit: int | None = None,
    progress=None,
) -> dict[str, int]:
    """Link the indexed set from their cards, counting what happened.

    A repo whose card names no GitHub repo is counted as ``unlinked`` rather than
    an error: the card genuinely has nothing to link, and inventing a match is
    the failure mode this module exists to prevent. A transport failure is an
    error and is logged with the repo id.
    """
    if repo_ids is not None:
        repos = db.get_hf_repos(repo_ids, kind)
    else:
        repos = db.list_hf_repos(
            kind=kind, limit=limit if limit is not None else 1_000_000
        )
    if limit is not None and repo_ids is None:
        repos = repos[:limit]
    result = {"requested": len(repos), "linked": 0, "unlinked": 0, "errors": 0}
    for done, repo in enumerate(repos, start=1):
        try:
            link = link_repo_from_card(db, client, repo)
        except Exception as exc:  # noqa: BLE001 - one bad card must not stop the run
            result["errors"] += 1
            logger.warning("HF card read failed for %s: %s", repo.repo_id, exc)
        else:
            if link is None:
                result["unlinked"] += 1
            else:
                result["linked"] += 1
        if progress is not None:
            progress(done, len(repos))
    return result


logger = logging.getLogger(__name__)
