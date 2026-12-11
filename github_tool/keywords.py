"""Predefined keyword map and crawl profiles.

Generic terms such as "DB" or "API" are weak GitHub queries on their own, so
each keyword expands to a topic qualifier plus a couple of phrases. The crawler
runs every variant and merges the results locally by repo id.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path


LANGUAGES: tuple[str, ...] = (
    "Python",
    "JavaScript",
    "TypeScript",
    "Go",
    "Rust",
    "C",
    "C++",
    "Java",
    "PHP",
    "Ruby",
    "C#",
    "Swift",
    "Kotlin",
    "Jupyter Notebook",
    "Zig",
)

# Display windows used everywhere (UI, links, trend engine).
WINDOWS: tuple[tuple[str, str, int], ...] = (
    ("today", "Today", 1),
    ("7d", "Last 7 days", 7),
    ("30d", "Last 30 days", 30),
    ("90d", "Last 90 days", 90),
    ("365d", "Last year", 365),
)

WINDOW_DAYS: dict[str, int] = {key: days for key, _, days in WINDOWS}
WINDOW_LABELS: dict[str, str] = {key: label for key, label, _ in WINDOWS}


@dataclass(frozen=True)
class Keyword:
    name: str
    slug: str
    topic: str | None
    phrases: tuple[str, ...] = ()
    description: str = ""

    def variants(self) -> list[str]:
        """Query fragments, one per variant (without language qualifier)."""
        out: list[str] = []
        if self.topic:
            out.append(f"topic:{self.topic}")
        for phrase in self.phrases:
            out.append(f'"{phrase}"' if " " in phrase else phrase)
        return out or [self.name]

    def search_queries(
        self, language: str | None = None, min_stars: int = 0
    ) -> list[str]:
        queries = []
        for variant in self.variants():
            parts = [variant]
            if language:
                parts.append(f"language:{language}")
            if min_stars > 0:
                parts.append(f"stars:>={min_stars}")
            queries.append(" ".join(parts))
        return queries

    def link_query(self, language: str | None = None) -> str:
        """A single query for link-out views: topic when available, else phrase."""
        base = self.variants()[0]
        return f"{base} language:{language}" if language else base

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "slug": self.slug,
            "topic": self.topic,
            "phrases": list(self.phrases),
            "description": self.description,
            "variants": self.variants(),
        }


KEYWORDS: tuple[Keyword, ...] = (
    Keyword(
        "RAG",
        "rag",
        "rag",
        ("retrieval augmented generation",),
        "Retrieval-augmented generation frameworks and tools",
    ),
    Keyword(
        "LLM",
        "llm",
        "llm",
        ("large language model", "llm inference"),
        "Large language model tooling and applications",
    ),
    Keyword(
        "DB",
        "db",
        "database",
        ("database engine", "sql database"),
        "Databases, storage engines, and SQL tooling",
    ),
    Keyword(
        "API",
        "api",
        "api",
        ("api framework", "rest api"),
        "API frameworks, gateways, and clients",
    ),
    Keyword(
        "Agents",
        "agents",
        "ai-agents",
        ("ai agent", "agentic framework"),
        "AI agents and agentic orchestration",
    ),
    Keyword(
        "Vector DB",
        "vector-db",
        "vector-database",
        ("vector database", "vector search"),
        "Vector databases and similarity search",
    ),
    Keyword(
        "MCP",
        "mcp",
        "mcp",
        ("model context protocol", "mcp server"),
        "Model Context Protocol servers and clients",
    ),
    Keyword(
        "Inference",
        "inference",
        "inference",
        ("llm inference", "model serving"),
        "Model inference and serving engines",
    ),
    Keyword(
        "Embeddings",
        "embeddings",
        "embeddings",
        ("embedding model", "vector embeddings"),
        "Embedding models and utilities",
    ),
    Keyword(
        "Fine-tuning",
        "finetuning",
        "fine-tuning",
        ("fine tuning", "lora"),
        "Fine-tuning and parameter-efficient training",
    ),
    Keyword(
        "Diffusion",
        "diffusion",
        "diffusion-models",
        ("diffusion model", "stable diffusion"),
        "Diffusion models and image generation",
    ),
    Keyword(
        "Transformers",
        "transformers",
        "transformers",
        ("transformer model", "attention mechanism"),
        "Transformer architectures and training libraries",
    ),
    Keyword(
        "Vision",
        "vision",
        "computer-vision",
        ("computer vision", "image classification"),
        "Computer vision and multimodal perception",
    ),
    Keyword(
        "LLM Eval",
        "llm-eval",
        "llm-evaluation",
        ("llm evaluation", "model benchmark"),
        "LLM evaluation, benchmarks, and harnesses",
    ),
    Keyword(
        "Speech",
        "speech",
        "speech-recognition",
        ("speech recognition", "text to speech"),
        "Speech recognition and synthesis",
    ),
    Keyword(
        "Prompt Eng",
        "prompt-eng",
        "prompt-engineering",
        ("prompt engineering", "system prompt"),
        "Prompt engineering and prompt management",
    ),
    Keyword(
        "Self-hosted",
        "self-hosted",
        "self-hosted",
        ("self hosted", "self-hosted"),
        "Self-hostable applications and tooling",
    ),
    Keyword(
        "Devtools",
        "devtools",
        "developer-tools",
        ("developer tools", "dev tooling"),
        "Developer tooling and productivity",
    ),
)

KEYWORD_BY_SLUG: dict[str, Keyword] = {k.slug: k for k in KEYWORDS}
KEYWORD_BY_NAME: dict[str, Keyword] = {k.name: k for k in KEYWORDS}


@dataclass(frozen=True)
class CrawlProfile:
    """A crawl preset plus its own steering defaults.

    Beyond ``min_stars`` a profile can aim a run without any CLI flag: the
    per-keyword ``keyword_weights`` order the keywords (heaviest planned first,
    which matters when a run is cut short) and give heavier keywords a larger
    share of the run's count-call budget; ``max_languages`` caps how many of the
    declared languages are expanded, in declaration order; ``count_call_budget``
    bounds the count requests one run of the profile may spend.
    """

    name: str
    keywords: tuple[str, ...]
    languages: tuple[str, ...]
    min_stars: int = 20
    fetch_readmes: bool = True
    description: str = ""
    keyword_weights: dict[str, int] = field(default_factory=dict)
    max_languages: int | None = None
    count_call_budget: int | None = None

    def ordered_keywords(self) -> tuple[str, ...]:
        """Keywords heaviest-first, stable within equal weights."""
        weights = self.keyword_weights or {}
        return tuple(
            sorted(
                self.keywords,
                key=lambda slug: -max(1, int(weights.get(slug, 1))),
            )
        )

    def language_budget(self) -> tuple[str, ...]:
        """The languages this profile expands, capped in declaration order."""
        if self.max_languages is None:
            return self.languages
        return self.languages[: max(0, self.max_languages)]

    def steering(self) -> dict[str, object]:
        """JSON-serializable steering defaults for the keyword map document."""
        return {
            "keyword_weights": dict(self.keyword_weights or {}),
            "max_languages": self.max_languages,
            "count_call_budget": self.count_call_budget,
        }


PROFILES: dict[str, CrawlProfile] = {
    "default": CrawlProfile(
        "default",
        tuple(k.slug for k in KEYWORDS),
        ("Python", "TypeScript", "JavaScript", "Go", "Rust", "C", "C++", "Java", "PHP"),
        # 12 keywords x 9 languages is the widest profile, so it is the one that
        # needs the run-level count budget most: 2,592 calls covers every
        # keyword x language x variant cell at 12 instead of 24.
        count_call_budget=2592,
        description="All keywords across the most common languages",
    ),
    "ai": CrawlProfile(
        "ai",
        (
            "rag",
            "llm",
            "agents",
            "vector-db",
            "mcp",
            "inference",
            "embeddings",
            "finetuning",
            "diffusion",
            "transformers",
            "vision",
            "llm-eval",
            "speech",
            "prompt-eng",
        ),
        ("Python", "TypeScript", "Go", "Rust"),
        # Weights order the plan and split the budget: `rag` keeps a 19-call
        # allowance per cell, `llm` 12, the agent/vector/MCP trio 8, and the
        # remaining keywords 4 or less — projected against the 1280-call
        # budget below (56 keyword x language cells at the old ~23 per cell).
        keyword_weights={
            "rag": 3,
            "llm": 3,
            "agents": 2,
            "vector-db": 2,
            "mcp": 2,
            "diffusion": 2,
            "transformers": 2,
            "vision": 2,
            "inference": 1,
            "embeddings": 1,
            "finetuning": 1,
            "llm-eval": 1,
            "speech": 1,
            "prompt-eng": 1,
        },
        count_call_budget=1280,
        description="AI/LLM keywords",
    ),
    "systems": CrawlProfile(
        "systems",
        ("db", "inference", "api"),
        ("C", "C++", "Rust", "Go", "Zig"),
        count_call_budget=420,
        description="Systems and infrastructure keywords",
    ),
    "web": CrawlProfile(
        "web",
        ("api", "self-hosted", "devtools", "llm"),
        ("TypeScript", "JavaScript", "Python", "Go", "PHP", "Ruby"),
        count_call_budget=576,
        description="Web application and tooling keywords",
    ),
}


def get_keyword(name_or_slug: str) -> Keyword:
    key = name_or_slug.strip()
    if key in KEYWORD_BY_SLUG:
        return KEYWORD_BY_SLUG[key]
    if key in KEYWORD_BY_NAME:
        return KEYWORD_BY_NAME[key]
    raise KeyError(f"Unknown keyword: {name_or_slug!r}")


def resolve_keyword(term: str) -> Keyword | None:
    """The predefined keyword a typed term names, or ``None`` when it names none.

    A free-text search box receives spellings the map never declares —
    "Vector DB", "llm", "RAG" — and each of those should still reach the
    topic-tested query instead of the raw text. The lookup is deliberately
    forgiving in that order (exact slug, exact name, then a case-folded match on
    both) and returns ``None`` rather than raising, because "no predefined
    keyword" is a normal answer for a typed term, not an error: the caller then
    falls back to the raw text.
    """
    key = term.strip()
    if not key:
        return None
    if key in KEYWORD_BY_SLUG:
        return KEYWORD_BY_SLUG[key]
    if key in KEYWORD_BY_NAME:
        return KEYWORD_BY_NAME[key]
    folded = key.casefold()
    for candidate, keyword in (*KEYWORD_BY_SLUG.items(), *KEYWORD_BY_NAME.items()):
        if candidate.casefold() == folded:
            return keyword
    return None


def ad_hoc_keyword(term: str) -> Keyword:
    """A transient keyword whose query is the raw typed text.

    The twelve predefined keywords are a starting point, not a boundary: a term
    outside the map ("vector database", "crdt") is a legitimate search, so it
    becomes a keyword with no topic and the text itself as its only phrase. It
    is deliberately never written to the keyword map — a label a user typed
    once is not a crawl profile — so the crawler and the profiles are untouched.
    """
    key = term.strip()
    if not key:
        raise ValueError("A keyword term cannot be empty")
    return Keyword(name=key, slug=key, topic=None, phrases=(key,))


def keyword_map_document() -> dict[str, object]:
    return {
        "generated_for": "github-tool",
        "languages": list(LANGUAGES),
        "windows": [
            {"key": key, "label": label, "days": days} for key, label, days in WINDOWS
        ],
        "keywords": [k.to_dict() for k in KEYWORDS],
        "profiles": {
            name: {
                "keywords": list(p.keywords),
                "languages": list(p.languages),
                "min_stars": p.min_stars,
                "fetch_readmes": p.fetch_readmes,
                "description": p.description,
                **p.steering(),
            }
            for name, p in PROFILES.items()
        },
    }


def write_keyword_map(path: str | Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(keyword_map_document(), indent=2) + "\n", encoding="utf-8"
    )
    return path
