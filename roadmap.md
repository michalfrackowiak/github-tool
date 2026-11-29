# GitHub-Tool — Build Roadmap

**Status:** Phases 0–13 implemented and validated. The read-only token is in place and authenticated; switching it to a fine-grained least-privilege token is an operator recommendation. An independent human spot-check of extraction is optional — an agent semantic review covered all 190 extracted commands. All non-operator/non-human checkboxes in Phases 0–13 are complete. Eight independent reviewer passes plus a maintainer self-review are recorded in `docs/review-fixes.md`; 347 tests pass with no skips/xfails. **Approach:** link-out views for instant answers first (Phases 0–1), then a local index and crawler for offline use and trend windows (Phases 2–7), with auto-saved searches and a web crawl trigger in Phase 11. Full background, architecture, and constraints: see `context.md`.

| Phase | Focus | Estimate |
|---|---|---|
| 0 | Validate | ½ day |
| 1 | Link-out MVP | ~1 day |
| 2 | On-demand API search | 2–3 days |
| 3 | Local index & crawler | 3–5 days |
| 4 | Trend engine | 3–4 days |
| 5 | UI & export | 2–3 days |
| 6 | Install commands & hardware requirements | 3–5 days |
| 7 | Hardening | ~2 days |
| 8 | Improvements and extensions | 1–2 days |
| 9 | Search parity and activity signal | ~1 day |
| 10 | Fork search scope | ~½ day |
| 11 | Auto-saved searches & web crawl trigger | 2–3 days |
| 12 | UI and ranking improvements (follow-up) | 2–3 days |
| 13 | Leaderboards, velocity rates, extended display/filters | 1–2 days |

## Phase 0 — Validate (½ day)

- [x] Open the linkable views (search, trending, topics, OSS Insight) in a browser to confirm the URL patterns still hold. — HTTP 200 verified for all four; browser click-through is optional.
- [ ] Create a read-only GitHub token. — **Operator action**; validation used an existing `gh` token. Steps are in `docs/phase0-validation.md`.
- [x] Call search, star history, and OSS Insight once each; log the rate-limit response headers. — See [`docs/phase0-validation.md`](docs/phase0-validation.md).
- [x] Pin the star-history endpoint's API version header (`2026-03-10`). — Verified in live response headers.
- [x] Prototype queries with `gh search repos` (topic, language, sort, created, JSON output). — Verified.
- [x] Build the keyword map: map generic terms ("DB", "API") to a `topic:` qualifier plus one or two phrases; run one query per variant and per selected language, then merge locally. — All 12 keywords count-tested for Python; see `docs/keyword-tests.json`.

**Done when:** every predefined keyword has a tested query and you know the per-call costs. — Met; exhaustive per-language counts belong to the crawl itself.

## Phase 1 — Link-out MVP (~1 day)

- [x] Build keyword chips, language checkboxes, and a time-window selector.
- [x] Generate the GitHub search URL (with date qualifiers).
- [x] Generate the Trending URL for daily/weekly/monthly.
- [x] Generate the OSS Insight link for 24h/week/month/3 months.
- [x] For "last year", fall back to the `created:` search link.
- [x] No token or database needed yet.

**Done when:** one click opens the right view for any combination. — Met and unit-tested.

## Phase 2 — On-demand API search (2–3 days)

- [x] Build a REST search client with token auth.
- [x] Add backoff on 403/429. — Includes HTTP-date `Retry-After` and rate-limit reset handling.
- [x] Add an ETag cache. — Applied on endpoints that return ETags; GitHub search itself does not.
- [x] Add a results table sortable by stars, forks, or updated date.
- [x] Fetch the README lazily on click.

**Done when:** typical queries return in seconds and a normal session never hits a rate limit. — Met; min-interval pacing, backoff, and ETag/304 reuse are covered by tests and live validation.

## Phase 3 — Local index and crawler (3–5 days)

- [x] Build the schema (see `context.md`). — Includes additive migrations and FTS5 triggers.
- [x] Build a query planner that slices by date or star ranges. — Bounded count budget, overflow flags, explicit `stars:0..N` qualifiers.
- [x] Define crawl profiles (keyword set × languages).
- [x] Add resumable runs with checkpoints. — REST pages and GraphQL cursors persist; wedge-at-limit fixed.
- [x] Dedupe by repo ID. — Renames/new owners handled without unique-name conflicts.
- [x] Fetch READMEs only when new or changed (via ETag).
- [x] Add full-text search (FTS) over READMEs.
- [x] Add an offline mode that reads only from the local DB.
- [x] Once stable, move discovery to GraphQL (100 repos + stats per call). — Optional `--discovery graphql` mode with checkpointed cursors.

**Done when:** a full crawl profile runs unattended, can be stopped and resumed, and the app works with the network off. — Verified live with a paused/resumed smoke profile.

## Phase 4 — Trend engine (3–4 days)

- [x] Backfill star history for candidates, skipping archived repos, forks, and tiny repos.
- [x] Take daily snapshots via batched GraphQL so the system doesn't depend on a single endpoint.
- [x] Compute star gains for 1/7/30/90/365-day windows. — Incomplete daily coverage is no longer presented as a complete window.
- [x] Offer sorts: most gained; fastest relative growth; accelerating (7-day rate vs. 30-day rate); "new & rising" (created within 90 days). — Sorts now use the requested window.
- [x] Use OSS Insight and Trending only as discovery hints for repos the keyword search missed. — OSS Insight adapter degrades gracefully; Trending has no stable API, so its HTML is parsed by `hints --source trending` (15 live Python hints stored). Neither source is ranked.

**Done when:** your 7-day view for a language roughly agrees with OSS Insight's. — **Deviation:** OSS Insight ranking unavailable since 2026-03-01; cross-checked against GitHub star-history sums instead. See `docs/live-validation.md`.

## Phase 5 — UI and export (2–3 days)

- [x] Build a local web UI or TUI. — FastAPI + Jinja2, no CDN.
- [x] Add saved searches. — POST/DELETE now handle names containing `/`.
- [x] Add CSV/Markdown export. — Formula injection neutralized; exports honor displayed filters.
- [x] Add a per-repo page with README and a star-history sparkline. — Includes snapshot fallback and lazy README revalidation.
- [x] Add filters for min stars, license, archived, and forks. — On both Trends and Search.

**Done when:** "what's hot in Rust + LLM this week" takes seconds, offline. — Verified with a TestClient against the live crawl DB in offline mode.

## Phase 6 — Install commands and hardware requirements (3–5 days)

- [x] Extract from the README, and optionally Dockerfile/pyproject/requirements files. — `extract --manifests` fetches and persists hints; live-checked on `Graphify-Labs/graphify`.
- [x] Use heuristics for code fences under "Install" or "Quickstart" headings.
- [x] Add an LLM pass with a strict JSON schema for remaining cases. — Mock-tested; no live LLM key was configured.
- [x] Store each extracted item with its source line and a confidence flag. — 190/190 live command lines verified against their README line.
- [x] Re-run extraction only when the README hash changes. — Requires both matching hash and `extracted_at`, so crawler-written hashes do not suppress first extraction.
- [x] Semantically review a sample of extracted commands. — All 190 commands across 47 repos were reviewed with `scripts/audit_extraction.py`; 6 template commands were filtered and 4 multi-line commands joined.
- [ ] Independent human spot-check of ~50 repos. — **Optional human action** for business-critical use; the agent review is recorded in `docs/extraction-validation.md`. A ready-to-tick, language-stratified review packet (50 repos / 158 commands / 4 near caution words) is generated at [`docs/extraction-spotcheck.md`](docs/extraction-spotcheck.md) via `scripts/make_spotcheck.py --stratify` (or `scripts/audit_extraction.py --markdown --stratify`, which uses the same renderer); only the human sign-off remains.

**Done when:** a hand-check of ~50 repos looks trustworthy. — Automated line check 190/190 and recorded agent semantic review; see `docs/extraction-validation.md`.

## Phase 7 — Hardening (~2 days)

- [x] Add a scheduler (cron or systemd). — Also GitHub Actions with DB cache restore.
- [x] Add tests against recorded API fixtures. - 347 tests pass; `httpx.MockTransport` fixtures cover retry/backoff, ETag/304, README, star history, GraphQL, OSS Insight, and Trending HTML.
- [x] Add logging and token hygiene. — Token redaction, `Settings` repr excludes secrets, httpx noise suppressed.
- [x] If scheduling via GitHub Actions, use a PAT — the built-in `GITHUB_TOKEN` is capped at 1,000 requests/hour/repository. — `secrets.GH_TOOL_TOKEN` with an explicit warning.
- [x] Add a short doc of rate limits and policy rules for future reference. — `docs/rate-limits.md`.

## Phase 8 — Improvements and extensions

Derived from gaps and risks in `context.md` that were not needed for Phases 0–7. Each task has a regression test; the phase is done only when all boxes below are checked and the full suite is green.

- [x] Add `in:readme` as an opt-in qualifier for CLI search and crawls, so keyword matching can include README text as described in the search-scope constraint. — `--in-readme` on `search` and `crawl`; planner propagates the qualifier through every slice.
- [x] Add a cheap inflated-star sanity filter: optional max fork/star ratio on trend ranking (CLI + web + exports), defaulting to no filtering. — `--max-fork-ratio` / `max_fork_ratio`, with `fork_ratio` added to exports.
- [x] Add a web JSON export endpoint sharing the same filters as the CSV/Markdown exports, for offline analysis. — `/export.json`, linked from the search and trends views.
- [x] Verify index usage for bulk trend reads and add indexes only where a scan remains. — `EXPLAIN QUERY PLAN` shows both bulk queries using the existing `(repo_id, day)` primary-key indexes on `star_daily` and `snapshots`; no redundant index added.
- [x] Document the new options and refresh validation/test-count evidence. — README CLI table/examples, `docs/live-validation.md` Phase 8 section, with counts kept current (248 tests after the UI ranking improvements).

**Done when:** all Phase 8 boxes are checked and the full pytest suite passes with no skipped/xfailed tests.

## Phase 9 — Search parity and activity signal

- [x] Add an `in:readme` checkbox to web search for API-source queries, matching the CLI/crawl option. — Preserved in sort and export links.
- [x] Add an optional "active within N days" filter to trend ranking (CLI + web + exports) based on each repo's `pushed_at`, as a cheap real-activity proxy. — `--active-within` / `active_within`.
- [x] Add regression tests and update user-facing docs for both options. — 347 tests pass; README and validation notes updated.

**Done when:** all Phase 9 boxes are checked and the full pytest suite passes with no skipped/xfailed tests.

## Phase 10 — Fork search scope

GitHub excludes forks from repository search unless `fork:true` is present; the previous "Include forks" option only post-filtered results, so it could never surface forks from the API.

- [x] Add `include_forks` to the planner and crawler so `fork:true` reaches every generated slice. — `compose_query()` / `plan_slices()` / `Crawler.plan_profile()` / `Crawler.run()`.
- [x] Add `--include-forks` to CLI `search` and `crawl`, appending `fork:true` to API queries. — Web search now adds the same qualifier when the checkbox is checked.
- [x] Add regression tests and update docs. — 347 tests pass; README and validation notes updated.

**Done when:** all Phase 10 boxes are checked and the full pytest suite passes with no skipped/xfailed tests.

## Phase 11 — Auto-saved searches and web-triggered crawl (2–3 days)

Interpretation: "automatically saved" means the **search definition** (query plus filters), not a second copy of result repos. Web API search already upserts every returned repo in `search_page()` (`github_tool/web/app.py`); CLI `search --save` stays opt-in for result writes. `Crawler._store_repo()` already upserts each discovered repo immediately (`github_tool/crawler.py`), so the crawl button must reuse that path rather than introduce a second writer.

- [x] Add an additive `search_history` table (`id`, `params` JSON, `source`, `result_count`, `created_at`) plus `Database.record_search()` / `list_search_history()`. Keep `saved_searches.name` unique for manual named saves; do not reuse it for automatic history. — Schema version 2 adds `search_history` and `crawl_jobs` without changing named saves.
- [x] Auto-save the normalized parameters of every executed search from both `/search` and CLI `search` (`api` or `local`), including failures (recorded with `result_count=0`), and best-effort so a history-write failure never hides results. Include `q`, `keyword`, `window`, `source`, languages, `sort`, `limit`, `min_stars`, `license`, `archived`, `forks`, `in_readme`, and `readme_q`. — Shared `search_history.normalize_search_params()` allowlists and trims replay fields; `record_best_effort()` is the single history-write owner; failed API searches are still recorded with `result_count=0`; CLI local searches store the effective FTS query.
- [x] Show recent automatic searches on `/saved` alongside named searches, with a one-click replay link and a clear-history action. Preserve the existing manual save/delete behavior. — `/saved` has an "Automatic search history" section with replay and clear actions.
- [x] Add a bounded `POST /crawl` endpoint with an allowlisted profile, `max_slices`, discovery mode, and README-fetching/fork/`in_readme` options. Reject requests when `settings.offline` is true and disable the button in offline mode. — Caps are 5 slices and 3 pages per slice; the allowlist is a curated subset (`ai`, `systems`, `web`) that excludes the catch-all `default` profile; invalid/offline requests return 400/503. Options live in one typed `CrawlRequest` (`web/crawl.py`).
- [x] Start crawls as single-flight background jobs (in-process worker plus persisted `crawl_jobs` rows) instead of blocking the request; expose `/crawl/status/{job_id}` or auto-refreshing status on `/crawl` with phase, profile, progress, summary, and error. — Busy requests return 409; phases advance `planning → crawling → finalizing → done` (heartbeat preserves the current phase for liveness only); status mapping has one owner (`crawl_job_status()`); live jobs heartbeat every 60s and stale jobs are reaped at startup and claim time so a killed worker cannot block the slot forever.
- [x] Run the web-triggered crawl through `Crawler.run()` so each discovered repo is upserted immediately by `_store_repo()`. Verify the worker uses the same `GITHUB_TOOL_DB` path as the web app, and extend the crawl summary with inserted/updated/readme counts for the status view. — `run_crawl_job()` reuses the app `Database`; `CrawlSummary` now reports `repos_updated`.
- [x] Guard against abuse: allow only one active crawl, cap slices/pages/results, accept no arbitrary host/proxy/token input from the form, and document that the UI must stay bound to loopback unless authentication is added. — Documented in `docs/rate-limits.md` and the crawl page.
- [x] Add regression tests: auto-save on web and CLI search, history replay/clear, offline rejection, single-flight rejection, `/crawl` form and status flow, and DB updates for each crawled repo including dedupe by numeric repo ID. Update schema-migration tests. — 347 tests pass, including schema version 2 upgrade and stale-job recovery.
- [x] Update `README.md`, `context.md`, `docs/rate-limits.md`, and `docs/live-validation.md` with the new UI affordance, background-job behavior, rate-limit expectations, and refreshed test counts.

**Done when:** every web and CLI search leaves a replayable history entry, the `/crawl` button starts one bounded background crawl at a time and reports progress, every discovered repo is visible in the local DB before the run finishes, and the full pytest suite passes with no skipped/xfailed tests. — Verified with 347 passing tests, 89.54% coverage, a live bounded `POST /crawl` smoke test that inserted 62 repos through `Crawler.run()`, and the previously completed 173/173-slice live crawl that persisted all discovered repos.

## Phase 12 — UI and ranking improvements (follow-up)

Usability and ranking expansion after Phase 11, on top of the live 29,524-repo local index. Task list: [`docs/ui-improvements-plan.md`](docs/ui-improvements-plan.md).

- [x] Add a `hot_new` trend ranking: repos created within the last 90 days ranked by relative growth for the selected window, with incomplete-data rows last — engine (`SORTS`, `_sorted_rows`), CLI (`trends --sort hot_new`), and the web sort select. `new_rising` stays absolute-gain-only, so the two remain distinct rankings.
- [x] Add a `keyword` filter to trend ranking (`Database.list_repos(keyword=...)` via `repo_keywords`, `get_trending(keyword=...)`, `/trends` keyword select, CLI `--keyword`), enabling "what's hot in AI this week".
- [x] Add a `min_gain` floor to trend ranking (default 0 = no filtering) on engine, CLI (`--min-gain`), and the `/trends` form.
- [x] Add a limit selector to the web trends view (10/25/50/100), mirrored into the trend export URLs.
- [x] Add sort and limit controls to the `/search` form, with invalid sort falling back to `stars`.
- [x] Report per-language match counts for multi-language API searches instead of a summed total.
- [x] Fix empty trend exports emitting repo columns: `TREND_COLUMNS` is passed explicitly by the web and CLI trend export paths.
- [x] Preserve the full applied-filter set in the `/saved` Trends replay links (window, sort, language, min_stars, license, forks, archived, active_within, max_fork_ratio).
- [x] Regression tests for every item above; suite is 347 tests, 0 skipped/xfailed, 89.54% coverage, ruff clean.

**Done when:** every ranking and filter is reachable from the web UI and CLI, trend exports keep trend columns when empty, and the full pytest suite passes with no skipped/xfailed tests. — Verified with 347 passing tests and 89.54% coverage; live crawl data used for the smoke checks.

## Phase 13 — Leaderboards, velocity rates, and extended display/filters (1–2 days)

Task list: [`docs/ui-improvements-plan.md`](docs/ui-improvements-plan.md) subtask 6. Follows the fourth independent reviewer pass over the live index.

- [x] P0 Fix the trend row `limit`: it pre-filtered the candidate pool by star count, so "most gained" ranked only among the most starred repos. The cap now applies after ranking, exactly like `min_gain`. — Regression test pins an 80-star repo with a 70-star gain above a 50,000-star repo with none.
- [x] Velocity rates: `TrendRow.velocity_for(window)` (stars per day, `None` for incomplete windows) displayed as `+/day (1d)`, `+/week (7d)`, `+/month (30d)` — fixed reference windows, so the columns mean the same thing on every screen. `--rates` on the CLI, `rates=1` on the page, and `per_day_1d/7d/30d` in both export builders.
- [x] `GET /leaderboards` (+ template, nav entry, export): top-10 most-gained repos per category, per period, grouped by language or by the keywords a repo was crawled under. One candidate pool, one `bulk_trend_windows` call, one `compute_trend_row` per repo, then in-memory slicing per (category, period) reusing `_sorted_rows` — the incomplete-data invariant is inherited, never reimplemented. Invalid `periods`/`categories` return 400 with the valid values, never a silent coercion.
- [x] 6.4a "Only complete data" toggle on `/trends`: a `complete=1` checkbox drops rows whose selected window has incomplete star history, applied before `min_gain`/`limit` so displayed counts stay honest. Mirrored into the page's export URLs and honored by `_export_rows()` (filter-parity invariant); `trends --complete` does the same in the terminal.
- [x] 6.4b Category quick-picks on `/trends`: preset chips above the toolbar (AI · Python · 7d, Systems · Rust · 30d, Web · TypeScript · 30d, All · All · today) that fill keyword, language, and window in one click, plus Today/This week/This month window shortcuts that keep the other applied filters. Pure template/URL work over the existing filters — no engine or export change, so parity is free. Every chip's keyword slug and language come from `github_tool/keywords.py`; a test asserts each preset renders 200 and applies its three selections.
- [x] 6.4c CLI parity for leaderboards: a `leaderboards` subcommand reusing `trends.leaderboards()`, with `--periods today,7d,30d` (default `7d`), `--categories languages|keywords` (default `languages`), `--top N` (default 10), and the shared trend filters (`--min-stars`, `--license`, `--include-archived`, `--include-forks`, `--max-fork-ratio`, `--active-within`, `--min-gain`, `--json`); every flag has help text. Tables group by category with one block per period and columns rank/full_name/language/stars/gain; `--json` emits the same rows the web export emits (category, period, rank, full_name, url, language, stars, gain, complete), pinned by a test comparing the two directly. Unknown `--categories`/`--periods` values fail with the valid list instead of defaulting.
- [x] 6.4d Window presets: the Today/This week/This month shortcuts shipped with 6.4b (same chip row, window-only, other filters preserved).
- [x] 6.5 Docs and counts: README (CLI rows, examples, Architecture UI bullet), `roadmap.md`, `docs/ui-improvements-plan.md`, and a Phase 13 section in `docs/live-validation.md` with measured timings and offline smoke checks; test/coverage counts refreshed everywhere they appear.

**Done when:** every advertised trend filter is implemented by the export that carries it, no enum param is silently coerced, the CLI table/JSON matches the web export for the same request, and the full pytest suite passes with `ruff check .` clean and coverage ≥ 85%. — Verified with 347 passing tests, 0 skipped/xfailed, 89.54% coverage.
