# UI & Ranking Improvements — Task Plan

Follow-up work to Phase 11 (`feat/ui-rank-improvements` branch). Goal: make the
local web UI more user friendly, add more trend rankings, and extend filter
options. Each subtask has a regression test; the full suite must stay green with
ruff clean and coverage ≥ 85%.

## Subtask 1 — Trend rankings and filters (engine → CLI → web → tests → docs)

- [x] 1.1 Add a new trend ranking sort: `hot_new` ("Hot new"). Semantics: repos
      created within the last 90 days (`is_new`) ranked by relative growth for the
      selected window, falling back to absolute gain when relative growth is not
      computable (incomplete data). Must sort incomplete-data rows last, mirroring
      `fastest_growth`.
- [x] 1.2 Add a `keyword` filter to the trend ranking (`get_trending` +
      `Database`), so the UI can answer "what's hot in AI this week".
- [x] 1.3 Add a `min_gain` filter to the trend ranking (drop rows whose gain in
      the selected window is below it; default 0 = no filtering).
- [x] 1.4 Add a `limit` selector to the web trends view (10/25/50/100) and honor it
      in `/trends` and the trend export URLs.
- [x] 1.5 Add `--sort hot_new`, `--keyword`, `--min-gain`, `--limit` to CLI
      `trends`; include the new filters in `trends --json` and trend exports.
- [x] 1.6 Add web form controls: keyword select, min gain input, limit select on
      `/trends`; wire through `/trends` params and trend export query strings.
- [x] 1.7 Regression tests for `hot_new`, keyword filter, min_gain, limit, and web
      wiring; keep all existing trend tests passing.

Subtask 1 is complete: engine (`hot_new` sort, keyword filter, min_gain,
limit plumbing), CLI flags, web form controls, regression tests, and plan
checkboxes updated.

## Subtask 2 — Search UI friendliness

- [x] 2.1 Add a Sort `<select>` to the `/search` form (stars / forks / updated) so
      the current sort is visible and can be changed without quick links.
- [x] 2.2 Make the result count honest for multi-language searches (per-language
      breakdown instead of a summed total, or equivalent wording).
- [x] 2.3 Add a limit selector (already supported server-side) to the search form.

Also completed alongside subtask 2:
- [x] P0: empty trend exports now use trend columns (`TREND_COLUMNS`) instead of
      falling back to the repo-column header (`/export.csv`, `/export.md`, CLI
      `export --trends`).
- [x] P5-lite: the `/saved` Trends replay link preserves the full applied-filter
      set (`window`, `sort`, `language`, `min_stars`, `license`, `forks`,
      `archived`, `active_within`, `max_fork_ratio`).

Subtask 2 is complete: sort/limit form controls, per-language counts, trend
export columns, and the saved-trends replay whitelist, with regression tests.

## Subtask 3 — Docs, full verification, PR

- [x] 3.1 Update README (CLI table, trends options, UI description) and
      `docs/live-validation.md`, `roadmap.md` with new options and refreshed test
      counts.
- [x] 3.2 Run `ruff check .`, full pytest suite with `--cov-fail-under=85`,
      and the launcher/exe rebuild + smoke test at the end.
- [x] 3.3 Open PR from `feat/ui-rank-improvements`, run CI, review, merge.
      — PR #5 merged as `961cfb8` (257 tests, 88.29% coverage).

## Subtask 4 — UI polish (second round, `feat/ui-polish-2`)

- [x] 4.1 P5 `/saved` readability: render stored params as a flex row of small
      `key: value` chips instead of the raw Python dict repr (escape as usual;
      the stored JSON format is untouched).
- [x] 4.2 P6 Crawl status UX: keep the head meta-refresh for active jobs and add
      a visible countdown plus a "Refresh now" link to `/crawl?job=...`; finished
      jobs (completed/failed/paused) get a final summary line and no refresh
      affordance.
- [x] 4.3 P7 Mobile table scroll: `.table-scroll` wrapper (`overflow-x: auto`,
      `-webkit-overflow-scrolling: touch`) around the trends, search, and repo
      tables.
- [x] 4.4 P8 `/links` filter controls: compact Keyword/Language/Window GET form
      that preserves the current selection from context.
- [x] 4.5 P10 Trend sort tooltips: every `sort` `<option>` carries a `title`
      explaining what the ranking is based on.
- [x] 4.6 Regression tests for each of the above in `tests/test_web.py`.

## Subtask 5 — Round 3: frontend correctness and polish (`feat/ui-round-3`)

From a third independent review pass. Invariants checked: filter parity (UI
control → its own links/exports), reachability, escaping/ids, empty states,
mobile overflow.

- [x] 5.1 P0 `/search` export parity: the CSV/JSON buttons carry `q`, `sort`,
      `window`, `source` that `_export_rows()` silently drops, so an export can
      return a different set than the page shows. Honor `q` (FTS id
      intersection) and `sort` (post-hoc), and stop advertising params that
      exports cannot implement.
- [x] 5.2 P0 Honest result counts on `/search`: local searches report
      "per-language matches reported" with `total = len(repos)`; distinguish
      "N shown of M indexed/API matches" and keep the multi-language breakdown.
- [x] 5.3 P1 Save-form parity: hidden `limit`/`readme_q` fields, and do not offer
      to save a failed or empty search.
- [x] 5.4 P1 Mobile + accessibility basics: `.mono`/`.param`/`td code`
      `overflow-wrap`, skip-to-content link, `aria-current` on the active nav
      link, `th scope="col"`, `aria-live` on the crawl countdown, 44 px tap
      targets.
- [x] 5.5 P1 Tell the user a search was recorded (one-line hint linking to
      `/saved`), since history auto-save is otherwise silent.
- [x] 5.6 P2 Crawl outcome feedback: inserted/updated counts plus a jump to
      `/trends`, and a copy affordance for the job id.
- [x] 5.7 P2 Empty states with the concrete next command (`/crawl`,
      API-source `/search`, `/repo`), copying `/trends`' pattern.
- [x] 5.8 P2 Copy-to-clipboard affordances for install commands and repo names,
      degrading to text selection when the Clipboard API is unavailable.
- [x] 5.9 Smaller fixes: validate `/trends` `window` instead of silently
      coercing; `repo.html` nav highlight; `/saved` relative timestamps; drop
      zero-valued params from trend export URLs; `title` on the `/saved` Trends
      replay link listing what it does not carry.

All nine items are done. Round 3 fixed two information bugs before polishing:
the /search export buttons carried filters they dropped (q, sort, window,
source), so an export could return a different set than the page above it, and
the local-search count was reported as "per-language matches". Both are now
fixed, and the local pipeline has one owner (_local_search_repos) so the page
and its export cannot drift again.

Performance work that came out of the same round: listing and trend-candidate
queries no longer load README text they never read (list_repos(with_readme=False)),
full-text narrowing is id-only (search_fts_ids / 
epos_by_ids), and
"how many indexed repos match" is a single SQL count (count_fts_matches).
Measured on the 29.5k-repo index: /search local browse 7.4s -> 1.0s,
/trends most_gained 21.7s -> 6.4s.


## Subtask 6 — Round 4: leaderboards, rates, extended views (`feat/ui-round-4`)

From a fourth independent review pass. The review measured the live index
(29.6k repos, no star history yet) and found a correctness bug that blocked
the whole round.

- [x] 6.1 P0 `limit` pre-filtered the trend candidate pool by star count, so
      "most gained" ranked only among the most starred repos. The cap now
      applies after ranking, exactly like `min_gain`. Regression test pins an
      80-star repo with a 70-star gain above a 50,000-star repo with none.
- [x] 6.2 Velocity rates: `TrendRow.velocity_for(window)` (stars per day, `None`
      for incomplete windows), displayed as `+/day (1d)`, `+/week (7d)`,
      `+/month (30d)` — fixed reference windows, so the columns mean the same
      thing on every screen. `--rates` on the CLI, `rates=1` on the page, and
      `per_day_1d/7d/30d` in both export builders.
- [x] 6.3 `GET /leaderboards` (+ template, nav entry, export): top-10 most-gained
      repos per category per period, grouped by language or by the keywords a
      repo was crawled under. One candidate pool, one `bulk_trend_windows` call,
      one `compute_trend_row` per repo, then in-memory slicing per
      (category, period) reusing `_sorted_rows` — so the incomplete-data
      invariant is inherited, never reimplemented. Invalid `periods`/`categories`
      return 400 with the valid values, never a silent coercion.
- [x] 6.4a "Only complete data" toggle on `/trends`: a `complete=1` checkbox
      drops rows whose selected window has incomplete star history. It is
      applied in `get_trending` after ranking and before `min_gain`/`limit`, so
      the survivors keep their order and the counts the page shows describe the
      rows actually displayed. The param rides into the trend export URLs and
      `_export_rows()` honors it, so filter parity holds; `trends --complete`
      mirrors it in the terminal.
- [x] 6.4b Category quick-picks on `/trends`: a chip row above the toolbar
      (AI · Python · 7d, Systems · Rust · 30d, Web · TypeScript · 30d,
      All · All · today) that fills keyword + language + window in one click,
      plus Today/This week/This month window shortcuts that keep the other
      applied filters. Pure links over the existing filters — no engine or
      export change — so parity is free. Every chip's keyword slug and language
      come from `github_tool/keywords.py` (KEYWORDS / PROFILES / LANGUAGES), and
      a regression test asserts each preset URL renders 200 and applies its
      three selections.
- [x] 6.4c CLI parity for leaderboards: a `leaderboards` subcommand in
      `github_tool/cli.py` reusing `trends.leaderboards()`, with
      `--periods today,7d,30d` (default `7d`), `--categories languages|keywords`
      (default `languages`), `--top N` (default 10) and the shared trend filters
      (`--min-stars`, `--license`, `--include-archived`, `--include-forks`,
      `--max-fork-ratio`, `--active-within`, `--min-gain`, `--json`); every flag
      has help text. Tables group by category with one block per period and
      columns rank/full_name/language/stars/gain; `--json` emits the same rows
      the web export emits (category, period, rank, full_name, url, language,
      stars, gain, complete), pinned by a test that compares the two directly.
- [x] 6.4d Window presets on `/trends`: the Today / This week / This month
      shortcuts shipped as part of 6.4b (same chip row, window-only, other
      filters preserved).
- [x] 6.5 Docs and counts: README (trends CLI row gains `--rates`,
      `--complete`, `--min-gain`, `--keyword`; a `leaderboards` command row;
      the `/leaderboards` and `/trends` views in the Architecture "UI" bullet),
      a Phase 13 section in `roadmap.md` and in `docs/live-validation.md` with
      the measured timings and offline smoke checks, and the test/coverage
      counts refreshed everywhere they appear.

Measured on the live index (cold/warm): `/leaderboards` default 18s cold,
~5s warm; `/trends` ~5s. Both are dominated by SQLite cold I/O over the whole
eligible pool, which a process-local memo cannot fix (the first read is the one
that has to touch disk), so no cache was added — see the loop notes.

- [x] 6.4 Extended display and filter options: an "only complete data" toggle on
      /trends (post-rank, mirrored into the export URLs), category quick-picks
      that fill keyword+language+window in one click, and window shortcuts.
- [x] 6.5 CLI parity and docs: `github-tool leaderboards` (periods, categories,
      top, shared trend filters, --json) reusing `trends.leaderboards()` so CLI
      and web cannot diverge; README/roadmap/live-validation updated with the new
      commands, flags, views, and test counts. Live validation after the backfill
      of the 492 largest repos: `/trends` today/week/month all rank different
      repos, rate columns populate, and both language and keyword boards render.

Fixed alongside: `take_snapshots` used to fail the whole 100-name GraphQL
batch when one repo had been renamed or deleted; it now splits the batch to
isolate the missing name and skips it, while rate-limit and transport errors
still propagate.

## Loop

Repeat: run crawl in background → review → plan → implement (subagents) → verify →
commit/push → PR → review → merge. Keep the local `main` synced after each merge.

---

## Subtask 7 — More rankings and views (Phase 14)

Fifth reviewer pass; the ranking vocabulary stops at "most gained", which says
nothing about repos losing stars, about small repos growing fast in relative
terms, or about a repo's position inside its own language.

- [ ] 7.1 `decaying` sort — rank by the largest *net star loss* over the selected
      window, incomplete-data rows last. `star_daily.stars_gained` can be
      negative, so `gain(window)` is already signed; the work is the comparator
      in `_sorted_rows` plus a display convention that does not hardcode `+`
      (`trends.html`, `cli.py` gain cells, `export._clean`).
- [ ] 7.2 `breakout` sort — relative growth among repos **below** a star ceiling,
      so a 400-star repo growing 30% outranks a 60,000-star repo growing 1%.
      Distinct from `new_rising` (absolute gain), `fastest_growth` (all sizes),
      and `hot_new` (creation age only): the differentiator is relative measure
      + a new `max_stars` param threaded into `get_trending`.
- [ ] 7.3 `cooling` sort — repos whose daily gain peaked earlier in the window and
      has since turned negative (momentum reversed *inside* the window). Derived
      from `star_daily` rows already loaded; `None` for incomplete windows, so
      partial windows never launder into a plausible number.
- [ ] 7.4 Percentile column — each row's rank inside its own language for the
      selected sort, on `/trends` and in both export builders.
- [ ] 7.5 `/views/languages` — language × window matrix of the top mover per
      language, from one candidate pool and one `bulk_trend_windows` call, then
      in-memory slicing (the `leaderboards()` cost rule reused, not re-derived).
- [ ] 7.6 `/views/compare` (top gainers beside top decliners for one window) and
      `/views/new` (repos created inside the window ranked by stars).
- [ ] 7.7 CLI parity: every new sort is a `trends --sort` value, every new view a
      reachable command/flag, and every new column lands in **both**
      `_trend_export_rows` copies (`web/app.py` and `cli.py`) with a test that the
      page and its export agree.

## Subtask 8 — Crawler configuration and steering (Phase 15)

The crawler exposes exactly one steering knob (`CrawlProfile.min_stars`) and no
user-facing way to aim a run. Every option threads through the single choke
point `planner.compose_query` (planner.py:96‑108) and `Crawler.run`, so the
`in_readme`/`include_forks` forwarding rule (`docs/review-fixes.md:118`) applies
to each new option: accepted by `plan_slices`, `plan_keyword`, `Crawler.run`,
`cli.cmd_crawl`, `CrawlRequest`/`from_dict`, and the `/crawl` form.

- [ ] 8.1 Frozen `CrawlOptions` in `crawler.py`: `min_stars`, `max_stars`,
      `created_after`, `pushed_after`, `license`, `exclude_archived`,
      `max_pages_per_slice`, `slice_order`, `in_readme`, `include_forks`.
      `Crawler.plan_profile` and `Crawler.run` read it instead of ad-hoc booleans.
- [ ] 8.2 New qualifiers emitted **only** by `compose_query`: `pushed:>=DATE`
      (the `_window_qualifier` precedent at cli.py:36‑46), `created:>=DATE`,
      `stars:<=N`, `license:X`, `archived:false`.
- [ ] 8.3 `--order-by stars|updated|best-match` steering the REST call at
      crawler.py:313 (today hardcoded `stars`/`desc`); the GraphQL path documents
      that it has no sort knob and ignores it rather than silently differing.
- [ ] 8.4 CLI `crawl` gains `--min-stars`, `--max-stars`, `--created-after`,
      `--pushed-after`, `--license`, `--exclude-archived`, `--order-by`,
      `--slice-cap`, `--sample N`, `--dry-run`; every flag has help text
      (`test_regressions.py:323 test_every_cli_option_has_help_text`).
- [ ] 8.5 Web `/crawl` form gains the same controls, each bounded (floors clamped,
      dates validated, unknown enum values rejected with the valid list) and
      round-tripped through `CrawlRequest`/`crawl_jobs.params` so a resumed job
      keeps the steering it started with.
- [ ] 8.6 Per-profile steering defaults on `CrawlProfile` (per-keyword weight used
      to order/budget slices, a per-profile language budget) with
      `keyword_map_document()` still JSON-serializable.
- [ ] 8.7 A run-level count budget (today `plan_profile` spends `max_count_calls=24`
      per keyword×language×variant), with `--dry-run` reporting the projected call
      total before any request is made.

## Subtask 9 — Hugging Face models, datasets, spaces, and statistics (Phase 16)

Same question as GitHub trends, different host, different popularity metric
(`likes`, `downloads`, `trendingScore` instead of stars). Design rules copied
deliberately: store the counter, snapshot it daily ourselves, derive growth
windows the same way star history is derived, and never launder a partial window
into a plausible number. All reads are public; `HF_TOKEN` only raises the
anonymous limit (500 req / 5 min per IP).

- [ ] 9.1 `github_tool/hf.py` `HuggingFaceClient` mirroring `GitHubClient`
      (injectable `transport`/`sleep`/`clock`/`cache`, offline gate before any
      transport call, `RateLimit`-header handling, the same retry/backoff):
      `list(kind=model|dataset|space, ...)` over `/api/{kind}` and
      `repo_detail(kind, repo_id)` over `/api/{kind}/{repo_id}`. `Settings` gains
      `hf_url`/`hf_token` (`repr=False`), `hf_configured` in `redacted()`.
- [ ] 9.2 Store: `hf_repos` (TEXT id `owner/name`, kind, likes, downloads,
      trending_score, pipeline_tag, library_name, tags, created_at,
      last_modified, gated), `hf_repo_keywords` (mirroring `repo_keywords`),
      `hf_daily` (one row per repo per day per counter — the HF `star_daily`),
      `hf_fts` (mirroring `repos_fts` + triggers). Schema version 3, additive
      migrations only, every method opening exactly one `connect()` block.
- [ ] 9.3 `github_tool/hf_stats.py` — the snapshot owner: write today's counters for
      the indexed set (`hf snapshot`) and derive gain windows from `hf_daily` with
      the same completeness rule as `star_gain`.
- [ ] 9.4 `github_tool/hf_rankings.py` — windows over `hf_daily` per counter,
      incomplete-data-last, `velocity_for`-style rates, and boards by
      `pipeline_tag` / `library` / kind reusing the `leaderboards()` cost rule.
- [ ] 9.5 CLI `hf-models|hf-datasets|hf-spaces` (search/filter/sort/`--json`),
      `hf snapshot`, `hf trends`, `hf boards` — every flag has help text.
- [ ] 9.6 Web `/hf`, `/hf/trends`, `/hf/boards`, `/hf/repo/{owner}/{name}` plus
      CSV/MD/JSON exports carrying exactly the page's filters, a nav entry, and the
      no-silent-coercion rule on enum params.
- [ ] 9.7 Cross-source link: match HF repos to GitHub repos by the URL on the model
      card / `repo:` tag only — no fuzzy name matching, or nothing. A model row can
      then show GitHub stars next to HF likes.
- [ ] 9.8 Regression tests per item (client with `MockTransport`, store idempotence,
      window math, export parity, CLI/web 400 behaviour), and a Phase 16 section in
      `docs/live-validation.md` with real measured timings.

## Loop

Repeat: run crawl in background → review → plan → implement (subagents) → verify →
commit/push → PR → review → merge. Keep the local main synced after each merge.
