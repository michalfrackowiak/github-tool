# GitHub-Tool user guide

A local-first way to discover GitHub repositories by keyword and rank them by
**recent star growth** — something GitHub's own search cannot report. Everything
in this guide is served by one local web app (no external assets, no tracking),
backed by a SQLite index you build with the bundled crawler.

The screenshots below were produced by
[`scripts/functional_walkthrough.py`](../scripts/functional_walkthrough.py)
against a seeded temporary database; the full click-by-click packet with every
step asserted is in [`functional-walkthrough.md`](functional-walkthrough.md).

---

## Getting started

```powershell
# From source
pip install -e ".[dev]"
python -m github_tool.serve            # http://127.0.0.1:8000

# Or the prebuilt desktop launcher
dist\github-tool-web.exe               # binds 127.0.0.1, opens the browser
```

Set `$env:GITHUB_TOKEN` (or log in with `gh`) for API search and README
fetches; without a token everything in **Links** plus **Search local index**
still works, and the app shows an orange **offline** pill. With
`GITHUB_TOOL_OFFLINE=1` no network call is possible at all — the banner below
is the app telling you exactly that.

![Discover — the landing page](screenshots/01-home.png)

The home page is the launchpad: pick a keyword, languages, and a time window,
then open the link-out views, search GitHub live, or search the local index.
The **Local index** card always tells you the truth about what has been crawled
(repos, keyword labels, last crawl time).

---

## Keywords — which keyword is rising?

The **Keywords** page ranks the *crawled keywords themselves*, not repos: two
tables ("Top keywords — last 7 days" and "last 30 days"), each ranked by the
total star gain of that keyword's repos in the window, with the pool size,
average gain per contributing repo, how many repos are rising, how many were
created inside the window, how many windows are actually complete, and the best
mover.

![Keywords — top keywords by window](screenshots/02-keywords.png)

The search bar takes **any** term, not just the twelve predefined keywords.
Typing a phrase that is not in the keyword map still reaches the local index
search and the link-out views for that exact phrase:

![Keywords — a typed, non-predefined term](screenshots/03-keyword-term.png)

Honesty notes you can rely on:

- A keyword whose repos all fell below a filter stays listed with zeros and
  ranks last — it is never dropped, so a zero means "no gain", not "missing".
- The **Complete** column (e.g. `207/6332`) says how many of the pool's repos
  actually have star history covering the whole window; averages are only
  computed over real data.
- A label the index holds that is not one of the predefined twelve (a discovery
  hint, say) still ranks — it just links nowhere, because there is no keyword
  filter to link to.

## Trends — rank repos by star gain

**Trends** is the core ranking. Choose a window (today → 365d), a sort
(`most_gained`, `decaying`, `breakout`, `cooling`, `fastest_growth`,
`accelerating`, `new_rising`, `hot_new`, or plain stars/updated), and filters:
keyword, language, min/max stars, license, archived/forks, a min-gain floor,
"active within N days", and an **only complete data** toggle that drops repos
whose star history does not cover the whole window.

![Trends — rank repos by star gain](screenshots/04-trends.png)

Tick **rates** to add stars-per-day columns for the fixed 1d/7d/30d windows:

![Trends — velocity columns](screenshots/05-trends-rates.png)

Every control is mirrored in the export buttons at the bottom of the page —
the CSV/Markdown/JSON files carry exactly the filters the page above them
applied.

## Boards — top gainers per group

**Boards** (`/leaderboards`) shows one table per category (language or crawled
keyword) and per period, all sliced from one candidate pool:

![Boards — top gainers per group](screenshots/06-leaderboards.png)

## Watchlist — your repos, their star gains

**Watchlist** (`/watchlist`) is your personal subset of the trend engine. Watch
a repo from its detail page, from any Trends or Search row (the Watch button
in the last column), or type its full name at the bottom of the watchlist
page. The table shows every watched repo with its stars, your note, and the
stars gained over the last 1, 7 and 30 days.

**Digests** make consecutive views report only what is new. Press **Run digests now** (or run `github-tool watch digest`) and the gains you see next are
stored as the baseline: the following digest counts only the stars gained
since. **Reset baseline** forgets it, so the next digest reports the ordinary
full 1/7/30-day windows again.

The honesty rules are the trend engine's own: a repo whose stored star history
does not cover a window shows the observed change across the days stored, a
`stale` badge in the Data column, and asterisks on the window numbers — never
a quiet zero. The CSV / Markdown / JSON buttons export exactly the rows the
table renders, and `github-tool watch digest --json` prints those same rows
from the terminal; `watch list`, `watch add owner/name --note …`, and
`watch remove` manage the list without the browser.

## Views — three more ways to slice

- **Languages** — a language × window matrix of the top mover per language:
  ![Views — language × window matrix](screenshots/07-views-languages.png)
- **Compare** — top gainers beside top decliners for one window, from a single
  pool so the two halves cannot disagree:
  ![Views — gainers beside decliners](screenshots/08-views-compare.png)
- **New** — repos created inside a window, ranked by their own stars. This is
  the one view that needs no star history:
  ![Views — repos created inside a window](screenshots/09-views-new.png)

## Links — instant external views, no index needed

**Links** opens GitHub search / Trending / topic pages for a keyword and
language in new tabs. It needs no token and no crawled data — it is the
"answer now" path while the index builds.

![Links — GitHub / Trending / topic link-outs](screenshots/10-links.png)

A term that is not in the keyword map is searched literally as a phrase:

![Links — an arbitrary phrase](screenshots/11-links-term.png)

## Search — local FTS or the GitHub API

`/search` runs two ways. **Local index** queries SQLite FTS over names,
descriptions and READMEs — instant, offline, free:

![Search — local full-text index](screenshots/12-search-local.png)

**GitHub API** runs a live search (sort by stars/forks/updated, include forks,
match README text) and stores what it returns. Both record every executed
search into replayable history.

![Search — the GitHub API branch](screenshots/24-search-api.png)

## Saved — history and named searches

Every executed search is auto-saved with its filters as replayable links;
named saves are separate and unchanged.

![Saved — history and named searches](screenshots/13-saved.png)

## Repo detail

Click any repo to see its metadata, star-history sparkline, the sanitised
README, and extracted install commands and hardware requirements:

![Repo detail — README and install hints](screenshots/14-repo.png)

## Hugging Face — models, datasets and Spaces

The HF section indexes Hub repos into its own store (`hf-models --fetch`), and
`hf-snapshot` stores daily counters. Growth is computed **only from your own
snapshots** — the Hub publishes no historical counts, so rankings stay empty
until two days of snapshots exist.

![HF — indexed models, datasets and Spaces](screenshots/16-hf.png)

![HF — counter growth by window](screenshots/17-hf-trends.png)

![HF — boards per category](screenshots/18-hf-boards.png)

A model card that names its GitHub repo links to it explicitly — never guessed
from a similar name:

![HF — repo detail and GitHub link](screenshots/19-hf-repo.png)

## Crawl — build and refresh the index

The **Crawl** page runs one bounded background crawl through the same
`Crawler` the CLI uses: max 5 slices, 3 pages per slice, one job at a time,
with the same steering controls as `github-tool crawl` (star floor and
ceiling, creation/push recency, license, exclude archived, slice order).

![Crawl — steering controls](screenshots/25-crawl-form.png)

In offline mode the start button is disabled and the page says why:

![Crawl — offline refusal](screenshots/15-crawl-offline.png)

Submitting returns a job page and the job runs in the background; progress,
summary and errors are visible either on the page or at `/crawl/status/<id>`:

![Crawl — submit and watch the job](screenshots/26-crawl-run.png)

For a full index use the CLI (it is not bounded like the web trigger):

```powershell
python -m github_tool crawl --profile ai        # resumable; pauses cleanly
python -m github_tool backfill --min-stars 50   # star history for candidates
python -m github_tool snapshot                  # daily star/fork snapshots
```

## Exports — CSV, Markdown, JSON with parity

Every page's export buttons emit exactly the rows the page rendered, with the
same filters. The walkthrough captures the files themselves:

| Page | Export file |
|---|---|
| Trends CSV | [screenshots/20-export.csv](screenshots/20-export.csv) · [screenshot](screenshots/20-export-csv.png) |
| Keywords Markdown | [screenshots/21-export.md](screenshots/21-export.md) · [screenshot](screenshots/21-export-md.png) |
| Boards JSON | [screenshots/22-export.json](screenshots/22-export.json) · [screenshot](screenshots/22-export-json.png) |

And when a value is wrong, the app refuses honestly instead of silently
coercing a different ranking — an unknown window returns a 400 that lists the
valid values:

![Honest refusal — an unknown window](screenshots/23-refusal.png)

---

## A daily workflow

1. **Crawl** a profile (`crawl --profile ai`, resumable) and **backfill** star
   history, then take daily **snapshots**.
2. Browse **Keywords** for the group-level picture, **Trends** for the repos,
   **Boards**/**Views** for the per-language cut.
3. Use **Links** for anything the index does not hold yet.
4. **Export** the table you are looking at; the file matches the page.

## Running the functional walkthrough

The screenshots above are generated by a repeatable, headless-browser
functional test. It seeds a temporary database, serves the real app twice
(offline, and online against a fake GitHub client), drives every surface with
Playwright, asserts visible text at each step, and writes screenshots plus a
generated report:

```powershell
pip install -e ".[dev,browser]"      # adds playwright
python -m playwright install chromium
python scripts/functional_walkthrough.py            # writes docs/screenshots + docs/functional-walkthrough.md
python scripts/functional_walkthrough.py --headed   # watch it drive the browser
```

No network access, no credentials, and no live index are involved; the crawl
step runs against a fake client so the walkthrough is deterministic. Exit code
is non-zero if any step's assertions fail.
