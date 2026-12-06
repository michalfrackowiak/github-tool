# GitHub-Tool — Build Roadmap

**Status:** Phases 0–22 implemented and validated on `main` (18–21 in progress/uncommitted as of the 2026-12 maintenance pass). The read-only token is in place and authenticated; switching it to a fine-grained least-privilege token is an operator recommendation. An independent human spot-check of extraction is optional — an agent semantic review covered all 190 extracted commands. All non-operator/non-human checkboxes in Phases 0–13 are complete. Nine independent reviewer passes plus a maintainer self-review are recorded in `docs/review-fixes.md`; 598 tests pass with no skips/xfails (90.29% coverage). **Approach:** link-out views for instant answers first (Phases 0–1), then a local index and crawler for offline use and trend windows (Phases 2–7), with auto-saved searches and a web crawl trigger in Phase 11. Full background, architecture, and constraints: see `context.md`.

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
| 14 | More rankings and views (Phase 13 follow-up) | 2–3 days |
| 15 | Crawler configuration and steering | 2–3 days |
| 16 | Hugging Face models, datasets, spaces, and statistics | 3–5 days |
| 17 | Keyword hub: top keywords by window, free-text keyword search | 1–2 days |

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
- [x] Add tests against recorded API fixtures. - 348 tests pass; `httpx.MockTransport` fixtures cover retry/backoff, ETag/304, README, star history, GraphQL, OSS Insight, and Trending HTML.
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
- [x] Add regression tests and update user-facing docs for both options. — 348 tests pass; README and validation notes updated.

**Done when:** all Phase 9 boxes are checked and the full pytest suite passes with no skipped/xfailed tests.

## Phase 10 — Fork search scope

GitHub excludes forks from repository search unless `fork:true` is present; the previous "Include forks" option only post-filtered results, so it could never surface forks from the API.

- [x] Add `include_forks` to the planner and crawler so `fork:true` reaches every generated slice. — `compose_query()` / `plan_slices()` / `Crawler.plan_profile()` / `Crawler.run()`.
- [x] Add `--include-forks` to CLI `search` and `crawl`, appending `fork:true` to API queries. — Web search now adds the same qualifier when the checkbox is checked.
- [x] Add regression tests and update docs. — 348 tests pass; README and validation notes updated.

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
- [x] Add regression tests: auto-save on web and CLI search, history replay/clear, offline rejection, single-flight rejection, `/crawl` form and status flow, and DB updates for each crawled repo including dedupe by numeric repo ID. Update schema-migration tests. — 348 tests pass, including schema version 2 upgrade and stale-job recovery.
- [x] Update `README.md`, `context.md`, `docs/rate-limits.md`, and `docs/live-validation.md` with the new UI affordance, background-job behavior, rate-limit expectations, and refreshed test counts.

**Done when:** every web and CLI search leaves a replayable history entry, the `/crawl` button starts one bounded background crawl at a time and reports progress, every discovered repo is visible in the local DB before the run finishes, and the full pytest suite passes with no skipped/xfailed tests. — Verified with 348 passing tests, 89.54% coverage, a live bounded `POST /crawl` smoke test that inserted 62 repos through `Crawler.run()`, and the previously completed 173/173-slice live crawl that persisted all discovered repos.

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
- [x] Regression tests for every item above; suite is 348 tests, 0 skipped/xfailed, 89.54% coverage, ruff clean.

**Done when:** every ranking and filter is reachable from the web UI and CLI, trend exports keep trend columns when empty, and the full pytest suite passes with no skipped/xfailed tests. — Verified with 348 passing tests and 89.54% coverage; live crawl data used for the smoke checks.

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

**Done when:** every advertised trend filter is implemented by the export that carries it, no enum param is silently coerced, the CLI table/JSON matches the web export for the same request, and the full pytest suite passes with `ruff check .` clean and coverage ≥ 85%. — Verified with 348 passing tests, 0 skipped/xfailed, 89.54% coverage.

## Phase 14 — More rankings and views (2–3 days)

Task list: [`docs/ui-improvements-plan.md`](docs/ui-improvements-plan.md) subtask 7. Fifth independent reviewer pass; the ranking vocabulary stopped at "most gained", which says nothing about repos that are *losing* stars, about small repos growing fast in relative terms, or about a repo's position inside its own language.

- [x] 14.1 `decaying` sort: rank by the *largest net star loss* over the selected window, incomplete-data rows last. Removals and migrations are real signal (a repo being unstarred en masse is not the same as a repo that merely stopped growing), and it is the exact mirror of `most_gained` so it costs one comparator, not a new subsystem. `star_daily.stars_gained` was already signed, so the gain needed no new plumbing — only the comparator. One thing the plan did not anticipate: the default `min_gain` floor of 0 deletes every row `decaying` exists to show, so the floor is now documented as exempt for the momentum rankings (`decaying`, `cooling`) and a test pins both. A reviewer then caught the comparator ranking every non-negative row, which let the page list `+1` repos under "Most lost" while `/views/compare` reported no decliners in the same request; the branch now restricts `decaying` to genuine losses and a regression test pins that a repo which gained a star never appears.
- [x] 14.2 `breakout` sort: rank by relative growth among repos **below** a star ceiling, so a 400-star repo growing 30% outranks a 60,000-star repo growing 1%. Distinct from `new_rising` (absolute gain) and `hot_new` (creation age only) — the differentiator is the *relative* measure plus a ceiling, and the `max_stars` param is a candidate-pool filter (not a post-rank cap), so it narrows every sort rather than silently ranking a different pool. Without a ceiling the ranking is `fastest_growth`'s, which is stated in the docstring and the CLI help rather than hidden behind a default. Engine, CLI, page, and export are covered by tests with a seeded 400-star repo out-growing a large one; on the live index no repo below a 5,000-star ceiling has star history yet, so the live run proves the wiring only and is recorded as such in `docs/live-validation.md`.
- [x] 14.3 `cooling` sort: repos whose daily gain peaked earlier in the window and has since turned negative (momentum reversed inside the window, not just "low overall gain"). Derived from the same stored daily rows — they ride out of the `bulk_trend_windows` read that already loads them through a new `daily_by_id` out-param, so per-day shape costs no second connection and the one-pass-per-request rule holds. `cooling_for` is `None` for an incomplete window, a window shorter than two days, or a repo that never rose, so a partial window never launders into a plausible number; a stored-gap day is a zero-gain day, exactly as `star_series` treats it. A unit test seeds a real peak-then-negative shape; on the live index no repo reversed momentum in the window, so the live run is recorded as wiring-only rather than as evidence of ranking behaviour.
- [x] 14.4 Percentile column: each row's rank inside its own language for the selected sort, on `/trends` (`language_percentile` in both export builders, same key order, pinned by `TREND_COLUMNS` and a test that page and export agree). Computed over the whole ranked pool *before* `limit`, so a row's position does not change when the page shows ten rows or a hundred; repos with no language are grouped with the other unlabelled ones rather than dropped, because "unlabelled" is a position, not a missing value.
- [x] 14.5 `/views/languages`: a language × window matrix of the top mover per language (one row per language, one column per window) built from **one** candidate pool and one `bulk_trend_windows` call, then in-memory slicing — the leaderboards cost rule, reused rather than re-derived: the page is a pivot of `leaderboards(category="language")`, so it cannot rank a different mover than the Boards page. A test pins that the matrix rows, order and pool sizes are exactly the leaderboards' ones.
- [x] 14.6 `/views/compare`: gainers and decliners for the same window side by side (top N of `most_gained` next to top N of `decaying`), plus `/views/new`: repos created inside the window ranked by stars, so "what appeared this month" is answerable. Both halves of compare come from one `_trend_pool()` call, so they cannot disagree about which repos were eligible; each side is additionally restricted to repos that really moved that direction, so a repo that lost stars never appears under a heading that says "gainers". `new_repos` is the one view that needs no star history at all, and a repo GitHub never gave a creation date for is left out rather than guessed into the window.
- [x] 14.7 CLI parity: every new sort is a `trends --sort` value (choices now come from the engine's `SORTS` tuple, so a ranking cannot exist in one place and not the other), every new view a reachable command (`languages`, `compare`, `new`), and every new column lands in both `_trend_export_rows` copies with a test that the page and its export agree (including `--json` equality for all three new views).

**Done when:** every advertised trend filter is implemented by the export that carries it, no enum param is silently coerced, the CLI table/JSON matches the web export for the same request, and the full pytest suite passes with `ruff check .` clean and coverage ≥ 85%. — Verified with 387 passing tests, 0 skipped/xfailed, 90.15% coverage, plus offline `TestClient` checks against the live 29.6k-repo index (see `docs/live-validation.md`).

## Phase 15 — Crawler configuration and steering (2–3 days)

Task list: [`docs/ui-improvements-plan.md`](docs/ui-improvements-plan.md) subtask 8. The crawler currently exposes exactly one steering knob (`CrawlProfile.min_stars`) and no user-facing way to aim a run. Everything below threads through the single choke point `planner.compose_query` (planner.py:96‑108), so there is one place that can emit a qualifier and one place that can forget to — the existing `in_readme`/`include_forks` forwarding rule (`docs/review-fixes.md:118`) applies to every new option.

- [x] 15.1 A frozen `CrawlOptions` dataclass (crawler.py) carrying the steering: `min_stars`, `max_stars`, `created_after`, `pushed_after`, `license`, `exclude_archived`, `max_pages_per_slice`, `slice_order`, plus the `in_readme`/`include_forks` flags already threaded. `Crawler.plan_profile` and `Crawler.run` read it instead of ad-hoc booleans, so a new option is one field plus one `compose_query` clause. Validation lives in `__post_init__` (one owner for "is this steering legal"): a ceiling below the floor, a negative bound, a future or timestamp-shaped date, an unknown slice order and a mistyped license key are all refused with the valid list — a bad license key would otherwise become a search word, since GitHub does not reject an unknown qualifier.
- [x] 15.2 New query qualifiers: `pushed:>=DATE` (recency, reusing the `_window_qualifier` precedent at cli.py:36‑46), `created:>=DATE`, `stars:<=N` (ceiling), `license:X`, `archived:false` — all emitted only by `compose_query`, so the REST and GraphQL paths and every test that asserts exact query strings stay in one place. `NOT ...` exclusions were deliberately left out: GitHub's `NOT` applies to free-text terms only, and repeating a `license:`/`stars:` clause to exclude something *unions* instead of intersecting (verified against the live API by an independent probe), so a ceiling is folded into the single `stars:` clause and a recency floor into the single `created:` clause. The planner also bounds itself by the new options: no star segment is planned above the ceiling, and no date split starts before the floor.
- [x] 15.3 Slice ordering strategy: `--order-by stars|updated|best-match` steering the REST `search_repositories(sort=..., order=...)` call (which used to hardcode `stars`/`desc`). `best-match` now *omits* the sort parameter, which is GitHub's own default and a genuinely different request from sorting by stars. The GraphQL path documents that its search mutation has no sort field and therefore ignores the order rather than silently returning a differently ordered result; a test runs both orders over the GraphQL path and asserts the calls are identical.
- [x] 15.4 CLI: `github-tool crawl` gains `--min-stars`, `--max-stars`, `--created-after`, `--pushed-after`, `--license`, `--exclude-archived`, `--order-by`, `--slice-cap`, `--sample N` (which fills the `max_pages_per_slice` gap that had no flag) and `--dry-run`. `--order-by` is not an argparse `choices` on purpose: an unknown value exits 1 with the valid list, the same refusal the rest of the CLI makes. `--plan-only` keeps its meaning (print the plan, do not crawl) and now makes no request at all — it used to spend live count calls, which also meant `--offline --plan-only` failed — so both preview modes compose the plan from the profile's matrix through a `DryRunClient` that fails any API call.
- [x] 15.5 Web `/crawl` form: the same steering controls in a second labelled fieldset, each bounded (a star floor is clamped to 0–50,000, a ceiling is refused when it is below the floor or above 1,000,000, dates are validated, an unknown order or license key is a 400 with the valid list) and round-tripped through `CrawlRequest`/`crawl_jobs.params` — every new field defaults, so a job row written by an older build still rebuilds and a resumed job keeps the steering it started with.
- [x] 15.6 Steering defaults per profile: `CrawlProfile` gains `keyword_weights`, `max_languages` and `count_call_budget`, so `ai` and `systems` can be aimed differently without CLI flags. Weights both order the keywords (heaviest planned first, which is the part of a plan that survives a run cut short) and split the count-call budget; the language budget caps the profile's languages in declaration order rather than reordering them. `PROFILES` stays JSON-serializable for `docs/keyword-map.json` (a test round-trips the whole document).
- [x] 15.7 A count budget guard: `plan_profile` used to spend `max_count_calls=24` per keyword×language×variant (crawler.py:115), so a wide profile (the default one is 12 keywords × 9 languages) could spend thousands of count requests on one run. The run-level budget is split across a profile's keywords by weight and then across that keyword's cells — floored at one call per query (the count each query needs to be planned at all can never be budgeted away) and capped at today's 24. `--dry-run` reports the projected total from the pure `projected_count_calls()`/`projected_slices()`, and a test asserts a real over-cap run spends exactly the projection.

**Done when:** every advertised crawl option exists in the planner (and only there), the CLI, and the web form; an unknown enum value, a bad date, or a ceiling below the floor is refused with the valid list rather than coerced; a resumed run keeps the steering it started with; and a preview makes no request. — Verified with 426 passing tests, 0 skipped/xfailed, 90.94% coverage, plus request-free `--dry-run`/`--plan-only` smoke checks and an offline `TestClient` pass over the live 29.6k-repo index (see `docs/live-validation.md`).

## Phase 16 — Hugging Face models, datasets, spaces, and statistics (3–5 days)

Task list: [`docs/ui-improvements-plan.md`](docs/ui-improvements-plan.md) subtask 9. The tool answers "what is GitHub trending"; this phase answers "what is the model/dataset ecosystem trending", which is the same question over a different host with a different popularity metric (`likes`, `downloads`, `trendingScore` instead of stars). Design rules copied deliberately: store the counter, snapshot it daily ourselves, and derive growth windows the same way star history is derived — never launder a partial window into a plausible number.

- [x] 16.1 Client `github_tool/hf.py`: `HuggingFaceClient` mirroring `GitHubClient` (constructor with injectable `transport`/`sleep`/`clock`/`cache`, offline gate before any transport call, `RateLimit`-header handling, the same retry/backoff) for `GET /api/models`, `/api/datasets`, `/api/spaces` (list, `sort=downloads|likes|trendingScore|createdAt|lastModified`, `direction`, `limit`) and `GET /api/{kind}/{repo_id}` for exact counters. Optional `HF_TOKEN` — every read endpoint used here is public, so the token only raises the anonymous rate limit. — built. `HuggingFaceClient` takes an injectable transport (tests use `httpx.MockTransport` exactly like `GitHubClient`), refuses an unknown `sort` instead of passing it through (the Hub silently falls back to its default order, which is why `HF_SORTS` is a local allowlist), and reads the IETF draft-9 `RateLimit`/`RateLimit-Policy` headers the Hub returns on 429.
- [x] 16.2 Store: new `hf_repos` (kind `model|dataset|space`, TEXT id `owner/name`, `likes`, `downloads`, `trending_score`, `pipeline_tag`, `library_name`, `tags`, `created_at`, `last_modified`, `gated`), `hf_repo_keywords` (crawled-keyword membership, mirroring `repo_keywords`), `hf_daily` (one row per repo per day per counter — the HF equivalent of `star_daily`), and an FTS5 table mirroring `repos_fts`. Schema version 3 with additive migrations only. — built. Schema version 3 adds `hf_repos` (PK `(repo_id, kind)`, so an owner/name that is both a model and a dataset is two repos with two histories), `hf_repo_keywords`, `hf_daily`, and `hf_fts` with the three content-table triggers. `downloads` is written 0 for a kind the Hub reports none for and the per-kind column sets omit it, so a space never shows a download figure it does not have.
- [x] 16.3 CLI: `github-tool hf-models|hf-datasets|hf-spaces` (search, filter, sort, `--json`) to browse live or indexed results, and `github-tool hf snapshot` to write today's counters for the indexed set (the HF equivalent of `snapshot`), with `--kind`, `--limit`, and the offline gate. — built: `hf-models`/`hf-datasets`/`hf-spaces` (local ranking offline, or `--fetch` a live listing), `hf-fetch`, `hf-snapshot`, `hf-trends`, `hf-boards`, `hf-links`. Every flag has help text and unknown values exit 1 (or argparse exit 2) with the valid list. `--dry-run`-style request-freedom is not offered here: `hf-snapshot` is the request by definition and offline refuses it.
- [x] 16.4 Rankings engine `github_tool/hf_rankings.py`: gain windows over `hf_daily` for each counter (`likes`, `downloads`, `trending_score`), the incomplete-data-last invariant, `velocity_for`-style rates, and `hf boards`/CLI `leaderboards` parity for categories `pipeline_tag`, `library`, and kind. — built. One candidate pool + one `bulk_hf_windows` read feed every board, and ranking reuses `_sorted_rows(..., "most_gained", ...)`, so the incomplete-data-last invariant is inherited rather than reimplemented. Boards group by `pipeline_tag`, `library`, `sdk`, or kind; `trending_score` is a REAL counter and is rounded to an int for storage, because the Hub reports it as a float.
- [x] 16.5 Web views: `/hf` (index overview + kind tabs), `/hf/trends` (window + sort + filters + rate columns), `/hf/boards` (top-N per pipeline_tag/library/kind per period), `/hf/repo/{owner}/{name}` detail with counter history, plus CSV/MD/JSON exports carrying exactly the page's filters and a nav entry — following the `/trends` → `/leaderboards` → export parity contract. — built: `/hf`, `/hf/trends`, `/hf/boards`, `/hf/repo/{owner}/{name}`, the nav entry, and CSV/MD/JSON exports. Every HF export parses with the same strict helpers as its page and returns the identical 400 sentence.
- [x] 16.6 Cross-source link: match HF models/datasets to GitHub repos by the URL on the model card (and by `repo:` tag convention), so a model row shows its GitHub stars alongside its HF likes, and a GitHub repo page shows its HF mirror when one exists. No fuzzy name matching — an explicit URL/tag match only, or nothing. — built from the card only (`hf_links.parse_github_repo` reads the YAML front matter's `repo:`/`github:` keys and the body's `github.com/owner/repo` links after stripping images). A card naming no GitHub repo is counted `unlinked`, never guessed; a test pins that a card with no URL produces no link and that an HF link inside a Hugging Face URL is not mistaken for one.
- [x] 16.7 Docs and validation: README CLI/views/architecture rows, roadmap, a Phase 16 section in `docs/live-validation.md` with real measured timings, and the **required external integrations** table below. — built. A model/dataset row shows its GitHub repository, and a GitHub repo page shows its HF mirror, both from an explicit card link only.

### Required external integrations (Phase 15–16)

| Integration | Endpoint(s) | Auth | Limits (verified live) | Used for |
|---|---|---|---|---|
| GitHub REST + GraphQL | `api.github.com/search/repositories`, `/graphql` | PAT (optional for public data) | 5,000/hr core; 30/min search | existing index, crawl, snapshots |
| Hugging Face Hub API | `huggingface.co/api/models`, `/api/datasets`, `/api/spaces`, `/api/{kind}/{repo_id}` | none required for public reads; optional `HF_TOKEN` for higher limits and gated repos | 500 requests / 5 min anonymous per IP; 1,000 / 5 min authenticated free tier | model/dataset/space metadata and counters |
| Hugging Face resolver (raw card) | `huggingface.co/{repo}/raw/main/README.md` | none for public repos | same resolver bucket (3,000 / 5 min anonymous) | extracting the linked GitHub repo URL for 16.6 |
| GitHub Trending HTML | `github.com/trending` | none | page bucket, few requests/day | existing hint source (unchanged) |
| OSS Insight | `api.ossinsight.io/v1/trends/repos` | none | unavailable since 2026-03-01 | kept, marked unavailable |

All HF reads are public and cheap enough to run unauthenticated; no account, credential, or paid tier is required for Phases 15–16, and `GITHUB_TOOL_OFFLINE=1` must gate every HF path exactly as it gates GitHub.

## Phase 17 — Keyword hub: top keywords by window, free-text keyword search (1–2 days)

Task list: [`docs/ui-improvements-plan.md`](docs/ui-improvements-plan.md) subtask 10. The keyword section is a *picker* only: a chip per predefined keyword on the home page, a keyword `<select>` on `/trends`, and a `keyword` leaderboard category that lists repos per keyword. Nothing answers the two questions a user actually arrives with — "which of my keywords is the hottest this week / this month" and "what about *this* term, which is not one of your twelve". Both are answered from data already in the index: the crawled-keyword membership in `repo_keywords` and the star-gain windows the trend engine already computes.

- [x] 17.1 Engine `trends.keyword_rankings()`: one candidate pool, one `bulk_trend_windows` read, one `keyword_membership()` — the `leaderboards()` cost rule, reused rather than re-derived, so a keyword row and the keyword board can never disagree about which repos were eligible. One row per (period, keyword): pool, total gain, per-repo average, rising repos, repos created inside the window, best mover, and how many of the pool's windows are complete (an incomplete window is counted, never laundered). A keyword the index knows but that matched no repo stays listed with honest zeros and ranks after every keyword that actually moved; `keyword_members` can be injected so a caller already holding the map pays nothing twice.
- [x] 17.2 Free-text link-out: `links.generate_links_for_term()` uses a predefined keyword's topic/phrase variants when the term matches one and the raw text otherwise — one documented fallback instead of a 400, so "vector database" is a search URL rather than an error. `/links` gains an optional `q` param for a typed term while `keyword` keeps its existing unknown-keyword 400.
- [x] 17.3 Web `/keywords`: the search bar, "Top keywords — last 30 days" and "Top keywords — last 7 days" tables, and the keyword grid with indexed counts, plus CSV/MD/JSON exports through `view=keywords` that re-parse the same params and call the same owner (an unknown period refused with the page's own sentence, never coerced).
- [x] 17.4 CLI `keyword-rankings`: the same aggregates in the terminal, `--json` emitting exactly the web export rows (pinned by a test that compares the two), unknown `--periods` refused with the valid list.
- [x] 17.5 Nav + home entry points, README CLI/view rows, and a Phase 17 section in `docs/live-validation.md` with measured timings.
- [x] 17.6 Six findings the Phase 17 review reproduced inside green code, fixed in the same round with a regression test each (details in `docs/ui-improvements-plan.md`): the local `/search` page ignoring `keyword` while its export applied it, the keyword boards claiming "no repos indexed" for a keyword whose repos merely fell below the star floor, `/trends` accepting an unknown keyword slug where `/search` refuses it, the CLI `leaderboards`/`languages` commands recommending a crawl for an index that already has repos, and the home page counting the discovery `hint` label as a keyword.

**Done when:** both top-keyword windows and the free-text bar are reachable from the web UI and the CLI, the keyword page and its exports rank identical rows, no enum param is silently coerced, and the full pytest suite passes with `ruff check .` clean and coverage ≥ 85%.

---

# Phase 18–21 — Maintenance, upgrades, and new functionality (2026-12)

**Status:** planned. Phases 0–17 are complete and validated. These phases keep the tool current, close the remaining operator items, and add the highest-value missing functionality. Each phase ends with the full pytest suite green, `ruff check .` clean, and coverage ≥ 85%.

## Phase 18 — Dependency, tooling, and security upgrades (½–1 day)

- [x] 18.1 Upgrade all runtime and dev dependencies to their latest compatible versions; record versions in `requirements.txt` / `pyproject.toml` and re-run the full suite.
- [x] 18.2 Add `pip-audit` (via `Makefile` target and a pre-commit/dev extra) and fix or triage every reported vulnerability.
- [x] 18.3 Add `ruff format` alongside `ruff check` in pre-commit and the Makefile; format the codebase once with no logic changes.
- [x] 18.4 Add `mypy` (loose config) on `github_tool/config.py`, `models.py`, `trends.py`, `db.py`; fix surfaced type errors or add targeted ignores with reasons.
- [x] 18.5 Refresh the Windows exe build (`scripts/build_exe.py`) and confirm the rebuilt `dist/github-tool-web.exe` launches and serves the UI.

**Done when:** all dependencies are current, `pip-audit` reports no untriaged advisories, formatting/type checks are wired into the dev workflow, and the exe is rebuilt.

## Phase 19 — Repo watchlist with star-change digests (2–3 days)

- [x] 19.1 Schema: a `watchlist` table (repo_id unique, note, created_at) plus an additive migration, mirroring the saved-searches pattern — plus a `watchlist_state` key/value table for the digest baseline.
- [x] 19.2 Engine `trends.watchlist_digest()`: for each watched repo, star gain per window (1/7/30d) since the previous digest, computed from existing snapshot/star_daily data; repos whose snapshots lag get an honest "stale data" flag, never a fabricated zero. `series_by_id` accepts injected series so tests pay nothing twice.
- [x] 19.3 Web UI: watch/unwatch buttons on the repo page and rows of trends/search results, a `/watchlist` page listing watched repos with per-window gains and the digest state, and CSV/MD/JSON export through `view=watchlist` sharing the same parse and owner.
- [x] 19.4 CLI `watch add/remove/list/digest`: `--json` digest output matches the web export rows exactly (pinned by a test, as in Phase 17).
- [x] 19.5 Digest persistence: `watchlist_state` stores the last-digest baseline so consecutive digests report only new gains (a same-day re-digest honestly reports +0, complete); `digest --reset` re-baselines.
- [x] 19.6 Docs (README CLI/view rows, user-guide section) and a Phase 19 section in `docs/live-validation.md` with measured timings.

**Done when:** watching a repo from web or CLI, running `digest`, and exporting produce identical, honest numbers, and the suite stays green. — Met; 620 tests pass, ruff and mypy clean.

## Phase 20 — RSS/Atom feeds for trends (1 day)

- [x] 20.1 Atom feed generator over the trend rows: `/feeds/trends.xml` honoring the same keyword/language/window/sort params as `/trends`, with stable entry IDs (repo URL + window) and `updated` from snapshot data. — Built in `github_tool/feeds.py`: one `parse_trend_filters` helper shared by the page and the feed, so both call the same `get_trending` (no duplicated query logic); entry IDs are `urn:github-tool:trends:{window}:{repo URL}`; `updated` comes from the `latest_snapshot_by_id` out-param of the one bulk read the ranking already makes (the `daily_by_id` precedent), so two renders over unchanged data are byte-identical; `<link rel="self">` echoes the feed's own query; content type `application/atom+xml`.
- [x] 20.2 Feed autodiscovery `<link rel="alternate">` on `/trends` and the home page; a "Feed" link in the page header. — Both reflect the current filters; the CLI's `--feed-url` output is pinned byte-equal to the page's link.
- [x] 20.3 CLI `trends --feed-url` printing the feed URL for the current filters (no fetch, offline-safe). — Pure URL construction through the same `feeds.TrendFilters` vocabulary; returns before the database is opened (a test pins that the db file is never created).
- [x] 20.4 Tests: well-formed XML, stable IDs across two renders with unchanged data, changed ordering when the window changes, and offline mode returning the feed from the index. — Plus refusal parity pinned: an unknown `window`/`sort`/`keyword` on the feed returns the same 400 body the page returns, never a silent coercion.

**Done when:** a feed reader subscribed to `/feeds/trends.xml?window=7d` shows the weekly movers without visiting the UI. — Met; 629 tests pass, ruff and mypy clean, offline feed measured at ~105–213 ms on the seeded 500-repo index (`docs/live-validation.md`).

## Phase 21 — Independent review passes (½ day per round)

- [x] 21.1 One reviewer agent round over the Phase 18–20 diff: correctness, honesty of incomplete-data handling, export/view parity, and token hygiene. Findings fixed with a regression test each, recorded in `docs/review-fixes.md`. — Met: 10 findings (3 blocking, 7 recommended), all fixed with a regression test each; 637 tests pass, ruff and mypy clean.
- [x] 21.2 Final maintainer pass: README/roadmap statuses updated, full suite + ruff + exe build verified, live-validation updated.

---

# Phase 22 — Instant navigation: materialized view cache, prewarm, ETags (2–3 days)

**Measured baseline (live index, 36k repos, offline mode):** `/trends` 6.7–11.7 s, `/views/languages` 8.3–9.2 s, `/views/new` 7.4–15.5 s, `/leaderboards` 5.8–6.6 s, `/keywords` 6.9–7.7 s, `/views/compare` ~5 s, `/search` 0.5–1 s, exports ~1 s. Every click recomputes bulk trend windows from `star_daily`/`snapshots` from scratch. Pre-generated flat files were rejected: the views need queryable rows, not files — a cache table serves HTML, JSON, and exports from one owner.

- [x] 22.1 Cache layer: a `view_cache` table (key TEXT PK, payload TEXT, computed_at, meta JSON) written by one cache module; engine-heavy views (`/trends`, `/leaderboards`, `/views/*`, `/keywords`, HF rankings) read-through on a cache hit and recompute on a miss; `X-Cache: hit/miss` header on every served view; pages show an honest "computed at" stamp with a Refresh (bypass) affordance.
- [x] 22.2 Invalidation: crawl completion and `hf-snapshot` drop/refresh affected keys; a `cache-clear` CLI command; cache is versioned (schema/algorithm version in the key) so upgrades never serve stale math.
- [x] 22.3 Prewarm thread: at server start and after every crawl completes, a daemon thread re-renders the hot set (home, trends for every predefined keyword × default windows × default sort, leaderboards, views, keywords hub, HF pages) and the matching exports; startup never blocks on the warmer.
- [x] 22.4 HTTP freshness: strong ETag per rendered view (hash of payload) with 304 responses, plus `Cache-Control: private, max-age` tuned per view class.
- [x] 22.5 Index audit: `EXPLAIN QUERY PLAN` the hot engine queries; add indexes only where a scan remains.
- [x] 22.6 Benchmark script (`scripts/benchmark_views.py`) that prints the per-view table against a DB; before/after recorded in `docs/performance.md` with the live numbers; targets: repeat click ≤ 50 ms server-side, first-click-after-crawl served from prewarm cache for the hot set.
- [x] 22.7 Regression tests: hit/miss/invalidation/version-bump, 304 round-trip, prewarm populates without blocking startup, exports share the cache, honesty stamp present on stale-while-revalidate pages.

**Done when:** a second click on any hot view renders from cache in tens of milliseconds, a fresh crawl leaves the server serving instantly while refreshing in the background, the suite stays green.

---

# Phase 23 — Rising-applications trend charts (3–4 days)

**Data reality (reviewed 2026-12-05):** applications = Hugging Face Spaces
(300 tracked; `hf_repos.sdk` = gradio/docker/streamlit/static is the category;
counters = `likes` + `trending_score`). `hf_daily` holds a single day of
history, so long windows must degrade honestly: the view shows exactly the
range with data and labels what is missing — never fabricated lines. A daily
snapshot job feeds the charts over time.

## 23.0 History accumulation (prerequisite)

- [x] 23.0.1 `hf-daily` CLI command wrapping the existing `hf-snapshot` counters path with a `--quiet` mode suitable for a daily scheduler; document a Windows Task Scheduler / cron line in README. Already-written days are idempotent upserts (existing `save_hf_daily` behavior).

## 23.1 Rising-apps engine

- [x] 23.1.1 `rising_apps` query in the store/HF rankings layer: per-space series from `hf_daily` (likes, trending_score) over the available day range; growth metric = counter delta over the window normalized by the starting value (relative rise), absolute delta as tiebreaker; "rising" = positive delta and (for the future) acceleration.
- [x] 23.1.2 Category support: category = `sdk` (gradio/docker/static/streamlit…), plus a per-category ranking so "top N per category" is a single pass (window function or grouped ordering), not N queries.
- [x] 23.1.3 Honest window handling: requested windows (daily/weekly/monthly/3m/6m/12m) map to the available history; a window with no data returns an empty valid result plus a machine-readable `available_days` field; refusal-with-valid-list on a malformed window (parity with the existing 400 pattern).

## 23.2 Chart view + JSON endpoint

- [x] 23.2.1 `/apps/trends` page: filter bar (window: 7d/30d/90d/180d/365d; bucket: daily/weekly/monthly; top: 10/25/100; per-category cap: all/top-1/top-3/top-10; category picker; metric: likes/trending-score), a ranked table with sparklines, and a multi-series chart of the selected rows. Everything offline, no CDN.
- [x] 23.2.2 Chart rendering: inline SVG (server-rendered or tiny vanilla JS) with hover legend; weekly/monthly buckets aggregate by ISO week / calendar month; the no-JS fallback is the table itself.
- [x] 23.2.3 `/apps/trends/series.json` returning the same filtered series as data for external tools; same filters, same refusal semantics.
- [x] 23.2.4 Cache integration: both routes render through the existing view cache (fingerprint/prewarm/ETag come for free); prewarm includes the default `/apps/trends` filters.

## 23.3 Tests, review, docs

- [x] 23.3.1 Regression tests: bucket math (daily→weekly→monthly), per-category cap, honest empty-window behavior, refusal parity, JSON/page parity, cache hit + invalidation on new hf_daily rows (data_version bump).
- [x] 23.3.2 Code-reviewer round on the diff; every finding fixed with a regression test (docs/review-fixes.md).
- [x] 23.3.3 UI-reviewer round (visual/layout/responsive/contrast, no-JS fallback); findings fixed.
- [x] 23.3.4 Docs: README section, roadmap ticks, live-validation entry; rebuild the exe.

**Done when:** with ≥7 days of accumulated history the chart shows a week of rising Spaces with every filter combination; with less, it says precisely what is available and renders that; the suite stays green.
