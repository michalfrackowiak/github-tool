# Functional walkthrough (generated)

Produced by `python scripts/functional_walkthrough.py` against a temporary
seeded database — no network, no credentials, no live index. Every step is
asserted on visible text before its screenshot is taken.

| # | Screen | What it demonstrates | Screenshot |
|---|---|---|---|
| 01 | Discover — the landing page | Nav bar, offline banner, keyword chips and the search entry point. | [![Discover — the landing page](../docs/screenshots/01-home.png)](../docs/screenshots/01-home.png) |
| 02 | Keywords — top keywords by window | Two rankings by total star gain plus the free-text keyword bar. | [![Keywords — top keywords by window](../docs/screenshots/02-keywords.png)](../docs/screenshots/02-keywords.png) |
| 03 | Keywords — a typed, non-predefined term | Any term, not just the twelve predefined slugs, reaches search and link-outs. | [![Keywords — a typed, non-predefined term](../docs/screenshots/03-keyword-term.png)](../docs/screenshots/03-keyword-term.png) |
| 04 | Trends — rank repos by star gain | Window, sort, keyword, min-gain, rates and the complete-data toggle. | [![Trends — rank repos by star gain](../docs/screenshots/04-trends.png)](../docs/screenshots/04-trends.png) |
| 05 | Trends — velocity columns | Stars-per-day columns use the fixed 1d/7d/30d windows. | [![Trends — velocity columns](../docs/screenshots/05-trends-rates.png)](../docs/screenshots/05-trends-rates.png) |
| 06 | Boards — top gainers per group | One table per category and period, sharing the trend engine. | [![Boards — top gainers per group](../docs/screenshots/06-leaderboards.png)](../docs/screenshots/06-leaderboards.png) |
| 07 | Views — language × window matrix | The top mover for each language, one row per window. | [![Views — language × window matrix](../docs/screenshots/07-views-languages.png)](../docs/screenshots/07-views-languages.png) |
| 08 | Views — gainers beside decliners | Both halves come from one candidate pool, so they cannot disagree. | [![Views — gainers beside decliners](../docs/screenshots/08-views-compare.png)](../docs/screenshots/08-views-compare.png) |
| 09 | Views — repos created inside a window | The one view that needs no star history. | [![Views — repos created inside a window](../docs/screenshots/09-views-new.png)](../docs/screenshots/09-views-new.png) |
| 10 | Links — GitHub / Trending / topic link-outs | Instant external views for a keyword and language; no index needed. | [![Links — GitHub / Trending / topic link-outs](../docs/screenshots/10-links.png)](../docs/screenshots/10-links.png) |
| 11 | Links — an arbitrary phrase | A term outside the keyword map is searched literally, not refused. | [![Links — an arbitrary phrase](../docs/screenshots/11-links-term.png)](../docs/screenshots/11-links-term.png) |
| 12 | Search — local full-text index | Offline FTS over names, descriptions and READMEs, with a named-save form. | [![Search — local full-text index](../docs/screenshots/12-search-local.png)](../docs/screenshots/12-search-local.png) |
| 13 | Saved — history and named searches | Auto-saved replayable history plus named saves. | [![Saved — history and named searches](../docs/screenshots/13-saved.png)](../docs/screenshots/13-saved.png) |
| 14 | Repo detail — README and install hints | Sanitised README, sparkline, install command and hardware requirement. | [![Repo detail — README and install hints](../docs/screenshots/14-repo.png)](../docs/screenshots/14-repo.png) |
| 15 | Crawl — offline refusal | Offline mode disables the start button and says why. | [![Crawl — offline refusal](../docs/screenshots/15-crawl-offline.png)](../docs/screenshots/15-crawl-offline.png) |
| 16 | HF — indexed models, datasets and Spaces | Separate Hub store; coverage sentence states how many snapshot days exist. | [![HF — indexed models, datasets and Spaces](../docs/screenshots/16-hf.png)](../docs/screenshots/16-hf.png) |
| 17 | HF — counter growth by window | Growth is computed from our own daily counters, not from the Hub. | [![HF — counter growth by window](../docs/screenshots/17-hf-trends.png)](../docs/screenshots/17-hf-trends.png) |
| 18 | HF — boards per category | Top-N most-gained HF repos per category and period. | [![HF — boards per category](../docs/screenshots/18-hf-boards.png)](../docs/screenshots/18-hf-boards.png) |
| 19 | HF — repo detail and GitHub link | Explicit model-card link-out to GitHub; nothing is guessed. | [![HF — repo detail and GitHub link](../docs/screenshots/19-hf-repo.png)](../docs/screenshots/19-hf-repo.png) |
| 20 | Export — CSV | The Trends page's CSV button; the downloaded file is saved beside the screenshot. | [![Export — CSV](../docs/screenshots/20-export-csv.png)](../docs/screenshots/20-export-csv.png) |
| 21 | Export — Markdown | The Keywords page's Markdown button; the downloaded file carries the same filters. | [![Export — Markdown](../docs/screenshots/21-export-md.png)](../docs/screenshots/21-export-md.png) |
| 22 | Export — JSON | The Boards page's JSON button; CLI --json emits these exact rows. | [![Export — JSON](../docs/screenshots/22-export-json.png)](../docs/screenshots/22-export-json.png) |
| 23 | Honest refusal — an unknown window | A bad value is refused with the valid list, never silently coerced. | [![Honest refusal — an unknown window](../docs/screenshots/23-refusal.png)](../docs/screenshots/23-refusal.png) |
| 24 | Search — the GitHub API branch | Same page, API source; the fake client stands in for GitHub. | [![Search — the GitHub API branch](../docs/screenshots/24-search-api.png)](../docs/screenshots/24-search-api.png) |
| 25 | Crawl — steering controls | Star floor/ceiling, recency, license, archived, slice order and count budget. | [![Crawl — steering controls](../docs/screenshots/25-crawl-form.png)](../docs/screenshots/25-crawl-form.png) |
| 26 | Crawl — submit and watch the job | A bounded job runs through the same Crawler as the CLI and persists repos. | [![Crawl — submit and watch the job](../docs/screenshots/26-crawl-run.png)](../docs/screenshots/26-crawl-run.png) |

## Step by step

### 01 — Discover — the landing page

- Path: `/`
- Page title: `Discover · GitHub-Tool`
- Asserted visible text: `Discover`, `Offline mode`, `RAG`
- Nav bar, offline banner, keyword chips and the search entry point.

![Discover — the landing page](../docs/screenshots/01-home.png)

### 02 — Keywords — top keywords by window

- Path: `/keywords`
- Page title: `Keywords · GitHub-Tool`
- Asserted visible text: `Top keywords`, `last 7 days`, `last 30 days`, `Search a term`, `Predefined keywords`
- Two rankings by total star gain plus the free-text keyword bar.

![Keywords — top keywords by window](../docs/screenshots/02-keywords.png)

### 03 — Keywords — a typed, non-predefined term

- Path: `/keywords?q=vector%20database`
- Page title: `Keywords · GitHub-Tool`
- Asserted visible text: `Search a term`, `Search local index`, `Open link-out views`
- Any term, not just the twelve predefined slugs, reaches search and link-outs.

![Keywords — a typed, non-predefined term](../docs/screenshots/03-keyword-term.png)

### 04 — Trends — rank repos by star gain

- Path: `/trends?window=7d&sort=most_gained`
- Page title: `Trends · GitHub-Tool`
- Asserted visible text: `acme/context`, `Rates`, `Complete`
- Window, sort, keyword, min-gain, rates and the complete-data toggle.

![Trends — rank repos by star gain](../docs/screenshots/04-trends.png)

### 05 — Trends — velocity columns

- Path: `/trends?window=7d&sort=most_gained&rates=1`
- Page title: `Trends · GitHub-Tool`
- Asserted visible text: `+/day (1d)`, `+/week (7d)`, `+/month (30d)`
- Stars-per-day columns use the fixed 1d/7d/30d windows.

![Trends — velocity columns](../docs/screenshots/05-trends-rates.png)

### 06 — Boards — top gainers per group

- Path: `/leaderboards?periods=7d,30d&categories=languages,keywords`
- Page title: `Boards · GitHub-Tool`
- Asserted visible text: `Boards`, `Python`, `RAG`
- One table per category and period, sharing the trend engine.

![Boards — top gainers per group](../docs/screenshots/06-leaderboards.png)

### 07 — Views — language × window matrix

- Path: `/views/languages`
- Page title: `Languages · GitHub-Tool`
- Asserted visible text: `Language`, `Python`, `Top mover`
- The top mover for each language, one row per window.

![Views — language × window matrix](../docs/screenshots/07-views-languages.png)

### 08 — Views — gainers beside decliners

- Path: `/views/compare?window=7d`
- Page title: `Gainers and decliners · GitHub-Tool`
- Asserted visible text: `Top gainers`, `Top decliners`
- Both halves come from one candidate pool, so they cannot disagree.

![Views — gainers beside decliners](../docs/screenshots/08-views-compare.png)

### 09 — Views — repos created inside a window

- Path: `/views/new?window=30d`
- Page title: `New repositories · GitHub-Tool`
- Asserted visible text: `New repositories`, `acme/nova`
- The one view that needs no star history.

![Views — repos created inside a window](../docs/screenshots/09-views-new.png)

### 10 — Links — GitHub / Trending / topic link-outs

- Path: `/links?keyword=rag&language=Python&window=30d`
- Page title: `rag links · GitHub-Tool`
- Asserted visible text: `github.com`, `Trending`, `RAG`
- Instant external views for a keyword and language; no index needed.

![Links — GitHub / Trending / topic link-outs](../docs/screenshots/10-links.png)

### 11 — Links — an arbitrary phrase

- Path: `/links?q=crdt`
- Page title: `crdt links · GitHub-Tool`
- Asserted visible text: `crdt`, `github.com`
- A term outside the keyword map is searched literally, not refused.

![Links — an arbitrary phrase](../docs/screenshots/11-links-term.png)

### 12 — Search — local full-text index

- Path: `/search?q=orbit&source=local`
- Page title: `Search · RAG`
- Asserted visible text: `acme/orbit`, `Search`, `Save`
- Offline FTS over names, descriptions and READMEs, with a named-save form.

![Search — local full-text index](../docs/screenshots/12-search-local.png)

### 13 — Saved — history and named searches

- Path: `/saved`
- Page title: `Saved searches · GitHub-Tool`
- Asserted visible text: `RAG this week`, `History`
- Auto-saved replayable history plus named saves.

![Saved — history and named searches](../docs/screenshots/13-saved.png)

### 14 — Repo detail — README and install hints

- Path: `/repo/acme/orbit`
- Page title: `acme/orbit · GitHub-Tool`
- Asserted visible text: `acme/orbit`, `pip install orbit`, `16 GB RAM`
- Sanitised README, sparkline, install command and hardware requirement.

![Repo detail — README and install hints](../docs/screenshots/14-repo.png)

### 15 — Crawl — offline refusal

- Path: `/crawl`
- Page title: `Crawl status · GitHub-Tool`
- Asserted visible text: `Offline`, `Start crawl`
- Offline mode disables the start button and says why.

![Crawl — offline refusal](../docs/screenshots/15-crawl-offline.png)

### 16 — HF — indexed models, datasets and Spaces

- Path: `/hf`
- Page title: `Hugging Face · GitHub-Tool`
- Asserted visible text: `Models`, `Datasets`, `Spaces`, `acme/orbit-model`
- Separate Hub store; coverage sentence states how many snapshot days exist.

![HF — indexed models, datasets and Spaces](../docs/screenshots/16-hf.png)

### 17 — HF — counter growth by window

- Path: `/hf/trends?window=7d&counter=likes`
- Page title: `HF Trends · GitHub-Tool`
- Asserted visible text: `acme/orbit-model`, `Likes`
- Growth is computed from our own daily counters, not from the Hub.

![HF — counter growth by window](../docs/screenshots/17-hf-trends.png)

### 18 — HF — boards per category

- Path: `/hf/boards?periods=7d,30d&categories=pipeline_tags`
- Page title: `HF Boards · GitHub-Tool`
- Asserted visible text: `Boards`, `acme/orbit-model`
- Top-N most-gained HF repos per category and period.

![HF — boards per category](../docs/screenshots/18-hf-boards.png)

### 19 — HF — repo detail and GitHub link

- Path: `/hf/repo/acme/orbit-model`
- Page title: `acme/orbit-model · GitHub-Tool`
- Asserted visible text: `acme/orbit-model`, `GitHub repository`, `acme/orbit`
- Explicit model-card link-out to GitHub; nothing is guessed.

![HF — repo detail and GitHub link](../docs/screenshots/19-hf-repo.png)

### 20 — Export — CSV

- Path: `/trends?window=7d`
- Page title: `Trends · GitHub-Tool`
- Asserted visible text: `Trend engine`, `CSV`, `download:rank`, `download:full_name`, `download:gain`
- The Trends page's CSV button; the downloaded file is saved beside the screenshot.

![Export — CSV](../docs/screenshots/20-export-csv.png)

### 21 — Export — Markdown

- Path: `/keywords`
- Page title: `Keywords · GitHub-Tool`
- Asserted visible text: `Keyword hub`, `CSV`, `download:Keyword`, `download:Gain`
- The Keywords page's Markdown button; the downloaded file carries the same filters.

![Export — Markdown](../docs/screenshots/21-export-md.png)

### 22 — Export — JSON

- Path: `/leaderboards?periods=7d`
- Page title: `Boards · GitHub-Tool`
- Asserted visible text: `Boards`, `CSV`, `download:title`, `download:rows`
- The Boards page's JSON button; CLI --json emits these exact rows.

![Export — JSON](../docs/screenshots/22-export-json.png)

### 23 — Honest refusal — an unknown window

- Path: `/keywords?periods=60d`
- Page title: `Error · GitHub-Tool`
- Asserted visible text: `Something went wrong`, `Valid values`
- A bad value is refused with the valid list, never silently coerced.

![Honest refusal — an unknown window](../docs/screenshots/23-refusal.png)

### 24 — Search — the GitHub API branch

- Path: `/search?q=agent&source=api`
- Page title: `Search · RAG`
- Asserted visible text: `acme/orbit`, `source`
- Same page, API source; the fake client stands in for GitHub.

![Search — the GitHub API branch](../docs/screenshots/24-search-api.png)

### 25 — Crawl — steering controls

- Path: `/crawl`
- Page title: `Crawl status · GitHub-Tool`
- Asserted visible text: `Steering`, `Start crawl`, `Slice`
- Star floor/ceiling, recency, license, archived, slice order and count budget.

![Crawl — steering controls](../docs/screenshots/25-crawl-form.png)

### 26 — Crawl — submit and watch the job

- Path: `/crawl?job=6f0b8ffa8bf94a9c966a422ae8c0e51e`
- Page title: `Crawl status · GitHub-Tool`
- Asserted visible text: `status:paused`, `profile:ai`, `Crawl`, `Steering`
- A bounded job runs through the same Crawler as the CLI and persists repos.

![Crawl — submit and watch the job](../docs/screenshots/26-crawl-run.png)

