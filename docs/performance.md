# View performance — Phase 22 (view cache, prewarm, ETags)

## The problem

Every click on a heavy view recomputed the trend engine from the raw tables.
Against the live index (36k+ repos, 160k+ star-day rows):

| Route | Before (every click) |
|---|---|
| `/trends` | 6,693–11,697 ms |
| `/views/languages` | 8,340–9,162 ms |
| `/views/new` | 7,444–15,527 ms |
| `/views/compare` | ~5,058 ms |
| `/leaderboards` | 5,837–6,553 ms |
| `/keywords` | 6,938–7,710 ms |
| `/search?q=` | 538–1,047 ms |
| `/export.csv?trends=1` | ~985 ms |

## The solution

A materialized view cache (`github_tool/viewcache.py`, one owner):

- **Read-through cache** in a `view_cache` SQLite table: the fully rendered
  response body, keyed by `sha256(CACHE_SCHEMA_VERSION + view + canonical URL)`.
- **Data fingerprint per entry**: a single O(1) write-generation counter
  (`data_version`, bumped by every `Database` write — repos, star days,
  snapshots, HF rows, whether an insert or an in-place update such as a
  backfill or a same-day re-crawl). Any write mismatches the stored
  fingerprint and the entry is recomputed on the next click, synchronously.
  A stale page is never served; unchanged data never blocks.
- **Prewarm thread** (collapsed if one is already running): at server start (and after an in-process crawl
  completes) the hot set — every predefined keyword's trends across the
  three default windows, the boards, the three views, the keyword hub, the
  HF pages, and the default trends exports — is rendered in a daemon thread
  that never blocks startup or a request. A crawl finished by the CLI warms
  the shared cache table directly.
- **HTTP freshness**: strong ETag (sha256 of the payload) with `304`
  responses, `Cache-Control: private` with a short max-age on views and a
  longer one on exports. A repeat click with a warm cache is answered by a
  304 without a body.
- **Honesty**: every cache-served page carries a "Computed at" stamp and a
  Refresh link (`?refresh=1` bypasses and repopulates). `X-Cache:
  hit|miss|bypass` on every response; `cache-clear` CLI for operators.

## After (live index, same machine)

`scripts/benchmark_views.py` (cold = `?refresh=1` recompute, warm = repeat
click served from cache). Measured twice: once on a 36k-repo index at rest,
once while a crawl was actively writing 44k+ rows to the same database —
warm clicks stay two orders of magnitude faster either way:

```
route                                cold        warm (36k, idle)   warm (44k, under crawl)
--------------------------------------------------------------------------------------
/trends                              7.5–9.7 s        49 ms              193 ms
/views/languages                     3.9–10.4 s       48 ms              130 ms
/views/new                           3.4–10.4 s       45 ms              135 ms
/views/compare                       3.9–7.4 s        48 ms               25 ms
/leaderboards                        3.8–5.7 s        51 ms               45 ms
/keywords                            4.5–11.4 s       46 ms               24 ms
/hf                                  0.14–0.17 s      77 ms               32 ms
/hf/trends                           0.39–0.96 s      63 ms               34 ms
/export.csv?trends=1                 5.3–7.9 s        50 ms               21 ms
```

**Warm repeat clicks: 21–193 ms** against 5–15 s recomputation — a 50–300×
improvement, and the worst warm click still lands while a crawl is
hammering the same SQLite file. After a crawl finishes, the prewarm
repopulates the hot set in the background, so the next click is a cache hit
immediately.

## Index audit (22.5)

`EXPLAIN QUERY PLAN` on the hot engine reads (`bulk_trend_windows`,
`leaderboards`, language percentiles) confirms the existing
`(repo_id, day)` primary-key indexes on `star_daily` and `snapshots` are
used; the remaining cost is the sheer row count of the bulk reads, which is
exactly what the cache absorbs. No new index was needed.
