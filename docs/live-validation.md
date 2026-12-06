# Live end-to-end validation

*Run 2026-11-24 on Windows, Python 3.14.8, authenticated with the existing `gh` token. Temporary databases under `%TEMP%`; no token values were printed. Phase 15 checks added 2026-11-30 against the live index at `C:\Users\asusj\.github-tool\github-tool.db` (29,667 repos).*

## Summary

| Phase | Check | Result |
|---|---|---|
| 1 | Link-out patterns | Search / Trending / Topic / OSS Insight URLs return HTTP 200 |
| 2 | REST search + ETag | 5-result RAG/Python search; README 200 then 304 with ETag |
| 3 | Crawl + resume | “smoke” profile (RAG × Python, ≥5,000 stars): first run paused after 1 slice, resume completed all 3 slices; 64 repos, 60 READMEs |
| 4 | Backfill + snapshots + trends | 60 repos backfilled (3,420 daily rows, 0 errors), 60 snapshots stored, trend table computed |
| 5 | UI + export | All pages 200 with real data; repo page had install command + sparkline; CSV/Markdown export |
| 4 | Trending discovery hints | GitHub Trending HTML collector fetched 15 Python repos; GraphQL `repo_stats` enriched and stored all 15 |
| 6 | Extraction | 60 READMEs → 190 commands, 727 hardware rows (154 numeric); 190/190 command lines matched their source line; all 190 commands semantically reviewed |
| 6 | Manifest hints | Live `extract --manifests` stored 31 dependency hints and 1 Docker image for `Graphify-Labs/graphify` |
| 7 | Tests / scheduler / logging | 348 pytest tests pass; scheduler snippets render; `httpx` noise suppressed and token redaction active |
| 12 | UI + ranking improvements | `hot_new`/keyword/min-gain/limit on `/trends`, per-language counts, search sort/limit controls, and trend-column exports verified offline against the 29,524-repo index (348 tests, 89.54% coverage) |
| 13 | Leaderboards, rates, complete toggle, quick picks, CLI parity | `/leaderboards` default/keywords and invalid-period 400, `/trends` rate columns, the `complete=1` toggle and its export parity, the quick-pick chips, and `github-tool leaderboards` table + `--json` all verified offline against the live index (348 tests, 89.54% coverage) |
| 14 | New rankings, percentile column, three views, CLI parity | the three new sorts are wired end to end (engine → CLI → page → both export copies) and pinned by unit tests with seeded signed/reversing data; on the live index the data behind them does not exist yet (0 negative 7-day gains, 0 repos with star history below a 5,000-star ceiling, 0 momentum reversals), so the pages honestly render empty instead of inventing signal; the language-percentile column appears on the page and in the CSV; `/views/languages`, `/views/compare`, `/views/new` all render 200 offline against the live index with 400s on unknown windows (391 tests, 90.15% coverage) |
| 16 | Hugging Face models, datasets, spaces, and statistics | /api/models, /api/datasets and /api/spaces listings fetched (10 each, 1.8s), one hf-snapshot pass over all 30 with **0 errors**, and /hf, /hf/trends, /hf/boards, /hf/repo/{id} all 200 offline (558 tests, 89.97% coverage) | | every new qualifier is emitted by `compose_query` alone and pinned by exact-string tests; `--dry-run`/`--plan-only` compose the plan with **zero** requests (proved by the `DryRunClient` seam and by `--offline` accepting either flag), the count-call budget is respected, a resume keeps the composed queries it started with, and the `/crawl` steering fieldset renders 200 offline against the live index while `POST /crawl` still refuses offline with 503 (426 tests, 90.94% coverage) |

## Phase 1 — links

The four roadmap patterns were already confirmed in [`phase0-validation.md`](phase0-validation.md). The generated link for 365 days now contains exactly one language qualifier and a `created:>=YYYY-MM-DD` fallback:

```text
https://github.com/search?q=topic%3Arag+created%3A%3E%3D2025-11-24+language%3APython&type=repositories&s=stars&o=desc
```

## Phase 2 — on-demand search and ETag

- `search_repositories("topic:rag language:Python", per_page=5)` → total 43,093; search budget 30/min.
- README fetch for the first result: 43 KB, ETag present.
- Repeat README fetch with `If-None-Match` → HTTP 304 (`not_modified=True`), preserving local text.
- GraphQL `repo_stats` returned live stars for two repos in one call.
- Rate snapshot after the run: core 4,989/5,000, search 27/30, GraphQL 4,992/5,000.

Note: GitHub's REST **search** endpoint does not send an `ETag`, so search responses cannot be revalidated with 304s. The ETag cache applies where GitHub provides ETags (READMEs, star history, and other conditional endpoints). Rate limiting/backoff remains the protection for search.

## Phase 3 — resumable crawl

A temporary profile `smoke` was injected for the test: keyword `rag`, language `Python`, `min_stars=5000`, READMEs enabled.

| Run | Status | Slices | Pages | Repos seen | Inserted | READMEs | Not modified |
|---|---|---|---|---|---|---|---|
| First (`--max-slices 1`) | paused | 1/3 | 1 | 62 | 62 | 62 | 0 |
| Resume | completed | 3/3 | 2 | 10 | 2 | 2 | 8 |

- Same numeric repo ID appearing in later slices was deduplicated (2 new inserts from 10 hits).
- 8 unchanged READMEs returned 304 and kept their text.
- 64 repos stored; 60 had READMEs (four 404s).
- Offline local FTS query (`"agents"`) returned matches with no network client.

## Phase 4 — trend engine

- `backfill --min-stars 5000 --weeks 8`: 60 requested, 60 fetched, 3,420 daily rows, 0 errors.
- `snapshot`: 60 rows stored for 2026-11-24 via one batched GraphQL call.
- Top 7-day rows (all languages):

| # | Repo | Stars | +7d | Relative | Accel |
|---|---|---|---|---|---|
| 1 | Graphify-Labs/graphify | 152,961 | 3,285 | 2.19% | 0.78 |
| 2 | HKUDS/DeepTutor | 62,285 | 2,128 | 3.54% | 0.47 |
| 3 | bojieli/ai-agent-book | 59,828 | 1,267 | 2.16% | 1.32 |
| 4 | headroomlabs-ai/headroom | 80,770 | 871 | 1.11% | 1.17 |
| 5 | Shubhamsaboo/awesome-llm-apps | 145,598 | 686 | 0.47% | 1.02 |

Cross-check: a direct sum of the star-history daily gains for Graphify-Labs/graphify over the same 7-day window gave 3,284 vs the engine's 3,285 (one-day boundary/partial-day difference).

**Deviation:** the roadmap's done-when was “your 7-day view for a language roughly agrees with OSS Insight's.” OSS Insight's event-derived ranking has been unavailable since 2026-03-01, so this comparison is impossible today. The engine was cross-checked against the underlying GitHub star-history sums instead. OSS Insight remains an optional adapter that degrades to an empty hint list.

**Discovery hints:** because OSS Insight is unavailable, `hints --source trending --language Python --period past_week` was added. It parsed 15 `owner/repo` links from `https://github.com/trending/python?since=weekly` (HTTP 200, matching the regex-parsed names), enriched them with one GraphQL `repo_stats` call, and stored 15 hint repos in a temporary DB. `--source all|oss|trending` selects the source; failures degrade to an empty list.

## Phase 5 — UI and export

Using a `TestClient` with the live crawl database in offline mode:

| Route | Status |
|---|---|
| `/` | 200 |
| `/links?keyword=rag&language=Python&window=7d` | 200 |
| `/search?keyword=rag&source=local&window=7d` | 200 |
| `/trends?window=7d&min_stars=5000` | 200 |
| `/trends?window=7d&sort=hot_new&keyword=rag&min_gain=0&limit=10` | 200 |
| `/repo/Graphify-Labs/graphify` | 200 |
| `/export.csv?trends=1&window=7d&min_stars=5000` | 200 |
| `/export.csv?trends=1&window=7d&sort=most_gained&keyword=rag&min_gain=0&limit=10` | 200 |
| `/health` | 200 |

The repo page contained the extracted `pip install graphifyy` command and an inline SVG sparkline. CSV and Markdown exports produced the expected trend rows.

## Phase 6 — extraction

See [`extraction-validation.md`](extraction-validation.md) for method and limitations. Headline: 60 READMEs, 190 commands (47 repos with at least one), 727 hardware rows of which 154 carry a numeric/GPU value, a 100% source-line match check, and a semantic review of all 190 commands (6 template placeholders removed, 4 multi-line commands joined). A live `extract --manifests` run on a copy of the crawl DB stored 31 dependency hints and one Docker base image for `Graphify-Labs/graphify`; the repo page renders them.

## Phase 7 — hardening

- Pytest suite: **348 tests pass, 0 skipped/xfailed**. Coverage includes recorded-style API fixtures with `httpx.MockTransport` (304 reuse, 429 backoff, `Retry-After`, GraphQL errors, OSS Insight unavailable, Trending HTML parsing), CLI, web UI, planner, crawler resume, trends, extraction, export, scheduler, and logging redaction, plus regressions for every reviewer finding listed in [`review-fixes.md`](review-fixes.md).
- `github_tool/logging.py` redacts the token and `Authorization: Bearer` values; `httpx`/`httpcore` loggers are quieted at default verbosity.
- `schedule --format cron|systemd|github-actions` prints copy-pasteable snippets. The Actions variant restores the SQLite database with `actions/cache` and uses a PAT secret.
- Token hygiene: tokens come only from the environment, are excluded from `Settings.__repr__`, never appear in URLs, and are not printed by the validator.

## Phase 8 — improvements and extensions

- `search --in-readme` and `crawl --in-readme` add GitHub's `in:readme` qualifier; the planner carries it through every emitted slice, including split/overflow slices.
- Trend ranking accepts an optional fork/star sanity filter (`--max-fork-ratio` / `max_fork_ratio`) and exports a `fork_ratio` column. Default behaviour is unchanged (no filtering).
- Trend ranking now supports the `hot_new` sort (repos created within 90 days ranked by relative growth for the selected window, incomplete-data rows last), a `--keyword` slug filter, a `--min-gain N` filter, and a web `--limit` selector (10/25/50/100) honored by `/trends` and the trend export URLs. Subtask 1 of [`docs/ui-improvements-plan.md`](ui-improvements-plan.md) is complete.

## Phase 12 — UI and ranking improvements (run 2026-11-28, offline TestClient)

- `/search` now has sort (stars/forks/updated) and limit form controls; an invalid `sort` value falls back to `stars`. Multi-language API searches report per-language match counts (e.g. `Python: N matches · Go: M matches`) instead of a summed total.
- `/trends` gained a keyword select, min-gain floor, and limit selector (10/25/50/100); all three carry into the trend export query strings, and the CLI mirrors them via `--keyword`, `--min-gain`, `--limit`, and `--sort hot_new`.
- Empty trend exports now use `TREND_COLUMNS` (`rank,full_name,gain,...`) instead of falling back to the repo-column header; `/saved` Trends replay links preserve the full applied-filter set including `forks`, `archived`, `active_within`, and `max_fork_ratio`.
- Subtask 2 plus the P0 and P5 items of [`docs/ui-improvements-plan.md`](ui-improvements-plan.md) are complete; the plan file lists the full task/subtask breakdown.
- `/export.json` returns the same filtered rows as `/export.csv` and `/export.md`; both search and trends pages link to all three formats.
- `EXPLAIN QUERY PLAN` on the bulk trend queries shows both use the existing `(repo_id, day)` primary-key indexes, so no redundant index was added.
- The final reviewer pass found one local-search inconsistency: the archived/fork checkboxes were parsed but not passed to `Database.list_repos` in the language-browse path. Fixed with a regression test.

## Phase 13 — leaderboards, velocity rates, and extended filters (run 2026-11-29, offline TestClient)

Offline `TestClient` checks against the live index (29,666 repos, `Settings(offline=True)`, same process). The suite stats come from the final Phase 13 verification run (348 tests, 89.54% coverage).

| Check | Result |
|---|---|
| `/trends` | 200 (100 rows) |
| `/trends?window=today&complete=1` | 200 (0 rows: nothing has a complete 1-day window yet) |
| `/leaderboards` | 200 (14 boards) |
| `/leaderboards?categories=keywords` | 200 (10 boards) |
| `/leaderboards?periods=60d` | 400 — "period: '60d'. Valid values: today, 7d, 30d, 90d, 365d" |
| `/leaderboards?categories=langs` | 400 — "category: 'langs'. Valid values: languages, keywords" |
| `/trends?window=30d&rates=1` | 200, all three rate headers (`+/day (1d)`, `+/week (7d)`, `+/month (30d)`) present |
| `/export.csv` linked from the rates page | 200, `per_day_1d/per_day_7d/per_day_30d` in the header |
| `/trends?window=30d&complete=1` page vs its `/export.json` link | identical row sets (both 0 rows here) |

Measured timings on the live index (SQLite read cache warm, no crawl running during the measurement): `/trends` 2.2s, `/trends?window=today&complete=1` 1.8s, `/leaderboards` 1.9s, `/leaderboards?categories=keywords` 1.9s, `/trends?window=30d&rates=1` 1.9s, `/export.csv` (rates) 1.8s. Both refusals answered in ~0.02s because no ranking runs before validation.

- The `leaderboards` CLI printed its grouped tables (14 category blocks, one table per period) against the same index, and `leaderboards --categories keywords --periods today,7d --top 5 --json` returned 100 rows that are byte-for-byte the `/export.json?leaderboards=1&categories=keywords&periods=today,7d&top=5` payload, with keys `category, period, rank, full_name, url, language, stars, gain, complete`.
- The quick-pick chips were checked in the test suite (every preset's keyword slug/language/window resolves and renders 200), which is where they belong: on this live index `complete=1` filters everything out, so a hand-check of a preset's *result* row would have shown an empty table either way.
- Suite as shipped: **348 tests pass, 0 skipped/xfailed; 89.54% coverage**, `ruff check .` clean.

## Phase 14 — new rankings, percentile column, and three views (run 2026-11-30, offline)

Offline checks against the live index (29,666 repos, `Settings(offline=True)`, same process). The suite stats come from the final Phase 14 verification run (391 tests, 90.15% coverage).

### The three new rankings: what the live index can and cannot show

`trends --window 7d --sort <sort> --limit 5` on the live index, measured before
any claim was written down:

| Sort | Rows on this index | What it answers |
|---|---|---|
| `decaying` | **0** | largest net star loss. The index holds **no negative 7-day gain** in any of its 492 repos with star history, so the ranking correctly returns nothing. Before the review fix it returned five `+1` rows — repos that *gained* a star — under a heading that said "Most lost", which is precisely the kind of plausible-but-wrong number this tool refuses to print. |
| `breakout --max-stars 5000` | 15,735 candidates, **0 with any star history** | relative growth below a star ceiling. Every repo under the ceiling lacks `star_daily`, so each row prints `Gain +0` and `Growth —`: the table is honestly "most-starred repos below 5,000", not a growth ranking. |
| `cooling` | **0 repos reversed** (`cooling_for(7)` non-`None` for 0 of 492) | momentum that peaked and then turned negative. With nothing reversed, the sort falls through to the gain order and the table equals `most_gained` — again, no invented signal. |

So on this index the three rankings are exercised by **unit tests with seeded
data** (signed daily rows for `decaying`, a real peak-then-negative shape for
`cooling`, a 400-star repo out-growing a 60,000-star one for `breakout`), not by
live rows. What the live run *does* prove is the wiring: every sort reaches the
CLI `choices` list, the page's sort select, both `_trend_export_rows` copies,
and the `max_stars` param rides into the trend export URL.

`cooling` reads the per-day rows out of the same `bulk_trend_windows` read that
already loads them (the new `daily_by_id` out-param), so it costs the same one
connection per request; `test_get_trending_does_not_open_a_connection_per_repo`
and `test_leaderboards_does_not_open_a_connection_per_repo` both still pass at
their original connection counts.

The percentile column populated for every ranked row; `export --trends --sort
cooling --limit 3` emits `language_percentile` as column 10 with `100.0` for the
top mover of each language.

### The three views

| Check | Status | Rows | Time |
|---|---|---|---|
| `/views/languages` | 200 | 15 languages, top-1 per language · per window | 40.4s cold, ~27s warm |
| `/views/languages?periods=today,7d,30d,90d,365d&top=3` | 200 | 15 languages × 5 windows | 33.7s |
| `/views/languages?periods=60d` | 400 — "Unknown view period: '60d'. Valid values: today, 7d, 30d, 90d, 365d" | — | 0.04s |
| `/views/compare?window=7d&top=5` | 200 | 5 gainers (0 decliners: nothing lost stars) | 5.4s |
| `/views/compare?window=60d` | 400 — same shape, `window` | — | 0.02s |
| `/views/new` | 200 | 25 of the newest repos | 10.0s |
| `/views/new?window=7d&limit=10` | 200 | 10 | 5.7s |
| `/views/new?window=60d` | 400 — same shape, `window` | — | 0.03s |

Both refusals answer in ~0.03s because no ranking runs before validation, and
each lists the valid values rather than coercing to a default.

`github-tool languages --periods today,7d,30d --top 3` printed the same matrix
from the terminal: Python 9,682 repos indexed, TypeScript 4,446, Rust 1,281, Go
1,099, JavaScript 16; `github-tool compare --window 7d --top 5 --min-stars 0`
printed the gainers table (`stablyai/orca +10,273` first) with "No repos moved in
this direction" for the decliners; `github-tool new --window 30d --limit 5` listed
`erkamyaman/rust-anything` (created 2026-11-16, 11,533 stars) first. Tests pin
that each command's `--json` is byte-for-byte the matching `/export.json` payload.

Measured timings on the live index (SQLite read cache warm, no crawl running
during the measurement): `/views/languages` 27–40s, `/views/compare` 5.4s,
`/views/new` 10.0s, `/export.csv?view=languages` 5.1s, `/export.json?view=compare`
5.1s, `/export.md?view=new` 11.8s. `/views/languages` is the expensive one
because one ranking pass must cover every language in the index; it is the same
one-pass cost rule as `/leaderboards` (cold 18s), pivoted rather than re-derived,
and no cache was added for the same reason recorded in Phase 13.

- Suite as shipped: **391 tests pass, 0 skipped/xfailed; 90.15% coverage**, `ruff check .` clean.
- Every new test was written before the change it covers and observed failing: the engine sorts and percentiles, the `min_gain` exemption for the momentum rankings, the `max_stars` ceiling, the percentile column, all three views (page shape, 400 behaviour, export parity, empty states), and the CLI table/JSON for all three new commands.
- The percentile column is deliberately not offered on `/views/*`: those views already rank within one language or one direction, so a second rank-in-group column would repeat the row's own position.

## Phase 15 — crawler configuration and steering

All checks below ran against the live index at `C:\Users\asusj\.github-tool\github-tool.db`
(**29,667 repos**) with `GITHUB_TOOL_OFFLINE` unset for the previews and set for the
offline route checks. No crawl, count, or README request was made: the previews
compose the plan from the profile's keyword × language × variant matrix.

### The preview makes no request

```text
$ python -m github_tool crawl --profile ai --dry-run --order-by updated --pushed-after 2026-09-01 --min-stars 100 --license mit
Crawl plan for profile ai — no count, search or README request was made
Steering: min_stars=100 max_stars=None created_after=- pushed_after=2026-09-01 license=mit exclude_archived=false in_readme=false include_forks=false order_by=updated sample_pages=-
Slice cap: 60 per query
Queries: 88 composed (one per keyword x language x variant); at most 5520 if every one of them has to be split
Projected count calls: at most 728 (88 at best)
   1  topic:rag language:Python stars:>=100 pushed:>=2026-09-01 license:mit
   2  "retrieval augmented generation" language:Python stars:>=100 pushed:>=2026-09-01 license:mit
   3  topic:rag language:TypeScript stars:>=100 pushed:>=2026-09-01 license:mit
   4  "retrieval augmented generation" language:TypeScript stars:>=100 pushed:>=2026-09-01 license:mit
   … 88 rows in total, one per keyword × language × variant
```

`--offline --plan-only` prints the same header (exit 0) — previously `--plan-only`
spent live count calls and failed outright in offline mode. `--offline` *without* a
preview flag is still refused: `error: Offline mode is enabled; network access is
disabled.` (exit 1).

### Steering and the slice cap

```text
$ python -m github_tool crawl --profile ai --plan-only --max-stars 20000 --exclude-archived --slice-cap 3
Crawl plan for profile ai — no count, search or README request was made
Steering: min_stars=20 max_stars=20000 created_after=- pushed_after=- license=- exclude_archived=true in_readme=false include_forks=false order_by=stars sample_pages=-
Slice cap: 3 per query
Queries: 88 composed (one per keyword x language x variant); at most 276 if every one of them has to be split
Projected count calls: at most 728 (88 at best)
   1  topic:rag language:Python stars:20..20000 archived:false
   2  "retrieval augmented generation" language:Python stars:20..20000 archived:false
   … 88 rows in total
```

The ceiling folds into the single `stars:` clause (`stars:20..20000`), never a second
one — GitHub unions repeated qualifiers of the same kind instead of intersecting
them, so `stars:>=20 stars:<=20000` would *widen* the query.

### Refusals

```text
$ python -m github_tool crawl --profile ai --dry-run --order-by sideways
error: Unknown slice order 'sideways'; valid values: stars, updated, best-match
$ echo $?
1
```

Also refused, each with exit 1: `--min-stars 500 --max-stars 100` (a ceiling below the
floor), `--pushed-after last tuesday` (a malformed date), `--license mits` (a typo
GitHub would read as a search word), `--sample 0`, `--slice-cap 0`.

### The count-call budget

| Profile | Keywords × languages | Composed queries | Projected count calls | Budget | Per-cell allowances |
|---|---|---|---|---|---|
| `default` | 12 × 9 | 315 | 2,592 | 2,592 | 8–12 |
| `ai` | 8 × 4 | 92 (88 unique) | 728 | 768 | 19 (rag), 12 (llm), 8 (agents, vector-db, mcp), 4 (inference, embeddings, fine-tuning) |
| `systems` | 3 × 5 | 45 | 405 | 420 | 9 |
| `web` | 4 × 6 | 72 | 576 | 576 | 8 |

Before this phase every keyword × language × variant cell had its own 24-call
allowance, so the same profiles could spend 2,208 (`ai`), 7,560 (`default`),
1,080 (`systems`) and 1,728 (`web`) count requests on one run. The projection is
what `--dry-run` prints, and `test_a_run_level_count_budget_bounds_the_planning_calls`
asserts a real over-cap run spends exactly the projection.

Verified by recomputation from `count_call_caps`/`projected_count_calls`:
`default` 2,592, `ai` 728, `systems` 405, `web` 576 — so the range is **405–2,592**,
and the per-cell allowances are `rag` 19, `llm` 12, `agents`/`vector-db`/`mcp` 8,
`inference`/`embeddings`/`fine-tuning` 4 for `ai`, with every other profile's
keywords sharing the default weight of 8.

### The web form

| Check | Status | Time |
|---|---|---|
| `GET /crawl` (offline, live index) | 200, all seven steering controls present, offline banner shown | 0.18s |
| `POST /crawl` (offline) | 503, "Crawls are disabled in offline mode" | — |
| `POST /crawl` with `min_stars=500&max_stars=100` | 400 | — |
| `POST /crawl` with `pushed_after=last tuesday` | 400 | — |
| `POST /crawl` with `license=mits` / `slice_order=sideways` | 400 | — |
| `POST /crawl` with the full steering | 303, every field present in `crawl_jobs.params`, rebuilt by `from_dict`, forwarded as the same `CrawlOptions` | — |
| `GET /crawl/status/does-not-exist` | 404 | 0.01s |

- Measured timings on the live index (SQLite read cache warm, no crawl running):
  `crawl --profile ai --dry-run …` 0.57s, `crawl --profile ai --plan-only --slice-cap 3`
  0.77s, `crawl --profile systems --plan-only` 0.59s. The previews are pure planning,
  so their cost is the DB open plus the keyword map, not the network.
- Suite as shipped: **558 tests pass, 0 skipped/xfailed; 89.97% coverage**, `ruff check .` clean.
- Every new test was written before the change it covers and observed failing: the exact
  composed strings for all five new qualifiers, the fold-the-ceiling/fold-the-floor
  rule, the planner's own bounds, the forwarding through `plan_slices`/`plan_keyword`,
  the `CrawlOptions` refusals, the REST sort steering, the GraphQL path ignoring the
  order, the resume keeping its steering, the budget, the profile defaults, and the CLI
  and web surfaces.
- Two deliberate gaps: the GraphQL path has no `sort` field, so a slice order is a
  REST-only knob (documented and pinned by identical-call assertions), and `NOT …`
  exclusions were not built, because GitHub's `NOT` covers free-text terms only and a
  repeated clause unions rather than excludes.
- No live crawl was run for this phase. The bound that matters is the count budget,
  and it is verified offline against an over-cap fake client; a steering-shaped live
  run would cost ~728 count requests against the 30/min search limit and add nothing
  the offline checks do not already prove.

## Phase 9 — search parity and activity signal

- Web search now exposes the same "Match README text" option as the CLI/crawl `--in-readme` flag; the qualifier is added to API-source queries and preserved in sort/export links.
- Trend ranking accepts `--active-within N` / `active_within=N`, filtering repos whose `pushed_at` is older than N days. It is a cheap activity proxy and is applied to the table and all three export formats.
- Seventh review pass: README-text matching is now applied consistently to the local search page and CSV/JSON exports, and to saved searches; non-finite `--max-fork-ratio` values are rejected instead of silently emptying results.

## Phase 10 — fork search scope

GitHub excludes forks from repository search unless `fork:true` is added (confirmed against the current GitHub search docs). The pre-existing "Include forks" option only post-filtered results, so it could never surface forks from the API. `--include-forks` on `search`/`crawl` and the web checkbox now add `fork:true` to every generated API query, including planner slices.

## Phase 11 — auto-saved searches and web crawl trigger

- Schema version 2 adds `search_history` and `crawl_jobs`. Named `saved_searches` stay unique and user-controlled; automatic history is separate so replays cannot clobber a manual save. `normalize_search_params()` allowlists and trims the query, keyword, window, source, language(s), sort, limit, min stars, license, archived/fork/README flags, and README query.
- Both `/search` and CLI `search` append a replayable entry for every executed search, including failed API searches recorded with zero results; writes are best-effort so a history failure never hides results. CLI local searches store the effective FTS text as `q` and omit the unused language filter; explicit API queries store the effective window qualifier because web replay skips that qualifier when `q` is present. `/saved` renders the last 20 entries with replay and clear-history actions.
- `POST /crawl` starts a bounded background job (max 5 slices, 3 pages per slice, allowlisted profiles/discovery, no host/proxy/token inputs). Offline requests return 503, invalid options 400, and a second concurrent request 409. `/crawl` auto-refreshes while a job is active and `/crawl/status/{job_id}` exposes phase, run, slice counts, summary, and error.
- The worker calls the same `Crawler.run()` as the CLI and writes through the app's `Database` path, so `Crawler._store_repo()` upsert(s) each discovered repo immediately (deduped by numeric GitHub ID). `CrawlSummary` now reports inserted, updated, and README counts. The crawler reports its run id to the job as soon as the run is created, the worker heartbeats every 60 seconds, and setup/dispatch failures are persisted as job errors. Stale jobs are reaped at startup and claim time so a killed worker cannot permanently block the single-flight slot.
- Verified offline with `TestClient`: history auto-save/replay/clear, offline and busy rejections, job status flow, and a fake worker that writes a repo through the app database before the job completes.
- A live bounded crawl was also driven through `POST /crawl` against a temporary DB using a one-keyword/one-language smoke profile: HTTP 303 to a job, then status `paused` (expected because only 1 of 2 planned slices was allowed), `pages_fetched=1`, `repos_seen=62`, `repos_inserted=62`, `error=null`, and 62 repos plus one keyword link present in SQLite. The token was read from `gh auth token` inside that process and never printed. The same crawler path was validated at full scale earlier by run `bfa59f1029f54b479728ee9db6c625ef` (`ai` profile, 173/173 slices, 9,538 repos inserted, 9,574 READMEs fetched); no second DB writer was introduced.
- Suite: **348 tests pass, 0 skipped/xfailed; 89.54% coverage**.

## Remaining operator actions

1. Create a fine-grained, public read-only token (Contents + Metadata read) instead of the broad `gh` scopes used for validation.
2. Treat OSS Insight and Trending as optional hints; both can be unavailable or empty.
3. If you need independent semantic confidence in Phase 6, hand-review a sample of extracted commands beyond the recorded agent review and source-line check (the LLM pass is implemented and tested with mocks, but no LLM key was configured for this run). The reproducible review aid is `python scripts/audit_extraction.py --db <db> --limit 50`.

## Phase 16 — Hugging Face (run 2026-11-30, live then offline)

Live checks against the Hub (anonymous, Settings(offline=False)), then offline
renders over the DB those checks wrote.

| Step | Result |
|---|---|
| GET /api/models?sort=likes&direction=-1&limit=10 | 10 models, 1.8s including datasets and spaces |
| GET /api/datasets?sort=likes&direction=-1&limit=10 | 10 datasets |
| GET /api/spaces?sort=likes&direction=-1&limit=10 | 10 Spaces, each with likes and sdk and **no downloads** |
| GET /api/models/{id}?expand[]=likes&expand[]=downloads&expand[]=trendingScore | 200, all three counters (the only way to read 	rendingScore — it is absent from a sort=likes listing) |
| hf-snapshot over the 30 fetched repos | {"requested": 30, "fetched": 30, "stored": 90, "errors": 0} |
| hf_daily rows per counter | likes 15, downloads 10 (models+datasets only), 	rending_score 15 |
| hf_daily rows for a space | likes + 	rending_score only — never a fabricated downloads |

Three defects were found by this live pass and fixed before the round was
proposed:

1. 
epo_detail sent expand[]=downloads for every kind, so **every Space
   snapshot failed** with HTTP 400 naming the options the Hub accepts. The
   expand list is now built per kind.
2. The per-kind counter set excluded 	rending_score for Spaces. Verified live
   that Spaces do report it, so the set is now ("likes", "trending_score").
3. A Space's absent download count was being written as a downloads series of
   0, which is a counter that never moves. HFCounters.downloads is now
   optional and the daily series omits it.

Offline renders over that DB (cold), all 200:

| Page | Bytes | Time |
|---|---|---|
| /hf | 5,713 | 1.4s |
| /hf/trends | 8,458 | 1.9s |
| /hf/trends?kind=model&rates=1&window=7d | 9,202 | 1.6s |
| /hf/trends?complete=1&window=90d | 8,510 | 1.5s |
| /hf/boards | 6,927 | 1.6s |
| /hf/boards?periods=7d,30d | 7,081 | 1.7s |
| /hf/repo/deepseek-ai/DeepSeek-R1 | 10,213 | 1.5s |

Refusals, all with the valid-values list: /hf/trends?window=60d,
/hf/trends?counter=bogus, /hf/trends?sort=sideways,
/hf/boards?categories=bogus, /hf/repo/nope/nope (404), and each of the
matching /export.*?hf=1... URLs (400 with the identical sentence its page
returns).

Rates and honesty: with 45 stored days, the 1/7/30-day windows are complete and
the 90-day one is not — so /hf/repo/{id} marks exactly the 365-day cell
partial and /hf/trends?window=90d&complete=1 honestly renders empty rather
than projecting a gain from a series that stops.

## Phase 17 — keyword hub: top keywords by window, free-text search (run 2026-12-01, offline)

Offline `TestClient` renders and CLI runs over a **copy** of the live index (the
original `~/.github-tool/github-tool.db` was only ever read to make the copy;
no network call was made). Index as measured: **29,667 repos**, **10 crawled
keyword labels** — `llm` 11,588, `agents` 11,147, `mcp` 9,826, `rag` 2,299,
`finetuning` 1,905, `embeddings` 737, `vector-db` 620, `inference` 540, `db` 15,
`api` 8 — and **163,816 `star_daily` rows**. Two of the twelve predefined
keywords (`devtools`, `self-hosted`) have never been crawled, so they rank with
honest zeros rather than vanishing. The candidate pool under the page's default
filters (`min_stars=50`) is 16,568 repos, every one carrying a label.

### What the two tables actually show

`github-tool keyword-rankings --periods 7d,30d --top 5`, verbatim numbers:

| Period | 1 | 2 | 3 | 4 | 5 |
|---|---|---|---|---|---|
| Last 7 days | Agents 6,332 / **+84,165** (`stablyai/orca` +8,399) | LLM 6,790 / +65,112 (`BaaRai/ARTEX` +6,103) | MCP 5,293 / +56,830 | RAG 1,323 / +13,943 | Embeddings 405 / +1,761 |
| Last 30 days | Agents 6,332 / **+544,692** | LLM 6,790 / +435,945 | MCP 5,293 / +384,473 | RAG 1,323 / +95,934 | Inference 325 / +7,319 |

The rest of the 30-day table: Vector DB 347 / +6,624 · Fine-tuning 1,030 /
+6,288 · DB 15 / +1,618 · API 7 / +577. `avg/repo` runs 4.3–86.0 and `new`
counts 0–204; the `complete` column is 207/6332, 246/6790, 148/5293 — i.e.
**the star history covers the 7 days for 207 of the 6,332 repos the agents
group holds**, which is what the column is for. The page marks that case with a
tooltip instead of quietly averaging a window most of the group never had.

### Cost rule and timings

A counting `Database` subclass plus a SQL spy confirmed, per request:
**1 candidate query, 1 `bulk_trend_windows`, 1 `keyword_membership()`** on
`/keywords` and on each of `/export.csv`, `/export.md`, `/export.json` — the
same counts `/leaderboards?categories=keywords` makes, and zero per-keyword
`get_trending` calls. Warm timings (best of 3, cache hot):

| Surface | Time | Result |
|---|---|---|
| `/keywords` | **2.65s** (3.34 / 2.72 / 2.65) | 200, 18,730 bytes |
| `/export.json?view=keywords` | 2.70s | 200, 20 rows |
| `/leaderboards?categories=keywords` | 3.07s | 200, for comparison |
| `keyword-rankings --json` | 5.23s cold | 20 rows, byte-identical to the export |

The **cold** first touch of a freshly made 1.1 GB copy took 93.45s / 36.10s /
28.91s for the same three surfaces — that is disk I/O on a copy the OS had never
read, not the page's cost; the boards page was cold-slow in the same ratio.
No cache was added, for the reason recorded in Phase 13.

### Refusals and the honest-number behaviour

- `/keywords?periods=60d` → **400** "Unknown view period: '60d'. Valid values:
  today, 7d, 30d, 90d, 365d" in ~0.03s — no ranking runs before validation, and
  the export refuses with the same sentence through `InvalidExportParam`.
- `keyword-rankings --periods 60d` → exit 1 with the same list;
  `--periods 60` (a bare day count `_window_days` accepts and no ranking window
  supports) → exit 1 from the CLI's own loop, so the sentence is the CLI's
  rather than the engine's tuple.
- `top` and `min_gain` are clamped, not refused, on every page that uses
  `_int_param` — including this one. That is the app-wide rule; it is recorded
  here because `top` is printed on the page and `min_gain` rides into the export
  URLs, so a hand-edited URL changes the ranking and the label together rather
  than silently.
- A label the index holds that is not one of the twelve predefined keywords
  (the discovery `hint` label) ranks on `/keywords` and in its exports, and
  links nowhere: there is no keyword filter for it to link to. It is not
  hidden and it is not invented either.
- The free-text bar hands a typed term to `/search?q=…&source=local` (full text
  over names, descriptions and READMEs) or to `/links?q=…`, which searches the
  exact phrase. A term that resolves to a predefined keyword keeps its
  topic-tested queries, so typing "Vector DB" reaches `topic:vector-database`
  rather than the bare words.

- Suite as shipped: **598 tests pass, 0 skipped/xfailed; 90.29% coverage**, `ruff check .` clean.

## Live index refresh (2026-12-01 → 2026-12-02)

The full `ai` profile was re-crawled against the live `~/.github-tool/github-tool.db`
as run `3fce1bcc6aa244148efda9d9d372650c` — 173/173 slices, status
`completed`, started 2026-12-01T14:57:18Z, finished 2026-12-02T00:36:27Z
(≈9h39m across three sessions). The final leg alone saw 3,186 repos,
inserted 11, updated 3,175, fetched 69 READMEs, and got 304 Not Modified for
3,111 (the ETag cache doing its job). Index after: **29,884 repos** (+217),
`llm` 11,664 · `agents` 11,252 · `mcp` 9,920 · `rag` 2,311 · `finetuning` 1,918 ·
`embeddings` 738 · `vector-db` 621 · `inference` 542.

The refresh survived two transient network failures, which is itself evidence:
the first (pre-fix) aborted the run mid-slice with a raw
`RemoteProtocolError`; the fix in `github.py` (`da2907c`) now retries
`httpx.TransportError` with the same bounded backoff a 5xx gets, and the second
failure — a DNS blip — surfaced as a clean `GitHub request failed after 4
attempts: getaddrinfo failed` with the run still resumable. The third resume
finished the profile without incident. Two regression tests cover the
retry-then-succeed and bounded-then-raise paths (`tests/test_client.py`).

`keyword-rankings --periods 7d --top 5` on the refreshed index: Agents 6,380
repos / +64,740 · LLM 6,827 / +50,183 · MCP 5,335 / +44,259 · RAG 1,333 /
+10,865 · Embeddings 405 / +1,371, best mover `stablyai/orca`. `star_daily`
row count is unchanged at 163,816 — a crawl upserts repos and keyword
membership, not star history; windows keep coming from snapshots/backfill.
## Phase 19 — repo watchlist with star-change digests (run 2026-12-06, offline)

Watchlist tables and state were validated offline against a seeded temporary
SQLite database (500 repos, 30 days of `star_daily` rows each, snapshots on
every other repo) through the real CLI (`python -m github_tool … --offline`)
and the real app served to FastAPI's `TestClient`. All times below are
wall-clock on the development machine and include Python start-up for the CLI
rows:

| Check | Result | Time |
|---|---|---|
| `watch add <indexed repo>` | `Watching acme/repo0.`; second add reports "Already watching; note updated" | ~630 ms |
| `watch add` an unindexed name | exit 1, "not in the local index" — never a silent watch | ~630 ms |
| `watch list` (20 watched) | table of names, stars, notes, watched-since | ~605 ms |
| `watch digest` (20 watched) | one row per repo, +1d/+7d/+30d and a complete/stale Data column | ~610 ms |
| `watch digest --json` (20 watched) | 20 rows, keys exactly the export columns | ~2.5 s |
| `watch digest --reset` | re-baselines: full 1/7/30-day windows this run, baseline=today after | ~1.3 s |
| `/watchlist` page (500-repo index, 20 watched) | HTTP 200, gains + state line + Run digest/Reset buttons | ~180 ms |
| `/export.csv?view=watchlist` | HTTP 200, 12 columns matching `WATCHLIST_COLUMNS` | ~23 ms |
| `/export.md?view=watchlist` | HTTP 200, "Watchlist digest" title | ~22 ms |
| `/export.json?view=watchlist` | HTTP 200, rows byte-identical to `watch digest --json` (pinned by test) | ~23 ms |

Behaviour checks, each with a regression test in the suite:

- Consecutive digests report only new gains: after a digest, the stored
  baseline makes the next one clamp every window at that date (+15 in the
  7-day column where the full window showed +35), and a same-day re-digest
  reports an honest, complete +0 rather than a stale flag.
- A repo whose star history lags is flagged `stale` with the observed change
  across the days stored; it is never shown as a complete zero. A snapshot
  that brackets a window within two days counts as complete, matching
  `db.snapshot_gain`'s rule.
- `watch digest --json` and `/export.json?view=watchlist` emit the same rows
  in the same order (`tests/test_cli.py::test_watch_digest_json_matches_the_web_export`,
  the Phase 17 parity pattern). The export never mutates the baseline; the
  CLI digest advances it after printing.
- Watch/unwatch round-trips from the repo detail page, Trends rows and Search
  rows, each bouncing back to where the click came from; the watch row dies
  with its repo (FK cascade).
- An unparseable `?baseline=` on the page or its exports 400s with the valid
  format, never a silently different digest.

Suite after Phase 19: **620 tests pass, 0 skipped/xfailed**; `ruff format .`
and `ruff check .` clean; `python -m mypy` clean (config/models/trends/db).

## Phase 20 — RSS/Atom feeds for trends (run 2026-12-06, offline)

The feed was validated offline against a seeded temporary SQLite database
(500 repos, 30 days of `star_daily` rows each, snapshots on every other repo)
through the real app served to FastAPI's `TestClient`, and the CLI
`--feed-url` path through the real `python -m github_tool` entry point. All
times below are wall-clock on the development machine and include Python
start-up for the CLI rows:

| Check | Result | Time |
|---|---|---|
| `GET /feeds/trends.xml?window=7d` (500-repo index) | HTTP 200, `application/atom+xml`, parses with `xml.etree`, `<link rel="self">` echoes the query | ~213 ms |
| `GET /feeds/trends.xml?window=30d&keyword=rag&language=Python` | HTTP 200, filters applied, self link carries all of them | ~105 ms |
| `/trends?window=7d` (same index, for comparison) | HTTP 200, HTML page with the Feed button | ~155 ms |
| `trends --feed-url --window 7d --sort hot_new --keyword rag … --offline` | prints `/feeds/trends.xml?window=7d&sort=hot_new&min_stars=10&keyword=rag&limit=25`, exit 0; the database file is never created — pure URL construction | ~500 ms |

Behaviour checks, each with a regression test in the suite:

- Well-formed XML: `xml.etree.ElementTree.fromstring` parses it, the root is
  `{http://www.w3.org/2005/Atom}feed`, and the content type is
  `application/atom+xml`.
- Stable IDs: entry IDs are `urn:github-tool:trends:{window}:{repo HTML URL}`
  and two identical renders are byte-identical — `updated` comes from the
  snapshot data (the `latest_snapshot_by_id` out-param of the one bulk read
  the ranking already makes), never from render time.
- The ordering follows the window: a seeded 1d-only mover leads the `today`
  feed while a larger older mover leads the `30d` feed.
- Offline mode: with `GITHUB_TOOL_OFFLINE` / `settings.offline` on and an
  exploding client wired in, the feed still serves from the local index.
- Refusal parity: an unknown `window`, `sort`, or `keyword` on the feed
  returns the same 400 body the page returns for the same value — never a
  silently coerced ranking. This is stricter than the export paths, which
  drop unrecognised values because the page only ever links valid ones.
- Autodiscovery: `/trends` and the home page carry
  `<link rel="alternate" type="application/atom+xml">` reflecting the current
  filters, and `/trends` shows a visible "Feed" button next to the export
  buttons. The CLI's `--feed-url` output is byte-equal to the page's link
  because both go through the same `feeds.TrendFilters`.

Suite after Phase 20: **629 tests pass, 0 skipped/xfailed**; `ruff format .`
and `ruff check .` clean; `python -m mypy` clean (config/models/trends/db).

## Phase 21 — review rounds and final state

Two independent reviewer rounds over the Phase 18–20 diff: round 1 found 10 issues (3 blocking), all fixed with regression tests; round 2 verified nine fixes, found one remaining blocker (the backslash open-redirect bypass in `_safe_back`) and four recommendations, all fixed. Suite after round 2: **638 tests pass, 0 skipped/xfailed**; `ruff format .` and `ruff check .` clean; `python -m mypy` clean; full details in `docs/review-fixes.md`.

## Phase 22 — view cache, prewarm, ETags

Before/after measured against the live 36k-repo index in offline mode
(`scripts/benchmark_views.py`; full tables in `docs/performance.md`):
before, every click recomputed the trend engine (6.7–15.5 s per view);
after, a warm repeat click renders in **45–77 ms** and a repeat request with
a warm ETag is answered `304` with no body. A completed crawl with unchanged
data keeps its cache hits (fingerprint-precise invalidation); any real data
write (crawl, hf-snapshot, CLI insert) recomputes on the next click, and the
crawler clears the table explicitly on completion. Suite after Phase 22:
**654 tests pass, 0 skipped/xfailed**; `ruff format .`/`ruff check .` clean;
`python -m mypy` clean.

## Phase 23 — rising-applications trend charts (2026-12-05)

- Suite: **709 passed, 0 skipped/xfailed** (~4 min); ruff format/check clean;
  mypy clean over six source files (`hf_rankings.py` newly covered).
- Engine verified against seeded histories: bracket-first window readings
  (weekly-cadence brackets rank complete), per-category caps in one pass,
  partial rows demoted, honest empty windows with machine-readable
  `available_days`/`covered_days`.
- Live page reviewed in a browser at 1280/728/360 px across 12-day, 1-day,
  and 0-day seeded databases (UI reviewer round): filters round-trip and are
  shareable via URL, cached repeat requests ~200 ms, empty/degraded states
  graceful, no-JS fallback complete.
- `hf_daily_days` EXPLAIN QUERY PLAN after the new index: index-only scan on
  `idx_hf_daily_counter_day`, no temp B-tree.
- History accumulation: `hf-daily` is idempotent (upsert), quiet on success,
  loud on stderr on failure; scheduled daily runs fill the chart windows
  (7d usable after ~8 days, 30d after ~32, and so on).
