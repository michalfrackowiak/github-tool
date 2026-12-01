# Reviewer findings and fixes

Seven independent reviewer passes were run near the end of the build, followed by an eighth self-review pass (the reviewer subagents hit their usage limit, so the maintainer reviewed directly). All findings below were addressed; each has a regression test in `tests/test_regressions.py` (or the relevant module test) unless the existing suite already covered it.

## Crawler / planner / trends / extraction

| Finding | Fix |
|---|---|
| Crawler wrote `readme_hash` before extraction, so the first extraction was skipped forever | `extract_for_repo` now requires both a matching hash **and** a non-null `extracted_at` |
| Profile planning could issue hundreds of thousands of `count_search` calls | Shared count memo; per-variant count budget (24) with explicit overflow slices when exhausted |
| Resume wedged when the last page was checkpointed but the slice was not finalized | `_run_rest_slice`/`_run_graphql_slice` finalize stale `running` slices at the page limit |
| >1,000-result slices were silently truncated | `estimated_count`/`overflow` persisted on `crawl_slices`; truncated slices marked `partial`, which is terminal for pending-slice queries |
| GraphQL resume restarted at page 1 | `graphql_cursor` persisted and restored; checkpoint stores the next cursor |
| A renamed repo could collide on `full_name` and abort a crawl | Conflicting name is retired with a `#<id>` suffix before the current owner is upserted |
| Stale snapshot baselines produced bogus short-window gains | Snapshot baselines and latest values must be within 2 days of the window endpoints |
| Partial daily history was reported as a complete window | Coverage checked against window start; partial data still displays its observed gain but is not used for relative growth/acceleration |
| `fastest_growth` / `new_rising` always ranked by 7-day values | `TrendRow.relative_growth_for(window)` added; both sorts now honor the requested window |
| `get_trending` opened ~10 SQLite connections per repo | `Database.trend_windows()` computes all five windows in one connection |
| `stars:0..9` bucket omitted its qualifier | `compose_query()` emits a bounded qualifier whenever `hi is not None` |

## Core / client / DB / web / security

| Finding | Fix |
|---|---|
| Global `--db` / `--offline` before a subcommand were overwritten | Subparser copies use `argparse.SUPPRESS` |
| CSV formula injection from GitHub-controlled cells | Cells starting `= + - @` (or control chars) are prefixed with `'` |
| Unvalidated `limit` / `min_stars` query params raised 500 | `_int_param()` clamps and falls back to defaults |
| Trends/search exports dropped displayed filters | Both export branches and the search export link now carry all filters |
| GitHub Actions schedule never restored its database | `actions/cache` restores `data/` and the WAL is checkpointed by shutdown |
| `Retry-After` HTTP-dates crashed; reset waits were truncated | `_retry_after_seconds()` parses delta-seconds and HTTP dates; long resets fail fast with a clear message |
| `Database(":memory:")` lost its schema between connections | A single in-memory connection is reused |
| No migration path for added columns | Additive `PRAGMA table_info` migrations for `repos` and `crawl_slices` |
| Saved-search Trends link encoded a Python list repr | `_qs()` expands lists into repeated query params |
| Sparkline ignored snapshots; stale READMEs were never revalidated | Snapshot fallback in `star_series`; README conditional GET on every repo-page visit |
| `?source=x` reached the client in offline mode and raised 500 | Unknown source values normalize to `api`, which offline mode maps to `local` |
| `Settings.__repr__` exposed the token | Token and LLM key fields use `repr=False` |
| Saved searches with `/` in the name could not be deleted | Delete is a POST form with a hidden `name` field |
| `search --limit 0` left a result variable unbound | Clean error and non-zero exit |
| Search page had no min-stars / license / archived / forks filters | Filters added to both search and trends, exports, and saved searches |

## Semantic extraction review (post-reviewer pass)

| Finding | Fix |
|---|---|
| 6 extracted commands were templates (`<plugin_name>`, `{version}`, `<...>`) | `_PLACEHOLDER_RE` extended; templates are skipped and a forced re-extraction cleaned the live DB |
| 4 extracted commands stopped at a trailing `\`, producing unusable fragments like `docker run \` | `_extract_commands` joins backslash continuations and reports the starting line; live commands for `kotaemon`, `DeepTutor`, and `crawl4ai` are now complete |
| OSS Insight hints were always empty because its ranking is unavailable | Added a GitHub Trending HTML collector (`--source trending|oss|all`); live run stored 15 Python repos |
| Manifest hints were implemented but never wired into the CLI or repo page | `extract --manifests` fetches requirements/pyproject/Dockerfile hints; they are persisted and rendered; live-checked on `Graphify-Labs/graphify` |
| Generated cron/systemd snippets embedded Windows `C:\...` paths, unusable on their POSIX target hosts | `render_schedule()` emits POSIX paths via `as_posix()`; snippets now explain `--root`/`--python` overrides and tests assert no backslashes |

## Third reviewer pass (spec + runtime correctness)

| Finding | Fix |
|---|---|
| `.env.example` told users to copy to a `.env` file that the app never loads | Header now states it is a template to export in the shell; token guidance points to fine-grained read-only PATs |
| Manifest fetching only checked exact `requirements.txt`, narrower than documented `requirements*.txt` | CLI enumerates the repo root and fetches every `requirements*.txt` plus `pyproject.toml`/`Dockerfile` (max 12); `GitHubClient.repo_root_files()` added |
| Manifest hints were skipped entirely for already-extracted repos, yet the fetches still cost API calls | `extract_for_repo` persists manifest hints before the unchanged-README early return |
| Switching REST↔GraphQL on resume reused incompatible pagination state, silently losing pages | Resume detects the mode switch and restarts those slices from page 1 with a warning |
| `discover_hints()` could raise from an unguarded `repo_stats()` loop despite its never-break contract | Batch loop wrapped so source discovery degrades gracefully to partial/empty hints |
| Planner consumed the last count-budget call then mislabelled a valid under-cap slice as overflow | `emit()` accepts the already-fetched count; exhaustion is only checked when a new count is needed |
| Planner `max_slices` cut ranges with no indication of omission | One explicitly flagged `truncated` overflow slice now stands in for the dropped ranges |
| Web trend exports (`/export.csv`, `/export.md`) returned 500 on an invalid `sort` | Sort is validated against `SORTS` and clamped like other numeric params |
| A resumed/finished crawl kept the stale `error` from an earlier failed run | Completion updates now clear `error` to `None` |
| `docs/keyword-tests.json` retained a stale RAG phrase variant no longer in `keywords.py` | Stale entry removed so evidence matches the current keyword map |

## Fourth reviewer pass (templates, data flow, generated data, CLI docs)

| Finding | Fix |
|---|---|
| Trends view/export showed gain for the selected window next to fixed 7-day relative growth and 7/30-day acceleration, so the displayed values could disagree with the `fastest_growth`/`accelerating` sort order | `TrendRow.relative_growth_for()` and new `acceleration_for()` are window-aware; template, CLI table, and both CSV/JSON export paths use them; `accelerating` sort uses the window-aware helper |
| Local web search listed repos by language/free text (no keyword filter), but the generated export link carried `keyword=`, silently dropping visible rows | `filter_params` only includes `keyword` for API-source searches; local exports now keep every displayed row |
| `keywords` command was implemented but absent from the README CLI table; many flags registered without `help=` | Added the `keywords` row (incl. `--json`) and help text for every CLI flag; regression tests assert all options are documented and README lists the command |

No findings in the fourth pass for undefined template variables/unregistered filters/XSS, stage-to-stage field or date mismatches, or generated-data drift (`docs/keyword-map.json` and `docs/keyword-tests.json` both match `keywords.py` exactly).

## Scale verification (post-reviewer)

| Finding | Fix |
|---|---|
| `get_trending()` opened one SQLite connection per candidate repo (~42 ms each on Windows), so a 10k-repo index would make the trends page take minutes | `Database.bulk_trend_windows()` fetches all candidates' daily/snapshots rows in one connection (batched by 500); `compute_trend_row()` accepts precomputed windows; shared `_windows_from_rows()` keeps the math identical. 300-repo ranking went from 9.49 s to 0.23 s, with bulk results verified equal to per-repo results |

## Source-spec cross-check (post-reviewer)

| Finding | Fix |
|---|---|
| `hints --period past_24h` sent an invalid OSS Insight period (live API returns HTTP 400); the link builder used the correct `past_24_hours`. The 24-hour OSS source silently failed for every call. | CLI choices and the Trending period mapping now use `past_24_hours`; a cross-module test asserts the CLI period set matches `links.OSS_INSIGHT_PERIODS`, all of which were live-checked (200 with the documented `data_quality.status = "unavailable"` payload) |

## Fifth reviewer pass (focused on the latest changes)

| Finding | Fix |
|---|---|
| Window-aware `relative_growth_for()` / `acceleration_for()` derived numbers from partial history: a repo with 7 of 30 days covered displayed a "30-day" growth/acceleration and could outrank complete rows in `fastest_growth`/`accelerating` sorts | `TrendRow` now carries `has_data` from `compute_trend_row()`; both helpers return `None` unless the selected window (and, for acceleration, its baseline window) is complete. CLI/web exports and the template already render `None` as blank/`—`. Regression tests reproduce the partial-history case and assert complete rows outrank incomplete rows in the `accelerating` and `fastest_growth` sorts |

No findings in the fifth pass for the bulk DB path (verified against 300 randomized datasets and 505 repos across the 500-id batch boundary), the OSS period fix, CLI help text, local-search export parity, Jinja2 method calls, or the `truncated` slice field.

## Sixth reviewer pass (final full-state review)

| Finding | Fix |
|---|---|
| Local web search by language ignored the "Include archived" / "Include forks" checkboxes: `Database.list_repos` defaults both to false, so those rows could never appear even with `archived=1` / `forks=1` | `list_repos()` now receives both flags from the parsed query parameters; a regression test confirms the rows appear only when requested |

No other material defects in the final state; the reviewer explicitly cleared the remaining modules.

## Seventh reviewer pass (Phase 8/9 changes)

| Finding | Fix |
|---|---|
| Web search's "Match README text" checkbox changed the API query but was dropped by the CSV/JSON export links, so exports included repos the page did not show | `_export_rows()` now applies the same README-only local filter (`_readme_matches`) and the local search page applies it too, so page, CSV, and JSON agree for both API and local sources; a dedicated `readme_q` parameter carries the exact keyword into local-source export links (local links intentionally omit `keyword`) |
| Saved searches silently dropped `in_readme`: the save form had no hidden input and `save_search()` had no `Form` parameter, so revisiting a saved search lost the qualifier | Added the hidden input and a `in_readme: str = Form("")` parameter; the flag is persisted in `params` and appears in the saved link |
| CLI `--max-fork-ratio nan` passed validation (`nan < 0` is false) and silently emptied results, while the web parser mapped `nan` to `None` and ignored it | `get_trending()` now rejects any non-finite ratio with a clear error; CLI and web behave consistently |

The reviewer explicitly cleared `planner.py` slice propagation, `crawler.py` propagation/resume, `trends.py` `pushed_at` cutoff and UTC parsing, `/export.json` serialization, and the new test coverage.

## Eighth pass (maintainer self-review, Phase 10 follow-up)

| Finding | Fix |
|---|---|
| `plan_keyword()` was the one planner entry point that did not accept or forward `in_readme`/`include_forks`, so any caller using it (it is part of the module's public surface and is unit-tested) silently dropped the `in:readme` / `fork:true` qualifiers that `plan_slices()`, `compose_query()`, and `Crawler.plan_profile()` all propagate | `plan_keyword()` now takes `in_readme`/`include_forks` and forwards them to every generated slice; a regression test asserts both qualifiers appear in all slices |

Cross-module re-check confirmed the CLI, web, crawler, and planner agree on `in_readme`, `include_forks`, `fork:true`, and `in:readme`; templates have no `|safe`/autoescape-off and the sparkline escapes its label; `Settings` redacts the token and LLM key; CSV export neutralizes formula injection. No other material defects found; suite is 242 tests, 0 skipped/xfailed.

## PR #1 review round (Phase 11)

The PR review recorded zero hard standards violations and these spec/judgement findings, all resolved:

| Finding | Fix |
|---|---|
| `POST /crawl` allowed every registered profile (`default` = all keywords × 9 languages), so no curation happened | `WEB_CRAWL_ALLOWED_PROFILES` is now a curated `{"ai", "systems", "web"}` subset in `web/crawl.py`; `default` is rejected with 400 and the UI dropdown shows only curated profiles |
| Job `phase` was stuck at `crawling` because the heartbeat rewrote the same value | `Crawler.run()` now emits `on_progress("planning" → "crawling" → "finalizing")`; heartbeat preserves the current phase for liveness only, and completion sets `done` |
| `CrawlSummary.status` was remapped inline in the worker (duplicated status semantics) | `crawl_job_status()` in `web/crawl.py` is the single owner; regression test covers all known and unknown statuses |
| Crawl options travelled as an untyped `dict[str, Any]` through form, job, runner, and worker | `CrawlRequest` is a frozen dataclass with validated bounds, `from_form()`/`from_dict()`/`as_dict()` conversion, and a regression test for clamping/round-trip |
| Failed API searches skipped history, conflicting with "every executed search is saved" | Web and CLI now record failed searches with `result_count=0` through shared `search_history.record_best_effort()`; tests assert the entry is created and search errors still surface |
| Replay regression test only inspected the `/saved` link, never followed it | Test now extracts and GETs the replay URL, asserting the original repo renders; add regression tests for curated profiles and phase advancement |

This round also extracted crawl orchestration from `web/app.py` into `web/crawl.py` (Divergent Change), removing ~120 lines of worker code from the routes module. Suite is 242 tests, 0 skipped/xfailed, 87% coverage.

## Phase 15 review round (crawler steering)

Pre-merge review of `feat/crawler-steering`. The branch's core design held up — one query-builder (`planner.compose_query`), every option forwarded by both `plan_slices` and `plan_keyword`, the run-level count budget actually *enforced* through per-keyword caps rather than merely projected, a `DryRunClient` that raises on any attribute access, and a full `CrawlRequest` round-trip. Two defects were found and fixed in-branch:

| Finding | Fix |
|---|---|
| `--order-by best-match` sent `sort=&order=` as empty values instead of omitting the parameters. GitHub tolerates it (verified live: same 200 and same default ranking as omitting them), so it was only latent — but it leaned on undocumented tolerance and left the ETag cache key (`sort=None`) inconsistent with the request URL. | `search_repositories` now omits `sort`/`order` entirely when the caller has no preference; regression test asserts the parameter is absent and that `sort=stars&order=desc` still rides along. |
| `LICENSE_KEYS` listed 41 license keys, but **7 of them are rejected by GitHub's own `license:` search qualifier with HTTP 422** — `apache-1.1`, `cdla-permissive-2.0`, `cdla-sharing-1.0`, `mpl-1.1`, `noassertion`, `python-2.0`, `zpl-2.1` (confirmed by probing all 41 keys live on 2026-11-30). The allowlist's comment also claimed an unknown key "silently becomes a search word", which is false for those. An over-permissive allowlist only moved the failure from the local flag check to the first planning request. | The 7 rejected keys are removed, the comment records what was verified and that the remaining 34 are the values the search qualifier accepts, and a regression test pins the rejected set out of the allowlist. |

Also verified and left as correct, with tests added to pin it: a star segment whose own range fits under the `max_stars` ceiling keeps that range (`stars:1000..4999` stays, never widened to `stars:1000..20000`), a segment whose floor is above the ceiling is not planned at all, and a ceiling larger than a segment bounds that segment rather than truncating it (`stars:100000..1000000`).

Two claims were checked and are deliberately **not** changed: GitHub's `NOT` operator covers free-text terms only and repeating a qualifier *unions* rather than excludes, so no `NOT` exclusions were added; and GraphQL's search mutation has no sort field, so `--order-by` is ignored there with a documented reason and a test proving identical calls rather than a silently different ordering.

## Phase 14 review round (rankings and views)

Pre-merge review of `feat/rankings-round-1`, including mutation testing (edit → run → restore) that confirmed each new test genuinely fails without its logic. Findings, all resolved in the same branch:

| Finding | Fix |
|---|---|
| The `decaying` comparator ranked every non-negative row, so `/trends?sort=decaying` listed repos with `+1` under a heading that says "Most lost" while `/views/compare` reported "no decliners" in the same request | The branch now restricts `decaying` to rows with a negative window gain, so both surfaces agree; regression test seeds a `+40`, a `0`, and a `-30` repo and asserts only the last appears on the page and the export |
| `github-tool languages --periods 7d,7d` crashed with an uncaught `IndexError` because the table re-split the raw `--periods` string instead of the engine's deduplicated list, giving two header columns and one body column | Table columns now derive from the same validated `periods` list; regression test pins `7d,7d` and `7d,,30d` (exit 0) plus `bogus` (exit 1) |
| The three Phase 14 view exports coerced an unknown window (`WINDOW_DAYS.get(key, 7)`), so `/views/compare?window=60d` was a 400 but its export button silently returned the 7-day ranking | A new `InvalidExportParam` exception plus handler makes all three view exports parse with the same strict helpers as their pages; regression test asserts 400 on both sides for each view |
| `views.README` sentence claimed every unknown window/period/sort is a 400, which was false for the two long-standing export paths | README now scopes the claim to Phase 14 pages *and* their exports, and states the older trend/board export paths' documented "return a valid ranking" behaviour explicitly |
| `docs/live-validation.md` and `roadmap.md` claimed live verification for `cooling` and `breakout` that does not exist: on this index no repo reversed momentum in the window, and no repo below a 5,000-star ceiling has any star history | Both docs now record what the live run actually showed (0 rows / fall-through to gain order) and state that the three rankings are exercised by seeded unit tests, with live proof limited to wiring |
| Duplicated `params` dict in `languages_view` (dead second copy ruff cannot flag) and unused `VIEW_PATHS` | Both removed |
| Unreachable `if not older or not recent` guard in `cooling_for` (both halves are non-empty for any `window >= 2`) | Removed; the `window < 2` guard already covers it |
| The "one shared signed convention" was four conventions, and `format_signed`'s `digits` parameter was unused | The web rate cells and the CLI `_velocity_cell` now both route through `format_signed(..., digits=2)` via a `signed` Jinja filter |
| Nothing pinned the two `_trend_export_rows` copies against each other, so a column added to only one would pass the suite | Regression test calls both and asserts column-for-column equality with and without `rates` |

Not changed, deliberately: `compare` has no language filter while `new` does (self-consistent, pinned by a test, and out of this round's scope), and `export --trends` threads `max_stars` but none of the other trend filters (a pre-existing gap from earlier rounds).

## Phase 16 review round (Hugging Face, found by live validation)

Phase 16's implementation was verified against the live Hub before being proposed, and three defects were found that only live traffic could expose — all three were invisible to the recorded-fixture tests:

| Finding | Fix |
|---|---|
| `repo_detail` sent `expand[]=downloads` for every kind, so **every Space snapshot failed** with HTTP 400 naming the options the Hub accepts. The per-kind counter set was known; the expand list was not built from it. | The `expand[]` list is now built from `valid_counters(kind)`, and the Hub's camelCase spelling goes through one `HF_EXPAND_BY_COUNTER` map. A regression test asserts a Space detail URL contains neither `downloads` nor `trending_score`... — correction: it contains `likes` and `trendingScore` and **no** `downloads`, and a second test asserts a model still expands all three. |
| The per-kind counter set excluded `trending_score` for Spaces, on the assumption that Spaces have no trending score. Verified live that they do: `GET /api/spaces/{repo}?expand[]=likes&expand[]=trendingScore` returns 200 with both. | `COUNTERS_BY_KIND["space"]` is now `("likes", "trending_score")`, with the live probe recorded in the comment. |
| A Space's absent download count was written as a `downloads` series of `0` — a counter that never moves, which a window gain would happily report as a real (unchanged) series. | `HFCounters.downloads` is now `int \\| None`, kept `None` when the Hub answers without the key, and the daily series omits it. `hf_repos.downloads` stays NOT NULL and writes 0 there, because the per-kind column sets already omit that column from exports rather than printing a fabricated figure. |

The round also shipped three behaviours that were designed for and pinned deliberately:
- **No fuzzy matching.** `hf_links` reads the card's YAML front matter (`repo:`/`github:`) and its body's `github.com/owner/repo` links after stripping images; a card naming no GitHub repo is counted `unlinked` and never guessed, and a `huggingface.co` link is not mistaken for a GitHub one.
- **`trending_score` is a REAL counter**, reported by the Hub as a float and rounded to an int for storage, so a Space can be ranked by it and a rate computed from it.
- **The request-free claim is scoped honestly.** There is no HF dry run, because `hf-snapshot` *is* the request; instead offline refuses it with a surfaced error, and a test asserts every HF network path exits 1 under `--offline` while every HF *view* still renders 200 reading only SQLite.

## Phase 15 review follow-ups (applied after Phase 16 merged)

The Phase 15 reviewer's delayed report listed findings that were still open when Phase 16 landed. All the actionable ones are now fixed on `main`:

| Finding | Fix |
|---|---|
| The `/crawl` form let a **future recency floor** and a **ceiling below the profile's floor** through to a 303, then failed inside the background worker — contradicting the README's claim that these are refused with a 400 | `CrawlRequest.from_form` now takes its final answer from `CrawlOptions` (the same validator the CLI uses), so both conditions are refused at the form with a 400 and no job row is written. Two regression tests. |
| `_bounded_floor` read a non-numeric star field as **0**, the one silent coercion in the change and a contradiction of the class docstring "Refused, never coerced" | It returns `None` for a non-numeric value, which the form turns into a 400. Regression test covers `min_stars=abc` and `max_stars=lots`. |
| `docs/keyword-map.json` was **stale** — `keyword_weights`, `max_languages`, and `count_call_budget` were missing from all four profiles after Phase 15 | Regenerated from `keyword_map_document()`, plus `test_committed_keyword_map_is_not_stale` so the file cannot drift again without a failure. |
| The count-budget numbers in `docs/live-validation.md` and `docs/ui-improvements-plan.md` were wrong in four of four rows (the profiles were swapped, and the per-cell allowances described as "19 (rag/llm), 12 (agents, vector-db, mcp), 4–8") | Recomputed from `count_call_caps`/`projected_count_calls`: `default` 2,592, `ai` 728, `systems` 405, `web` 576; the flat-per-cell alternative was 7,560/2,208/1,080/1,728. The comment in `keywords.py` (which claimed "19, 12, 6") is corrected too. |
| `--dry-run`/`--plan-only` ignored `--max-slices`, so the preview described a crawl the run would not perform | The preview now prints the run-level cut ("`--max-slices 3`: this run would execute the first 3 slice(s) and leave the rest pending (resumable)"), pinned by a test. |
| `parse_iso_date` accepted the compact ISO spelling `20260901` while its own message promised `YYYY-MM-DD` | The parsed value must round-trip to the input's own spelling, so `20260901`, `2026-9-1`, and `01/09/2026` are all refused. |
| `tests/test_cli_crawl.py` had no trailing newline (nit) | Fixed. |
| `crawl.html` hardcoded `max="1000000"` while `WEB_CRAWL_MAX_STAR_CEILING` owns the bound (nit) | Passed through from the route like the other bounds. |

Deliberately **not** changed, because both were judged out of scope in the original review: `compare` still has no language filter while `new` does, and `export --trends` still threads `max_stars` but none of the other trend filters. The `count_call_caps` `max(1, …)` floor can still overshoot a very small *programmatic* budget (it is unreachable through the CLI or the web form, which both enforce a floor).

## Phase 17 review follow-ups (applied before merge)

The Phase 17 reviewer verified every invariant (one candidate query, one
`bulk_trend_windows` and one `keyword_membership` read per render on `/keywords`
and on each of its exports; page/export/CLI row-for-row equality under a
non-default filter set; the strict 400 on an unknown `periods`; the ranking
order and the completeness rule, each recomputed independently from `star_daily`)
and reproduced five defects. All five are fixed on this branch:

| Finding | Fix |
|---|---|
| The keyword grid promised a filter the page does not have: "Every indexed repo under each keyword, **before the star floor above**", with no star-floor control on the page | The copy now says what the counts are — every repo the index holds. The counts come from `keyword_counts()`, which applies no floor, so the sentence can only describe that. |
| `/keywords`' empty state recommended a crawl for a populated index and hedged "either no repos are indexed yet, or none passed the applied filters" — the exact defect F2/F4/F5 had just fixed on the boards page and both CLI commands | The page now passes the unfiltered index size and branches on truth: nothing crawled (crawl advice), or repos indexed but no repo crawled under a keyword (crawl with a profile whose keywords cover them). A label always yields a row — with zeros when the filters excluded everything — so a third "raise the star floor" branch would have been unreachable, which is why it is not written. Two tests. |
| `docs/ui-improvements-plan.md` lost its closing `## Loop` paragraph when subtask 10 was inserted above it | Restored verbatim from history. |
| `avg_gain` divided a `min_gain`-filtered total by the unfiltered pool, so under a floor it printed the average of nothing real (`+63` over a 4-repo pool where three repos contributed read as 15.8 instead of 21) | It now divides by the repos that cleared the floor, and the docstring says so: `pool` still describes the group's size, the average describes what contributed. One test seeds a floor of 20 and pins both. |
| Dead code in `_keyword_ranking_periods` | Kept — the loop is reachable, for the one spelling `_window_days` accepts and no ranking window supports (`--periods 60`), and it answers with the CLI's own valid-list sentence instead of the engine's tuple. The docstring now says that. |

Deliberately **not** changed: `top`/`min_gain` are still clamped rather than
refused on `/keywords`, because that is the app-wide `_int_param` rule
(pre-existing on `/trends` and `/leaderboards`) and the page prints the applied
value so the ranking and the label cannot disagree; changing it is a per-param
opt-in for a future round, not a one-page fix. Also noted for the docs rather
than the code: `/export.csv?keyword=typo` still answers 200 with an empty body
while `/search?keyword=typo` 400s (pre-existing on `main`).

## Remaining operator actions (not code defects)

1. Create a fine-grained, public read-only token instead of the broad `gh` scopes used for validation.
2. Independently hand-check a sample of extracted install commands if semantic confidence is business-critical; an agent semantic review covered all 190 commands across 47 repos and the automated line check was 190/190 correct.
3. OSS Insight's ranking is unavailable since 2026-03-01, so the roadmap's cross-check against it cannot be performed; GitHub star-history sums were used instead.
