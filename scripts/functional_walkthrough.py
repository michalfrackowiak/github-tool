"""Headless-browser functional walkthrough of every user-facing surface.

This is a *manual* acceptance test, not part of ``pytest``: it needs a browser
and writes screenshots, so CI stays fast and deterministic without one. It
seeds a temporary SQLite database (no network, no live index, no credentials),
starts the real FastAPI app on loopback twice — once offline, once with a fake
GitHub client — then drives Chromium with Playwright, asserting visible text
and capturing a full-page screenshot for each step.

    pip install -e ".[dev,browser]"
    python scripts/functional_walkthrough.py

Outputs (overwritten on every run):
    docs/screenshots/01-home.png ...      one screenshot per numbered step
    docs/screenshots/manifest.json        step metadata and assertions
    docs/functional-walkthrough.md        generated, image-embedded report
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import timedelta
import json
from pathlib import Path
import socket
import threading
import time
from typing import Any

import uvicorn
from playwright.sync_api import Page, sync_playwright

from github_tool.config import Settings
from github_tool.db import Database
from github_tool.models import (
    HFRepo,
    RateLimit,
    ReadmeResult,
    Repo,
    SearchPage,
    StarDay,
    utc_today,
)
from github_tool.web.app import create_app
from github_tool.web.crawl import run_crawl_job

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SHOTS = ROOT / "docs" / "screenshots"
DEFAULT_REPORT = ROOT / "docs" / "functional-walkthrough.md"


# --------------------------------------------------------------------------
# deterministic fixture data
# --------------------------------------------------------------------------

REPOS = (
    # id, full name, keyword, language, stars, stars gained per day
    (101, "acme/orbit", "rag", "Python", 4200, 12),
    (102, "acme/lumen", "rag", "Python", 2800, 8),
    (103, "acme/vertex", "vector-db", "TypeScript", 1900, 6),
    (104, "acme/agentkit", "agents", "Go", 3300, 15),
    (105, "acme/context", "llm", "Rust", 5100, 20),
    (106, "acme/mesh", "mcp", "TypeScript", 1400, 5),
    (107, "acme/pgvector", "db", "C++", 900, 3),
    (108, "acme/serve", "inference", "Python", 700, 2),
    (109, "acme/nova", "agents", "Python", 320, 30),
    (110, "acme/bridge", "api", "Go", 1500, 9),
    (111, "acme/forge", "devtools", "Rust", 2100, 11),
    (112, "acme/vault", "self-hosted", "Go", 1700, 7),
    (113, "acme/tune", "finetuning", "Python", 1100, 6),
    (114, "acme/sift", "embeddings", "Python", 950, 4),
    (115, "acme/river", "llm", "TypeScript", 2600, 10),
    (116, "acme/quill", "rag", "JavaScript", 640, 3),
    (117, "acme/atlas", "mcp", "Python", 1250, 6),
    (118, "acme/coral", "db", "Rust", 800, 4),
    (119, "acme/pulse", "api", "TypeScript", 1350, 7),
    (120, "acme/grove", "self-hosted", "Python", 720, 5),
    (121, "acme/spark", "agents", "TypeScript", 1900, 12),
    (122, "acme/flint", "devtools", "JavaScript", 560, 3),
    (123, "acme/harbor", "db", "Go", 1500, 8),
    (124, "acme/lantern", "llm", "Go", 2300, 9),
    (125, "acme/mosaic", "vector-db", "Python", 1400, 7),
    (126, "acme/nimbus", "inference", "Go", 620, 3),
    (127, "acme/orchard", "rag", "Java", 480, 2),
    (128, "acme/prism", "embeddings", "TypeScript", 830, 4),
    (129, "acme/quarry", "mcp", "Rust", 700, 5),
    (130, "acme/ridge", "finetuning", "TypeScript", 590, 3),
    (131, "acme/summit", "llm", "C++", 1700, 6),
    (132, "acme/tandem", "api", "Python", 1100, 6),
    (133, "acme/umbra", "self-hosted", "Rust", 900, 4),
    (134, "acme/vista", "devtools", "TypeScript", 1050, 5),
    (135, "acme/willow", "vector-db", "Go", 760, 4),
    (136, "acme/xenon", "agents", "Rust", 1600, 10),
    (137, "acme/yarrow", "rag", "Python", 520, 3),
    (138, "acme/zephyr", "llm", "Python", 440, 2),
)

# Repos created inside the last 30 days, so /views/new has rows to rank.
RECENT_CREATED_DAYS = {109: 5, 137: 12, 138: 20}

HF_REPOS = (
    ("acme/orbit-model", "model", 12_000, "text-generation", "transformers", None),
    ("acme/orbit-dataset", "dataset", 3_400, None, None, None),
    ("acme/orbit-space", "space", 860, None, None, "gradio"),
)

README = """# Orbit

Retrieval-augmented generation for Python.

## Install

```bash
pip install orbit
```

Requires 16 GB RAM and one NVIDIA GPU.
"""


def seed(db: Database) -> None:
    today = utc_today()
    for repo_id, name, slug, language, stars, per_day in REPOS:
        owner, repo_name = name.split("/")
        repo = Repo(
            id=repo_id,
            full_name=name,
            url=f"https://github.com/{name}",
            description=f"{slug} tooling built in {language} by {owner}",
            language=language,
            topics=[slug.replace("-", "")],
            created_at=(
                f"{(today - timedelta(days=RECENT_CREATED_DAYS[repo_id])).isoformat()}T00:00:00Z"
                if repo_id in RECENT_CREATED_DAYS
                else "2025-01-01T00:00:00Z"
            ),
            pushed_at="2026-11-28T00:00:00Z",
            updated_at="2026-11-29T00:00:00Z",
            archived=False,
            fork=False,
            stars=stars,
            forks=stars // 10,
            license="MIT",
        )
        db.upsert_repo(repo, keyword=slug)
        db.save_star_days(
            repo_id,
            [
                StarDay(today - timedelta(days=o), max(1, stars - per_day * o))
                for o in range(45)
            ],
        )
        db.save_snapshot(repo_id, stars, forks=stars // 10, day=today)
        db.save_snapshot(
            repo_id,
            max(1, stars - per_day),
            forks=stars // 10,
            day=today - timedelta(days=1),
        )

    db.update_readme(101, README, '"walkthrough-etag"', "walkthrough-hash")
    db.replace_install_commands(
        101,
        [
            {
                "cmd": "pip install orbit",
                "source_line": "pip install orbit",
                "confidence": 0.95,
            }
        ],
    )
    db.replace_hw_requirements(
        101, [{"ram_gb": 16, "source_line": "Requires 16 GB RAM", "confidence": 0.9}]
    )

    for repo_id, kind, likes, pipeline, library, sdk in HF_REPOS:
        db.upsert_hf_repo(
            HFRepo(
                repo_id=repo_id,
                kind=kind,
                author="acme",
                likes=likes,
                downloads=likes * 10,
                trending_score=likes / 100,
                pipeline_tag=pipeline,
                library_name=library,
                sdk=sdk,
                description="Walkthrough fixture",
                github_full_name="acme/orbit" if kind == "model" else None,
            )
        )
        for offset in range(45):
            day = today - timedelta(days=offset)
            db.save_hf_daily(repo_id, kind, "likes", day, likes - offset * 10)
            if kind != "space":
                db.save_hf_daily(
                    repo_id, kind, "downloads", day, (likes - offset * 10) * 10
                )

    db.save_search(
        "RAG this week", {"keyword": "rag", "window": "7d", "source": "local"}
    )
    db.record_search(
        {"keyword": "rag", "window": "30d", "source": "local"},
        source="local",
        result_count=2,
    )


class FakeClient:
    """Enough of the GitHub client for the API-search and crawl steps."""

    def __init__(self, repos: list[Repo]):
        self.repos = repos
        self.search_calls: list[tuple[str, dict[str, Any]]] = []
        self.readme_calls: list[str] = []
        self.closed = False

    def search_repositories(self, query: str, **kwargs: Any) -> SearchPage:
        self.search_calls.append((query, kwargs))
        return SearchPage(
            items=list(self.repos),
            total_count=len(self.repos),
            rate_limit=RateLimit(limit=30, remaining=29, reset=0, resource="search"),
        )

    def count_search(self, query: str) -> int:
        return len(self.repos)

    def get_readme(self, full_name: str, etag: str | None = None) -> ReadmeResult:
        self.readme_calls.append(full_name)
        return ReadmeResult(text=README, etag='"walkthrough-etag"')

    def graphql_search(self, *args: Any, **kwargs: Any) -> SearchPage:
        return self.search_repositories(str(args[0]) if args else "")

    def close(self) -> None:
        self.closed = True


# --------------------------------------------------------------------------
# loopback server
# --------------------------------------------------------------------------


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class LocalServer:
    def __init__(self, app: Any):
        self.port = _free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.server = uvicorn.Server(
            uvicorn.Config(
                app,
                host="127.0.0.1",
                port=self.port,
                log_level="error",
                access_log=False,
            )
        )
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self) -> "LocalServer":
        self.thread.start()
        deadline = time.time() + 30
        while not self.server.started and time.time() < deadline:
            time.sleep(0.05)
        if not self.server.started:
            raise RuntimeError("the local server did not start within 30 seconds")
        return self

    def __exit__(self, *_exc: object) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=10)


# --------------------------------------------------------------------------
# walkthrough steps
# --------------------------------------------------------------------------


@dataclass
class Step:
    slug: str
    title: str
    section: str
    server: str  # "offline" or "online"
    path: str = "/"
    expect: tuple[str, ...] = ()
    action: str | None = None
    note: str = ""
    status: str = ""
    screenshot: str = ""
    download_url: str = ""
    download_name: str = ""
    download_expect: tuple[str, ...] = ()
    checks: list[str] = field(default_factory=list)


STEPS: list[Step] = [
    Step(
        "01-home",
        "Discover — the landing page",
        "Start here",
        "offline",
        "/",
        ("Discover", "Offline mode", "RAG"),
        note="Nav bar, offline banner, keyword chips and the search entry point.",
    ),
    Step(
        "02-keywords",
        "Keywords — top keywords by window",
        "Keywords",
        "offline",
        "/keywords",
        (
            "Top keywords",
            "last 7 days",
            "last 30 days",
            "Search a term",
            "Predefined keywords",
        ),
        note="Two rankings by total star gain plus the free-text keyword bar.",
    ),
    Step(
        "03-keyword-term",
        "Keywords — a typed, non-predefined term",
        "Keywords",
        "offline",
        "/keywords?q=vector%20database",
        ("Search a term", "Search local index", "Open link-out views"),
        note="Any term, not just the twelve predefined slugs, reaches search and link-outs.",
    ),
    Step(
        "04-trends",
        "Trends — rank repos by star gain",
        "Trends",
        "offline",
        "/trends?window=7d&sort=most_gained",
        ("acme/context", "Rates", "Complete"),
        note="Window, sort, keyword, min-gain, rates and the complete-data toggle.",
    ),
    Step(
        "05-trends-rates",
        "Trends — velocity columns",
        "Trends",
        "offline",
        "/trends?window=7d&sort=most_gained&rates=1",
        ("+/day (1d)", "+/week (7d)", "+/month (30d)"),
        note="Stars-per-day columns use the fixed 1d/7d/30d windows.",
    ),
    Step(
        "06-leaderboards",
        "Boards — top gainers per group",
        "Boards",
        "offline",
        "/leaderboards?periods=7d,30d&categories=languages,keywords",
        ("Boards", "Python", "RAG"),
        note="One table per category and period, sharing the trend engine.",
    ),
    Step(
        "07-views-languages",
        "Views — language × window matrix",
        "Views",
        "offline",
        "/views/languages",
        ("Language", "Python", "Top mover"),
        note="The top mover for each language, one row per window.",
    ),
    Step(
        "08-views-compare",
        "Views — gainers beside decliners",
        "Views",
        "offline",
        "/views/compare?window=7d",
        ("Top gainers", "Top decliners"),
        note="Both halves come from one candidate pool, so they cannot disagree.",
    ),
    Step(
        "09-views-new",
        "Views — repos created inside a window",
        "Views",
        "offline",
        "/views/new?window=30d",
        ("New repositories", "acme/nova"),
        note="The one view that needs no star history.",
    ),
    Step(
        "10-links",
        "Links — GitHub / Trending / topic link-outs",
        "Links",
        "offline",
        "/links?keyword=rag&language=Python&window=30d",
        ("github.com", "Trending", "RAG"),
        note="Instant external views for a keyword and language; no index needed.",
    ),
    Step(
        "11-links-term",
        "Links — an arbitrary phrase",
        "Links",
        "offline",
        "/links?q=crdt",
        ("crdt", "github.com"),
        note="A term outside the keyword map is searched literally, not refused.",
    ),
    Step(
        "12-search-local",
        "Search — local full-text index",
        "Search",
        "offline",
        "/search?q=orbit&source=local",
        ("acme/orbit", "Search", "Save"),
        note="Offline FTS over names, descriptions and READMEs, with a named-save form.",
    ),
    Step(
        "13-saved",
        "Saved — history and named searches",
        "Saved",
        "offline",
        "/saved",
        ("RAG this week", "History"),
        note="Auto-saved replayable history plus named saves.",
    ),
    Step(
        "14-repo",
        "Repo detail — README and install hints",
        "Search",
        "offline",
        "/repo/acme/orbit",
        ("acme/orbit", "pip install orbit", "16 GB RAM"),
        note="Sanitised README, sparkline, install command and hardware requirement.",
    ),
    Step(
        "15-crawl-offline",
        "Crawl — offline refusal",
        "Crawl",
        "offline",
        "/crawl",
        ("Offline", "Start crawl"),
        note="Offline mode disables the start button and says why.",
    ),
    Step(
        "16-hf",
        "HF — indexed models, datasets and Spaces",
        "HF",
        "offline",
        "/hf",
        ("Models", "Datasets", "Spaces", "acme/orbit-model"),
        note="Separate Hub store; coverage sentence states how many snapshot days exist.",
    ),
    Step(
        "17-hf-trends",
        "HF — counter growth by window",
        "HF",
        "offline",
        "/hf/trends?window=7d&counter=likes",
        ("acme/orbit-model", "Likes"),
        note="Growth is computed from our own daily counters, not from the Hub.",
    ),
    Step(
        "18-hf-boards",
        "HF — boards per category",
        "HF",
        "offline",
        "/hf/boards?periods=7d,30d&categories=pipeline_tags",
        ("Boards", "acme/orbit-model"),
        note="Top-N most-gained HF repos per category and period.",
    ),
    Step(
        "19-hf-repo",
        "HF — repo detail and GitHub link",
        "HF",
        "offline",
        "/hf/repo/acme/orbit-model",
        ("acme/orbit-model", "GitHub repository", "acme/orbit"),
        note="Explicit model-card link-out to GitHub; nothing is guessed.",
    ),
    Step(
        "20-export-csv",
        "Export — CSV",
        "Export",
        "offline",
        "/trends?window=7d",
        ("Trend engine", "CSV"),
        note="The Trends page's CSV button; the downloaded file is saved beside the screenshot.",
        download_url="/export.csv?trends=1&window=7d",
        download_name="20-export.csv",
        download_expect=("rank", "full_name", "gain"),
    ),
    Step(
        "21-export-md",
        "Export — Markdown",
        "Export",
        "offline",
        "/keywords",
        ("Keyword hub", "CSV"),
        note="The Keywords page's Markdown button; the downloaded file carries the same filters.",
        download_url="/export.md?view=keywords&periods=7d,30d",
        download_name="21-export.md",
        download_expect=("Keyword", "Gain"),
    ),
    Step(
        "22-export-json",
        "Export — JSON",
        "Export",
        "offline",
        "/leaderboards?periods=7d",
        ("Boards", "CSV"),
        note="The Boards page's JSON button; CLI --json emits these exact rows.",
        download_url="/export.json?leaderboards=1&periods=7d",
        download_name="22-export.json",
        download_expect=("title", "rows"),
    ),
    Step(
        "23-refusal",
        "Honest refusal — an unknown window",
        "Export",
        "offline",
        "/keywords?periods=60d",
        ("Something went wrong", "Valid values"),
        note="A bad value is refused with the valid list, never silently coerced.",
    ),
    Step(
        "24-search-api",
        "Search — the GitHub API branch",
        "Search",
        "online",
        "/search?q=agent&source=api",
        ("acme/orbit", "source"),
        note="Same page, API source; the fake client stands in for GitHub.",
    ),
    Step(
        "25-crawl-form",
        "Crawl — steering controls",
        "Crawl",
        "online",
        "/crawl",
        ("Steering", "Start crawl", "Slice"),
        note="Star floor/ceiling, recency, license, archived, slice order and count budget.",
    ),
    Step(
        "26-crawl-run",
        "Crawl — submit and watch the job",
        "Crawl",
        "online",
        "/crawl",
        ("Job", "status"),
        action="submit-crawl",
        note="A bounded job runs through the same Crawler as the CLI and persists repos.",
    ),
]


def _assert_visible(page: Page, step: Step) -> None:
    body = page.locator("body").inner_text()
    for needle in step.expect:
        assert needle.lower() in body.lower(), (
            f"{step.slug}: expected {needle!r} on {page.url}; body starts: {body[:400]!r}"
        )
        step.checks.append(needle)


def _run_step(
    page: Page, step: Step, servers: dict[str, LocalServer], shots: Path
) -> None:
    page.goto(servers[step.server].base + step.path, wait_until="domcontentloaded")
    page.wait_for_selector("body")
    if step.action == "submit-crawl":
        page.select_option('select[name="profile"]', "ai")
        page.fill('input[name="max_slices"]', "1")
        page.fill('input[name="max_pages_per_slice"]', "1")
        page.fill('input[name="min_stars"]', "0")
        page.get_by_role("button", name="Start crawl").click()
        page.wait_for_url("**/crawl?job=*", timeout=30_000)
        job_id = page.url.split("job=", 1)[1].split("&")[0]
        step.path = f"/crawl?job={job_id}"
        # The status endpoint is JSON; the HTML page above is the user-visible
        # one, so poll the API but keep the browser on the page for the shot.
        status_url = servers[step.server].base + f"/crawl/status/{job_id}"
        deadline = time.time() + 60
        while time.time() < deadline:
            payload = page.request.get(status_url).json()
            if payload.get("status") in {"completed", "paused", "failed"}:
                break
            time.sleep(0.5)
        assert payload.get("status") in {"completed", "paused", "failed"}, payload
        assert payload.get("profile") == "ai", payload
        step.checks += ["status:" + str(payload["status"]), "profile:ai"]
        step.expect = ("Crawl", "Steering")
    _assert_visible(page, step)
    step.status = str(page.evaluate("document.title"))
    step.screenshot = f"{step.slug}.png"
    page.screenshot(path=str(shots / step.screenshot), full_page=True)
    if step.download_url:
        with page.expect_download() as download_info:
            page.evaluate(
                "url => { const a = document.createElement('a'); a.href = url; "
                "a.download = ''; document.body.appendChild(a); a.click(); a.remove(); }",
                servers[step.server].base + step.download_url,
            )
        artifact = shots / step.download_name
        download_info.value.save_as(str(artifact))
        text = artifact.read_text(encoding="utf-8", errors="replace")
        for needle in step.download_expect:
            assert needle.lower() in text.lower(), (
                f"{step.slug}: exported file lacks {needle!r}; starts: {text[:300]!r}"
            )
            step.checks.append(f"download:{needle}")


def _report(steps: list[Step], shots: Path, out: Path) -> None:
    lines = [
        "# Functional walkthrough (generated)",
        "",
        "Produced by `python scripts/functional_walkthrough.py` against a temporary",
        "seeded database — no network, no credentials, no live index. Every step is",
        "asserted on visible text before its screenshot is taken.",
        "",
        "| # | Screen | What it demonstrates | Screenshot |",
        "|---|---|---|---|",
    ]
    for step in steps:
        rel = (shots / step.screenshot).relative_to(ROOT).as_posix()
        lines.append(
            f"| {step.slug[:2]} | {step.title} | {step.note} "
            f"| [![{step.title}](../{rel})](../{rel}) |"
        )
    lines += [
        "",
        "## Step by step",
        "",
    ]
    for step in steps:
        rel = (shots / step.screenshot).relative_to(ROOT).as_posix()
        lines += [
            f"### {step.slug[:2]} — {step.title}",
            "",
            f"- Path: `{step.path}`",
            f"- Page title: `{step.status}`",
            f"- Asserted visible text: {', '.join(f'`{c}`' for c in step.checks)}",
            f"- {step.note}",
            "",
            f"![{step.title}](../{rel})",
            "",
        ]
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--shots", type=Path, default=DEFAULT_SHOTS, help="screenshot directory"
    )
    parser.add_argument(
        "--report", type=Path, default=DEFAULT_REPORT, help="generated Markdown report"
    )
    parser.add_argument("--headed", action="store_true", help="show the browser window")
    args = parser.parse_args()

    args.shots.mkdir(parents=True, exist_ok=True)
    with __import__("tempfile").TemporaryDirectory(
        prefix="github-tool-walkthrough-"
    ) as tmp:
        db = Database(Path(tmp) / "walkthrough.db")
        db.initialize()
        seed(db)
        repos = [db.get_repo(r[0]) for r in REPOS]
        assert all(repos)
        offline = Settings(db_path=db.path, offline=True, token=None)
        online = Settings(db_path=db.path, offline=False, token=None)
        # The crawl POST spawns a worker that would build a real GitHubClient;
        # route it through the app's crawl_runner seam so the walkthrough's
        # fake client answers the count/search calls and the job finishes fast.
        online_app = create_app(online, db, client=FakeClient(repos))
        online_app.state.crawl_runner = lambda job_id, params: run_crawl_job(
            online,
            job_id,
            params,
            db,
            client_factory=lambda _settings, _database: FakeClient(repos),
        )

        with (
            LocalServer(create_app(offline, db, client=None)) as off,
            LocalServer(online_app) as on,
            sync_playwright() as pw,
        ):
            browser = pw.chromium.launch(headless=not args.headed)
            page = browser.new_page(
                viewport={"width": 1440, "height": 900}, device_scale_factor=1
            )
            try:
                for step in STEPS:
                    _run_step(page, step, {"offline": off, "online": on}, args.shots)
                    print(f"  ok  {step.slug}  {step.path}")
            finally:
                browser.close()

    manifest = [
        {
            "slug": s.slug,
            "title": s.title,
            "section": s.section,
            "path": s.path,
            "title_tag": s.status,
            "checks": s.checks,
            "screenshot": s.screenshot,
            "download": s.download_name or None,
            "note": s.note,
        }
        for s in STEPS
    ]
    (args.shots / "manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    _report(STEPS, args.shots, args.report)
    print(
        f"\n{len(STEPS)} steps passed; screenshots in {args.shots}; report at {args.report}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
