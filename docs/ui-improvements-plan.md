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

## Loop

Repeat: run crawl in background → review → plan → implement (subagents) → verify →
commit/push → PR → review → merge. Keep the local `main` synced after each merge.
