# Crawler backend — architecture contract

The backend is a standalone queue-based crawler. It runs **without** the
github-tool web app. It reuses `github_tool.github` (GitHubClient with
multi-token rotation), `github_tool.keywords` (keyword map) and
`github_tool.db` (schema + account registry) **as libraries**.

Infrastructure (docker compose at repo root): RabbitMQ (AMQP 5672, management
15672) and Redis (6379). `docker compose up -d` starts both.

Entry points, all via `python -m backend <role>`:
- `producer`  — plans a profile into page tasks, enqueues them
- `worker`    — consumes page tasks, crawls GitHub, writes results to Redis
- `exporter`  — merges Redis results into `db/github-tool.db`, commits, pushes
- `admin`     — FastAPI admin panel (config, live status, statistics)
- `rebuild`   — rebuilds the full local DB (README text + FTS) from `db/`

## RabbitMQ topology (module `backend/broker.py`)

Queues (durable, with a dead-letter exchange per queue, `<name>.dlx` /
`<name>.dl` routing key, messages rejected without requeue land there):

| queue         | body (JSON)                                                                                     | producer    | consumer |
|---------------|-------------------------------------------------------------------------------------------------|-------------|----------|
| `crawl.plan`  | `{"run_id": str, "profile": str}`                                                                | admin/CLI   | producer |
| `crawl.pages` | `{"run_id": str, "query": str, "page": int, "max_pages": int, "sort": str, "order": str}`        | producer    | worker   |
| `crawl.repos` | `{"run_id": str, "full_name": str}` — per-repo enrichment (README, star history); DECLARED but unused in phase 1 (contract marks it PHASE 2)         | worker      | worker   |

`prefetch_count=1` on `crawl.pages` (search quota is the scarce resource);
workers ack on completion, nack(requeue=False) on permanent errors (4xx not
rate-limit related), nack(requeue=True) on transport errors (RabbitMQ redelivers).

## Redis keys (module `backend/store.py` — one owner of the schema)

| key                                   | type     | purpose                                                     |
|---------------------------------------|----------|-------------------------------------------------------------|
| `repo:<full_name_lowered>`            | string   | JSON repo payload from the worker (metadata + extracted fields + optional `keyword` slug — always present on phase-1 plans — which the exporter wires into `repo_keywords`) |
| `repo:new:<run_id>`                   | set      | full names first seen in this run (exporter cursor input)   |
| `repo:readme:<full_name_lowered>`     | string   | raw README text (worker phase 2; exporter shards it)        |
| `run:<run_id>`                        | hash     | profile, planned_cells, created_at (pages_total lives in its own counter; see next two rows) |
| `run:<run_id>:pages_done`             | counter  | acked page tasks                                            |
| `run:<run_id>:pages_total`            | counter  | enqueued page tasks                                         |
| `export:requested`                    | string   | admin panel's "trigger export now" marker (exporter-owned)  |
| `export:readme_cursor`                | set      | full names already shard-persisted (exporter-owned)         |
| `stats:repos_seen` / `stats:repos_new`| counters | lifetime counters (admin panel)                             |
| `stats:pages:<hour:%Y%m%d%H>`         | counter  | pages fetched per hour, TTL 48h (throughput chart)          |
| `account:<tail>`                      | hash     | last probe: status, core_remaining/limit/reset, search_*    |
| `lease:account:<tail>`                | string   | worker id holding the account, TTL 120s, renewed in-loop    |
| `worker:<worker_id>`                  | hash     | heartbeat: pid, started_at, current task, accounts held; TTL 90s |

Repo payload JSON mirrors the `repos` table columns (full_name, url,
description, language, topics list, created_at, pushed_at, stars, forks,
license, homepage, archived, fork, fetched_at). Workers never write SQLite.

## Account leasing (module `backend/accounts.py`)

- Registry: the existing `github_accounts` table in the local DB
  (`~/.github-tool/github-tool.db`, via `github_tool.db`) — same accounts the
  web app manages; Redis is only the COORDINATION layer, never the store.
- `acquire(worker_id) -> list[str]`: claims every unclaimed/expired account
  (SET key `lease:account:<tail>` value `worker_id` NX EX 120).
- `renew(worker_id)`: EXPIRE 120 on leases held by this worker.
- `release(worker_id)`: delete this worker's leases (on shutdown).
- A worker builds ONE `GitHubClient(settings, tokens=held_tokens)`; when it
  holds none it runs anonymous (degraded, still functional).

## Exporter (module `backend/exporter.py`)

- Merge `repo:*` payloads into `db/github-tool.db` — metadata only, the
  exporter NEVER writes `readme_text` there (GitHub file limit). Upsert by
  `full_name`; `repo_keywords` mirrors the web crawler's keyword wiring.
- README texts (phase 2) go to `db/readmes/<shard>.jsonl.gz`, shard
  `readmes-<run_id>-<n>.jsonl.gz`, ~2000 repos per shard, append-only: a
  written shard is never rewritten, the exporter tracks written ids in
  `export:readme_cursor` (set of done full names).
- After a successful merge: `git add db/ && git commit -m "crawler export: N repos" && git push`.
  Skips silently (log only) when nothing changed or the tree is unclean
  beyond `db/`. `--no-push` flag for offline runs.
- `python -m backend.rebuild`: reads `db/github-tool.db` + `db/readmes/*.jsonl.gz`
  into a full local DB (README text columns + FTS rebuild) at
  `~/.github-tool/github-tool.db` or `--out PATH`.

## Admin panel (module `backend/admin/app.py`, port 8500, loopback)

- `GET /` dashboard: queue depths (RabbitMQ management HTTP API), worker
  heartbeats, per-account leases + last probe limits, run progress
  (pages_done/pages_total), throughput (stats counters), export status; a
  "Trigger export" button POSTs to the exporter queue/file marker.
- `POST /accounts/add|delete`, `POST /accounts/refresh` — same semantics as
  the web app's crawl-page accounts section (validations, 409 on duplicate,
  probe via `refresh_rate_limits`, persist to the accounts table AND mirror
  probe status into Redis `account:<tail>` hashes).
- `POST /keywords/add`, `POST /keywords/delete` — custom keywords in a new
  `custom_keywords` table (label TEXT UNIQUE, topic TEXT, phrases TEXT —
  JSON list, created_at TEXT) in the local DB; `get_plan_keywords()`
  (module-level helper in `backend/keywords_ext.py`) merges
  `github_tool.keywords.KEYWORDS` with the custom rows, so the producer
  automatically plans them next run.
- Jinja2 templates in `backend/admin/templates/`, style consistent with the
  main app (dark, .card/.badge vocabulary). Tokens never rendered (tails only).

## Config (module `backend/config.py`)

Env-overridable dataclass (all prefixed `CRAWLER_`): `CRAWLER_RABBIT_URL` (amqp://guest:guest@localhost:5672/),
`CRAWLER_REDIS_URL` (redis://localhost:6379/0), `CRAWLER_ADMIN_PORT` (8500), `CRAWLER_DB_PATH`
(repo `db/github-tool.db`), `CRAWLER_LOCAL_DB` (~/.github-tool/github-tool.db),
`CRAWLER_WORKER_MAX_PAGES` (3), `CRAWLER_EXPORT_INTERVAL_S` (0 = run once and exit).
Never log tokens; tails only. Reuse `github_tool.config.Settings` for the
GitHub client fields (api_url, user_agent, offline...).

## One-time migration

`python -m backend migrate` splits an existing FULL working database (README
text included) into the export layout: metadata-only `db/github-tool.db` +
append-only README shards. Run once before the first export.

## Testing

- Unit: plan→task split, lease acquire/renew/expire, export merge into a temp
  DB, keyword merge. Use `fakeredis` for store tests and a fake AMQP
  connection/patched `pika` for broker flows — NO test may require live
  Docker services (live E2E is run manually and recorded in this doc).
- Existing suite must stay green: `python -m pytest tests/ -q`.
