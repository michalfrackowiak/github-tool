# GitHub-Tool

Discover GitHub repositories by keyword and rank them by popularity **and recent star growth**. GitHub does not natively report "stars gained in the last N days" for a keyword, so GitHub-Tool combines instant link-out views with a local index and its own star-history data.

- **Phases 0–22 implemented** — link-out MVP, on-demand API search, resumable crawler, trend engine, web UI/export, extraction, hardening, README-search parity, activity/inflation sanity filters, fork-inclusive search, automatically saved searches, a bounded web crawl trigger, the ranking and filter expansions (`hot_new`, keyword filter, min-gain floor, velocity rates, an "only complete data" toggle, quick-pick chips), top-10 `/leaderboards` boards with terminal parity, the Phase 14 rankings and views (`decaying`, `breakout` with a `max_stars` ceiling, `cooling`, a per-language percentile column, and the `/views/languages`, `/views/compare`, `/views/new` views with CLI parity), the Phase 15 crawler steering (a star floor and ceiling, creation/push recency floors, a license key, `archived:false`, slice ordering, per-profile defaults, and a run-level count-call budget, all with `--dry-run`/`--plan-only` previews that make no request), the Phase 16 Hugging Face index (`/hf` pages and `hf-*` CLI commands over models, datasets, and Spaces), and the Phase 17 keyword hub (`/keywords`: top crawled keywords for the last 7 and 30 days ranked by total star gain, plus a free-text keyword bar), and the Phase 19 repo watchlist (`/watchlist` plus `github-tool watch add/remove/list/digest`, with per-window gains since the previous digest and CSV/Markdown/JSON export parity), and the Phase 20 Atom trend feeds (`/feeds/trends.xml` with autodiscovery and `trends --feed-url`) are all in place. Phase 0 evidence is in [`docs/phase0-validation.md`](docs/phase0-validation.md); live end-to-end checks are in [`docs/live-validation.md`](docs/live-validation.md).
- **Known caveats** — OSS Insight's trend ranking is unavailable (since 2026-03-01; GitHub Trending is used as the live hint source instead); authenticated validation currently uses an existing token, and a fine-grained public read-only token is recommended for scheduled use; README extraction is line-verified and semantically reviewed, but an independent human spot-check is still recommended for business-critical use. See [`docs/extraction-validation.md`](docs/extraction-validation.md). Hugging Face rankings stay empty until `github-tool hf-snapshot` has stored counters on at least two different days: the Hub publishes no historical like counts, so all HF growth comes from our own snapshots. Review outcomes are in [`docs/review-fixes.md`](docs/review-fixes.md).

## Quickstart (Windows / PowerShell)

```powershell
cd C:\r\github-tool
py -3.14 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -U pip
pip install -e ".[dev]"

# Public data works without a token; set one for the 5,000/hr budget.
$env:GITHUB_TOKEN = "<fine-grained, public read-only token>"

# Offline smoke test: regenerates docs/keyword-map.json only.
python scripts\validate_phase0.py --skip-network
```

Run the live Phase 0 checks (four link patterns, one search, one star-history call, one OSS Insight call):

```powershell
python scripts\validate_phase0.py --json docs\phase0-results.json
```

The script never prints the token or `Authorization` header, and writes the keyword map from code on every run.

## Windows desktop executable (single file)

Build a self-contained launcher for the local web UI:

```powershell
python -m pip install -e ".[exe]"
python scripts\build_exe.py
```

Double-click `dist\github-tool-web.exe`. It binds **only** `127.0.0.1`, picks port 8000 (or the next free port), and opens the browser automatically. Press Ctrl+C in the console window to stop it. `GITHUB_TOOL_DB`, `GITHUB_TOOL_OFFLINE`, and `GITHUB_TOOL_PORT` still apply; if no token is in the environment, the launcher reads `gh auth token` in-process (never printed or written to disk) so an existing `gh` login works. Public data works without a token at lower rate limits.

For development without building, `python -m github_tool.launcher` does the same thing.

A prebuilt single-file binary is committed in this repository at `dist\github-tool-web.exe`, rebuilt from the current `main` so it always carries the latest UI. Download that one file and double-click it — no Python install, no venv, no build step — or run `python scripts\build_exe.py` to rebuild it yourself after a source change.

## Configuration

The app reads the **process environment**. `.env.example` is a template only — there is no automatic `.env` loader.

| Variable | Purpose | Default |
|---|---|---|
| `GITHUB_TOKEN` / `GH_TOKEN` | API token; optional for public data | unset |
| `GITHUB_TOOL_DB` | SQLite database path | `~/.github-tool/github-tool.db` |
| `GITHUB_TOOL_OFFLINE` | `1` disables all network access | unset |
| `GITHUB_TOOL_PORT` | Port for the desktop launcher (falls back to a free port) | 8000 |
| `GITHUB_TOOL_LLM_URL` | OpenAI-compatible endpoint for extraction | unset |
| `GITHUB_TOOL_LLM_KEY` | LLM API key | unset |
| `GITHUB_TOOL_LLM_MODEL` | LLM model name | unset |

Recommended token: fine-grained PAT, **Public Repositories (read-only)**, with Metadata read-only (mandatory) and Contents read-only for READMEs. Do not use the broad `repo`/`workflow` scopes the Phase 0 validation happened to have available.

## CLI

The console entry point is `github-tool` (also `python -m github_tool`). All commands are implemented and tested.

| Command | Purpose | Phase |
|---|---|---|
| `github-tool keywords` | Print the keyword map; `--json PATH` writes it (used to regenerate `docs/keyword-map.json`). No token or DB needed. | 1 |
| `github-tool links` | Print GitHub search / Trending / topic / OSS Insight URLs for a keyword, language, and window. No token or DB needed. | 1 |
| `github-tool search` | On-demand REST search, sorted by stars/forks/updated, with backoff and ETag cache; `--local` uses FTS, `--in-readme` matches README text, `--include-forks` adds `fork:true`. Every search is auto-saved as replayable history; `--save` still opts into storing result repos. | 2 |
| `github-tool init-db` | Create or upgrade the SQLite schema and FTS5 index. | 3 |
| `github-tool crawl` | Run a resumable crawl profile (keyword set × languages), slicing queries to stay under 1,000 results; `--in-readme` includes README text and `--include-forks` includes forks. Steering: `--min-stars` (default: the profile's floor), `--max-stars`, `--created-after`, `--pushed-after`, `--license`, `--exclude-archived`, `--order-by stars|updated|best-match`, `--slice-cap N`, `--sample N`; `--dry-run`/`--plan-only` print the composed queries and the projected count-call total without making any request. | 3, 15 |
| `github-tool trends` | Compute 1/7/30/90/365-day star gains and trend sorts from the local index; sorts include `most_gained`, `decaying`, `breakout`, `cooling`, `fastest_growth`, `accelerating`, `new_rising`, `hot_new`, `stars`, `updated`; `--max-fork-ratio` filters inflated star counts, `--active-within N` filters stale repos, `--keyword` restricts to a keyword slug, `--min-gain N` drops low-gain rows (ignored by `decaying`/`cooling`, which rank the opposite direction), `--limit N` caps rows, `--max-stars N` is the star ceiling the `breakout` ranking lives in, `--rates` adds stars-per-day columns for the fixed 1d/7d/30d windows, `--complete` keeps only repos whose star history covers the whole selected window, `--feed-url` prints the `/feeds/trends.xml` Atom feed URL for these filters without opening the database or the network. | 4, 14, 20 |
| `github-tool backfill` | Backfill star history for candidate repos, skipping archived repos, forks, and tiny repos. | 4 |
| `github-tool leaderboards` | Top-`--top N` most-gained repos per category, per period, from the same ranking as `/leaderboards`; `--periods today,7d,30d` picks the windows, `--categories languages|keywords` picks the grouping, and it shares the trend filters (`--min-stars`, `--license`, `--include-archived`, `--include-forks`, `--max-fork-ratio`, `--active-within`, `--min-gain`, `--json`). `--json` emits the same rows the web export does. | 12, 13 |
| `github-tool keyword-rankings` | Which crawled keyword gained the most, per period, from the same ranking as `/keywords`; `--periods 7d,30d` picks the windows (default), `--top N` caps the keywords per period (default 12), and it shares the trend filters (`--min-stars`, `--license`, `--include-archived`, `--include-forks`, `--max-fork-ratio`, `--active-within`, `--min-gain`, `--json`). One block per period with pool, total/average gain, rising and new counts, complete windows, and the best mover; a keyword with no repos keeps its honest zeros and ranks last. `--json` emits the same rows the web export does. | 17 |
| `github-tool watch` | Watch repos and print star-change digests: `watch add owner/name [--note TEXT]`, `watch remove`, `watch list`, and `watch digest` — per watched repo, gains over the last 1/7/30 days, only the gains since the previous digest once one has run, and `digest --reset` re-baselines. A repo whose star history lags is flagged `stale` in the Data column, never shown as a quiet zero. `digest --json` emits the same rows `/export.json?view=watchlist` does. | 19 |
| `github-tool cache-clear` | Drop cached view renders: `cache-clear` clears every view class, `--view trends` (or `leaderboards`, `views`, `keywords`, `hf`, `exports`, `home`) one. The cache repopulates on the next click or from the startup prewarm. | 22 |
| `GET /feeds/trends.xml` (web) | Atom feed over the same trend rows as `/trends`, honoring the same keyword/language/window/sort/limit filters: stable entry IDs (repo URL + window), `updated` from the snapshot data, `<link rel="self">` echoing the feed's query, and autodiscovery links on `/trends` and the home page. Unknown enum params are refused exactly as the page refuses them. Serves offline from the local index. | 20 |
| `github-tool hf-models` / `hf-datasets` / `hf-spaces` | Browse the local Hugging Face index ranked by counter growth (offline), or `--fetch` a live Hub listing into it. `--counter likes\|downloads\|trending_score` (per kind), `--window`, `--rank-sort`, `--pipeline-tag`, `--library`, `--sdk`, `--min-likes`, `--keyword`, `--min-gain`, `--max-value`, `--complete`, `--rates`, `--json`. | 16 |
| `github-tool hf-fetch` | Query the Hub and store what it returns (`--kind`, `--sort`, `--asc`, `--limit`, `--full`). | 16 |
| `github-tool hf-snapshot` | Store today's HF counters for the indexed set; `--kind`, `--limit` (the anonymous budget is 500 requests / 5 min). | 16 |
| `github-tool hf-daily` | The same counters path as `hf-snapshot`, wrapped for a daily scheduler: idempotent same-day upserts and `--quiet` (no output on success, exit code only). | 23 |
| `github-tool hf-trends` | Rank indexed HF repos by counter growth, the same engine the `/hf/trends` page uses. | 16 |
| `github-tool hf-boards` | Top-N most-gained HF repos per category (`--categories pipeline_tags\|libraries\|sdks\|kinds`), per period, from that same pool. | 16 |
| `github-tool hf-links` | Link indexed HF repos to their GitHub repository, read from the model card. | 16 |
| `github-tool snapshot` | Take daily star/fork snapshots, batched via GraphQL. | 4 |
| `github-tool languages` | Language × window matrix of the top mover per language (the `/views/languages` pivot); `--periods today,7d,30d` picks the windows, `--top N` the rows per language, and it shares the trend filters. `--json` emits the same rows the web export does. | 14 |
| `github-tool compare` | Top gainers beside top decliners for one window (the `/views/compare` ranking); `--window today,7d,30d,90d,365d` and `--top N`, plus the shared trend filters and `--max-stars`. `--json` emits the same rows the web export does. | 14 |
| `github-tool new` | Repos created inside a window, ranked by their own star count (the `/views/new` view); `--window`, `--language`, `--limit`, and the repo filters. `--json` emits the same rows the web export does. | 14 |
| `github-tool extract` | Extract install commands and hardware requirements (heuristics + optional LLM); `--manifests` adds dependency/base-image hints. | 6 |
| `github-tool export` | Export CSV or Markdown (repos or trends). | 5 |
| `github-tool serve` | Start the local FastAPI + Jinja2 web UI; `/saved` shows auto-saved search history, `/crawl` starts a bounded background crawl with the same steering controls as the CLI (star floor/ceiling, recency dates, license, exclude-archived, slice order), `/export.csv`, `/export.md`, `/export.json` share the same view filters, `/leaderboards` renders the trend boards, and `/views/languages`, `/views/compare`, `/views/new` render the Phase 14 rankings, and `/watchlist` renders the watchlist digest with a "Run digest now" button. | 5, 11, 12, 14, 15, 19 |
| `github-tool schedule` | Print cron/systemd/GitHub Actions snippets. | 7 |
| `github-tool hints` | Pull discovery hints from GitHub Trending HTML and/or the OSS Insight adapter (`--source all|oss|trending`). | 4 |
| `github-tool rate-limit` | Print current GitHub rate-limit buckets. | 7 |

Example usage:

```powershell
python -m github_tool links rag --language Python --window 30d
python -m github_tool search DB --language Rust --sort stars --limit 50 --in-readme --include-forks
python -m github_tool crawl --profile ai
python -m github_tool crawl --profile ai --dry-run --order-by updated --pushed-after 2026-09-01 --min-stars 100 --license mit
python -m github_tool backfill --min-stars 50
python -m github_tool snapshot
python -m github_tool trends --window 7d --language Python --sort most_gained --max-fork-ratio 0.5 --active-within 90
python -m github_tool trends --sort hot_new --keyword rag --min-gain 5 --limit 30 --rates --complete
python -m github_tool trends --sort decaying --window 7d
python -m github_tool trends --sort breakout --max-stars 5000 --window 7d
python -m github_tool trends --sort cooling --window 7d
python -m github_tool leaderboards --categories keywords --periods today,7d,30d --top 10
python -m github_tool keyword-rankings --periods 7d,30d --top 12 --min-stars 100
python -m github_tool hf-models --fetch --limit 30
python -m github_tool hf-snapshot --limit 100
python -m github_tool hf-daily --quiet
python -m github_tool hf-trends --counter likes --window 7d --rates --limit 20
python -m github_tool hf-boards --periods 7d,30d --categories pipeline_tags --top 10
python -m github_tool languages --periods today,7d,30d --top 3
python -m github_tool compare --window 7d --top 10
python -m github_tool new --window 30d --limit 25
python -m github_tool watch add owner/name --note "keep an eye"
python -m github_tool watch digest
python -m github_tool extract --fetch-missing --manifests --limit 50
python -m github_tool hints --source trending --language Python
python -m github_tool serve
```

Global flags `--db PATH` and `--offline` work before or after the subcommand. In offline mode the web UI and `search --local` never touch the network, and the web crawl button is disabled.

**Scheduling the HF history job.** The rising-application charts (`/apps/trends`) are only as long as the counter history stored in `hf_daily`, and the Hub publishes no historical counts — one run per day builds the trend windows. `github-tool hf-daily --quiet` is the scheduler-safe form: it reuses the `hf-snapshot` counters path, is an idempotent upsert (re-running or retrying the same day overwrites the same rows instead of duplicating them), prints nothing on success, exits 0, and exits 1 when every read failed. Typical lines:

```text
# cron (Linux) — every day at 06:00 server time
0 6 * * *  cd /opt/github-tool && .venv/bin/python -m github_tool hf-daily --quiet
```

```text
Windows Task Scheduler — action: start a program
  Program:   C:\opt\github-tool\.venv\Scripts\python.exe
  Arguments: -m github_tool hf-daily --quiet
  Start in:  C:\opt\github-tool
```

(`github-tool schedule` prints cron/systemd/GitHub Actions snippets for the GitHub-side jobs; the same shapes cover this one.) The daily write stales the cached HF and apps views, which the next server request re-renders.

Every executed search (web or CLI, `api` or `local`) appends its normalized query and filters to `search_history`; `/saved` lists the last 20 with one-click replay and a clear-history action. Named saves remain separate and unchanged. The `/crawl` page can start one bounded background crawl at a time (max 5 slices, 3 pages per slice) through the same `Crawler.run()` used by the CLI, and its **Steering** group offers the same controls the CLI does: a star floor and ceiling, creation/push recency dates, a license key, "exclude archived", and the slice order. Each control is bounded (floors clamped, dates validated, a ceiling below the floor refused), an unknown order or license key is a 400 rather than a query GitHub would silently read as a search word, and every field is stored on the job so a resumed or queued crawl keeps the steering it was started with. Each discovered repo is upserted immediately by the crawler, and job progress/summary/errors are available on `/crawl` and `/crawl/status/{job_id}`. Jobs heartbeat while running; stale or failed workers release the slot automatically. Keep the UI bound to loopback unless you add authentication — the form accepts no host, proxy, or token input.

The `/search` form exposes sort (stars/forks/updated) and limit controls, and multi-language searches report per-language match counts. `/trends` adds a keyword filter, a min-gain floor, a limit selector (10/25/50/100), the `hot_new` sort, a `rates` toggle (stars per day over the fixed 1d/7d/30d windows), an "only complete data" toggle that drops repos whose star history does not cover the whole selected window, and a row of quick-pick chips (AI · Python · 7d, Systems · Rust · 30d, Web · TypeScript · 30d, All · All · today) plus Today/This week/This month shortcuts that fill keyword, language, and window in one click — every one of them mirrored in the trend export URLs, which carry exactly the filters the page above them applied. Phase 14 adds three more rankings — `decaying` (largest net star loss), `breakout` (relative growth below a `max stars` ceiling), and `cooling` (daily gain peaked earlier in the window and has since turned negative) — a `max stars` control next to `min stars`, and a per-language **percentile** column (`language_percentile` in the export) so a rank reads as a position inside the repo's own language. `/leaderboards` shows top-N most-gained boards per language and per crawled keyword, one table per period, sharing the trend engine, ranking, and filters; its CSV/Markdown/JSON buttons export every rendered board (category, period, rank, full_name, url, language, stars, gain, complete), and `github-tool leaderboards` prints the same rows from the terminal. `/keywords` ranks the crawled keywords rather than the repos: two "Top keywords" tables by default (last 7 days and last 30 days, each ranked by that window's total gain, with a keyword whose pool lost every repo to a filter kept visible with honest zeros), a free-text bar that hands any typed term to the local index search or the link-out views, and CSV/Markdown/JSON buttons carrying exactly the filters the page applied — `github-tool keyword-rankings` prints the same rows from the terminal. `/links?q=<term>` accepts a term that is not one of the twelve keywords as a literal GitHub search of that phrase instead of a 400. The **Views** section adds `/views/languages` (a language × window matrix of the top mover, pivoting the same one-pass ranking as Boards), `/views/compare` (top gainers beside top decliners for one window, from a single pool so the two halves cannot disagree), and `/views/new` (repos created inside a window, ranked by stars — the one view that needs no star history), each with CSV/Markdown/JSON buttons carrying exactly the filters the page applied, and each with a CLI twin (`github-tool languages`, `compare`, `new`) whose `--json` is byte-for-byte the web export. An unknown window, period, or sort is refused with a 400 listing the valid values, never silently coerced — on every Phase 14 page *and* on its own export buttons. The two long-standing export paths (`?trends=1&sort=bogus`, `?leaderboards=1&periods=60d`) keep their earlier documented behaviour of returning a valid ranking instead of failing, which is why their pages pass only values they accept. Empty trend exports keep the trend-column header (`rank,full_name,gain,...`) instead of falling back to repo columns, and the Trends replay links on `/saved` carry the full applied-filter set. A later polish pass renders saved parameters as readable chips, adds a countdown plus "Refresh now" next to the crawl meta-refresh, wraps the wide tables in a horizontally scrollable container, adds keyword/language/window filters to `/links`, and gives every trend sort a `title` explaining what it ranks by. Two consequences of Phase 17 worth knowing before you click: a bare `/search?source=local` now applies the `rag` keyword filter exactly as the API branch always did (an index crawled with `--profile systems` therefore shows nothing on that bare URL — by design, since the page and its export must not disagree), and `/trends?keyword=<label>` refuses a label that is not one of the twelve predefined keywords with a 400 listing the valid slugs, while `/keywords` still ranks such a label when the index holds one and links it nowhere. Plan and progress: [`docs/ui-improvements-plan.md`](docs/ui-improvements-plan.md).

## Architecture

Five parts:

1. **Collectors** — REST and GraphQL clients with token auth, retry/backoff, ETag caching, README fetching, and the star-history endpoint. OSS Insight sits behind an optional adapter. Repository search takes `sort=stars|updated` (or none at all, GitHub's "best match"); GraphQL search has no sort field, so a slice order is a REST-only knob and is documented as ignored on the GraphQL path.
2. **Store** — SQLite with FTS5. Repos are keyed by the **numeric GitHub repo ID**, not the URL, because repos get renamed. Tables cover repos, star history, daily snapshots, keyword membership, crawl runs/slices/jobs, named saved searches plus automatic `search_history`, and install/hardware extraction. A crawl slice persists its **composed query**, so the steering travels with the run and a resume re-runs exactly the queries that were planned.
3. **Trend engine** — computes star gains for today, 7, 30, 90, and 365 days; sorts by absolute gain, relative growth, acceleration, "new & rising" (created within 90 days), "hot new" (new repos ranked by relative growth), "decaying" (largest net star loss), "breakout" (relative growth below a star ceiling), and "cooling" (daily gain peaked inside the window and has since turned negative), plus a per-language percentile per row. The same one-pass engine renders `/keywords`' per-window keyword rankings from one candidate pool, one bulk window read, and one keyword-membership read. Every ranking is a slice of one candidate pool and one bulk window read, so a page never opens a connection per repo.
4. **View cache** — heavy views and their exports render through a materialized cache (`github_tool/viewcache.py`): a `view_cache` table stores the fully rendered body keyed by schema version + view + canonical URL. Every entry carries a fingerprint of a write-generation counter bumped by every data write (insert or in-place update), so any underlying change recomputes on the next click — a stale page is never served — while unchanged data answers in tens of milliseconds. A daemon prewarm thread renders the hot set (every predefined keyword's trends, boards, views, keyword hub, HF pages, default exports) at startup and after a crawl completes, without blocking startup or requests. Responses carry strong ETags (`304` on repeat), `X-Cache: hit|miss|bypass`, and an honest "Computed at" stamp with a Refresh link; `github-tool cache-clear [--view NAME]` drops entries by hand.
5. **UI** — local FastAPI + Jinja2 views (no external assets or CDN): `/trends` ranks repos by star gain for a chosen window with filters, rate columns, an "only complete data" toggle, and quick-pick chips; `/leaderboards` renders top-N boards per language and per crawled keyword across several periods; `/keywords` ranks the crawled keywords themselves by window and resolves a typed term to the local index or the link-out views; `/views/languages`, `/views/compare`, and `/views/new` render the Phase 14 rankings; `/watchlist` renders the Phase 19 watchlist digest; `/search` browses the local index or queries the API; Hugging Face has its own set (`/hf`, `/hf/trends`, `/hf/boards`, `/hf/repo/...`) over a separate store of Hub models, datasets and Spaces; `/apps/trends` charts the rising applications (Spaces) with inline-SVG multi-series charts, sparklines, and a `series.json` twin; and CSV/Markdown/JSON exports carry exactly the filters the page above them applied. Everything reads only from SQLite in offline mode.

Data flow: keyword map → sliced search queries → repo metadata + README (ETag-aware) → star history + daily snapshots → trend windows → UI/export. Star-history and OSS Insight are both behind adapters so the system can fall back to its own snapshots.

## Windows and star growth

| Window | Source |
|---|---|
| Today, 7d, 30d, 90d, 365d | Star-history endpoint (weekly buckets, 1–2 calls per repo) |
| Fallback / long-term | Daily snapshots taken by the tool |
| Discovery hints only | OSS Insight, GitHub Trending |

**OSS Insight is currently unavailable.** On 2026-11-24 the API returned HTTP 200 with empty rows and `data_quality.status = "unavailable"` since 2026-03-01 (event capture dropped to ~0.3% of baseline). Empty means the metric is missing, not that no repos trend. The link is kept but marked unavailable and nothing blocks on it.

## Rate limits and policy

- Core: 5,000 req/hr authenticated, 60 unauthenticated.
- Search: 30 req/min authenticated, 10 unauthenticated, max 1,000 results per query.
- GraphQL: 5,000 points/hr plus secondary limits.
- Star history: 1–2 core calls per repo for up to one year.
- Web crawl trigger: bounded to 5 slices and 3 pages per slice, one active job at a time; disabled in offline mode; every steering control is validated and persisted with the job.
- Crawl steering: one owner for query assembly (`planner.compose_query`). A star ceiling and a recency floor are **folded into** the existing `stars:`/`created:` clause rather than appended beside it, because GitHub *unions* repeated qualifiers of the same kind instead of intersecting them.
- API-first; no bulk scraping; Trending fetched only a few times a day.
- GitHub Actions' built-in `GITHUB_TOKEN` is capped at 1,000 req/hr/repo — use a PAT for scheduled runs.

Details: [`docs/rate-limits.md`](docs/rate-limits.md) · validation evidence: [`docs/phase0-validation.md`](docs/phase0-validation.md) · user guide: [`docs/user-guide.md`](docs/user-guide.md) · background: [`context.md`](context.md) · plan: [`roadmap.md`](roadmap.md).

## Testing

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

**709 tests pass, 0 skipped/xfailed.** The suite covers links, keywords, schema/FTS and schema upgrades, the HTTP client with recorded fixtures and `MockTransport` (retry/backoff, ETag/304, README, star history, GraphQL, Trending HTML), the query planner (including the exact composed query for every steering qualifier), crawler resume/dedupe, the REST-vs-GraphQL sort behaviour, the request-free dry-run/plan-only path, trend math and sorts, extraction (heuristics + strict LLM JSON + manifest hints), export, CLI (including the `leaderboards`, `languages`, `compare`, `new`, and `keyword-rankings` commands and their JSON parity with the web exports, the Phase 19 `watch` command with the same digest/export parity, and every crawler steering flag and its refusals), scheduler, logging redaction, the web UI (including auto-saved search history, the bounded crawl trigger with its steering round-trip, the leaderboards boards, the complete-data toggle, the trend quick picks, the Phase 14 rankings and views, the Phase 17 keyword hub with its typed-term bar and export parity, and the Phase 19 watchlist round-trip with watch/unwatch buttons and digest exports, plus the Phase 20 Atom feed with stable IDs, refusal parity, and CLI `--feed-url` parity; the Phase 23 rising-application charts with bucket math, per-category caps, honest empty windows, page/JSON refusal parity, and cache invalidation on new `hf_daily` rows), the desktop launcher, and both extraction-audit scripts.

Install the development tooling with `python -m pip install -e ".[dev]"` (or `python -m pip install -r requirements.txt`). GitHub Actions (`.github/workflows/ci.yml`) runs `ruff check .` and the test suite with coverage on pushes and pull requests targeting `main`.

On top of the unit suite, `python scripts/functional_walkthrough.py` is a headless-browser functional test: it seeds a temporary database, serves the real app offline and against a fake GitHub client, drives all 26 screens with Playwright, asserts visible text on each, and writes the screenshots plus the generated walkthrough in `docs/screenshots/` and `docs/functional-walkthrough.md`. It needs the `browser` extra (`pip install -e ".[browser]"`) and `python -m playwright install chromium`; it is run manually, so CI stays browser-free. A guided tour of every feature, illustrated with those screenshots, is [`docs/user-guide.md`](docs/user-guide.md).

The two audit tools share one Markdown renderer, so these produce the same human spot-check packet:

```powershell
python scripts\make_spotcheck.py --stratify --limit 50 --out docs\extraction-spotcheck.md
python scripts\audit_extraction.py --stratify --limit 50 --markdown docs\extraction-spotcheck.md
```

Offline validation script (always safe):

```powershell
python scripts\validate_phase0.py --skip-network   # regenerates docs/keyword-map.json
```

## Repository layout

```
github_tool/
  config.py models.py keywords.py links.py       # settings, domain models, keyword map, link-out views
  db.py github.py planner.py crawler.py          # SQLite/FTS, API client, slicing, resumable crawl
                                                 # (crawler.py also owns CrawlOptions: the steering)
  trends.py extraction.py export.py scheduler.py # trend engine, Phase 6 extraction, export, scheduler snippets
  cli.py logging.py search_history.py __main__.py # CLI, token redaction, replayable search definitions
  web/                                            # FastAPI app, Jinja2 templates, CSS
tests/                                            # pytest suite + recorded API fixtures
scripts/                                          # validate_phase0.py, audit_extraction.py, make_spotcheck.py, functional_walkthrough.py
docs/                                             # validation reports, rate limits, user guide, generated keyword map
context.md roadmap.md pyproject.toml
```

## Screenshots

The app as it opens — keyword, language and window pickers on the Discover page, the local index (38 seeded repositories across all 12 keyword labels here), and the offline banner shown when no token is configured:

![GitHub-Tool — the Discover page](docs/screenshots/01-home.png)

**Keywords** — which crawled keyword is rising, per window, plus a free-text bar for any term:

![Keywords — top keywords by window](docs/screenshots/02-keywords.png)

**Trends** — repositories ranked by 7-day star gain, with relative growth, acceleration, and per-language percentiles:

![Trends — rank repos by star gain](docs/screenshots/04-trends.png)

**Boards** — top-N most-gained repos per language and per crawled keyword, one table per period:

![Boards — top gainers per group](docs/screenshots/06-leaderboards.png)

The full click-by-click tour of every surface (search, saved, repo detail, Hugging Face, crawl, exports, refusals) is in [`docs/functional-walkthrough.md`](docs/functional-walkthrough.md), generated with its screenshots by `scripts/functional_walkthrough.py`.

## Documentation

- **[User guide](docs/user-guide.md)** — an illustrated tour of every screen: Keywords, Trends, Boards, Views, Links, Search, Saved, repo detail, Hugging Face, Crawl, and exports.
- **[Functional walkthrough](docs/functional-walkthrough.md)** — the generated click-by-click report behind the screenshots, asserted on visible text by `scripts/functional_walkthrough.py`.
- Background reading: [`docs/rate-limits.md`](docs/rate-limits.md), [`docs/review-fixes.md`](docs/review-fixes.md), [`roadmap.md`](roadmap.md).

## Project map

Generated with [graphify](https://graphify.com) (`graphify extract . --code-only`,
then `graphify cluster-only . --no-label`); the queryable graph lives in
`graphify-out/graph.json` (2,128 nodes, 6,321 edges, no circular imports) and
`graphify-out/GRAPH_TREE.html` is a browsable tree. Rebuild after code changes
with `graphify update .` (no API cost).

### Module map (symbol count per module, from the graph)

| Module | Symbols | Role |
| --- | --- | --- |
| `github_tool/db.py` | 154 | SQLite store: repos, star days, snapshots, HF, watchlist, view cache, data-version counter |
| `github_tool/web/app.py` | 139 | FastAPI UI: trends, leaderboards, keywords, views, watchlist, HF pages, feeds, exports |
| `github_tool/cli.py` | 90 | Every command: crawl, fetch, trends, watch, cache-clear, hf-*, backfill |
| `github_tool/models.py` | 59 | Dataclasses shared by store, engine and UI |
| `github_tool/trends.py` | 49 | One-pass trend engine: gains, acceleration, decaying/breakout/cooling, digest, backfill |
| `github_tool/extraction.py` | 47 | Install/hardware extraction from READMEs and code |
| `github_tool/crawler.py` | 45 | Slice planner + resumable crawl runner (clears the view cache on completion) |
| `github_tool/viewcache.py` | 40 | Materialized view cache: fingerprint, prewarm, ETag/304, stamp |
| `github_tool/github.py` | 39 | GitHub REST client (search, repo fetch, star history) |
| `github_tool/hf.py` | 30 | Hugging Face Hub client |
| `github_tool/hf_rankings.py` | 28 | HF trend rankings |
| `github_tool/feeds.py` | — | Atom feed rendering |
| `tests/` | ~950 | 709 regression tests across 26 files |

### Architectural hubs (god nodes)

`Database` (179 edges), `create_app()` (132), `utc_today()` (81), `Repo` (73),
`main()` (73), `StarDay` (66), `Settings` (46), `get_trending()` (45),
`GitHubClient` (44), `Crawler` (42) — everything routes through the store and
the app factory; the trend engine's `get_trending()` is the single read path
all cached views share.
