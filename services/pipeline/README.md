# stac-higher-pipeline

The data-plane pipeline service for STAC Higher (ROADMAP §3). Phase 0 scope:
package skeleton, a queue interface with a Procrastinate (PostgreSQL) backend,
a no-op scheduled heartbeat job, and a `/health` endpoint.

Phases 1–5 add the connection test/health jobs, the ingest scheduler/workers,
and the delivery dispatcher/workers behind the same queue interface; retention
GC and the flow monitor land in Phase 6.

## Layout

```
src/pipeline/
  config.py                    # env-driven settings (see contract below)
  log.py                       # structured JSON logging (stdlib only)
  health.py                    # FastAPI /health app factory
  main.py                      # entrypoint: schema setup + worker + health server
  queue/
    interface.py               # QueueBackend ABC — business logic depends on this
    memory.py                  # in-memory backend for unit tests
    procrastinate_backend.py   # Procrastinate (LISTEN/NOTIFY) backend
  jobs/
    heartbeat.py               # periodic no-op heartbeat job
```

## Queue interface

Business logic never imports Procrastinate. It registers handlers and enqueues
work through `pipeline.queue.interface.QueueBackend`:

- `register_task(func, name=...)` / `register_periodic(func, name=..., cron=...)`
- `enqueue(job_name, payload)` / `enqueue_batch(job_name, payloads)` — jobs are
  batch-oriented (one job = N files/items) per the roadmap's topology decision
- `setup()` — idempotent one-time infrastructure prep (Procrastinate: apply its
  schema; SQS in Phase 8: validate queues)
- `run_worker()` — consume and execute jobs
- `check_connection()` — raises `QueueConnectionError` when the backend is down

The Procrastinate backend installs its objects into a dedicated `procrastinate`
PostgreSQL schema (see `docs/decisions/0001-migration-ownership.md`). An SQS
backend lands in Phase 8 as a second implementation of the same ABC.

**Crash recovery (#227).** A worker killed mid-job raises nothing, so the job
stays `doing`. The minute `pipeline.stalled_job_recovery` periodic calls
`retry_stalled()` for every task: a `doing` job whose worker's heartbeat is
300 s old (or whose worker row is gone) goes back to `todo`, at most 3 times
(`MAX_STALLED_ATTEMPTS`, drawn from the same `attempts` budget as `RetrySpec`
retries and job timeouts); a job a waiting `queueing_lock` covers, or one at
the cap, is closed `failed`. Periodic ticks are requeued like any job. A job
that *hangs* on a live worker is the timeout's case (#224), not this one.
The ledger sweeps still own work that has a database row;
`tests/test_every_status_has_an_exit.py` fails when a status of a record table
has no way out.

## Environment contract

| Variable | Default | Purpose |
|---|---|---|
| `DATABASE_URL` | `postgresql://username:password@localhost:5433/postgis` | Postgres for the job queue **and** `stac_higher.connections`/`connection_checks` (compose-internal value: `postgresql://username:password@database:5432/postgis`) |
| `HEALTH_PORT` | `8083` | Port for the `/health` HTTP server |
| `HEALTH_HEARTBEAT_STALE_SECONDS` | `300` | No heartbeat tick (one a minute) for this long fails `/health`, and `/livez` while the queue database is reachable (#329). Also the start-up grace before the first tick. At least `120`, so one late tick cannot trip it. |
| `HEALTH_SLOT_GRACE_SECONDS` | `300` | Added to a queue's longest job timeout to give its saturation window: a queue with every slot busy and none turned over in that window fails `/health` and `/livez` (#329). With the default timeouts: `bytes` 1500 + 300 = 1800 s, `default` 3000 + 300 = 3300 s. At least `60`. |
| `QUEUE_SCHEMA` | `procrastinate` | PostgreSQL schema owned by Procrastinate |
| `LOG_LEVEL` | `INFO` | Root log level |
| `CREDENTIALS_MASTER_KEY` | _(unset)_ | base64-encoded 32-byte AES-256-GCM key, **identical to the app's**. Decrypts connection credentials. Absent at startup is tolerated — the connection drain/health-sweep ticks fail loudly (logged) instead of killing the process. |
| `EGRESS_ALLOW_HOSTS` | _(empty)_ | Comma-separated hostnames the egress policy permits even when they resolve to private/loopback addresses (e.g. the compose-internal test servers). Matched case-insensitively. |
| `ASSET_HREF_BASE` | `/api/assets` | Root-relative base path ITEMIZE uses when building an item's asset `href`s (`{ASSET_HREF_BASE}/{collection}/{item}/{filename}`) — must match the app's asset route (ADR 0005). |
| `INGEST_MAX_WINDOW_PREFIXES` | `1000` | The most prefixes one DISCOVER tick may expand an ingest `path_template` into (W-1). Exceeding it fails the tick loudly rather than listing for an hour — a 90-day window at hourly granularity is a configuration mistake, not a workload. |
| `CONNECTION_CHECKS_RETENTION_DAYS` | `30` | Age after which connection_checks rows are deleted by the hourly history sweep (M2-G). |
| `PROCESS_CHECKS_RETENTION_DAYS` | `30` | Whole number >= 1. Age after which FINISHED (`done`/`failed`) process_checks rows (UI "Run once" requests) are deleted by the hourly history sweep (#55). `pending`/`running` rows are never swept here. |
| `HISTORY_RETENTION_DAYS` | `365` | Window for pruning delivery_log/ingest_files rows of soft-deleted associations (and itemless terminal deliveries). |
| `GC_BATCH_ITEMS` | `500` | Max items one retention sweep tick processes per collection (M2-F; backlogs drain across ticks). The collect leg is sized by `GC_COLLECT_MARKS` below. |
| `GC_COLLECT_MARKS` | `10000` | Marks one asset-collect round claims (M3-F). The tick drains rounds until one comes back short, makes no progress, or `GC_COLLECT_TICK_BUDGET_SECONDS` is spent. 2.6M marks/day ÷ 288 ticks = 9 028 needed. |
| `GC_COLLECT_LIST_CONCURRENCY` | `8` | Concurrent `list_objects_v2` prefix listings per collect round (M3-F). |
| `GC_COLLECT_TICK_BUDGET_SECONDS` | `240` | Time after which the collect tick starts no further round (M3-F; the cron is `*/5`). |
| `GC_BACKLOG_ALERT_MARKS` | `1000` | Per-collection count of open marks past `collect_after` for over `GC_BACKLOG_ALERT_SECONDS` that raises the `asset_gc_backlog` alert (M3-F). |
| `GC_BACKLOG_ALERT_SECONDS` | `3600` | How long a mark must have been due to count as backlogged (M3-F). |
| `DISPATCH_GIVE_UP_SECONDS` | `3600` | Whole number >= 60. How long the dispatcher keeps retrying a catalog change that fails with an unexpected error before it stores it in `dispatch_dead_letters` and moves on (#252). Counted as retry cool-offs (15 s doubling to 5 min), so the default is 16 retries; each retry also waits for the next wake. Bad data is stored at once regardless. |
| `PGSTAC_QUEUE_DRAINER` | `pipeline` | Who runs `pgstac.query_queue` (M3-A). `pipeline`: the `pipeline.pgstac_queue_drain` tick `CALL`s `pgstac.run_queued_queries()` every minute. `database`: pg_cron owns the drain (RDS/Aurora — not in the local pgstac image) and the tick only samples depth/age, so the two never fight. `use_queue` and `update_collection_extent` are SESSION GUCs set automatically — the OPPOSITE pairing on each connection type: the writer's pool carries `use_queue` ON (queues the write); the drainer's connection carries `update_collection_extent` ON and `use_queue` explicitly FALSE (the nested extent refresh runs in whichever session drains the queue, not the one that writes). Neither pairing needs configuration anywhere. A new partition (new collection, or a new month on a `partition_trunc` collection) is invisible to datetime-ordered STAC search until this drain runs — a bounded ~1-minute blind window normally, unbounded if the drainer stops (I-114). |
| `PGSTAC_QUEUE_STALE_SECONDS` | `300` | The queue's oldest entry older than this logs a WARNING — the staleness bound on partition statistics; a rising `pipeline_pgstac_query_queue_oldest_seconds` means whichever drainer is configured has stopped. |
| `PGSTAC_QUEUE_HISTORY_DAYS` | `7` | `pgstac.query_queue_history` rows older than this are deleted by the same tick (pgstac never prunes that table). |
| `CUBE_SNAPSHOT_RETENTION_SECONDS` | `3600` | `pipeline.cube_maintain_sink` expires cube snapshots older than this, then garbage-collects with the same cutoff, on sinks with a window only (Z-6, ADR 0022). At least `300`, so a mistyped `0` cannot pull a snapshot from under a reader. |
| `CUBE_REPO_WARN_BYTES` | `1073741824` | A cube repository at or above this many bytes logs a WARNING and its sink's `last_maintenance.status` reads `attention` (I-143: Icechunk never deletes transaction logs or `overwritten/` backups). |
| `FINALIZE_STALE_SECONDS` | `1800` | A `staged_uploads` row stranded `finalizing` this long is presumed crashed — the finalize sweep flips it back to `pending` and re-enqueues the job (Phase 7 §6.4). |
| `WEBHOOK_MAX_ATTEMPTS` | `5` | Webhook notification attempts (including the first) before a `notification_deliveries` row dead-letters and raises a `webhook_failed` alert (M2-C, ADR 0010). |
| `WEBHOOK_RETRY_SECONDS` | `60` | Cool-off before the notify sweep re-enqueues a `failed` webhook delivery. |
| `WEBHOOK_TIMEOUT_SECONDS` | `10` | Per-POST webhook timeout. |
| `WEBHOOK_STALL_SECONDS` | `900` | A webhook delivery stranded `delivering` this long is presumed crashed and re-enters the retry path (counts as an attempt). |
| `PROCESS_RUNTIME_IMAGE` | `stac-higher-process-runtime:local` | The platform runtime image every `inline_python` run executes on (ADR 0013) — `runtime.runtime_image: "default"`. |
| `PROCESS_RUNTIME_IMAGE_STACTOOLS` | `stac-higher-process-runtime-stactools:local` | The image behind `runtime.runtime_image: "stactools"` (X-3, the built-in extractor library). **Empty** declares the deployment ships no such image: a run asking for the alias dies naming this variable rather than launching on the base image. |
| `PROCESS_HARDWARE_PROFILES_FILE` | _(unset — the repo checkout's `infra/hardware-profiles/local.json`)_ | Path to the deployment's hardware-profile document (K-1, process-compute spec §3), re-checked at launch against the revision's `hardware` block. The image copies `infra/hardware-profiles/local.json` here through the `hardware` named build context and sets this variable to that path; unset means the checkout fallback (dev, pytest). An unreadable or missing file is our infrastructure failing, not the process's — the run is requeued without spending an attempt. |
| `PROCESS_IMAGE_POLICY_FILE` | _(unset — the repo checkout's `infra/image-policy/default.json`)_ | The image policy (C-1, container-images spec §7). `pipeline.images.policy.load_image_policy` reads it and fails closed. The image copies the file here through the `imagepolicy` named build context. The scan drain reads it every tick and the launch path for every kind 2/3 run (C-2); a missing or invalid file skips the drain tick and requeues those runs, and `GET /health` reports it under `image_policy`. |
| `IMAGE_SCANNER_IMAGE` | `stac-higher-image-scanner:local` | The platform scanner image (C-2, container-images spec §6.1; `services/image-scanner/`). |
| `PROCESS_SCANNER_NETWORK` | `none` | The scanner run's Docker network (spec §11). `none` means every scan fails for want of a registry; compose sets `stac-higher_scanner-egress`. |
| `IMAGE_SCANNER_DB_UPDATE` | `true` | Refresh the baked Grype DB at scan start (spec §6.1). `false` for an air-gapped deployment, which rebuilds the scanner image instead. |
| `GRYPE_DB_UPDATE_URL` | _(unset — Anchore's listing)_ | Where that refresh comes from; an air-gap mirror when set. |
| `IMAGE_SCAN_CONCURRENCY` | `1` | Scans running at once, deployment-wide. Each holds one worker slot for up to the policy's `scan_limits.timeout_seconds` (ISSUES I-124). |
| `REGISTRY_DOCKERHUB_USER` / `REGISTRY_DOCKERHUB_TOKEN` | _(unset)_ | Optional deployment Docker Hub credential for `docker.io` images that carry no group `registry` credential, for scans and launch pulls alike (spec §5). Unset = anonymous, which shares Docker's 100-pulls-per-6-hours-per-IP budget (ISSUES I-125). The token never appears in logs or `repr`. |
| `STAGING_S3_ACCESS_KEY_ID` / `STAGING_S3_SECRET_ACCESS_KEY` | _(unset — the default AWS credential chain)_ | The platform bucket's keys, used for the S3 client, STS, EXTRACT's GDAL reads and the cube writer's Icechunk storage. Set both or neither. Unset = Pod Identity / IRSA / instance profile. Compose sets the MinIO keys. The secret never appears in `repr`. |
| `PGSSLMODE` / `PGSSLROOTCERT` | _(unset — no TLS requirement)_ | libpq's TLS settings for `DATABASE_URL` (all pipeline connections, pypgstac included); see `docs/backend.md` 'Deployment: S3 credentials and database TLS'. |
| `PROCESS_CREDENTIAL_GRACE_SECONDS` | `300` | Run credentials live for the profile's `max_queue_wait_seconds` + `timeout_seconds` + this (K-4). |
| `PROCESS_EXTRACT_MAX_RUNNING` | `4` | Whole number >= 1. How many extractor runs on the default profile (exempt from its capacity and CPU cap) may run at once, deployment-wide (K-4, I-170). |
| `PROCESS_CHECK_MAX_AGE_SECONDS` | `900` | Whole number >= 1. A UI test-run request (`process_checks`) still `pending` after this is failed as expired instead of started, so a backlog or an executor outage never runs a stale request (#55). |
| `PROCESS_CHECK_LOST_GRACE_SECONDS` | `600` | Whole number >= 1. Grace past the max age before a claimed test-run request that never got a run (a worker died between claim and attach, or the run row was deleted) is failed as lost (#55). |
| `PROCESS_EXECUTOR` | `docker` | Which executor runs process runs and image scans: `docker` (the socket proxy) or `kubernetes` (one Job per run, admitted by Kueue; K-5). Anything else fails startup. The value is what `process_runs.executor_backend` records; switching with runs in flight strands them (drain first). |
| `PROCESS_K8S_NAMESPACE` | `stac-higher-runs` | The namespace every run Job and Secret lives in (Kubernetes executor). |
| `PROCESS_K8S_API_URL` | _(unset — `https://$KUBERNETES_SERVICE_HOST:$KUBERNETES_SERVICE_PORT`)_ | The API server. `https` always; `http` only to a loopback host (the tests). Unset outside a cluster: every tick that needs the executor logs a WARNING and does nothing, and `/health` reports it. |
| `PROCESS_K8S_TOKEN_FILE` | `/var/run/secrets/kubernetes.io/serviceaccount/token` | The pipeline's ServiceAccount token, re-read on every request (bound tokens rotate). |
| `PROCESS_K8S_CA_FILE` | `/var/run/secrets/kubernetes.io/serviceaccount/ca.crt` | The cluster CA the API server's certificate is verified against. |
| `PROCESS_K8S_RUN_SERVICE_ACCOUNT` | `stac-higher-run` | The token-less ServiceAccount run pods run as (`infra/kubernetes/`). |
| `PROCESS_K8S_DEFAULT_QUEUE` | `process-runs` | The Kueue LocalQueue for a run whose profile names none, and for image scans. |
| `PROCESS_K8S_PRIORITY_CLASSES` | _(unset — each priority names itself)_ | `kueue` mode only (set in `postgres` mode it fails startup): JSON object with exactly the keys `interactive` and `triggered`, each the WorkloadPriorityClass its Jobs name (image scans run as `triggered`). Helm sets it for a release outside namespace `stac-higher`, whose classes carry its runs prefix (`<namespace>-runs-interactive`). |
| `PROCESS_K8S_DEFAULT_DENY_POLICY` | `stac-higher-runs-default-deny` | The runs namespace's default-deny NetworkPolicy the executor requires before it starts any run. |
| `PROCESS_K8S_REGISTRY_MIRRORS` | _(unset — no mirrors)_ | JSON object, registry host → pull-through mirror prefix (`{"ghcr.io": "<ecr>/ghcr"}`). Applied to platform images (runtime, stactools, scanner) at Job creation, path and digest kept; never to a user's own image. Helm fills it from `registry.mirrorPrefixes` / `global.imageRegistry`. |
| `PROCESS_K8S_ADMISSION` | `kueue` | Who admits Kubernetes runs (K-10): `kueue` (each Job carries Kueue's queue and priority labels and Kueue's quota bounds it) or `postgres` (no Kueue: Jobs carry no Kueue label, and the claim admits each profile's runs against its `backend.kubernetes.capacity`, null = unbounded). Exact values; anything else fails startup. |
| `PROCESS_K8S_SCAN_PLACEMENT` | _(unset — no placement)_ | `postgres` mode only (set in `kueue` mode it fails startup): JSON object with the `node_selector`, `tolerations` and `runtime_class` keys of `backend.kubernetes`, the placement of an image scan's Job. Helm fills it from `processRuns.defaultFamily`. |
| `PROCESS_MAX_CREDENTIAL_SECONDS` | _(unset — no limit)_ | The longest run credential the pipeline will mint, as an integer ≥ 900 (anything else fails startup). Set `3600` on AWS, where STS role chaining caps a session at one hour. A run or scan needing more is refused with `credential_budget_exceeded` (deployment-artifacts spec §8). |
| `DB_POOL_MIN` | `2` | Connections the process-wide async pool keeps warm (M3-B). The pool grows on demand and trims back after `max_idle` (600 s), so a mostly-idle deployment holds two backends, not `DB_POOL_MAX`. |
| `DB_POOL_MAX` | `18` | Ceiling on concurrent checkouts. **Size it as at least `WORKER_CONCURRENCY + 6`** — the worker's job concurrency (M3-D default 12) plus the periodic ticks that can overlap a job (dispatch poll, flow monitor, history sweep, GC) plus K-4's run watcher and cancel listener. Too small does not error immediately: a caller waits `pool.timeout` (30 s) and then raises `psycopg_pool.PoolTimeout`, which surfaces as a failed job with a queue retry. Watch `requests_waiting` on `/health` — persistently non-zero means the pool is undersized. |
| `WORKER_CONCURRENCY` | `12` | Jobs the worker process runs at once, both queues together (M3-D; spec §7 decision 2, S-C's 12–16 band at the conservative end). Size `DB_POOL_MAX` to at least this + 6; the process logs a WARNING at startup when it is not. |
| `WORKER_BYTES_CONCURRENCY` | `4` | Of those slots, how many the `bytes` queue gets — `pipeline.ingest_fetch`, `pipeline.ingest_itemize`, `pipeline.deliver`, the jobs that hold object bytes or a GDAL block cache. Resident memory scales with THIS number (see "Concurrency (M3-D)"); the `default` queue runs everything else with the remainder (8). At least 1, less than `WORKER_CONCURRENCY`. |
| `FLOW_STATS_FLUSH_SECONDS` | `2.0` | ITEMIZE's per-item `flow_stats` deltas are summed in memory and written once per association per interval; `last_activity_at` trails the item by at most this. Counts are exact; a crash loses at most one interval of telemetry, never a row. |
| `QUEUE_DELETE_JOBS` | `successful` | The workers' per-job deletion policy (`never` \| `successful` \| `always`; M3-G). `successful` deletes a succeeded job and its events the moment it finishes; failed jobs are never deleted at finish. |
| `QUEUE_RETENTION_HOURS` | `24` | The hourly `pipeline.queue_retention` tick prunes succeeded / cancelled / aborted stragglers older than this (M3-G). |
| `QUEUE_FAILED_RETENTION_HOURS` | `720` | Failed jobs older than this (30 days) are pruned by the same tick; `0` keeps failed jobs forever (M3-G). |
| `GDAL_CACHEMAX` | `64` | GDAL block-cache ceiling in MB for EXTRACT's `/vsis3` raster reads (M3-C) — an integer number of MB only; GDAL's own `25%`/`512MB` forms raise in `Settings.from_env`. GDAL's own variable; also passed into every `rasterio.Env`. Part of the "Memory envelope (M3-C)" section below. |
| `FETCH_CHUNK_BYTES` | `8388608` | Multipart part size for streamed copy-mode FETCH uploads (M3-C) — a plain integer byte count, no unit suffix. Part of the "Memory envelope (M3-C)" section below. |
| `FETCH_TRANSFER_CONCURRENCY` | `4` | Parts in flight per streamed FETCH upload (M3-C) — a plain integer count. Per-upload buffer = `FETCH_CHUNK_BYTES × FETCH_TRANSFER_CONCURRENCY`. Part of the "Memory envelope (M3-C)" section below. |

## Connections (Phase 2)

The pipeline is the only runtime that decrypts connection credentials and the
only one with the protocol adapters + egress policy (ROADMAP §5.2, ADR 0004).
All of this lives under `src/pipeline/connections/`:

- **`envelope.py`** — decrypt/seal the credential envelope (`0x01` version ‖
  12-byte nonce ‖ AES-256-GCM ciphertext+tag), byte-for-byte compatible with
  the app's `crypto.ts`. A cross-runtime known-answer test locks the format.
- **`egress.py`** — deny-by-default SSRF guard: resolves the target host and
  blocks loopback/private/link-local/unique-local/multicast/reserved and the
  cloud metadata IP (v4 + v6, incl. IPv4-mapped forms). `EGRESS_ALLOW_HOSTS`
  is the only escape hatch. Every adapter calls it before opening a socket.
- **`adapters/`** — `StorageAdapter` ABC (`test/list/get/put/delete`) with
  `S3Adapter` (boto3), `SftpAdapter` (asyncssh; serves `ssh` + `sftp`, exposes
  the server host key), `FtpAdapter` / `FtpsAdapter` (aioftp; FTPS does
  implicit or explicit TLS). `adapter_for(row, credentials)` is the factory;
  `stac-api` raises `NotImplementedError`.
- **`adapters/tofu.py`** — pure trust-on-first-use decision: first-pin when no
  key is stored, match, or a hard-fail mismatch.
- **`repo.py`** / **`probe.py`** — the DB seam over the two tables and the
  decrypt→adapter→TOFU pipeline both jobs share.

### Jobs

| Job (periodic name) | Cron | What it does |
|---|---|---|
| `pipeline.connection_check_drain` | `* * * * *` | Drains **all** pending `connection_checks` rows (`FOR UPDATE SKIP LOCKED`), runs `adapter.test()`, writes the check `result` + updates the parent connection's health and TOFU pin. |
| `pipeline.connection_health_sweep` | `*/5 * * * *` | Tests every enabled connection and updates its health columns (no `connection_checks` rows). |
| `pipeline.process_check_drain` | `* * * * *` | #55. Drains `process_checks` (the UI "Run once" bridge) in four guarded legs: expires `pending` rows older than `PROCESS_CHECK_MAX_AGE_SECONDS`, starts fresh ones as `is_test` runs on the check's revision via `trigger_run` (skipped when the executor is unavailable), finishes checks whose run is terminal (`succeeded` → `done`, `dead`/`cancelled` → `failed`), and fails lost ones. Separate from `process_run_tick` so a drain fault cannot stall production runs. A test run never publishes. |
| `pipeline.pgstac_queue_drain` | `* * * * *` | M3-A. Samples `pgstac.query_queue` (depth + oldest age → `/metrics`), `CALL`s `pgstac.run_queued_queries()` when `PGSTAC_QUEUE_DRAINER=pipeline`, prunes `query_queue_history`. The queue holds the partition-statistics refreshes the writer defers through its `use_queue` session GUC; its depth is bounded by partitions written, not items. |

The two connection jobs above only UPDATE `status`/`last_checked_at`/
`last_error`/`host_key`/`host_key_pinned_at` — **never `connections.updated_at`**
(that means "user last edited") — and never create the tables (ADR 0001).

**Drain cadence (accepted deviation):** Procrastinate's periodic scheduler is
1-minute-granular, so ADR 0004's "~10 s" drain target is approximated by a
1-minute tick that clears the whole pending backlog at once. True sub-minute
latency needs a NOTIFY-woken drain — flagged in ADR 0004 "Revisit", not built in
Phase 2.

### Integration test servers

`infra/compose.test-servers.yml` (repo root) stands up throwaway SFTP/FTP/FTPS
servers on the compose network for the **lead** to run adapter integration
against (S3 reuses MinIO). Unit tests here mock every external client and DNS —
no live servers, no Docker.

## Ingest (Phase 4)

Poll-based ingest of files from source connections into built-in-catalog
collections (ROADMAP §6.1). One `IngestAssociation` (`stac_higher.
collection_connections`, `direction = 'ingest'`) runs the pipeline:

```
poll → DISCOVER → GROUP → FETCH → EXTRACT → ITEMIZE → post-ingest
```

- **poll / DISCOVER** (`ingest/scheduler.py`, `ingest/discover.py`) — the
  `ingest_poll` periodic job enqueues one DISCOVER job per enabled association
  every N whole-minute ticks (`config.poll_frequency_seconds`, Procrastinate's
  1-minute granularity). DISCOVER lists the source, normalizes paths relative
  to `source_path`, filters by `include`/`exclude` globs, and runs the
  **settled check**: a file's size/fingerprint must be unchanged across two
  consecutive polls before it's eligible — protects against picking up a
  file mid-upload. A fingerprint change on an already-`itemized` file is a new
  version of the same product (re-ingest).
- **Date window (W-1, `ingest/window.py`)** — three optional config fields
  bound what a tick takes IN, so an association can point at a public
  archive the size of NODD (`noaa-goes19`, ~250,000 objects per product)
  safely. `window.begin` / `window.end` are each an RFC3339 timestamp or a
  `-<n>[smhd]` offset, re-resolved against *now* on every poll (that is what
  makes a rolling window roll; `end` absent = open to now); only entries whose
  `FileEntry.mtime` falls in the half-open `[begin, end)` are admitted, and
  an entry with **no** mtime is skipped and counted (`undateable`) once a
  window is set. `path_template` (tokens `{Y}` `{m}` `{d}` `{j}` `{H}`,
  zero-padded, UTC; granularity = the finest token present) is appended to
  `source_path` and expanded from the window into the prefixes worth listing,
  so the LISTING is bounded and not just its result — `"ABI-L2-MCMIPC/"` +
  `"{Y}/{j}/{H}/"` + `{begin: "-6h"}` lists six hourly prefixes of ~12 keys
  instead of one prefix of ~250,000. `max_files_per_poll` caps how many NEW
  files one tick admits, oldest first, so a wide window becomes a paced
  backfill (known files never count against it). Counters on the tick log:
  `prefixes_listed`, `out_of_window`, `undateable`, `deferred_by_cap`. The
  window governs what comes in, never what stays — an item whose file ages
  out of the window remains in the catalog under retention alone.
- **GROUP** (`ingest/group.py`) — `grouping.rule: none` itemizes each settled
  file immediately as its own item; `shared_basename` waits for sibling files
  sharing a basename, plus sidecars named `<sibling's full name>.idx|.aux.xml|.sha256|.md5`
  (`SIDECAR_SUFFIXES`), up to `timeout_seconds`, then applies `on_timeout`
  (`ingest_partial` | `discard`). Appended sidecars are listed after the
  primary.
- **FETCH** (`ingest/fetch.py`) — copy-mode only: buffered `adapter.get` →
  `platform.put_object` into canonical storage at
  `assets/{collection}/{item}/{filename}`, sha256 checksum recorded, ledger
  row → `stored`. `storage_mode: reference` associations stop at `settled`
  (Slice C consumes them — see [`../../docs/ISSUES.md`](../../docs/ISSUES.md) I-21).
- **EXTRACT** (`ingest/extract.py`) — turns a group's `stored` members into a
  STAC item dict per the association's `metadata.strategy` (§5.1):
  `raster_auto` (rio-stac/pystac over an in-memory `rasterio.MemoryFile` read
  of the primary raster — no GDAL S3 config needed since bytes are already in
  canonical storage), `sidecar` (parse an adjacent XML — via `defusedxml`,
  hardened against XXE and entity-expansion DoS — or JSON sidecar file), or
  `defaults_only` (a null-geometry item from collection defaults). Every
  non-primary member becomes an additional asset; a member sharing the
  primary's filename stem always loses to the `data` asset. Asset hrefs point
  at `{ASSET_HREF_BASE}/{collection}/{item}/{filename}`. A field that can't be
  resolved raises `ExtractError` rather than emitting a bad item.
- **ITEMIZE** (`ingest/itemize.py`, `stac/pgstac_writer.py`) — `run_itemize`
  re-reads each source file's latest ledger row and acts only on members still
  `stored` (idempotent, restart-safe), calls EXTRACT, validates the item with
  the **core** `stac_pydantic.Item` model (offline, core-structural gate —
  intentionally not `stac_pydantic.api.Item`, which requires a `root` link
  EXTRACT-built items don't carry), then upserts via **pypgstac**
  (`Loader.load_items(..., insert_mode=Methods.upsert)` in a thread) — verified
  to write item data only via temp `ON COMMIT DROP` staging tables and pgstac's
  own upsert functions, no DDL (ADR 0001-compatible). EXTRACT failure or a
  validation failure marks the members `failed`; a missing collection is a
  permanent `failed` (`CollectionMissing`); any other upsert error propagates
  so the job retries. On success the members go `itemized` and post-ingest
  runs. See [ADR 0006](../../docs/decisions/0006-ingest-metadata-and-upsert.md)
  for the library choices (pinned `rio-stac`/`pystac`/`rasterio`/`defusedxml`/
  `stac-pydantic`/`pypgstac[psycopg]`, why the rasterio wheels need **no
  Dockerfile change** (bundled GDAL, no system install), and why the
  `pgstac` image is pinned to `v0.9.11` to stay in lockstep with the pinned
  `pypgstac` client).
- **post-ingest** (`ingest/postingest.py`) — `leave` (default) no-ops,
  `delete` removes the source files, `move:<path>` copies then deletes.
  Non-fatal: a failed source cleanup is logged but never fails the job or
  reverts the ledger (the item is already catalogued).

`jobs/ingest.py` registers each stage as a queue task and chains them,
idempotent against the `ingest_files` ledger throughout.

## Delivery (Phase 5)

Event-driven push of catalog items to delivery destinations (ROADMAP §6.4). A
pgstac item change is captured by the app-owned outbox trigger into
`stac_higher.item_events` (migration 007,
[ADR 0007](../../docs/decisions/0007-outbox-trigger-ownership.md)); the pipeline
drains the outbox, matches delivery associations, and copies asset bytes to the
destination:

```
pgstac item change → item_events (trigger) → dispatch → deliver
```

- **dispatch** (`dispatcher/loop.py`, `dispatcher/repo.py`) — the
  `pipeline.dispatch_poll` periodic job (`* * * * *`) claims pending outbox rows
  (`FOR UPDATE SKIP LOCKED`, id order), skips `delete` events (deletions never
  propagate, §6.4), reads each item via `pgstac.get_item`, matches enabled
  `direction='deliver'` associations (`delivery/matcher.py`: CQL2 `item_filter`
  + `asset_keys`), and groups the matches into one batched `pipeline.deliver`
  job **per association**. It enqueues **before** marking the outbox rows
  processed (at-least-once; a failed enqueue leaves them pending). Slice C swaps
  the poll for a `LISTEN`-woken loop.
- **cube sinks** (`jobs/cubes.py`, `cubes/repo.py`; virtual cube spec §5) —
  an `insert` event on a collection with enabled cube sinks writes one
  `cube_appends` ledger row per sink (`ON CONFLICT DO NOTHING`; no datetime →
  `skipped: no_datetime`) and enqueues `pipeline.cube_append {cube_sink_id}`
  with `lock` = `queueing_lock` = `cube:{id}`, before the event drains. A
  second enqueue while one is waiting comes back `Enqueued(coalesced=True)`,
  never an exception. `pipeline.cube_kick` (`*/5 * * * *`) first requeues any
  `cube_append` a dead worker left `doing` (`QueueBackend.retry_stalled`;
  heartbeat silent 300 s, the workers' prune horizon too; one job is
  requeued at most 3 times), which would otherwise hold its sink's lock
  forever (since #227 the minute stalled-job recovery covers these jobs too), then re-enqueues sinks with `pending` rows older than 2 minutes.
  The cap is per job, not per sink: crash-loop protection for a sink's work
  belongs on its ledger rows (`cube_appends.attempts`, Z-4). `cube_append`
  claims ≤ 50 pending rows and appends their headers virtually to the cube's
  Icechunk repository in one commit (`cubes/append.py`); a source read that
  fails in transit (NODD 5xx, timeout, DNS) stops the batch and ends the job
  without failing the row, and the next 5-minute `cube_kick` retries it (only
  the oldest failed row keeps its attempt, I-145).
  `pipeline.cube_maintain` (`23 * * * *`) enqueues one
  `pipeline.cube_maintain_sink` per enabled sink under the same `lock`, with
  its own `queueing_lock` `cube-maintain:{id}` (`cube_kick` recovers a stalled
  one too; the age trim makes it the sink's second writer, ADR 0023). It prunes the
  ledger (terminal rows > 7 days), and on a sink with a window it age-trims
  a stopped source, then expires and garbage-collects snapshots
  (`cubes/maintain.py`). It republishes the recorded tip, records
  `last_maintenance` (`docs/monitoring.md`), then enqueues
  `pipeline.cube_measure_sink`, which takes no lock (`queueing_lock`
  `cube-measure:{id}`) and merges the per-kind sizes into the current summary.
  The pipeline never writes `cube_sinks.updated_at` (the app's version, #98).
- **deliver** (`delivery/worker.py`, `delivery/repo.py`, `jobs/dispatch.py`) —
  the `pipeline.deliver` task loads the destination connection, builds its
  adapter, and runs each item through `deliver_item`: resolve each asset's
  source bytes (canonical `platform.get_object`, the ingest source adapter for
  reference-mode assets, or an S3→S3 server-side copy — see below), render the
  destination path (`delivery/path.py` — `{collection} {item_id} {filename}
  {yyyy} {mm} {dd}` tokens, UTC dates), apply the association's
  `on_update`/`overwrite` policy, write atomically via `adapter.put_atomic`
  (S3 direct PUT; SFTP/FTP `.part`→`move`) or `adapter.copy_object_from` for a
  server-side copy, write any payload sidecars, and record a
  `stac_higher.delivery_log` row (`pending`→`delivering`→`delivered`, or
  `failed`). A per-item failure marks that row `failed` without aborting the
  batch (retry → dead-letter is B-iii).

Ownership (ADR 0001): the pipeline reads `collection_connections`/`connections`
+ pgstac items and writes `delivery_log` plus (M2-A) the
`collection_connections.flow_stats` telemetry column — in the same transaction
as each `delivery_log` status change, never touching `updated_at` (that column
means "user edit"); the app owns the DDL (migrations 007, 008 + 009).

**Slice B-i scope:** canonical bytes → S3/MinIO destination, live-verified
2026-07-21.

**Slice B-ii scope (done; live-verified 23/23 on 2026-07-22):**

- **`delivered_assets`** (migration `009_delivery_log_delivered_assets`) —
  `delivery_log.delivered_assets` jsonb, a per-asset `{fingerprint, size,
  filename}` map. Fingerprints are `sha256:<hex>` (streamed) or
  `etag:<etag>/<size>` (server-side copy) — the two kinds compare unequal, so
  a transfer-path switch costs at most one redundant redeliver (I-47).
  `upsert_pending`'s redelivery conflict branch resets `attempts = 0` —
  resolves I-44.
- **`on_update`/`overwrite`** (`delivery/worker.py`) — an item-level
  `on_update` gate (`ignore` fires once per item, keyed off a prior
  `delivery_log` row's status, never the outbox `op` — I-37) and a per-asset
  log-based `overwrite` policy (`never`/`always`/`if_newer` against
  `delivered_assets`, no destination round-trip).
- **Payload sidecars** (`delivery/payload.py`) — a coreutils-format checksum
  per written asset (`{filename}.{algo}`), the item JSON rewritten on every
  processed event (`{item_id}.json`), and a completion marker
  (`{item_id}.done`, a JSON manifest) written **last**, only when something
  was actually written.
- **Reference-mode source** — bytes read through the ingest source
  connection's adapter: ledger-first (`DeliveryRepo.load_reference_sources`
  over `ingest_files`), the adapter built lazily per connection
  (`build_adapter`, decrypting only when invoked) and cached per item — no
  HTTP client.
- **S3→S3 server-side copy** (`delivery/transfer.py`) — `can_server_side_copy`
  gates on an s3 destination whose endpoint normalizes equal to the
  platform's `STAGING_S3_ENDPOINT` (both `None` = real AWS; a malformed
  endpoint degrades to streaming), computed once per job in
  `jobs/dispatch.py`; `S3Adapter.copy_object_from` performs the `CopyObject`,
  falling back to streaming on failure. A `sha256` payload checksum forces
  streaming (no hash without the bytes); `md5` can ride a single-part
  object's ETag (`platform.head_object`), but a multipart ETag isn't an md5
  and falls back to streaming too.

Pipeline suite 306 passed/2 skipped, ruff clean. Code done, live verification
pending (a later lead-only task) — not yet claimed live-verified.

Deferred to **Slice B-iii**: retry → dead-letter, per-connection concurrency
caps, and live SFTP/FTP destination runs. See
[`../../docs/ISSUES.md`](../../docs/ISSUES.md) I-43, I-45, I-47.

## Finalize (Phase 7, P7-E)

The ADR 0014 producer-parameterized staging→canonical seam
(`src/pipeline/finalize/`): push-ingest is the first caller, Phase 9 process
runs plug in without a parallel path.

- **Seam** (`seam.py`) — `FinalizeRequest {producer, staging_prefix,
  output_collections, items, provenance}` → `FinalizeResult {upserted,
  rejected}`. The neutral steps (`steps.py`: platform pre-flight → rewrite →
  validate → checksum → copy-verify move → upsert restricted to
  `output_collections` → delete staged originals) contain **no producer
  branching** — a source-level test pins it. Producer differences live in the
  request plus a *resolver*/*recorder* pair registered per producer.
- **Push producer layer** (`push.py`) — the resolver claims the
  `staged_uploads` row (`pending → finalizing`, item-bound; concurrent
  duplicates and already-terminal rows no-op with a `stale_claim`
  metric/log) and enforces the §4.2 admission rules (single session both
  directions, minted-for-this-collection, unbound-or-bound-here); the
  recorder stamps the verdict and applies the §6.3 op-discriminated
  rejection outcome: **insert → delete** (GC-marking the canonical prefix
  first when bytes already moved — ADR 0011), **brokered update → restore**
  the `prior_item` snapshot (`restored: true`), **direct update →
  leave-broken**. A sweep-recovery run (no recorded op) takes the
  conservative branch: restore if a snapshot exists, otherwise leave —
  never delete.
- **Validation** — `stac/validate.py`, the exact gate ITEMIZE uses (lifted
  from `ingest/itemize.py`; §6.2 — pushed and polled items pass identically).
- **Jobs** (`jobs/finalize.py`) — `pipeline.finalize` (payload
  `{upload_id, collection_id, item_id, event_op}`, enqueued by the P7-F
  dispatcher before draining the staged event) and the five-minute
  `pipeline.finalize_sweep` (§6.4: expire `pending` past
  `created_at + STAGING_TTL_SECONDS` — the §4.1 governing clock — and
  requeue stale `finalizing` claims).
- **Ledger clock** — `jobs/staging_cleanup.py` now skips `staging/` prefixes
  whose ledger row is non-terminal and younger than the TTL (no-row prefixes
  keep the mtime rule; an unreadable ledger skips the tick — never delete
  blind).
- **Metrics** (§9) — `pipeline_finalize_items_total{producer, outcome}` and
  `pipeline_finalize_bytes_total{producer}`; the job/sweep get
  run/duration/outcome from the central `instrument_handler` wrap.

## Image scans (C-2)

`pipeline.image_scan_drain` (`* * * * *`, `jobs/image_scans.py`) fails scans
stalled past the policy timeout + 600 s, then claims one pending
`image_scans` row (deployment-wide cap `IMAGE_SCAN_CONCURRENCY`), launches
the scanner through the executor with an STS credential for
`scans/{image_id}/{scan_id}/`, reads `result.json` back as untrusted data
(`pipeline/images/drain.py`: it must name this scan's image, tag, kind,
prefix and platform), evaluates it against the policy and transitions the
image: pass -> `approved`, fail -> `rejected` (admission) or `flagged`
(rescan of an approved image, unless an exception is live), failure ->
`scan_failed`. A transient scanner or registry fault ends the same way, in
`scan_failed` — there is no automatic retry; the operator re-requests a
rescan. A second add of an already-known digest folds into the existing row
(the folded scan is recorded with kind `admission`, even though spec §9.1
calls it a rescan): the triggering scan row is re-pointed at the existing
image (`image_scans.image_id` updated in place — the scan row itself is
kept, not deleted), and only then is the now scan-less provisional
`container_images` row deleted. The scan id from the original 202 still
resolves, under the existing image's id, matching spec §9.1 ("the client
follows the scan id from the 202, whose `image_id` is authoritative once the
scan is `done`") — C-3's `getImageScan`
(`app/src/lib/images/storage.ts`) resolves a scan by `image_id = $1 OR the
image $1 no longer exists`, so after a fold the scan is still found by its
scan id under BOTH the existing image's id and the deleted provisional one;
only the provisional image's own detail GET (`/api/images/<provisional
id>`) 404s. The scanner's registry credential (the
group's, or the deployment Docker Hub one) is resolved into the scanner
container's own environment at launch and stays there until the container
is reaped, the same posture as any run's `secret_ref` injection (spec
§6.2). The orphan reaper judges scanner containers
(`stac-higher.run-kind=image_scan`) against `image_scans`, never
`process_runs`. Two operational notes: (i) with no `CREDENTIALS_MASTER_KEY`
set, an admission scan of a private image fails fast as `could_not_start`
and leaves the image `scan_failed` -- there is no automatic retry, unlike
the launch path, which requeues the same missing-key condition instead of
dying (`registry_auth.RegistryAuthUnavailable` is launch-time
infrastructure); the operator re-requests a rescan once the key is set.
(ii) The image write (`record_admission` / `record_rescan` /
`merge_admission`) and the scan row's `finish_scan` are separate
transactions, so a crash between them can leave `last_scan_id` pointing at
a scan the stall sweep later fails -- the image keeps its transitioned
status, but its `last_scan_id` then names a `failed` scan rather than the
`done` one that actually produced it.

**C-4.** `pipeline.image_rescan_tick` (`15 * * * *`, `jobs/image_scans.py`,
`images/lifecycle.py`) first expires admin exceptions: it re-evaluates the
latest stored scan against the current policy, clears the four
`exception_*` columns, and on a fail goes `flagged`. The UPDATE and its
`audit_log` row (`exception_expired`, actor `pipeline`, empty `actor_groups`
— visible in admin audit views only) are one statement, compare-and-set on
`(status, exception_expires_at)`. It then inserts one `rescan` row
(`requested_by = pipeline`) per approved/flagged image older than
`rescan_interval_hours` with no open scan (`FOR UPDATE SKIP LOCKED`); the
tick and the app's "Rescan now" serialize on that lock, though a narrow
snapshot race can still add one redundant rescan. On a rescan the drain
stores the diff against the image's previous scan (`images/diff.py`) and
HEADs the tag itself (`images/drift.py`: `resolve_pinned`, the image's pull
credential, HTTPS only, never fatal), writing
`tag_current_digest`/`tag_checked_at` when the registry answered. Before
each drain tick, `images/alerts.py` reconciles `process_image_flagged`.
`history_retention` runs the scan retention leg (`images/retention.py`).
Pulled user images are still never removed from the daemon (I-137).

## Develop

Requires [uv](https://docs.astral.sh/uv/) (falls back to `python3 -m venv` +
`pip install -e ".[dev]"`).

```sh
cd services/pipeline
uv sync --extra dev      # create .venv and install
uv sync --extra dev --extra stactools   # + the built-in extractor library's eleven
                                        #   packages (X-2): tests/test_stactools_adapters.py
                                        #   skips without them; CI installs them
uv run pytest            # unit tests (no database needed)
uv run ruff check .      # lint
uv run pipeline          # run the service (needs Postgres per DATABASE_URL)
```

DB-integration tests auto-skip unless `DATABASE_URL` is set:

```sh
DATABASE_URL=postgresql://username:password@localhost:5433/postgis uv run pytest
```

## Health endpoint

`GET /health` on `HEALTH_PORT` returns `200` when the queue backend is
reachable and the workers are not stuck (`liveness`, below), `503` otherwise:

```json
{
  "service": "pipeline",
  "version": "<x.y.z>",
  "status": "ok",
  "queue": { "backend": "procrastinate", "reachable": true, "error": null },
  "heartbeat": { "count": 3, "last_run_at": "2026-07-14T12:00:00+00:00" },
  "liveness": {
    "heartbeat": { "stale": false, "waiting_for_slot": false, "age_seconds": 41, "threshold_seconds": 300 },
    "queues": {
      "default": { "capacity": 8, "in_flight": 3, "youngest_age_seconds": 2, "window_seconds": 3300, "stuck": false },
      "bytes": { "capacity": 4, "in_flight": 4, "youngest_age_seconds": 12, "window_seconds": 1800, "stuck": false }
    }
  },
  "db_pool": {
    "database:5432/postgis": {
      "pool_min": 2, "pool_max": 16, "pool_size": 4,
      "pool_available": 3, "requests_waiting": 0
    }
  },
  "image_policy": { "file": "/app/share/image-policy/default.json", "ok": true, "version": 1, "error": null },
  "executor": { "name": "kubernetes", "reachable": true, "error": null }
}
```

`liveness` (#329) holds the two conditions that mean the workers are stuck.
Either one makes `/health` a 503:

- **`heartbeat.stale`**: the every-minute heartbeat job has not run for
  `HEALTH_HEARTBEAT_STALE_SECONDS` (counted from process start until its
  first tick). The `default` queue is not taking jobs, or the periodic
  deferrer has stopped.
  It does not count while `heartbeat.waiting_for_slot` is true: every
  `default` slot is busy, so the tick (which runs on that queue) is waiting
  behind long jobs. That is a busy pipeline; `queues.default.stuck` fails it
  if no slot ever frees.
- **`queues.<name>.stuck`**: every slot of the queue is busy and the youngest
  running job started longer ago than `window_seconds` (the queue's longest
  job timeout plus `HEALTH_SLOT_GRACE_SECONDS`), so no slot has turned over
  in that time. A job cannot legitimately outlive its timeout, so this means
  cancellation is not working. A full queue whose jobs keep finishing is
  healthy. The numbers come from this process's own record of its running
  jobs (`queue/slots.py`), not from the database.

`GET /livez` is the Kubernetes liveness probe: `503` only for what a restart
fixes. It returns the same `liveness` block with `status` (`ok` | `stuck`)
and `database` (`reachable` | `unreachable`). A stuck queue always fails it.
A stale heartbeat fails it only while the queue database is reachable: during
a database outage the tick cannot run and a restart would not help, so
`/livez` stays `200` (and `/health` is `503`). A failing check logs one
WARNING (`liveness check failed`) with the numbers, so the reason survives the
restart. A restart drains for 25 s, then aborts the jobs still running;
Procrastinate requeues those per their retry settings and transfers come back
through their stall sweeps. The heartbeat check assumes **one pipeline
replica** (the chart pins it): see the module docstring of `health.py`.

`db_pool` (M3-B) reports `psycopg_pool` stats per database, keyed by a
redacted DSN identity (`host:port/dbname` — never the user or password). It is
`{}` until the first pooled connection is opened, and it does **not** affect
the 200/503 decision: the queue's own `check_connection()` is the database
liveness signal, and an idle process with no pool is healthy. Cumulative
counters (`connections_num`, `requests_num`, `requests_queued`, `usage_ms`)
appear only once they are non-zero. `pipeline_jobs_in_flight{job}` on
`/metrics` is the in-process evidence that the job slots are in use (M3-D):
at most 8 across the `default` jobs and 4 across `ingest_fetch` /
`ingest_itemize` / `deliver`.

`image_policy` (C-2) names the image policy file and whether it parses. It
does **not** affect the 200/503 decision: inline processes do not need it,
and a broken policy already fails closed where it matters (no scan runs, no
user-image run launches).

`executor` (K-5) names `PROCESS_EXECUTOR` and whether the executor answers:
Docker lists its run containers; Kubernetes lists one Job (which also proves
the Role) and checks the runs namespace's default-deny NetworkPolicy, so a
missing policy shows here by name. Probed at most every 30 s, 5 s budget.
Informational: it never affects the 200/503 decision.

## Connection pooling (M3-B)

Every repo statement checks out of a process-wide `psycopg_pool.AsyncConnectionPool`
(`src/pipeline/db/pool.py`), keyed by DSN and opened lazily on first use.
Before M3-B each repo method forked its own backend — 4.19 ms measured, ~14
per ingested item, ~420 connections/s at the M3 budget (scoping notes M3-S-D).

- Each pooled connection runs the two pgstac session GUCs once, when it is
  created (`configure=configure_pgstac_session_async`, spec §4.2; ADR 0020,
  `docs/decisions/0020-pgstac-session-guc-pairings.md`). They are harmless on
  the non-pgstac statements the repos issue.
- `pool.connection()` commits on success and rolls back on exception, exactly
  as a directly-opened connection does — transaction boundaries are unchanged.
- **Not pooled, deliberately:** Procrastinate's `PsycopgConnector` (it owns
  its own pool); the dispatch listener's dedicated autocommit LISTEN
  connection; `ProcrastinateQueue.setup()` / `check_connection()` — the first
  runs before anything else exists, the second *is* the health probe; and the
  pgstac queue drainer (`stac/query_queue.py`), because `CALL
  pgstac.run_queued_queries()` COMMITs inside itself and Postgres refuses that
  inside a transaction block, so it needs an autocommit connection.
- The pgstac UPSERT path keeps a separate **sync** pool (M3-A,
  `writer_pool()` / `WRITER_POOL_MAX = 4` in `stac/pgstac_writer.py`):
  pypgstac is synchronous, runs inside `asyncio.to_thread`, and sets
  `autocommit=True` on its checkouts. Both pools carry the same GUCs through
  the same `db/pgstac_session.py` hook.
- `main.run()` closes both pools in its `finally`, before `queue.aclose()`.
- The pool warms lazily on first use, and that warm-up is bounded by
  `POOL_OPEN_TIMEOUT_SECONDS` (10 s, `pipeline/db/pool.py`). A
  `PoolTimeout("pool initialization incomplete after 10 sec")` raised at first
  use means the database or the `configure` hook is failing (psycopg_pool
  logs the cause at WARNING) — a different thing from the 30 s checkout
  timeout above, which means the pool is undersized.

Measured on the compose stack, `loadgen --label m3b`, 900 items at 30/s,
`--mode copy --metadata defaults_only`, `pg_stat_database.sessions` delta per
catalogued item: **19.5 → 0.10 new backend sessions per item** (2026-09-09
baseline on the pre-pool M3-A build; 2026-09-14 pooled build — 17,570 → 92
sessions for the same 900 items; the pool held its two warm connections for
17,895 checkouts with `requests_waiting: 0`). `ingest_fetch` mean 24 → 12 ms,
`ingest_itemize` 32 → 9 ms; the pipeline kept pace with the 30/s feed where the
baseline lagged at 21–24 items/s. Laptop numbers — they rank the fix, they are
not platform capacity.

## Concurrency (M3-D)

One process, two Procrastinate workers, twelve job slots (`WORKER_CONCURRENCY`):

| queue | slots | jobs | why |
|---|---:|---|---|
| `default` | `WORKER_CONCURRENCY - WORKER_BYTES_CONCURRENCY` (8) | every periodic tick, DISCOVER, GROUP, dispatch, backfill, finalize, process triggers/runs/finalize, GC, notify, drains | metadata and SQL; the memory budget never caps them |
| `bytes` | `WORKER_BYTES_CONCURRENCY` (4) | `pipeline.ingest_fetch`, `pipeline.ingest_itemize`, `pipeline.deliver` | the jobs that hold object bytes (FETCH's stream buffers, delivery's transfer) or a GDAL block cache (EXTRACT) |

Two workers rather than one semaphore because a slot a FETCH holds while
waiting on an in-process semaphore is still a slot: only a worker that claims
just its own queue leaves the other queue's slots free. Both workers run a
periodic deferrer; the second defer of every tick hits the
`UNIQUE (task_name, periodic_id, defer_timestamp)` row and is logged by
Procrastinate as already deferred — one execution per tick, as before, and
every periodic runs on `default` (they are registered without a queue).
Neither worker installs its own signal handler (asyncio's
`add_signal_handler` replaces rather than layers, so the second would steal
SIGTERM from the first): `ProcrastinateQueue.run_worker` owns one handler that
cancels both, waits out both graceful drains whichever ends first, and does
the same on an outer cancellation or a crash of either worker — the pools are
never closed under an in-flight job. The process-level exit on one SIGTERM
(the health server and the NOTIFY listener stopping with the worker) is M3-J
(#37).

**Memory.** For the ingest byte path (M3-C):

```
peak RSS ≈ 255 MiB + ((GDAL_CACHEMAX + 16 MiB VSI cache) + (FETCH_TRANSFER_CONCURRENCY + 1) × FETCH_CHUNK_BYTES) × WORKER_BYTES_CONCURRENCY
         = 255 MiB + 120 MiB × 4 ≈ 735 MiB with the defaults
```

The multiplier is the `bytes` queue's slots, because only its jobs hold
buffers. **That formula is asset-size-independent for FETCH and the located
EXTRACT read only.** `pipeline.deliver` still reads each canonical object
whole before hashing and writing it (I-134; streaming it is M3-K, #38), so
while that holds the honest envelope per `bytes` slot is the LARGER of the
120 MiB buffer term and the largest asset the deployment delivers — about
1.25 GB at the 250 MB size tier with 4 slots. Process input staging on
`default` also buffers whole inputs, bounded per run by its own 4-way
semaphore (I-91). Raise `WORKER_BYTES_CONCURRENCY` when the byte-realistic
mix needs more than four transfers in flight (S-C: ~10 slots for 30 items/s
of 34 MB streamed objects; ~3 when the server-side copy gate allows) and size
the container from the formula. `WORKER_CONCURRENCY` is the total;
`DB_POOL_MAX >= WORKER_CONCURRENCY + 6` or the process logs a WARNING at
startup and callers wait on the pool under load.

**Connections.** Per pipeline process, worst case: the repo pool
(`DB_POOL_MAX`, 18) + Procrastinate's own pool (`WORKER_CONCURRENCY + 4`, 16)
+ the pgstac writer pool (4) + one standalone LISTEN connection per worker (2)
+ the dispatch LISTEN connection (1) + K-4's cancel LISTEN connection (1) +
the health probe (1) = **43**. The rest
of the compose stack holds about 28 (the STAC API, titiler, tipg, the app), so
Postgres's default `max_connections = 100` fits one pipeline replica; a second
needs `max_connections` raised or the pools trimmed. Idle, the pools hold
their `min_size` only (2 + 2 + 1).

**The FETCH claim.** `ingest_files` settled → fetching is a single
`UPDATE … WHERE id = %s AND status = 'settled'` (`IngestRepo.transition_ledger`;
`rowcount = 0` means another worker won the row and this one skips it). S-C's
audit found this the only ledger transition that was a read-then-write guard
rather than a claim; every other leg was already `FOR UPDATE SKIP LOCKED` or a
single conditional statement. Two overlapping FETCHes for one group (GROUP
re-emitting before FETCH ran, or two overlapping GROUP ticks) now store the row
once instead of fetching the same bytes twice and bumping the rollup twice.

**`flow_stats` batching (spec §7.4).** ITEMIZE's per-item bump goes to the
process `FlowStatsBatcher` (`flow/batcher.py`) and the association row is
written once per association per `FLOW_STATS_FLUSH_SECONDS` — the DISCOVER
shape (one rollup per tick) applied to ITEMIZE. The row lock behind
`bump_flow_stats` measured flat at ~460 bumps/s per association (S-D): not a
ceiling at 30 items/s, but a serialization point every concurrent ITEMIZE on
one association would queue behind. Counts are exact; `last_activity_at` /
`last_error_at` trail by at most one interval; a crash loses at most one
interval of telemetry, never a row. DISCOVER's bump and the delivery repo's
in-transaction rollup are unchanged (delivery batching is M3-E, cut) — but
both rollups lock the association row `FOR NO KEY UPDATE`, never `FOR
UPDATE`: the ledger inserts in the same transaction already hold the row's
foreign-key share lock, and the strong lock deadlocks against another
transaction's share lock (I-135).

**Blocking calls.** Every blocking call in the worker is `asyncio.to_thread`
(boto3, rasterio, pgstac). `main.run()` sizes the loop's default executor to
`max(WORKER_CONCURRENCY + 4, min(32, cpus + 4))` threads: the stdlib default
would be a hidden ceiling below the slots on a small container, and on a
large host it is the higher number, so it stays the floor. Some jobs fan out
more than one thread (process input staging, the health sweep); they queue on
the executor rather than deadlock, since no pooled thread waits on another
`to_thread` result.

**Shared in-process state under 12 concurrent jobs** — the review spec §5/§8
asked for beyond S-C's database-level audit:

| state | where | shared how | verdict |
|---|---|---|---|
| async repo pool registry | `db/pool.py` `_pools` + `asyncio.Lock` | one pool per DSN, double-checked under the lock; sized `DB_POOL_MAX` | safe; the pool is the bound |
| pgstac writer pool registry | `stac/pgstac_writer.py` `_POOLS` + `threading.Lock`, `WRITER_POOL_MAX = 4` | sync pool used from `to_thread`; at most 4 upserts in flight | safe; ITEMIZE (≤ 4 on `bytes`) alone can fill it, so a concurrent finalize / process-finalize upsert waits `pool.timeout` — watch for `PoolTimeout` in a load run before raising it |
| Procrastinate connector pool | `PsycopgConnector`, `min_size 2 / max_size WORKER_CONCURRENCY + 4` | claims, finishes, heartbeats and in-handler `enqueue`s; job work itself uses the repo pool | safe; 2 of the connections are the workers' LISTENs (standalone, outside the pool) |
| boto3 clients | `storage/platform.build_platform_client`, `connections/adapters/s3.py` | built per job handler / per adapter instance; never module-level | safe (boto3 clients are also documented thread-safe) |
| GDAL / rasterio | `ingest/raster_io.open_raster` | `rasterio.Env` per open; GDAL's block cache is one **process-global** cache bounded by `GDAL_CACHEMAX`, thread-safe | safe; the per-slot term in the formula over-counts it, in the safe direction |
| Prometheus registry | `metrics.REGISTRY` | module-level, client-library locking | safe |
| heartbeat state | `jobs/heartbeat.STATE` | single writer (the periodic, `queueing_lock`) | safe |
| flow_stats batcher | `flow/batcher.FLOW_BATCHER` | event-loop-only callers, no threads | safe by construction |
| process input staging | `process/staging.py` own `asyncio.Semaphore` | per run | safe; runs stay on `default`; buffers whole inputs (I-91) |
| delivery transfer | `delivery/worker.py` `_stream_canonical` | per job; whole object in memory | bounded by the 4 `bytes` slots, not by asset size (I-134, M3-K) |
| `global` statements | none in `pipeline/` outside `loadgen/fixtures.py` | — | — |

**Measured** on the compose stack, 2026-09-21, `loadgen --label m3d…`,
`--mode copy --metadata defaults_only --deliver`, 64 KiB opaque assets, the
pipeline restarted before the run (laptop numbers — they rank the change, they
are not platform capacity; the harness and its preconditions:
`src/pipeline/loadgen/README.md`):

| measure | result |
|---|---|
| saturation ingest (2000 items offered at once) | **84.8 items/s** — all 2000 itemized in 23.6 s (M3-B kept pace with 30/s; the pre-pool baseline lagged at 21–24/s) |
| sustained 30 items/s for 60 s (1800 items) | every DISCOVER minute-batch cleared inside its minute (ingest bursts of 36–71 items/s) |
| container RSS | peak 142.5 MiB, flat 131–143 MiB across every window (72 MiB idle) |
| `pipeline_jobs_in_flight` | `bytes` max 4 of 4, `default` max 2 |
| double-FETCH check | `flow_stats` items = files = pgstac items on every label |
| repo pool (`DB_POOL_MAX` 16) | grew to 14; `requests_waiting` 0; 104 of 100,580 checkouts queued; `PoolTimeout` 0 |
| delivery, after I-135 | 1800/1800 delivered, 0 retries across 555 `deliver` jobs, job mean 0.093 s, bursts to 54 items/s |
| G-3 concurrency check | 120 process runs for 300 items, every run `attempts = 1` |

Before the I-135 fix the same sustained run failed 48 `deliver` jobs
permanently and retried 190 more on `DeadlockDetected`, and the `deliver`
mean read 0.5–0.6 s — that figure was deadlock wait, not delivery work. A
retried attempt logs at INFO (`job_error_retry`), not ERROR: read the Postgres
log for `deadlock detected` and `procrastinate_events` for retries, not just
the pipeline's error lines. The full run record is the "M3-D landed" comment
on PR #22.

## Queue-table retention (M3-G)

Procrastinate keeps every finished job and its ~3 events unless told
otherwise (S-F measured ~660 B/job — ~7 GB/day at the M3 budget, on the
catalog's instance). Two settings bound it: `QUEUE_DELETE_JOBS`
(`successful` — both workers delete a succeeded job the moment it finishes;
`never` keeps everything, `always` keeps nothing) and the hourly
`pipeline.queue_retention` tick (`:41`), which prunes succeeded / cancelled /
aborted stragglers older than `QUEUE_RETENTION_HOURS` (24) and failed jobs
older than `QUEUE_FAILED_RETENTION_HOURS` (720 = 30 days; `0` keeps failures
forever). Failed jobs are the history an operator debugs from — the default
keeps them for a month, never deletes them at finish. `GET :8083/metrics`
exposes `pipeline_queue_jobs_rows{status}` after every tick and
`pipeline_queue_jobs_pruned_total{status}`; at steady state `succeeded` stays
near zero. M2-G's `history_retention` (ADR 0012) covers the application's
tables only.

## Memory envelope (M3-C)

Worker memory no longer scales with asset size. Two paths changed:

- **EXTRACT** opens rasters in place through GDAL (`/vsis3/<bucket>/<key>`
  under the platform's or the source connection's session — `ingest/raster_io.py`,
  `MemberByteSource.locate`) instead of buffering the object into a
  `MemoryFile`. GDAL's block cache does the reading and `GDAL_CACHEMAX` caps
  it. SFTP/FTP sources cannot be located and keep the buffered read (I-83). A `/vsi*` open also pins a per-handle VSI cache of up to 16 MiB (one per in-flight ITEMIZE), set by `VSICURL_TUNING` in `raster_io.py` (I-129).
- **FETCH** (copy mode) server-side-copies when the platform's keys can read
  the source bucket on the same endpoint (`ingest/transfer.py`, the delivery
  path's `can_server_side_copy` gate), and otherwise streams a multipart upload
  whose buffers are `≈ (FETCH_TRANSFER_CONCURRENCY + 1) × FETCH_CHUNK_BYTES`
  (below). A failed copy falls back to streaming.
  `pipeline_ingest_fetch_transfers_total{mode}` counts which path ran.

The asset collector (M3-F) holds one round of listings — at most
`GC_COLLECT_MARKS` × ~1.5 keys × ~120 B ≈ 2 MB — a fixed term, independent of
the backlog.

Per-worker peak RSS, S-E's formula with these settings:

```
255 MiB + ((GDAL_CACHEMAX + 16 MiB VSI cache) + (FETCH_TRANSFER_CONCURRENCY + 1) × FETCH_CHUNK_BYTES) × WORKER_BYTES_CONCURRENCY
= 255 MiB + (80 + 40) MiB × bytes slots      → ~735 MiB at M3-D's default 4
```

The multiplier is `WORKER_BYTES_CONCURRENCY` (M3-D: the `bytes` queue's
slots — see "Concurrency"), because only that queue's jobs hold buffers. Size
a deployment by that line for the ingest path; delivery still buffers whole
objects (I-134), so until M3-K the per-slot term is the larger of 120 MiB and
the largest delivered asset. A reference-mode
`/vsis3` read puts the connection's decrypted credentials into a GDAL session
(built inside `S3Adapter.gdal_location`, never logged) — the same keys the
worker already decrypts for boto3, in one more place.

- `GDAL_CACHEMAX` accepts an **integer number of MB only**. GDAL's own `25%` /
  `512MB` forms are NOT accepted: `Settings.from_env` raises on them, and a
  non-numeric value in a `RasterLocation`'s options makes `open_raster` raise
  `ValueError` (it converts MB → bytes for rasterio at its single coercion
  point; builders write `str(settings.gdal_cachemax_mb)`).
- The streamed FETCH upload's real in-memory bound — already folded into the
  formula above — is `≈ (FETCH_TRANSFER_CONCURRENCY + 1) × FETCH_CHUNK_BYTES`,
  not the naive `FETCH_CHUNK_BYTES × FETCH_TRANSFER_CONCURRENCY` product:
  s3transfer buffers `max_in_memory_upload_chunks` chunks plus one submission
  chunk for a non-seekable body, and `upload_stream` pins
  `max_in_memory_upload_chunks` to the concurrency. With the defaults that is
  ≈ 40 MiB, not 32.
- Two `locate()` call sites differ on purpose: `_best_effort_raster_geometry`
  swallows a raising `locate()` (the I-27 "never raises" layer falls back to
  bytes / no geometry), while `build_item`'s `raster_auto` branch lets it raise
  — there a raise is equivalent to the `read()` it replaces.
- If `awscrt` is ever installed, boto3 may pick the CRT transfer manager,
  which ignores `TransferConfig` (the whole chunk/concurrency envelope); it is
  not a dependency today — pin `preferred_transfer_client="classic"` if that
  changes.
- Reference-mode `locate()` does one blocking pinned-endpoint resolve per
  raster item on the event loop (allow-listed hosts skip DNS).
- `S3Adapter.copy_source` returns a source for anonymous (public-bucket)
  connections too, so each such member pays one failed server-side copy and a
  WARNING before falling back to the stream — expected noise on public NODD
  ingest.
## Hardware profiles (K-1)

A run asks for hardware by naming a **profile** the deployment defines plus
CPU/memory/GPU counts within its bounds (process-compute spec §3, ADR 0019).
The profile document is one JSON file both runtimes read
(`PROCESS_HARDWARE_PROFILES_FILE`; the image copies
`infra/hardware-profiles/local.json` to `/app/share/hardware-profiles/` through
the `hardware` named build context; unset means the repo checkout). The app
validates it strictly at deploy time and serves it minus each profile's
`backend` block on `GET /api/processes/hardware-profiles`; the pipeline
re-checks the revision's `hardware` block at launch (`check_hardware_bounds`)
and a run outside its profile — or naming a profile this deployment lacks —
dies with the bound in its error, before inputs are planned or credentials
minted. `RunSpec` carries `cpu`, `gpu_count`, the resolved `profile` and a
`priority` (`interactive` for a UI test run, `triggered` otherwise; unread
until Kueue, K-5/K-6).

K-3 consumes `backend.docker` (`docker_backend()`, lenient: an absent block
is unbounded with no device requests, a malformed one is a dead run naming
the profile). `DockerExecutor` sets `NanoCpus` from a process run's `cpu`
(image scans stay uncapped), and for `gpu_count > 0` sends the profile's
`device_requests` with `Count` = `gpu_count` — only when `GET /info` on the
socket proxy (`INFO=1`, read-only, cached per executor once it succeeds)
reports an `nvidia` runtime. The launch raises `HardwareUnavailable` and the
run is `dead`, naming the profile, when: the host has no such runtime; the
proxy refuses `/info` with a 403 for a GPU run; the daemon refuses the
device driver on create or start ("could not select device driver"); or the
run's `cpu` exceeds the daemon's `NCPU` (checked up front, best effort, with
the daemon's "Range of CPUs" refusal on create as the fallback). `capacity` is the per-host concurrent-run limit per profile,
admitted in the claim itself (`repo._admit_and_claim`): under a per-profile
advisory lock, in a READ COMMITTED transaction, the claim counts admitted
runs (`running` with `executor_backend` set) and either claims the run or
leaves it `queued` as `pending_capacity` with `next_attempt_at = now + 15 s`.
Extractor runs on the default profile are exempt from the profile's
capacity and CPU cap and are admitted against their own deployment-wide
pool instead (`PROCESS_EXTRACT_MAX_RUNNING`, default 4; K-4 addendum A3).
`backend.kubernetes` is parsed with the document since K-5 (a malformed
block makes the file unusable, as `backend.docker` does) and read by the
Kubernetes executor only; on that backend the claim skips the profiles'
Docker capacities (Kueue's quota is the bound).

## Submit, then reconcile (K-4)

The executor ABC is `submit / status / cancel / logs / reap / list_launched`
plus an optional `watch()`; nothing waits on a run (`process/executor.py`'s
docstring is the contract). The claim path (`run_one`) stages, mints
credentials for `max_queue_wait + timeout + grace`, submits, records the
handle (`record_submission`, fenced on the claim stamp) and returns. Every
submitted run is then reconciled by `process/reconcile.py`: **events are
wake-ups and `status()` is the truth**, and a verdict is written only inside
`repo.collecting()`, a transaction holding the row `FOR UPDATE SKIP LOCKED`
across log capture and the verdict, with the container reaped after commit —
so the watcher, the tick and the cancel listener can race and the run is
still finalized exactly once, across a worker restart. Three wake paths run
in `main.py` beside the worker: the **run watcher** (`process/watcher.py`,
Docker `GET /events` filtered to the `stac-higher.run-id` label through the
socket proxy's `EVENTS=1`, a RESYNC on every connect), the **cancel
listener** (`LISTEN process_run_cancel`, fired by the app's cancel verb) and
the one-minute **run tick** (the backstop; it also enforces Docker's timeout
on read, R10). A run leaving `running` wakes the oldest run waiting for its
pool. The stall sweep touches only unsubmitted rows. Image scans submit and
poll `status()` in their thread (`run_to_exit`) and are ignored by the
watcher (I-124).

## Kubernetes executor (K-5)

`PROCESS_EXECUTOR=kubernetes` selects `process/kubernetes_executor.py`
through `process/factory.py`'s `build_executor(settings)`, the one place an
executor is built. It talks to the API server with the standard library
(`process/kube_api.py`; no client library). One run is one Job
`stac-run-{run_id}-{hex6}` (`stac-scan-…` for a scan; the suffix makes the
handle unique per submission) plus a Secret of the same name holding its
complete environment, owned by the Job; a private user image adds a
`{job}-pull` Secret. The manifests are pure functions
(`process/kubernetes_manifests.py`): Kueue labels, requests = limits, a
locked-down `restricted` pod (uid 10001, read-only root, memory-backed
`/tmp`, no token), the run's timeout as the POD's deadline so a timed-out
pod keeps its log, and `podFailurePolicy` failing the Job on a disrupted pod.

`status()` maps the Job, its Kueue Workload and its newest pod onto K-4's
phases: Kueue holding the Job, a preemption or a pod waiting for a node is
`pending_capacity` (no attempt spent); a pod starting or pulling is
`starting`; a ready pod is `running`; the Job's `Complete`/`Failed` is
`exited` (deadline → `timed_out`, OOM named, a pull failure after 5 minutes);
a deleted Job or a disrupted pod is `lost` (requeued, no attempt). `watch()`
merges a Job watch and a Workload watch into wake-ups and raises on a 410 or
silence so the run watcher resyncs. `cancel()` lowers a started pod's
deadline to 1 s (the pod and its log are kept until `reap`) or deletes a Job
that never started. No run starts unless the runs namespace has the
NetworkPolicy `stac-higher-runs-default-deny`; a run asking for network
access no policy can express (`inputs`, `open`, `hosts`) is refused. Kueue
owns admission, so the claim skips the profiles' Docker capacities on this
backend (the extractor pool still applies).

RBAC is `infra/kubernetes/pipeline-role.yaml`. The tests drive the executor
against a fake API server (`tests/_fake_kube.py`) that enforces that Role,
and `tests/test_kubernetes_rbac.py` fails if any grant goes unused. On a
real cluster it runs in K-6's kind leg (below).

## Kubernetes integration suite (kind, K-6, K-10, K-12)

The kind modules run the executor against a kind cluster
(`.github/workflows/kind.yml`), one leg per admission mode
(`PROCESS_K8S_ADMISSION`): `tests/test_integration_kind_executor.py` in both,
with `tests/test_integration_kind_kueue.py` on a cluster with Kueue (`kueue`)
or `tests/test_integration_kind_postgres.py` on one without it (`postgres`;
it also needs `DATABASE_URL`, a database with the app's migrations, for the
one-slot capacity test). They skip unless `KIND_INTEGRATION=1`; with it set
and a variable missing, or the cluster in the other mode, collection fails.
The executor runs as the pipeline's ServiceAccount (`stac-higher-pipeline`,
a bound token); the admin kubeconfig is used only by the harness
(`tests/_kind.py`, through `kubectl`) to inject faults and observe. On a
machine with Docker and kind, from the repo root:

```bash
scripts/kind-up.sh "$PWD/.kind"            # or: scripts/kind-up.sh "$PWD/.kind" postgres
docker buildx bake -f services/process-runtime/docker-bake.hcl runtime \
  --set runtime.tags=stac-higher-process-runtime:kind --load
kind load docker-image stac-higher-process-runtime:kind --name stac-higher
cd services/pipeline
set -a; . ../../.kind/kind.env; set +a
uv run pytest tests/test_integration_kind_executor.py tests/test_integration_kind_kueue.py -v
kind delete cluster --name stac-higher
```

For the `postgres` mode, export `DATABASE_URL` (a throwaway database: the
capacity test claims runs on it) before `kind-up.sh`, which writes it to
`kind.env`, and run `tests/test_integration_kind_postgres.py` in place of
the kueue module.

The workflow crosses the two modes with two Kubernetes versions (K-12): the
chart's floor and a current one, both pinned in `infra/kind/versions.env`.
`KIND_KUBERNETES=current scripts/kind-up.sh ...` creates the cluster on the
current node image (the default is the floor); use the matching kubectl
(`KUBECTL_VERSION_CURRENT`).

The tests share one 1-CPU quota and run serially, each starting and ending
with an empty runs namespace. The scenarios that settle K-5's open
assumptions (preemption, timeout, cancel, the Kueue webhook's denial) print
`K6-OBSERVATION` lines and append them to `$KIND_OUT/observations.jsonl`.
`scripts/kind-diagnostics.sh <dir> <admin-kubeconfig>` collects logs and
object state, never Secrets.

## Shutdown

One SIGTERM (`docker compose stop`, a deploy restart) stops the process
cleanly. The worker stops fetching, waits up to 25 s
(`SHUTDOWN_GRACEFUL_TIMEOUT_SECONDS`) for in-flight jobs, then aborts the
rest — Procrastinate re-queues an aborted job per its retry strategy — and
its return takes the health server and the NOTIFY listener down with it
(`main.run_until_first_exit`), after which `main.run()` closes the pools. The
compose service's `stop_grace_period` is 30 s so the drain finishes before
Docker's SIGKILL; keep the two numbers in that order. A container that exits
137 was killed before the drain completed — raise the grace period, not the
timeout. A crash in any of the three takes the others down the same way and
re-raises, so compose restarts the service.

## Docker

The `Dockerfile` builds a multi-stage image whose entrypoint applies the
Procrastinate schema idempotently, then runs the worker (with the periodic
heartbeat) and the health server in one process. The compose service is owned
by the docker-compose workstream; this package only ships the image.


## Telemetry (M2-H)

`GET :8083/metrics` serves Prometheus exposition (no scraper ships in
docker-compose — curl-verifiable; ROADMAP §8). Instrument map
(`src/pipeline/metrics.py`):

- `pipeline_job_runs_total{job,outcome}` / `pipeline_job_seconds{job}` — every
  queue task and periodic tick, wrapped centrally at Procrastinate
  registration (new jobs are covered automatically; the in-memory test
  backend stays bare).
- `pipeline_ingest_events_total{stage}` (`settled_file` / `itemized_item` /
  `failed`) + `pipeline_ingest_bytes_total` — incremented at the M2-A
  flow-stats choke points.
- `pipeline_deliveries_total{outcome}` (`delivered`/`failed`/`dead`),
  `pipeline_delivery_bytes_total`, `pipeline_delivery_seconds` — the delivery
  worker's terminal transitions.
- `pipeline_webhook_deliveries_total{outcome}` and
  `pipeline_alerts_total{event}` (`raised`/`auto_resolved`).
- `pipeline_pgstac_query_queue_depth`, `pipeline_pgstac_query_queue_oldest_seconds`
  (gauges, set by the drain tick) and `pipeline_pgstac_query_queue_queries_total{outcome}`
  — the only outside-the-process evidence the writer's session-scoped
  `use_queue` is in effect, and the alarm for a drainer that stopped (M3-A).
  `pipeline_pgstac_query_queue_drain_failures_total` counts ticks whose `CALL`
  did not complete at all, and is deliberately NOT folded into
  `..._queries_total{outcome="error"}`: that label counts individual queued
  STATEMENTS pgstac ran and recorded an error for (a dropped partition, say),
  which is routine, while a drain failure means nothing ran and the queue is
  growing. Alert on the failure counter and on the age gauge; the statement
  errors are a lower-priority signal.

Logging is structured JSON via `log.py` (`configure_logging`); log data
belongs in `extra={...}` fields, not the message string.
