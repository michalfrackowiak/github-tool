"""Tests for the explicit HF-to-GitHub card link (Phase 16, subtask 9.7).

The rule under test is negative as much as positive: a card that names no GitHub
repo produces *no* link, and a similar-looking name is never promoted into one.
"""

from __future__ import annotations

import pytest

from github_tool.hf import HuggingFaceClient
from github_tool.hf_links import (
    CardLink,
    link_indexed_repos,
    link_repo_from_card,
    normalise_github_url,
    parse_github_repo,
)
from github_tool.models import HFRepo
from github_tool.hf import HuggingFaceError


def make_hf_repo(repo_id="acme/widget", kind="model", **kwargs) -> HFRepo:
    defaults = dict(
        author="acme",
        likes=100,
        tags=["customcode"],
        description="A demo model card",
    )
    defaults.update(kwargs)
    return HFRepo(repo_id=repo_id, kind=kind, **defaults)


# ------------------------------------------------------------------ normalising
@pytest.mark.parametrize(
    "value,expected",
    [
        (
            "https://github.com/Stability-AI/generative-models",
            "Stability-AI/generative-models",
        ),
        (
            "http://www.github.com/Stability-AI/generative-models/",
            "Stability-AI/generative-models",
        ),
        ("github.com/Stability-AI/generative-models", "Stability-AI/generative-models"),
        ("https://github.com/o/r.git", "o/r"),
        (
            "https://github.com/deepseek-ai/DeepSeek-R1/blob/main/LICENSE",
            "deepseek-ai/DeepSeek-R1",
        ),
        ("https://gist.github.com/o/r", None),
        ("https://gitlab.com/o/r", None),
        ("https://github.com/organizations/foo", None),
        ("https://github.com/topics", None),
        ("https://github.com/just-an-owner", None),
        ("https://example.com/github.com/o/r", None),
        ("", None),
    ],
)
def test_normalise_github_url(value, expected):
    assert normalise_github_url(value) == expected


# --------------------------------------------------------------------- parsing
def test_the_repo_front_matter_key_wins():
    card = """---
license: mit
repo: https://github.com/Stability-AI/generative-models
---
# Demo
See https://github.com/an/unrelated-repo for something else.
"""
    link = parse_github_repo(card)
    assert link == CardLink("Stability-AI/generative-models", "repo key")


def test_the_repo_front_matter_key_accepts_a_bare_pair():
    card = "---\nrepo: Stability-AI/generative-models\n---\n# Demo\n"
    assert parse_github_repo(card).github_full_name == "Stability-AI/generative-models"


def test_a_markdown_link_is_a_match():
    card = "# Demo\n\nCode: [generative-models](https://github.com/Stability-AI/generative-models)\n"
    link = parse_github_repo(card)
    assert link == CardLink("Stability-AI/generative-models", "markdown link")


def test_an_html_anchor_is_a_match():
    card = '<a href="https://github.com/Stability-AI/generative-models">code</a>\n'
    assert parse_github_repo(card).source == "html anchor"


def test_a_bare_url_is_a_match():
    card = (
        "# Demo\n\nImplementation: https://github.com/Stability-AI/generative-models\n"
    )
    assert parse_github_repo(card).source == "bare url"


def test_a_card_with_no_github_url_has_no_link():
    card = """---
license: mit
---
# Demo

[homepage](https://example.com/model) - see also https://huggingface.co/acme/widget
"""
    assert parse_github_repo(card) is None


def test_an_image_is_not_a_link():
    """A card's badge images often point at another repo's assets.

    ``DeepSeek-R1``'s card embeds logos from ``DeepSeek-V2``. Reading an image as
    a declaration would attach the wrong repository's stars to this model.
    """
    card = (
        '<img src="https://github.com/other-org/other-repo/raw/main/logo.svg" width="60%">\n'
        "![badge](https://github.com/other-org/other-repo/blob/main/badge.svg)\n"
    )
    assert parse_github_repo(card) is None


def test_a_repo_key_in_prose_is_not_a_repo_key():
    """Only the front matter ``repo:`` key counts, not a sentence using the word."""
    card = "# Demo\n\nThis repo: nothing here at all\n"
    assert parse_github_repo(card) is None


def test_the_front_matter_key_is_only_read_from_the_header():
    card = "---\nlicense: mit\n---\n\n## Notes\n\nrepo: some/other-repo\n"
    assert parse_github_repo(card) is None


def test_the_same_card_always_yields_the_same_answer():
    card = (
        "---\nrepo: owner/canonical\n---\n"
        "[first](https://github.com/first/one) and [second](https://github.com/second/two)\n"
    )
    for _ in range(3):
        assert parse_github_repo(card).github_full_name == "owner/canonical"


def test_an_empty_card_has_no_link():
    assert parse_github_repo("") is None
    assert parse_github_repo(None) is None


# ------------------------------------------------------------ storing the link
def test_link_repo_from_card_stores_the_declared_repo(db):
    repo = make_hf_repo()
    db.upsert_hf_repo(repo)
    card = "---\nrepo: https://github.com/Stability-AI/generative-models\n---\n# Demo\n"

    class Client:
        def model_card(self, repo_id):
            assert repo_id == repo.repo_id
            return card

    link = link_repo_from_card(db, Client(), repo)
    assert link.github_full_name == "Stability-AI/generative-models"
    assert (
        db.get_hf_repo(repo.repo_id).github_full_name
        == "Stability-AI/generative-models"
    )
    assert [
        r.repo_id for r in db.hf_repos_for_github("Stability-AI/generative-models")
    ] == [repo.repo_id]


def test_no_link_is_stored_when_the_card_names_none(db):
    db.upsert_hf_repo(make_hf_repo())

    class Client:
        def model_card(self, repo_id):
            return "# Demo\n\nNothing to see at https://example.com.\n"

    assert link_repo_from_card(db, Client(), db.get_hf_repo("acme/widget")) is None
    assert db.get_hf_repo("acme/widget").github_full_name is None


def test_a_missing_card_stores_nothing(db):
    db.upsert_hf_repo(make_hf_repo())

    class Client:
        def model_card(self, repo_id):
            return None

    assert link_repo_from_card(db, Client(), db.get_hf_repo("acme/widget")) is None


def test_a_name_similarity_is_never_promoted_to_a_link(db):
    """The failure mode this module exists to prevent."""
    db.upsert_hf_repo(make_hf_repo("generative-models/latent-diffusion"))
    # A GitHub repo of a nearby name exists in the index...
    from github_tool.models import Repo

    db.upsert_repo(
        Repo(
            id=7,
            full_name="Stability-AI/generative-models",
            url="https://github.com/Stability-AI/generative-models",
            stars=42000,
        )
    )

    class Client:
        def model_card(self, repo_id):
            return "# latent diffusion\nNo code link here.\n"

    link = link_repo_from_card(
        db, Client(), db.get_hf_repo("generative-models/latent-diffusion")
    )
    assert link is None
    assert db.hf_repos_for_github("Stability-AI/generative-models") == []
    # ...and the reverse lookup finds nothing to show on the GitHub page.
    assert db.hf_repos_for_github("stability-ai/generative-models") == []


def test_link_indexed_repos_counts_linked_unlinked_and_errors(db):
    db.upsert_hf_repo(make_hf_repo("acme/linked"))
    db.upsert_hf_repo(make_hf_repo("acme/plain"))
    db.upsert_hf_repo(make_hf_repo("acme/broken"))
    cards = {
        "acme/linked": "---\nrepo: acme/Repo\n---\n# Demo\n",
        "acme/plain": "# Demo\n\nno link at all\n",
    }

    class Client:
        def model_card(self, repo_id):
            if repo_id not in cards:
                raise HuggingFaceError("card read failed", status=500)
            return cards[repo_id]

    result = link_indexed_repos(db, Client())
    assert result == {"requested": 3, "linked": 1, "unlinked": 1, "errors": 1}
    assert db.get_hf_repo("acme/linked").github_full_name == "acme/Repo"


def test_link_indexed_repos_can_be_scoped_to_ids_and_kind(db):
    db.upsert_hf_repo(make_hf_repo("acme/one", kind="model"))
    db.upsert_hf_repo(make_hf_repo("acme/one", kind="dataset"))
    db.upsert_hf_repo(make_hf_repo("acme/two", kind="space"))
    calls: list[str] = []

    class Client:
        def model_card(self, repo_id):
            calls.append(repo_id)
            return "---\nrepo: acme/Repo\n---\n"

    link_indexed_repos(db, Client(), ["acme/one"], kind="model")
    assert calls == ["acme/one"]
    # The model row got the link; the dataset shares the id but not the link.
    assert db.get_hf_repo("acme/one", "model").github_full_name == "acme/Repo"
    assert db.get_hf_repo("acme/one", "dataset").github_full_name is None


def test_the_live_client_is_used_for_the_card_read(db):
    """``link_repo_from_card`` reads through the real client, so offline is a gate."""
    import httpx

    from github_tool.config import Settings

    settings = Settings(db_path=db.path, offline=True)
    client = HuggingFaceClient(
        settings,
        transport=httpx.MockTransport(
            lambda request: (_ for _ in ()).throw(AssertionError("must not be called"))
        ),
    )
    db.upsert_hf_repo(make_hf_repo())
    with pytest.raises(RuntimeError):
        link_repo_from_card(db, client, db.get_hf_repo("acme/widget"))
    client.close()
    assert db.get_hf_repo("acme/widget").github_full_name is None
