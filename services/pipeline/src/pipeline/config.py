"""Environment-driven settings.

Env contract (documented in README.md):

- ``DATABASE_URL``  — Postgres DSN for the job queue.
  Default targets the compose-exposed pgstac instance from the host.
- ``HEALTH_PORT``   — port for the /health HTTP server.
- ``QUEUE_SCHEMA``  — PostgreSQL schema owned by Procrastinate.
- ``LOG_LEVEL``     — root log level.
- ``CREDENTIALS_MASTER_KEY`` — base64-encoded 32-byte AES-256-GCM key, shared
  with the app. Only the connection drain/health-sweep jobs need it; absence is
  tolerated at startup (those ticks fail loudly instead of killing the process).
- ``EGRESS_ALLOW_HOSTS`` — comma-separated allowlist of hostnames the egress
  policy permits even when they resolve to private/loopback addresses (e.g. the
  compose-internal test servers). Matched case-insensitively.
- ``DB_POOL_MIN`` / ``DB_POOL_MAX`` — size bounds for the process-wide async
  connection pool the repos check out of (M3-B). ``DB_POOL_MAX`` must exceed
  the worker's job concurrency plus the overlapping periodic ticks.
- ``WORKER_CONCURRENCY`` — jobs the worker process runs at once, both queues
  together (M3-D, default 12; spec §7 decision 2).
- ``WORKER_BYTES_CONCURRENCY`` — how many of those slots belong to the ``bytes``
  queue (ingest FETCH/ITEMIZE, deliver — the jobs that hold object bytes or a
  GDAL cache; default 4). The ``default`` queue runs everything else with the
  remainder. At least 1, and less than ``WORKER_CONCURRENCY``.
- ``JOB_TIMEOUT_SECONDS`` / ``TRANSFER_JOB_TIMEOUT_SECONDS`` /
  ``PROCESS_JOB_TIMEOUT_SECONDS`` — how long one job attempt may run before it
  is cancelled (#224): most jobs / the jobs that move whole objects (FETCH,
  ITEMIZE, deliver, both finalize jobs) / the process run tick and immediate
  run. Each must stay
  ``JOB_TIMEOUT_MARGIN_SECONDS`` below the stall window that re-drives the
  same work, or start-up fails (``check_job_timeouts``).
- ``HEALTH_HEARTBEAT_STALE_SECONDS`` — how long without a heartbeat tick (one
  a minute) before ``/health`` and ``/livez`` fail (#329, default 300, at
  least 120). Also the start-up grace before the first tick.
- ``HEALTH_SLOT_GRACE_SECONDS`` — added to a queue's longest job timeout to
  give the window after which a queue with every slot busy is reported stuck
  (#329, default 300, at least 60).
- ``FLOW_STATS_FLUSH_SECONDS`` — how long ITEMIZE's per-item flow_stats deltas
  are summed in memory before one rollup write per association (default 2.0).
- ``QUEUE_DELETE_JOBS`` — the workers' per-job deletion policy (M3-G): ``never`` |
  ``successful`` (default) | ``always``.
- ``QUEUE_RETENTION_HOURS`` — the hourly retention job prunes succeeded /
  cancelled / aborted jobs older than this (M3-G, default 24).
- ``QUEUE_FAILED_RETENTION_HOURS`` — failed jobs older than this are pruned
  (default 720 = 30 days); ``0`` keeps failed jobs forever.
- ``GDAL_CACHEMAX`` — GDAL block-cache ceiling in MB for EXTRACT's raster reads
  (M3-C, default 64). GDAL reads this variable natively; the pipeline also
  passes it into every ``rasterio.Env``.
- ``FETCH_CHUNK_BYTES`` — multipart part size for streamed FETCH uploads
  (default 8 MiB).
- ``FETCH_TRANSFER_CONCURRENCY`` — parts in flight per streamed FETCH upload
  (default 4).

Platform object storage (Phase 3 — the platform's OWN bucket, MinIO locally /
S3 in cloud; distinct from per-connection endpoints):

- ``STAGING_S3_ENDPOINT`` — S3/MinIO endpoint URL; default is the compose MinIO.
  Set empty for real AWS (boto3 resolves the regional endpoint).
- ``STAGING_S3_REGION`` — client region.
- ``STAGING_S3_ACCESS_KEY_ID`` / ``STAGING_S3_SECRET_ACCESS_KEY`` — the platform
  bucket's keys; unset or blank = the default AWS credential chain (Pod
  Identity / IRSA / instance profile); set both or neither.
- ``PROCESS_MAX_CREDENTIAL_SECONDS`` — the longest run credential the pipeline
  will mint: an integer of at least 900 (the STS minimum); blank = no limit.
- ``PROCESS_CREDENTIAL_GRACE_SECONDS`` — added to a run's timeout for its
  credential lifetime: a non-negative integer; blank = 300. Both settings are
  parsed exactly as the app parses them (digits only, no sign).
- ``STAGING_BUCKET`` — platform bucket name.
- ``STAGING_S3_FORCE_PATH_STYLE`` — path-style addressing (MinIO needs it).
- ``STAGING_TTL_SECONDS`` — age after which a ``staging/`` upload is swept.
- ``ASSET_HREF_BASE`` — root-relative base path for asset hrefs the pipeline
  writes into ``item.assets[*].href`` (ingest EXTRACT/ITEMIZE). Must match the
  app's asset route prefix (default ``/api/assets``).
- ``PGSTAC_QUEUE_DRAINER`` — who runs ``pgstac.query_queue`` (M3-A): ``pipeline``
  (default; the ``pipeline.pgstac_queue_drain`` tick CALLs
  ``pgstac.run_queued_queries()`` every minute) or ``database`` (pg_cron owns
  the drain; the tick only samples depth/age so the two never fight).
- ``PGSTAC_QUEUE_STALE_SECONDS`` — the queue's oldest entry older than this
  logs a WARNING (the staleness bound on partition statistics, spec §4.6).
- ``PGSTAC_QUEUE_HISTORY_DAYS`` — ``pgstac.query_queue_history`` rows older
  than this are pruned by the same tick (pgstac never prunes it).
- ``DISPATCH_GIVE_UP_SECONDS`` — how long the dispatcher keeps retrying a
  catalog change that fails with an unexpected error before it stores it in
  ``dispatch_dead_letters`` and moves on (#252; default 3600, at least 60).
- ``CUBE_SNAPSHOT_RETENTION_SECONDS`` — ``pipeline.cube_maintain_sink`` expires
  cube snapshots older than this, then garbage-collects with the same cutoff
  (virtual cube spec §10; at least 300).
- ``CUBE_REPO_WARN_BYTES`` — a cube repository at or above this size logs a
  WARNING and its sink's ``last_maintenance.status`` reads ``attention`` (I-143).
- ``PROCESS_HARDWARE_PROFILES_FILE`` — path of the hardware-profile document
  (K-1, spec §3). Unset means the repo checkout's
  ``infra/hardware-profiles/local.json``; the image sets it to its copy.
- ``IMAGE_SCANNER_IMAGE`` / ``PROCESS_SCANNER_NETWORK`` / ``IMAGE_SCANNER_DB_UPDATE``
  / ``GRYPE_DB_UPDATE_URL`` / ``IMAGE_SCAN_CONCURRENCY`` -- the image scanner
  (C-2, container-images spec §6, §11); ``REGISTRY_DOCKERHUB_USER`` /
  ``REGISTRY_DOCKERHUB_TOKEN`` -- the optional deployment Docker Hub
  credential (spec §5, ISSUES I-125).
- ``PROCESS_EXECUTOR`` -- ``docker`` (default) or ``kubernetes`` (K-5); any
  other value fails startup. ``PROCESS_K8S_NAMESPACE``, ``PROCESS_K8S_API_URL``
  (default: the in-cluster ``KUBERNETES_SERVICE_HOST/PORT``),
  ``PROCESS_K8S_TOKEN_FILE``, ``PROCESS_K8S_CA_FILE``,
  ``PROCESS_K8S_RUN_SERVICE_ACCOUNT``, ``PROCESS_K8S_DEFAULT_QUEUE`` and
  ``PROCESS_K8S_REGISTRY_MIRRORS`` (a JSON object, registry host -> mirror
  prefix) configure the Kubernetes executor. ``PROCESS_K8S_ADMISSION`` (K-10)
  -- ``kueue`` (default: Kueue admits each Job) or ``postgres`` (the claim
  admits runs against each profile's ``backend.kubernetes.capacity`` and Jobs
  carry no Kueue label); any other value fails startup.
  ``PROCESS_K8S_SCAN_PLACEMENT`` (K-10, postgres mode only; set in kueue mode
  it fails startup) -- a JSON object with the ``node_selector``,
  ``tolerations`` and ``runtime_class`` keys of ``backend.kubernetes``: the
  placement of an image scan's Job, which has no profile.
  ``PROCESS_K8S_PRIORITY_CLASSES`` (R-12, kueue mode only; set in postgres
  mode it fails startup) -- a JSON object mapping each logical priority
  (``interactive``, ``triggered``) to the WorkloadPriorityClass name its Jobs
  carry; unset, each names itself. ``PROCESS_K8S_DEFAULT_DENY_POLICY`` (R-12)
  -- the runs namespace's default-deny NetworkPolicy the executor requires
  before starting runs (default ``stac-higher-runs-default-deny``).
"""

from __future__ import annotations

import json
import os
import re
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal, NamedTuple

if TYPE_CHECKING:
    from pipeline.process.hardware import KubernetesBackend

DEFAULT_DATABASE_URL = "postgresql://username:password@localhost:5433/postgis"
DEFAULT_HEALTH_PORT = 8083
DEFAULT_QUEUE_SCHEMA = "procrastinate"

# The endpoint, region and bucket defaults target the compose MinIO; unset
# access keys mean the AWS default credential chain. A cloud deployment
# overrides the endpoint, region and bucket via env.
DEFAULT_STAGING_S3_ENDPOINT = "http://minio:9000"
DEFAULT_STAGING_S3_REGION = "us-east-1"
# STS rejects sessions shorter than this; process/credentials.py reuses it.
STS_MIN_DURATION_SECONDS = 900
DEFAULT_STAGING_BUCKET = "stac-higher"
DEFAULT_STAGING_TTL_SECONDS = 86400  # 24h

DEFAULT_ASSET_HREF_BASE = "/api/assets"
#: Base for the catalog-item hrefs finalize writes into `derived_from` links
#: (D-1). Root-relative by default, like ASSET_HREF_BASE.
DEFAULT_CATALOG_HREF_BASE = "/"

# Ingest crash recovery (ISSUES I-52). A FETCH stalled longer than the stall
# threshold is presumed crashed (idempotent to re-run); failed rows retry after
# the cool-off, at most max-retries times. A `stored` row stalled longer than
# its threshold means ITEMIZE never landed despite queue retries (ISSUES I-55);
# it re-enters at `settled` against the same max-retries budget.
DEFAULT_INGEST_FETCH_STALL_SECONDS = 1800  # 30 min
DEFAULT_INGEST_FAILED_RETRY_SECONDS = 300  # 5 min cool-off
DEFAULT_INGEST_MAX_RETRIES = 3
DEFAULT_INGEST_STORED_STALL_SECONDS = 1800  # 30 min
#: W-1: the most prefixes one DISCOVER tick may expand a `path_template` into.
#: Exceeding it fails the tick loudly — a 90-day window at hourly granularity
#: is a configuration mistake, not a workload.
DEFAULT_INGEST_MAX_WINDOW_PREFIXES = 1000

# Delivery crash recovery (M2-0). A delivery_log row still `pending`/`delivering`
# this long after its last update is presumed crashed — the deliver job died
# between the pre-record and `deliver_item`, or a worker died mid-transfer. The
# stall sweep re-enters it into the retry path. Widen this for deployments whose
# single transfers legitimately run longer than the window.
DEFAULT_DELIVERY_STALL_SECONDS = 1800  # 30 min

# History-table retention (M2-G, ADR 0012). connection_checks are ephemeral
# test requests; delivery_log/ingest_files provenance is pruned only for
# soft-deleted associations (plus itemless terminal deliveries) past the
# window — live flows keep their full ledgers.
DEFAULT_CONNECTION_CHECKS_RETENTION_DAYS = 30
#: #55: finished (`done`/`failed`) UI test-run requests are pruned past this.
DEFAULT_PROCESS_CHECKS_RETENTION_DAYS = 30
DEFAULT_HISTORY_RETENTION_DAYS = 365

# Retention & GC (M2-F, ADR 0011). Batch size bounds one sweep tick's work;
# large backlogs drain across the five-minute ticks.
DEFAULT_GC_BATCH_ITEMS = 500
# M3-F: the collect leg at rate (spec §3, S-B). Marks per round, concurrent
# listings per round, and how long one tick keeps draining rounds (the cron is
# */5, so 240 s leaves the tick room to finish). 2.6M marks/day / 288 ticks =
# 9 028 marks a tick, so ONE round of 10 000 covers the envelope. One round
# holds <= GC_COLLECT_MARKS x ~1.5 keys x ~120 B ~= 2 MB: a fixed term of the
# memory envelope, not a multiple of the backlog.
DEFAULT_GC_COLLECT_MARKS = 10000
DEFAULT_GC_COLLECT_LIST_CONCURRENCY = 8
DEFAULT_GC_COLLECT_TICK_BUDGET_SECONDS = 240
# M3-F: the asset_gc_backlog alert fires per collection when at least
# GC_BACKLOG_ALERT_MARKS open marks have been due for over
# GC_BACKLOG_ALERT_SECONDS.
DEFAULT_GC_BACKLOG_ALERT_MARKS = 1000
DEFAULT_GC_BACKLOG_ALERT_SECONDS = 3600
# #252: how long the dispatcher keeps retrying a catalog change that fails
# with an unexpected error before it gives up and stores it in
# dispatch_dead_letters. Counted as time spent in retry cool-offs (15 s
# doubling to 5 min), so the default hour is 16 retries. Below a minute a
# brief failover would already store rows and raise the dispatch_dead alert.
DEFAULT_DISPATCH_GIVE_UP_SECONDS = 3600
MIN_DISPATCH_GIVE_UP_SECONDS = 60
#: A due item-scoped asset_gc mark whose catalog item still exists is only
#: superseded once it is this far overdue (seconds). Younger than that, the
#: retention sweep may be between its mark and its delete (grace 0 makes the
#: mark due at once; both sweeps run on the same cron), so leave it alone.
GC_SUPERSEDE_MIN_OVERDUE_SECONDS = 600

# pgstac query queue (M3-A, spec §4.3/§4.6). `use_queue` is a SESSION GUC on
# the writer's connections (pipeline/db/pgstac_session.py); the queue itself
# is global and something must drain it. pg_cron is not in the pgstac image,
# so locally the pipeline drains; a cloud deployment with pg_cron sets
# `database` and the tick becomes a sampler.
PGSTAC_QUEUE_DRAINERS = ("pipeline", "database")
DEFAULT_PGSTAC_QUEUE_DRAINER = "pipeline"
#: Drain cadence is one minute; twice that plus slack is "the drainer stopped".
DEFAULT_PGSTAC_QUEUE_STALE_SECONDS = 300
DEFAULT_PGSTAC_QUEUE_HISTORY_DAYS = 7

# Virtual cube maintenance (Z-6, virtual cube spec §10, I-143). Expiry keeps an
# hour of snapshots by default, so a reader that opened a recent snapshot is
# not cut off mid-animation; the floor keeps a mistyped 0 from deleting the
# snapshot a reader is on. ~8 MB/day of bookkeeping reaches 1 GiB in ~4 months.
DEFAULT_CUBE_SNAPSHOT_RETENTION_SECONDS = 3600
MIN_CUBE_SNAPSHOT_RETENTION_SECONDS = 300
DEFAULT_CUBE_REPO_WARN_BYTES = 1024**3

# Push-ingest finalize (Phase 7, §6.4). A staged_uploads row stranded
# `finalizing` this long is presumed crashed (idempotent to re-run) — the
# finalize sweep flips it back to pending and re-enqueues the job.
DEFAULT_FINALIZE_STALE_SECONDS = 1800  # 30 min

# Push-rejection alerting (Phase 7, §8 — P7-H). The flow monitor fires a
# collection-anchored `push_rejected` alert while rejected staged_uploads
# rows exist inside this window (and newer than the dedup key's last
# resolved_at); the alert auto-resolves once rejections age out of it.
DEFAULT_PUSH_ALERT_LOOKBACK_SECONDS = 86400  # 24 h

# Webhook notification dispatch (M2-C). Attempts include the first; failed
# rows retry after the cool-off until the cap, then dead-letter (which raises
# a `webhook_failed` alert). A claim stranded `delivering` past the stall
# window is presumed crashed and re-enters the retry path.
DEFAULT_WEBHOOK_MAX_ATTEMPTS = 5
DEFAULT_WEBHOOK_RETRY_SECONDS = 60
DEFAULT_WEBHOOK_TIMEOUT_SECONDS = 10
DEFAULT_WEBHOOK_STALL_SECONDS = 900  # 15 min

# --- Process executor (Phase 9 / M5-B, ADR 0013) ---------------------------
#: The least-privilege socket proxy, never the raw daemon socket — the
#: executor's startup self-check refuses a unix:// host outright.
DEFAULT_DOCKER_HOST = "tcp://docker-socket-proxy:2375"
#: Platform-built runtime image (services/process-runtime). Slice 1 runs
#: inline_python on this image only; user-supplied images are refused at the
#: app's write gate (ADR 0013 slice-1 scope).
DEFAULT_PROCESS_RUNTIME_IMAGE = "stac-higher-process-runtime:local"
#: The `stactools` variant (X-queue spec §8): the built-in extractor library's
#: image, selected by `runtime.runtime_image: "stactools"`. Set it EMPTY to
#: declare that this deployment has no such image — a run asking for the
#: alias then dies naming the variable, rather than launching on the base
#: image where `import stac_higher_stactools` would fail less clearly.
DEFAULT_PROCESS_RUNTIME_IMAGE_STACTOOLS = "stac-higher-process-runtime-stactools:local"
#: Dedicated network for run containers — the egress-policy analog at the
#: executor boundary. `none` means no network at all, which is the right
#: default: a process that needs egress is an explicit deployment decision.
DEFAULT_PROCESS_NETWORK = "none"
DEFAULT_PROCESS_LOG_MAX_BYTES = 10 * 1024 * 1024  # 10 MB (§9)
#: Credential lifetime = run timeout + this, so a run using its full budget
#: can still finish a last upload.
DEFAULT_PROCESS_CREDENTIAL_GRACE_SECONDS = 300
#: STS role the run session is derived from. MinIO accepts any ARN here;
#: AWS deployments set the real one, whose partition the run's session policy
#: reuses (#158).
DEFAULT_PROCESS_STS_ROLE_ARN = "arn:aws:iam::000000000000:role/stac-higher-process-run"
#: A run still `running` after this is presumed crashed and is requeued
#: (M5-C, the M2-0 sweep pattern). Comfortably above the default run timeout
#: so a legitimately slow run is never mistaken for a stranded one.
DEFAULT_PROCESS_RUN_STALL_SECONDS = 3600
#: #55 D5: a UI test-run request still `pending` after this is failed as
#: expired instead of started, so a backlog (or an executor outage) never runs
#: a stale revision long after someone clicked "Run once".
DEFAULT_PROCESS_CHECK_MAX_AGE_SECONDS = 900
#: #55 D6: grace past the max age before a claimed check that never got a run
#: is failed as lost (a worker died between claim and attach).
DEFAULT_PROCESS_CHECK_LOST_GRACE_SECONDS = 600
#: K-4 (plan addendum A3): how many EXEMPT extractor runs (an extractor on the
#: default profile, `repo.capacity_exempt`) may be admitted at once across the
#: deployment. Before K-4 the worker ran one process run at a time, which was
#: their only bound; submit-then-reconcile removes it. 4 is at or above the
#: old per-process bound, so ingest throughput cannot regress.
DEFAULT_PROCESS_EXTRACT_MAX_RUNNING = 4
#: GOES spec §4: the highest `runtime.network.level` this deployment permits.
#: `isolated` until the egress proxy (spec §11) exists; the pipeline enforces
#: it at launch independently of the app's write gate.
DEFAULT_PROCESS_NETWORK_MAX = "isolated"
#: K-5 (process-compute spec §3.3, §6): the process-run executor backends
#: (``PROCESS_EXECUTOR``); the value is what ``process_runs.executor_backend``
#: holds. Pinned by ``tests/contract-fixtures/process-executor.json``.
PROCESS_EXECUTORS = ("docker", "kubernetes")
DEFAULT_PROCESS_EXECUTOR = "docker"
#: K-5 (spec §6.1): every run Job and Secret lives in this one namespace.
DEFAULT_PROCESS_K8S_NAMESPACE = "stac-higher-runs"
#: K-5: the pipeline pod's projected ServiceAccount token and the cluster CA,
#: read per request (bound tokens rotate).
DEFAULT_PROCESS_K8S_TOKEN_FILE = "/var/run/secrets/kubernetes.io/serviceaccount/token"
DEFAULT_PROCESS_K8S_CA_FILE = "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt"
#: K-5 (K5-R14): the token-less ServiceAccount every run pod runs as.
DEFAULT_PROCESS_K8S_RUN_SERVICE_ACCOUNT = "stac-higher-run"
#: K-5: the Kueue LocalQueue a run goes to when its profile names none.
DEFAULT_PROCESS_K8S_DEFAULT_QUEUE = "process-runs"
#: K-10: who admits Kubernetes runs (``PROCESS_K8S_ADMISSION``): Kueue's
#: quota, or the claim against each profile's ``backend.kubernetes.capacity``.
PROCESS_K8S_ADMISSIONS = ("kueue", "postgres")
DEFAULT_PROCESS_K8S_ADMISSION = "kueue"
#: R-12: the WorkloadPriorityClass each logical priority's Jobs name
#: (``PROCESS_K8S_PRIORITY_CLASSES``, kueue mode): itself unless the chart
#: renders a release's own classes. Keys are ``executor.PRIORITIES``
#: (``tests/test_contract_fixtures.py`` pins both against the cluster fixture).
DEFAULT_PROCESS_K8S_PRIORITY_CLASSES: Mapping[str, str] = MappingProxyType(
    {"interactive": "interactive", "triggered": "triggered"}
)
#: R-12: the runs namespace's default-deny NetworkPolicy
#: (``PROCESS_K8S_DEFAULT_DENY_POLICY``); the chart renders it under this name.
DEFAULT_PROCESS_K8S_DEFAULT_DENY_POLICY = "stac-higher-runs-default-deny"
#: K-5: plain http:// to the API server only to these hosts (the unit tests'
#: fake API server; never a real cluster).
_LOOPBACK_HOSTS = ("127.0.0.1", "::1", "localhost")
#: K-1: unset means the repo checkout's ``infra/hardware-profiles/local.json``;
#: the image sets it to its copy of the deployment's profile set.
DEFAULT_PROCESS_HARDWARE_PROFILES_FILE: str | None = None
#: GOES spec §3.4: remote input files staged concurrently per run.
DEFAULT_PROCESS_INPUT_STAGE_CONCURRENCY = 4
#: C-2 (spec §6.1): the platform-built scanner image (services/image-scanner).
DEFAULT_IMAGE_SCANNER_IMAGE = "stac-higher-image-scanner:local"
#: C-2 (spec §11): the scanner's network. `none` in code means a scan cannot
#: reach a registry and fails, the right default for a deployment that has
#: not decided on scanner egress; compose sets its `scanner-egress` network.
DEFAULT_PROCESS_SCANNER_NETWORK = "none"
#: C-2: scans running at once across the deployment. A scan holds a worker
#: slot for up to the policy timeout until K-4 (ISSUES I-124).
DEFAULT_IMAGE_SCAN_CONCURRENCY = 1
#: How long the daily flow-stats history is kept (P9-E: ~400 days, so a
#: year-over-year comparison always has a full prior year to compare against).
#: A bounded DELETE — the row count is subjects x days.
DEFAULT_FLOW_STATS_RETENTION_DAYS = 400

# --- Database connection pool (M3-B, spec §3 / S-D) ------------------------
#: Connections the async repo pool keeps warm. Small: the pool grows on demand
#: and `max_idle` (600 s) trims it back, so a mostly-idle deployment holds two
#: backends, not sixteen.
DEFAULT_DB_POOL_MIN = 2
#: Ceiling on concurrent checkouts. Must exceed the worker's job concurrency
#: (M3-D default 12) plus the periodic ticks that can overlap a job — dispatch
#: poll, flow monitor, history sweep, GC — or a caller waits `pool.timeout`
#: (30 s) and then raises `psycopg_pool.PoolTimeout`. Formula in
#: services/pipeline/README.md: DB_POOL_MAX >= WORKER_CONCURRENCY +
#: POOL_HEADROOM (the job slots, the overlapping ticks, and K-4's run watcher
#: and cancel listener, which check out repo connections beside the jobs).
DEFAULT_DB_POOL_MAX = 18
#: The periodic ticks that can overlap a job (4) + K-4's run watcher and
#: cancel listener (2).
POOL_HEADROOM = 6

# --- Memory envelope (M3-C, spec §3 / S-E) ---------------------------------
#: GDAL block cache ceiling (MB). GDAL honours the GDAL_CACHEMAX env var on
#: its own; it is also passed explicitly into every rasterio.Env so the bound
#: holds even when the process env is not what the compose file set.
DEFAULT_GDAL_CACHEMAX_MB = 64
#: Streamed FETCH: multipart part size and parts in flight. Bounded memory per
#: streamed upload = (FETCH_TRANSFER_CONCURRENCY + 1) x FETCH_CHUNK_BYTES ≈
#: 40 MiB at the defaults (s3transfer buffers max_in_memory_upload_chunks
#: plus one submission chunk).
DEFAULT_FETCH_CHUNK_BYTES = 8 * 1024 * 1024
DEFAULT_FETCH_TRANSFER_CONCURRENCY = 4
# Per-worker peak RSS ~= 255 MiB + ((GDAL_CACHEMAX + 16 MiB VSI cache) + (FETCH_TRANSFER_CONCURRENCY
# + 1) x FETCH_CHUNK_BYTES) x WORKER_BYTES_CONCURRENCY — independent of asset size.

# --- Worker concurrency (M3-D, spec §3 / S-C) -------------------------------
#: Jobs in flight per worker process, both queues together — S-C's 12-16 band
#: for the byte-realistic mix, at the conservative end (spec §7, decision 2).
#: DB_POOL_MAX must be >= this + 4 (the periodic ticks that overlap jobs).
DEFAULT_WORKER_CONCURRENCY = 12
#: Slots reserved for the `bytes` queue: ingest FETCH/ITEMIZE and deliver, the
#: jobs that hold object bytes or a GDAL block cache. Resident memory scales
#: with THIS number (S-E: 255 MiB + (GDAL_CACHEMAX + fetch buffers) x slots),
#: so the cheap stages on `default` are never capped by the memory budget.
DEFAULT_WORKER_BYTES_CONCURRENCY = 4
#: ITEMIZE's flow_stats deltas are summed in memory and written once per
#: association per this interval (spec §7.4 carve-out). The row lock behind
#: `bump_flow_stats` measured flat at ~460 bumps/s per association (S-D), so
#: at concurrency 12 every ITEMIZE on one association would otherwise queue
#: ~2 ms behind the others — a serialization point, not a throughput ceiling.
DEFAULT_FLOW_STATS_FLUSH_SECONDS = 2.0

# --- Job timeouts (#224) ------------------------------------------------------
#: One attempt of a job is cancelled past its timeout (queue/timeouts.py).
#: Without one, a handler awaiting a dead socket holds its slot for good:
#: Procrastinate's stalled-job recovery only sees dead WORKERS, and the
#: ledger sweeps re-drive the work while the hung job still runs. Each value
#: must sit at least the margin below the stall window that re-drives the same
#: rows, so the job is gone before its work comes back (check_job_timeouts).
#:
#: Every job not listed below: the periodic ticks, the cheap `default`-queue
#: tasks and webhook_notify (bounded by WEBHOOK_STALL_SECONDS, 900 s).
DEFAULT_JOB_TIMEOUT_SECONDS = 600
#: Jobs that move whole objects: the `bytes` queue (FETCH, ITEMIZE, deliver)
#: and both finalize jobs (push and process-run publish, staging → canonical).
#: Bounded by INGEST_FETCH_STALL_SECONDS, INGEST_STORED_STALL_SECONDS,
#: DELIVERY_STALL_SECONDS and FINALIZE_STALE_SECONDS (1800 s each); those
#: sweeps measure from a stamp the job writes after it starts, so a job past
#: this is dead before its rows are re-driven. Raise it together with them
#: for very large single transfers.
DEFAULT_TRANSFER_JOB_TIMEOUT_SECONDS = 1500
#: process_run_tick / process_run_now: submit-and-return (K-4), but on the way
#: they stage inputs and may pull an image (up to 900 s), for up to RUN_BATCH
#: runs. Bounded by PROCESS_RUN_STALL_SECONDS (3600 s).
DEFAULT_PROCESS_JOB_TIMEOUT_SECONDS = 3000
#: How far below its stall window a timeout must sit: one sweep tick (the
#: sweeps run every minute) plus clock skew between worker and database.
JOB_TIMEOUT_MARGIN_SECONDS = 120

# --- Stuck-worker health check (#329) ---
#: No heartbeat tick (every minute) for this long fails /health and /livez:
#: five missed ticks. The floor keeps one late tick from tripping it.
DEFAULT_HEALTH_HEARTBEAT_STALE_SECONDS = 300
MIN_HEALTH_HEARTBEAT_STALE_SECONDS = 120
#: A queue's saturation window is its longest job timeout plus this, so the
#: window can never sit below a timeout: a job cancelled at its timeout has
#: this long to give its slot back before the queue is called stuck.
DEFAULT_HEALTH_SLOT_GRACE_SECONDS = 300
MIN_HEALTH_SLOT_GRACE_SECONDS = 60

# --- Queue-table retention (M3-G, spec §3 / S-F) ---
# Procrastinate keeps every finished job and its ~3 events forever unless told
# otherwise: ~660 B/job, ~7 GB/day at the M3 budget, on the catalog's instance.
# The worker deletes SUCCEEDED jobs as they finish; the hourly retention job
# prunes stragglers and, after a long window, failed jobs (an operator's
# debugging history — kept, but not forever).
QUEUE_DELETE_JOB_CONDITIONS = ("never", "successful", "always")
DEFAULT_QUEUE_DELETE_JOBS = "successful"
DEFAULT_QUEUE_RETENTION_HOURS = 24
#: 0 = never prune failed jobs.
DEFAULT_QUEUE_FAILED_RETENTION_HOURS = 720


def _parse_bool(raw: str | None, default: bool) -> bool:
    if raw is None:
        return default
    return raw == "1" or raw.strip().lower() == "true"


def _parse_network_max(value: str) -> str:
    # Local import: config must not import the process package at module load.
    from pipeline.process.config import NETWORK_LEVELS

    v = (value or "").strip().lower()
    if v not in NETWORK_LEVELS:
        raise ValueError(f"PROCESS_NETWORK_MAX must be one of {NETWORK_LEVELS}, got {value!r}")
    return v


def _parse_process_executor(value: str | None) -> str:
    """K-5 (K5-R18): a misspelt backend must not run silently on Docker, so
    anything outside ``PROCESS_EXECUTORS`` fails startup. Blank = the default."""
    v = (value or "").strip().lower() or DEFAULT_PROCESS_EXECUTOR
    if v not in PROCESS_EXECUTORS:
        raise ValueError(
            f"PROCESS_EXECUTOR must be one of {PROCESS_EXECUTORS}, got {value!r}"
        )
    return v


#: A Kubernetes namespace name: an RFC 1123 label.
_DNS_LABEL_RE = re.compile(r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")


def _parse_k8s_namespace(value: str | None) -> str:
    namespace = _optional(value) or DEFAULT_PROCESS_K8S_NAMESPACE
    if not _DNS_LABEL_RE.fullmatch(namespace):
        raise ValueError(
            f"PROCESS_K8S_NAMESPACE must be a DNS-1123 label (lower-case letters, digits "
            f"and '-', at most 63), got {value!r}"
        )
    return namespace


def _k8s_settings(env: Mapping[str, str]) -> dict[str, object]:
    """The Kubernetes executor's settings, parsed and validated (K-5)."""
    return {
        "process_k8s_namespace": _parse_k8s_namespace(env.get("PROCESS_K8S_NAMESPACE")),
        "process_k8s_api_url": _parse_k8s_api_url(env),
        "process_k8s_token_file": _optional(env.get("PROCESS_K8S_TOKEN_FILE"))
        or DEFAULT_PROCESS_K8S_TOKEN_FILE,
        "process_k8s_ca_file": _optional(env.get("PROCESS_K8S_CA_FILE"))
        or DEFAULT_PROCESS_K8S_CA_FILE,
        "process_k8s_run_service_account": _optional(env.get("PROCESS_K8S_RUN_SERVICE_ACCOUNT"))
        or DEFAULT_PROCESS_K8S_RUN_SERVICE_ACCOUNT,
        "process_k8s_default_queue": _optional(env.get("PROCESS_K8S_DEFAULT_QUEUE"))
        or DEFAULT_PROCESS_K8S_DEFAULT_QUEUE,
        "process_k8s_registry_mirrors": _parse_registry_mirrors(
            env.get("PROCESS_K8S_REGISTRY_MIRRORS")
        ),
        "process_k8s_default_deny_policy": _parse_default_deny_policy(
            env.get("PROCESS_K8S_DEFAULT_DENY_POLICY")
        ),
        **_k8s_admission_settings(env),
    }


def _k8s_admission_settings(env: Mapping[str, str]) -> dict[str, object]:
    """K-10: ``PROCESS_K8S_ADMISSION`` and ``PROCESS_K8S_SCAN_PLACEMENT``.
    The mode is exact (no case folding or trimming: a value the chart did not
    write is a mistake); unset or empty is ``kueue``. A scan placement in
    kueue mode fails startup: there the flavor places scans (I-195)."""
    raw = env.get("PROCESS_K8S_ADMISSION")
    admission = raw or DEFAULT_PROCESS_K8S_ADMISSION
    if admission not in PROCESS_K8S_ADMISSIONS:
        raise ValueError(
            f"PROCESS_K8S_ADMISSION must be one of {PROCESS_K8S_ADMISSIONS}, got {raw!r}"
        )
    placement_raw = (env.get("PROCESS_K8S_SCAN_PLACEMENT") or "").strip()
    placement = None
    if placement_raw:
        if admission != "postgres":
            raise ValueError(
                "PROCESS_K8S_SCAN_PLACEMENT applies only with PROCESS_K8S_ADMISSION=postgres "
                f"(it is {admission!r}): with Kueue the ResourceFlavor places image scans"
            )
        from pipeline.process.hardware import parse_scan_placement

        placement = parse_scan_placement(placement_raw)
    return {
        "process_k8s_admission": admission,
        "process_k8s_scan_placement": placement,
        "process_k8s_priority_classes": _parse_priority_classes(
            env.get("PROCESS_K8S_PRIORITY_CLASSES"), admission
        ),
    }


#: R-12: a WorkloadPriorityClass name the Job's ``kueue.x-k8s.io/priority-class``
#: label carries: a DNS subdomain that is also a valid label value (at most 63).
_PRIORITY_CLASS_RE = re.compile(r"^[a-z0-9]([-a-z0-9.]{0,61}[a-z0-9])?$")
#: A Kubernetes object name: a DNS-1123 subdomain (at most 253).
_DNS_SUBDOMAIN_RE = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*$")


def _parse_priority_classes(value: str | None, admission: str) -> Mapping[str, str]:
    """R-12: ``PROCESS_K8S_PRIORITY_CLASSES``, a JSON object with exactly the
    keys of ``DEFAULT_PROCESS_K8S_PRIORITY_CLASSES``, each a WorkloadPriorityClass
    name; unset or blank is the default (each priority names itself). Kueue mode
    only: in postgres mode Jobs carry no priority label, so a value is a mistake."""
    what = "PROCESS_K8S_PRIORITY_CLASSES"
    raw = (value or "").strip()
    if not raw:
        return DEFAULT_PROCESS_K8S_PRIORITY_CLASSES
    if admission != "kueue":
        raise ValueError(
            f"{what} applies only with PROCESS_K8S_ADMISSION=kueue (it is {admission!r}): "
            "in postgres mode run Jobs carry no priority class"
        )
    try:
        doc = json.loads(raw)
    except ValueError as err:
        raise ValueError(f"{what} must be a JSON object: {err}") from err
    expected = set(DEFAULT_PROCESS_K8S_PRIORITY_CLASSES)
    if not isinstance(doc, dict) or set(doc) != expected:
        raise ValueError(
            f"{what} must be a JSON object with exactly the keys {sorted(expected)} "
            f"(priority -> WorkloadPriorityClass name), got {raw!r}"
        )
    for priority, name in doc.items():
        if not isinstance(name, str) or _PRIORITY_CLASS_RE.fullmatch(name) is None:
            raise ValueError(
                f"{what}: the class for {priority!r} must be a WorkloadPriorityClass name "
                f"(lower-case letters, digits, '-' and '.', at most 63), got {name!r}"
            )
    return MappingProxyType({p: doc[p] for p in DEFAULT_PROCESS_K8S_PRIORITY_CLASSES})


def _parse_default_deny_policy(value: str | None) -> str:
    """R-12: ``PROCESS_K8S_DEFAULT_DENY_POLICY``, a NetworkPolicy name (DNS-1123
    subdomain); unset or blank is the chart's name."""
    name = _optional(value) or DEFAULT_PROCESS_K8S_DEFAULT_DENY_POLICY
    if len(name) > 253 or _DNS_SUBDOMAIN_RE.fullmatch(name) is None:
        raise ValueError(
            "PROCESS_K8S_DEFAULT_DENY_POLICY must be a NetworkPolicy name (a DNS-1123 "
            f"subdomain, at most 253), got {value!r}"
        )
    return name


def _parse_k8s_api_url(env: Mapping[str, str]) -> str | None:
    """K-5: ``PROCESS_K8S_API_URL``, else the in-cluster
    ``https://$KUBERNETES_SERVICE_HOST:$KUBERNETES_SERVICE_PORT`` (an IPv6
    host bracketed); None outside a cluster. ``https`` always; ``http`` only
    to a loopback host (the unit tests' fake API server)."""
    raw = (env.get("PROCESS_K8S_API_URL") or "").strip()
    if not raw:
        host = (env.get("KUBERNETES_SERVICE_HOST") or "").strip()
        if not host:
            return None
        port = (env.get("KUBERNETES_SERVICE_PORT") or "443").strip()
        raw = f"https://[{host}]:{port}" if ":" in host else f"https://{host}:{port}"
    parsed = urllib.parse.urlparse(raw)
    try:
        hostname = parsed.hostname
        parsed.port  # noqa: B018 -- raises ValueError on a malformed port
    except ValueError as err:
        raise ValueError(f"PROCESS_K8S_API_URL is not a URL: {raw!r}") from err
    if not hostname:
        raise ValueError(f"PROCESS_K8S_API_URL needs a host, got {raw!r}")
    if parsed.scheme == "https":
        return raw
    if parsed.scheme == "http" and hostname in _LOOPBACK_HOSTS:
        return raw
    raise ValueError(
        "PROCESS_K8S_API_URL must be https:// (http:// only to a loopback host), "
        f"got {raw!r}"
    )


def _parse_registry_mirrors(value: str | None) -> dict[str, str]:
    """K-5 (K5-R12): a JSON object ``{"<registry host>": "<mirror prefix>"}``;
    blank = no mirrors. A key must be a registry host (the image-reference
    grammar's host: no scheme, no path); a value a non-empty prefix with no
    scheme, stored without a trailing slash."""
    from pipeline.images.reference import IMAGE_HOST_RE

    raw = (value or "").strip()
    if not raw:
        return {}
    what = "PROCESS_K8S_REGISTRY_MIRRORS"
    try:
        doc = json.loads(raw)
    except ValueError as err:
        raise ValueError(f"{what} must be a JSON object: {err}") from err
    if not isinstance(doc, dict):
        raise ValueError(f"{what} must be a JSON object of registry host -> mirror prefix")
    mirrors: dict[str, str] = {}
    for host, prefix in doc.items():
        if not isinstance(host, str) or IMAGE_HOST_RE.fullmatch(host) is None:
            raise ValueError(f"{what}: {host!r} is not a registry host")
        if not isinstance(prefix, str) or not prefix.strip("/ ") or "://" in prefix:
            raise ValueError(
                f"{what}: the mirror for {host!r} must be a registry prefix without a "
                f"scheme, got {prefix!r}"
            )
        mirrors[host] = prefix.strip().rstrip("/")
    return mirrors


def _parse_allow_hosts(raw: str | None) -> frozenset[str]:
    """Split a comma-separated host list into a lowercased set (empties dropped)."""
    if not raw:
        return frozenset()
    return frozenset(h.strip().lower() for h in raw.split(",") if h.strip())


def _parse_pgstac_queue_drainer(raw: str | None) -> str:
    value = (raw or DEFAULT_PGSTAC_QUEUE_DRAINER).strip().lower()
    if value not in PGSTAC_QUEUE_DRAINERS:
        raise ValueError(
            f"PGSTAC_QUEUE_DRAINER must be one of {PGSTAC_QUEUE_DRAINERS}, got {raw!r}"
        )
    return value


def _parse_worker_concurrency(env: dict[str, str]) -> tuple[int, int]:
    total = int(env.get("WORKER_CONCURRENCY", str(DEFAULT_WORKER_CONCURRENCY)))
    bytes_slots = int(
        env.get("WORKER_BYTES_CONCURRENCY", str(DEFAULT_WORKER_BYTES_CONCURRENCY))
    )
    if total < 1:
        raise ValueError(f"WORKER_CONCURRENCY must be >= 1, got {total}")
    if bytes_slots < 1 or bytes_slots >= total:
        raise ValueError(
            "WORKER_BYTES_CONCURRENCY must be >= 1 and < WORKER_CONCURRENCY"
            f" ({total}), got {bytes_slots}"
        )
    return total, bytes_slots


def _parse_queue_delete_jobs(raw: str) -> str:
    value = raw.strip().lower()
    if value not in QUEUE_DELETE_JOB_CONDITIONS:
        raise ValueError(
            f"QUEUE_DELETE_JOBS must be one of {QUEUE_DELETE_JOB_CONDITIONS}, got {raw!r}"
        )
    return value


def _parse_flush_seconds(raw: str | None) -> float:
    value = float(raw) if raw is not None else DEFAULT_FLOW_STATS_FLUSH_SECONDS
    if value <= 0:
        raise ValueError(f"FLOW_STATS_FLUSH_SECONDS must be > 0, got {value}")
    return value


def _parse_scan_concurrency(raw: str | None) -> int:
    value = int(raw) if raw not in (None, "") else DEFAULT_IMAGE_SCAN_CONCURRENCY
    if value < 1:
        raise ValueError(f"IMAGE_SCAN_CONCURRENCY must be >= 1, got {value}")
    return value


def _parse_cube_retention(raw: str | None) -> int:
    value = int(raw) if raw not in (None, "") else DEFAULT_CUBE_SNAPSHOT_RETENTION_SECONDS
    if value < MIN_CUBE_SNAPSHOT_RETENTION_SECONDS:
        raise ValueError(
            "CUBE_SNAPSHOT_RETENTION_SECONDS must be >= "
            f"{MIN_CUBE_SNAPSHOT_RETENTION_SECONDS}, got {value}"
        )
    return value


def _parse_dispatch_give_up(raw: str | None) -> int:
    value = int(raw) if raw not in (None, "") else DEFAULT_DISPATCH_GIVE_UP_SECONDS
    if value < MIN_DISPATCH_GIVE_UP_SECONDS:
        raise ValueError(
            "DISPATCH_GIVE_UP_SECONDS must be >= "
            f"{MIN_DISPATCH_GIVE_UP_SECONDS}, got {value}"
        )
    return value


def _parse_cube_warn_bytes(raw: str | None) -> int:
    value = int(raw) if raw not in (None, "") else DEFAULT_CUBE_REPO_WARN_BYTES
    if value < 1:
        raise ValueError(f"CUBE_REPO_WARN_BYTES must be >= 1, got {value}")
    return value


def _optional(raw: str | None) -> str | None:
    """Blank means unset: compose passes `${VAR:-}` as an empty string."""
    value = (raw or "").strip()
    return value or None


#: The app's rule for the credential-budget settings (``^\d+$`` in JS, which is
#: ASCII-only). Python's ``int()`` would also take ``+300``, ``-60``, ``3_00``
#: and non-ASCII digits, so the shape is checked first (#157; pinned by
#: tests/contract-fixtures/process-credential-budget.json).
_SECONDS = re.compile(r"[0-9]+")


def _parse_max_credential_seconds(raw: str | None) -> int | None:
    value = _optional(raw)
    if value is None:
        return None
    if not _SECONDS.fullmatch(value) or int(value) < STS_MIN_DURATION_SECONDS:
        raise ValueError(
            "PROCESS_MAX_CREDENTIAL_SECONDS must be an integer number of seconds, "
            f"at least {STS_MIN_DURATION_SECONDS} (the STS minimum), got {raw!r}"
        )
    return int(value)


def _parse_credential_grace_seconds(raw: str | None) -> int:
    """Blank means the default, as in the app; a sign is refused -- a negative
    grace would loosen the budget and let run credentials expire mid-run."""
    value = _optional(raw)
    if value is None:
        return DEFAULT_PROCESS_CREDENTIAL_GRACE_SECONDS
    if not _SECONDS.fullmatch(value):
        raise ValueError(
            "PROCESS_CREDENTIAL_GRACE_SECONDS must be a non-negative integer number of "
            f"seconds, got {raw!r}"
        )
    return int(value)


def _parse_positive_int(name: str, raw: str | None, default: int) -> int:
    """A whole number >= 1; blank means the default. Zero is refused: a zero
    max age would expire every test request before it could start, and a zero
    retention would delete a verdict before the UI polls it (#55)."""
    value = _optional(raw)
    if value is None:
        return default
    if not _SECONDS.fullmatch(value) or int(value) < 1:
        raise ValueError(f"{name} must be a whole number >= 1, got {raw!r}")
    return int(value)


def _parse_int_at_least(name: str, raw: str | None, default: int, floor: int) -> int:
    """A whole number >= ``floor``; blank means the default."""
    value = _optional(raw)
    if value is None:
        return default
    if not _SECONDS.fullmatch(value) or int(value) < floor:
        raise ValueError(f"{name} must be a whole number >= {floor}, got {raw!r}")
    return int(value)


def _parse_extract_max_running(raw: str | None) -> int:
    """K-4 A3: a whole number >= 1; blank means the default. Zero or a sign
    is refused rather than read as "unbounded" -- an unbounded exempt pool is
    exactly what this setting exists to prevent."""
    value = _optional(raw)
    if value is None:
        return DEFAULT_PROCESS_EXTRACT_MAX_RUNNING
    if not _SECONDS.fullmatch(value) or int(value) < 1:
        raise ValueError(
            f"PROCESS_EXTRACT_MAX_RUNNING must be a whole number >= 1, got {raw!r}"
        )
    return int(value)


def _parse_staging_keys(env: dict[str, str]) -> tuple[str | None, str | None]:
    access = _optional(env.get("STAGING_S3_ACCESS_KEY_ID"))
    secret = _optional(env.get("STAGING_S3_SECRET_ACCESS_KEY"))
    if (access is None) != (secret is None):
        raise ValueError(
            "STAGING_S3_ACCESS_KEY_ID and STAGING_S3_SECRET_ACCESS_KEY must be set "
            "together, or both left unset for the default AWS credential chain"
        )
    return access, secret


@dataclass(frozen=True)
class Settings:
    database_url: str = DEFAULT_DATABASE_URL
    health_port: int = DEFAULT_HEALTH_PORT
    queue_schema: str = DEFAULT_QUEUE_SCHEMA
    log_level: str = "INFO"
    #: None when unset — the drain/sweep jobs raise a clear error on their tick.
    credentials_master_key: str | None = None
    egress_allow_hosts: frozenset[str] = field(default_factory=frozenset)
    #: Platform object storage (Phase 3). Empty endpoint => real-AWS resolution.
    staging_s3_endpoint: str | None = DEFAULT_STAGING_S3_ENDPOINT
    staging_s3_region: str = DEFAULT_STAGING_S3_REGION
    staging_s3_access_key: str | None = None
    staging_s3_secret_key: str | None = field(default=None, repr=False)
    staging_bucket: str = DEFAULT_STAGING_BUCKET
    staging_s3_force_path_style: bool = True
    staging_ttl_seconds: int = DEFAULT_STAGING_TTL_SECONDS
    asset_href_base: str = DEFAULT_ASSET_HREF_BASE
    catalog_href_base: str = DEFAULT_CATALOG_HREF_BASE
    #: Ingest crash recovery (I-52) — see the DEFAULT_INGEST_* constants.
    ingest_fetch_stall_seconds: int = DEFAULT_INGEST_FETCH_STALL_SECONDS
    ingest_failed_retry_seconds: int = DEFAULT_INGEST_FAILED_RETRY_SECONDS
    ingest_max_retries: int = DEFAULT_INGEST_MAX_RETRIES
    ingest_stored_stall_seconds: int = DEFAULT_INGEST_STORED_STALL_SECONDS
    #: Ingest window prefix ceiling (W-1) — see DEFAULT_INGEST_MAX_WINDOW_PREFIXES.
    ingest_max_window_prefixes: int = DEFAULT_INGEST_MAX_WINDOW_PREFIXES
    #: Delivery crash recovery (M2-0) — see DEFAULT_DELIVERY_STALL_SECONDS.
    delivery_stall_seconds: int = DEFAULT_DELIVERY_STALL_SECONDS
    #: Finalize crash recovery (Phase 7 §6.4) — see DEFAULT_FINALIZE_STALE_SECONDS.
    finalize_stale_seconds: int = DEFAULT_FINALIZE_STALE_SECONDS
    #: Push-rejection alert window (Phase 7 §8) — see
    #: DEFAULT_PUSH_ALERT_LOOKBACK_SECONDS.
    push_alert_lookback_seconds: int = DEFAULT_PUSH_ALERT_LOOKBACK_SECONDS
    #: Retention & GC sweep batch size (M2-F).
    gc_batch_items: int = DEFAULT_GC_BATCH_ITEMS
    #: M3-F collect leg: marks per round / concurrent listings / tick budget.
    gc_collect_marks: int = DEFAULT_GC_COLLECT_MARKS
    gc_collect_list_concurrency: int = DEFAULT_GC_COLLECT_LIST_CONCURRENCY
    gc_collect_tick_budget_seconds: int = DEFAULT_GC_COLLECT_TICK_BUDGET_SECONDS
    #: M3-F asset_gc_backlog alert threshold (per collection) and age.
    gc_backlog_alert_marks: int = DEFAULT_GC_BACKLOG_ALERT_MARKS
    gc_backlog_alert_seconds: int = DEFAULT_GC_BACKLOG_ALERT_SECONDS
    #: #252: the dispatcher's retry budget for a failing catalog change.
    dispatch_give_up_seconds: int = DEFAULT_DISPATCH_GIVE_UP_SECONDS
    #: pgstac query-queue drain (M3-A) — see the DEFAULT_PGSTAC_QUEUE_* constants.
    pgstac_queue_drainer: str = DEFAULT_PGSTAC_QUEUE_DRAINER
    pgstac_queue_stale_seconds: int = DEFAULT_PGSTAC_QUEUE_STALE_SECONDS
    pgstac_queue_history_days: int = DEFAULT_PGSTAC_QUEUE_HISTORY_DAYS
    #: Virtual cube maintenance (Z-6) — see the DEFAULT_CUBE_* constants.
    cube_snapshot_retention_seconds: int = DEFAULT_CUBE_SNAPSHOT_RETENTION_SECONDS
    cube_repo_warn_bytes: int = DEFAULT_CUBE_REPO_WARN_BYTES
    #: History-table retention windows (M2-G).
    connection_checks_retention_days: int = DEFAULT_CONNECTION_CHECKS_RETENTION_DAYS
    process_checks_retention_days: int = DEFAULT_PROCESS_CHECKS_RETENTION_DAYS
    history_retention_days: int = DEFAULT_HISTORY_RETENTION_DAYS
    #: Webhook notification dispatch (M2-C) — see the DEFAULT_WEBHOOK_* constants.
    webhook_max_attempts: int = DEFAULT_WEBHOOK_MAX_ATTEMPTS
    webhook_retry_seconds: int = DEFAULT_WEBHOOK_RETRY_SECONDS
    webhook_timeout_seconds: int = DEFAULT_WEBHOOK_TIMEOUT_SECONDS
    webhook_stall_seconds: int = DEFAULT_WEBHOOK_STALL_SECONDS
    #: Process executor (M5-B, ADR 0013) — see the DEFAULT_PROCESS_* /
    #: DEFAULT_DOCKER_HOST constants.
    docker_host: str = DEFAULT_DOCKER_HOST
    process_runtime_image: str = DEFAULT_PROCESS_RUNTIME_IMAGE
    #: Empty string ⇒ the alias is unavailable here (see the DEFAULT_ constant).
    process_runtime_image_stactools: str = DEFAULT_PROCESS_RUNTIME_IMAGE_STACTOOLS
    process_network: str = DEFAULT_PROCESS_NETWORK
    process_log_max_bytes: int = DEFAULT_PROCESS_LOG_MAX_BYTES
    process_credential_grace_seconds: int = DEFAULT_PROCESS_CREDENTIAL_GRACE_SECONDS
    process_max_credential_seconds: int | None = None
    process_sts_role_arn: str = DEFAULT_PROCESS_STS_ROLE_ARN
    #: Endpoint the RUN uses to reach object storage. Usually the same as the
    #: pipeline's, but it is separate because the two can differ: the run sits
    #: on its own network, where the platform's endpoint hostname may not
    #: resolve. None => fall back to the pipeline's staging endpoint.
    process_run_s3_endpoint: str | None = None
    process_run_stall_seconds: int = DEFAULT_PROCESS_RUN_STALL_SECONDS
    process_check_max_age_seconds: int = DEFAULT_PROCESS_CHECK_MAX_AGE_SECONDS
    process_check_lost_grace_seconds: int = DEFAULT_PROCESS_CHECK_LOST_GRACE_SECONDS
    process_extract_max_running: int = DEFAULT_PROCESS_EXTRACT_MAX_RUNNING
    process_network_max: str = DEFAULT_PROCESS_NETWORK_MAX
    #: K-1: path of the hardware-profile document — see DEFAULT_PROCESS_HARDWARE_PROFILES_FILE.
    process_hardware_profiles_file: str | None = DEFAULT_PROCESS_HARDWARE_PROFILES_FILE
    process_input_stage_concurrency: int = DEFAULT_PROCESS_INPUT_STAGE_CONCURRENCY
    #: K-5 (spec §6): which executor runs process runs and image scans -- see
    #: PROCESS_EXECUTORS. Only ``kubernetes`` reads the ``process_k8s_*`` fields.
    process_executor: str = DEFAULT_PROCESS_EXECUTOR
    process_k8s_namespace: str = DEFAULT_PROCESS_K8S_NAMESPACE
    #: K-5: the API server; resolved in from_env. None = not in a cluster.
    process_k8s_api_url: str | None = None
    process_k8s_token_file: str = DEFAULT_PROCESS_K8S_TOKEN_FILE
    process_k8s_ca_file: str = DEFAULT_PROCESS_K8S_CA_FILE
    process_k8s_run_service_account: str = DEFAULT_PROCESS_K8S_RUN_SERVICE_ACCOUNT
    process_k8s_default_queue: str = DEFAULT_PROCESS_K8S_DEFAULT_QUEUE
    #: K-5 (K5-R12): registry host -> pull-through mirror prefix, applied to
    #: every image a run Job pulls. A plain dict: the frozen dataclass is
    #: never hashed.
    process_k8s_registry_mirrors: Mapping[str, str] = field(default_factory=dict)
    #: K-10: see PROCESS_K8S_ADMISSIONS.
    process_k8s_admission: Literal["kueue", "postgres"] = DEFAULT_PROCESS_K8S_ADMISSION
    #: K-10 (plan D3): an image scan's placement in postgres mode; None = none.
    process_k8s_scan_placement: KubernetesBackend | None = None
    #: R-12: logical priority -> WorkloadPriorityClass name (kueue mode).
    process_k8s_priority_classes: Mapping[str, str] = DEFAULT_PROCESS_K8S_PRIORITY_CLASSES
    #: R-12: the default-deny NetworkPolicy ``require_isolation`` reads.
    process_k8s_default_deny_policy: str = DEFAULT_PROCESS_K8S_DEFAULT_DENY_POLICY
    #: C-2 image scanner (spec §6, §11) -- see the DEFAULT_IMAGE_SCANNER_* constants.
    image_scanner_image: str = DEFAULT_IMAGE_SCANNER_IMAGE
    process_scanner_network: str = DEFAULT_PROCESS_SCANNER_NETWORK
    #: Refresh the Grype DB at scan start (spec §6.1); false for air-gap.
    image_scanner_db_update: bool = True
    #: Grype's DB listing URL; None = Anchore's. An air-gapped mirror goes here.
    grype_db_update_url: str | None = None
    #: The optional deployment Docker Hub credential (spec §5, I-125).
    registry_dockerhub_user: str | None = None
    registry_dockerhub_token: str | None = field(default=None, repr=False)
    image_scan_concurrency: int = DEFAULT_IMAGE_SCAN_CONCURRENCY
    flow_stats_retention_days: int = DEFAULT_FLOW_STATS_RETENTION_DAYS
    #: Async repo connection pool (M3-B) — see the DEFAULT_DB_POOL_* constants.
    db_pool_min: int = DEFAULT_DB_POOL_MIN
    db_pool_max: int = DEFAULT_DB_POOL_MAX
    #: Worker concurrency (M3-D) — see the DEFAULT_WORKER_* constants.
    worker_concurrency: int = DEFAULT_WORKER_CONCURRENCY
    worker_bytes_concurrency: int = DEFAULT_WORKER_BYTES_CONCURRENCY
    flow_stats_flush_seconds: float = DEFAULT_FLOW_STATS_FLUSH_SECONDS
    #: Job timeouts (#224) — see the DEFAULT_*JOB_TIMEOUT_SECONDS constants.
    job_timeout_seconds: int = DEFAULT_JOB_TIMEOUT_SECONDS
    transfer_job_timeout_seconds: int = DEFAULT_TRANSFER_JOB_TIMEOUT_SECONDS
    process_job_timeout_seconds: int = DEFAULT_PROCESS_JOB_TIMEOUT_SECONDS
    #: Stuck-worker health check (#329).
    health_heartbeat_stale_seconds: int = DEFAULT_HEALTH_HEARTBEAT_STALE_SECONDS
    health_slot_grace_seconds: int = DEFAULT_HEALTH_SLOT_GRACE_SECONDS
    #: Queue-table retention (M3-G) — see the DEFAULT_QUEUE_* constants.
    queue_delete_jobs: str = DEFAULT_QUEUE_DELETE_JOBS
    queue_retention_hours: int = DEFAULT_QUEUE_RETENTION_HOURS
    #: 0 = never prune failed jobs.
    queue_failed_retention_hours: int = DEFAULT_QUEUE_FAILED_RETENTION_HOURS
    #: Memory envelope (M3-C) — see the DEFAULT_GDAL_CACHEMAX_MB /
    #: DEFAULT_FETCH_* constants.
    gdal_cachemax_mb: int = DEFAULT_GDAL_CACHEMAX_MB
    fetch_chunk_bytes: int = DEFAULT_FETCH_CHUNK_BYTES
    fetch_transfer_concurrency: int = DEFAULT_FETCH_TRANSFER_CONCURRENCY

    @property
    def default_queue_concurrency(self) -> int:
        """Slots left for the `default` queue once the `bytes` queue has its share."""
        return self.worker_concurrency - self.worker_bytes_concurrency

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> Settings:
        env = os.environ if env is None else env
        worker_concurrency, worker_bytes_concurrency = _parse_worker_concurrency(env)
        process_executor = _parse_process_executor(env.get("PROCESS_EXECUTOR"))
        staging_access_key, staging_secret_key = _parse_staging_keys(env)
        settings = cls(
            database_url=env.get("DATABASE_URL", DEFAULT_DATABASE_URL),
            health_port=int(env.get("HEALTH_PORT", str(DEFAULT_HEALTH_PORT))),
            queue_schema=env.get("QUEUE_SCHEMA", DEFAULT_QUEUE_SCHEMA),
            log_level=env.get("LOG_LEVEL", "INFO").upper(),
            credentials_master_key=env.get("CREDENTIALS_MASTER_KEY") or None,
            egress_allow_hosts=_parse_allow_hosts(env.get("EGRESS_ALLOW_HOSTS")),
            staging_s3_endpoint=env.get("STAGING_S3_ENDPOINT", DEFAULT_STAGING_S3_ENDPOINT) or None,
            staging_s3_region=env.get("STAGING_S3_REGION", DEFAULT_STAGING_S3_REGION),
            staging_s3_access_key=staging_access_key,
            staging_s3_secret_key=staging_secret_key,
            staging_bucket=env.get("STAGING_BUCKET", DEFAULT_STAGING_BUCKET),
            staging_s3_force_path_style=_parse_bool(env.get("STAGING_S3_FORCE_PATH_STYLE"), True),
            staging_ttl_seconds=int(
                env.get("STAGING_TTL_SECONDS", str(DEFAULT_STAGING_TTL_SECONDS))
            ),
            asset_href_base=env.get("ASSET_HREF_BASE", DEFAULT_ASSET_HREF_BASE),
            catalog_href_base=env.get("CATALOG_HREF_BASE", DEFAULT_CATALOG_HREF_BASE),
            ingest_fetch_stall_seconds=int(
                env.get(
                    "INGEST_FETCH_STALL_SECONDS",
                    str(DEFAULT_INGEST_FETCH_STALL_SECONDS),
                )
            ),
            ingest_failed_retry_seconds=int(
                env.get(
                    "INGEST_FAILED_RETRY_SECONDS",
                    str(DEFAULT_INGEST_FAILED_RETRY_SECONDS),
                )
            ),
            ingest_max_retries=int(env.get("INGEST_MAX_RETRIES", str(DEFAULT_INGEST_MAX_RETRIES))),
            ingest_max_window_prefixes=int(
                env.get(
                    "INGEST_MAX_WINDOW_PREFIXES",
                    str(DEFAULT_INGEST_MAX_WINDOW_PREFIXES),
                )
            ),
            delivery_stall_seconds=int(
                env.get(
                    "DELIVERY_STALL_SECONDS",
                    str(DEFAULT_DELIVERY_STALL_SECONDS),
                )
            ),
            finalize_stale_seconds=int(
                env.get(
                    "FINALIZE_STALE_SECONDS",
                    str(DEFAULT_FINALIZE_STALE_SECONDS),
                )
            ),
            push_alert_lookback_seconds=int(
                env.get(
                    "PUSH_ALERT_LOOKBACK_SECONDS",
                    str(DEFAULT_PUSH_ALERT_LOOKBACK_SECONDS),
                )
            ),
            ingest_stored_stall_seconds=int(
                env.get(
                    "INGEST_STORED_STALL_SECONDS",
                    str(DEFAULT_INGEST_STORED_STALL_SECONDS),
                )
            ),
            gc_batch_items=int(env.get("GC_BATCH_ITEMS", str(DEFAULT_GC_BATCH_ITEMS))),
            gc_collect_marks=int(env.get("GC_COLLECT_MARKS", str(DEFAULT_GC_COLLECT_MARKS))),
            gc_collect_list_concurrency=int(
                env.get(
                    "GC_COLLECT_LIST_CONCURRENCY", str(DEFAULT_GC_COLLECT_LIST_CONCURRENCY)
                )
            ),
            gc_collect_tick_budget_seconds=int(
                env.get(
                    "GC_COLLECT_TICK_BUDGET_SECONDS",
                    str(DEFAULT_GC_COLLECT_TICK_BUDGET_SECONDS),
                )
            ),
            gc_backlog_alert_marks=int(
                env.get("GC_BACKLOG_ALERT_MARKS", str(DEFAULT_GC_BACKLOG_ALERT_MARKS))
            ),
            gc_backlog_alert_seconds=int(
                env.get("GC_BACKLOG_ALERT_SECONDS", str(DEFAULT_GC_BACKLOG_ALERT_SECONDS))
            ),
            dispatch_give_up_seconds=_parse_dispatch_give_up(
                env.get("DISPATCH_GIVE_UP_SECONDS")
            ),
            pgstac_queue_drainer=_parse_pgstac_queue_drainer(env.get("PGSTAC_QUEUE_DRAINER")),
            pgstac_queue_stale_seconds=int(
                env.get("PGSTAC_QUEUE_STALE_SECONDS", str(DEFAULT_PGSTAC_QUEUE_STALE_SECONDS))
            ),
            pgstac_queue_history_days=int(
                env.get("PGSTAC_QUEUE_HISTORY_DAYS", str(DEFAULT_PGSTAC_QUEUE_HISTORY_DAYS))
            ),
            cube_snapshot_retention_seconds=_parse_cube_retention(
                env.get("CUBE_SNAPSHOT_RETENTION_SECONDS")
            ),
            cube_repo_warn_bytes=_parse_cube_warn_bytes(env.get("CUBE_REPO_WARN_BYTES")),
            connection_checks_retention_days=int(
                env.get(
                    "CONNECTION_CHECKS_RETENTION_DAYS",
                    str(DEFAULT_CONNECTION_CHECKS_RETENTION_DAYS),
                )
            ),
            process_checks_retention_days=_parse_positive_int(
                "PROCESS_CHECKS_RETENTION_DAYS",
                env.get("PROCESS_CHECKS_RETENTION_DAYS"),
                DEFAULT_PROCESS_CHECKS_RETENTION_DAYS,
            ),
            history_retention_days=int(
                env.get("HISTORY_RETENTION_DAYS", str(DEFAULT_HISTORY_RETENTION_DAYS))
            ),
            webhook_max_attempts=int(
                env.get("WEBHOOK_MAX_ATTEMPTS", str(DEFAULT_WEBHOOK_MAX_ATTEMPTS))
            ),
            webhook_retry_seconds=int(
                env.get("WEBHOOK_RETRY_SECONDS", str(DEFAULT_WEBHOOK_RETRY_SECONDS))
            ),
            webhook_timeout_seconds=int(
                env.get("WEBHOOK_TIMEOUT_SECONDS", str(DEFAULT_WEBHOOK_TIMEOUT_SECONDS))
            ),
            webhook_stall_seconds=int(
                env.get("WEBHOOK_STALL_SECONDS", str(DEFAULT_WEBHOOK_STALL_SECONDS))
            ),
            docker_host=env.get("DOCKER_HOST", DEFAULT_DOCKER_HOST),
            process_runtime_image=env.get("PROCESS_RUNTIME_IMAGE", DEFAULT_PROCESS_RUNTIME_IMAGE),
            process_runtime_image_stactools=env.get(
                "PROCESS_RUNTIME_IMAGE_STACTOOLS", DEFAULT_PROCESS_RUNTIME_IMAGE_STACTOOLS
            ).strip(),
            process_network=env.get("PROCESS_NETWORK", DEFAULT_PROCESS_NETWORK),
            process_log_max_bytes=int(
                env.get("PROCESS_LOG_MAX_BYTES", str(DEFAULT_PROCESS_LOG_MAX_BYTES))
            ),
            process_credential_grace_seconds=_parse_credential_grace_seconds(
                env.get("PROCESS_CREDENTIAL_GRACE_SECONDS")
            ),
            process_max_credential_seconds=_parse_max_credential_seconds(
                env.get("PROCESS_MAX_CREDENTIAL_SECONDS")
            ),
            process_sts_role_arn=env.get("PROCESS_STS_ROLE_ARN", DEFAULT_PROCESS_STS_ROLE_ARN),
            process_run_s3_endpoint=env.get("PROCESS_RUN_S3_ENDPOINT") or None,
            process_run_stall_seconds=int(
                env.get(
                    "PROCESS_RUN_STALL_SECONDS",
                    str(DEFAULT_PROCESS_RUN_STALL_SECONDS),
                )
            ),
            process_check_max_age_seconds=_parse_positive_int(
                "PROCESS_CHECK_MAX_AGE_SECONDS",
                env.get("PROCESS_CHECK_MAX_AGE_SECONDS"),
                DEFAULT_PROCESS_CHECK_MAX_AGE_SECONDS,
            ),
            process_check_lost_grace_seconds=_parse_positive_int(
                "PROCESS_CHECK_LOST_GRACE_SECONDS",
                env.get("PROCESS_CHECK_LOST_GRACE_SECONDS"),
                DEFAULT_PROCESS_CHECK_LOST_GRACE_SECONDS,
            ),
            process_extract_max_running=_parse_extract_max_running(
                env.get("PROCESS_EXTRACT_MAX_RUNNING")
            ),
            process_network_max=_parse_network_max(
                env.get("PROCESS_NETWORK_MAX", DEFAULT_PROCESS_NETWORK_MAX)
            ),
            process_hardware_profiles_file=env.get("PROCESS_HARDWARE_PROFILES_FILE") or None,
            process_input_stage_concurrency=int(
                env.get(
                    "PROCESS_INPUT_STAGE_CONCURRENCY",
                    str(DEFAULT_PROCESS_INPUT_STAGE_CONCURRENCY),
                )
            ),
            process_executor=process_executor,
            # K-5 review C9: read only where they are used, so a malformed
            # PROCESS_K8S_* value cannot stop a Docker deployment.
            **(_k8s_settings(env) if process_executor == "kubernetes" else {}),
            image_scanner_image=_optional(env.get("IMAGE_SCANNER_IMAGE"))
            or DEFAULT_IMAGE_SCANNER_IMAGE,
            process_scanner_network=_optional(env.get("PROCESS_SCANNER_NETWORK"))
            or DEFAULT_PROCESS_SCANNER_NETWORK,
            image_scanner_db_update=_parse_bool(env.get("IMAGE_SCANNER_DB_UPDATE"), True),
            grype_db_update_url=_optional(env.get("GRYPE_DB_UPDATE_URL")),
            registry_dockerhub_user=_optional(env.get("REGISTRY_DOCKERHUB_USER")),
            registry_dockerhub_token=_optional(env.get("REGISTRY_DOCKERHUB_TOKEN")),
            image_scan_concurrency=_parse_scan_concurrency(env.get("IMAGE_SCAN_CONCURRENCY")),
            flow_stats_retention_days=int(
                env.get(
                    "FLOW_STATS_RETENTION_DAYS",
                    str(DEFAULT_FLOW_STATS_RETENTION_DAYS),
                )
            ),
            db_pool_min=int(env.get("DB_POOL_MIN", str(DEFAULT_DB_POOL_MIN))),
            db_pool_max=int(env.get("DB_POOL_MAX", str(DEFAULT_DB_POOL_MAX))),
            worker_concurrency=worker_concurrency,
            worker_bytes_concurrency=worker_bytes_concurrency,
            flow_stats_flush_seconds=_parse_flush_seconds(env.get("FLOW_STATS_FLUSH_SECONDS")),
            queue_delete_jobs=_parse_queue_delete_jobs(
                env.get("QUEUE_DELETE_JOBS", DEFAULT_QUEUE_DELETE_JOBS)
            ),
            queue_retention_hours=int(
                env.get("QUEUE_RETENTION_HOURS", str(DEFAULT_QUEUE_RETENTION_HOURS))
            ),
            queue_failed_retention_hours=int(
                env.get(
                    "QUEUE_FAILED_RETENTION_HOURS", str(DEFAULT_QUEUE_FAILED_RETENTION_HOURS)
                )
            ),
            gdal_cachemax_mb=int(env.get("GDAL_CACHEMAX", str(DEFAULT_GDAL_CACHEMAX_MB))),
            fetch_chunk_bytes=int(env.get("FETCH_CHUNK_BYTES", str(DEFAULT_FETCH_CHUNK_BYTES))),
            fetch_transfer_concurrency=int(
                env.get("FETCH_TRANSFER_CONCURRENCY", str(DEFAULT_FETCH_TRANSFER_CONCURRENCY))
            ),
            job_timeout_seconds=_parse_positive_int(
                "JOB_TIMEOUT_SECONDS",
                env.get("JOB_TIMEOUT_SECONDS"),
                DEFAULT_JOB_TIMEOUT_SECONDS,
            ),
            transfer_job_timeout_seconds=_parse_positive_int(
                "TRANSFER_JOB_TIMEOUT_SECONDS",
                env.get("TRANSFER_JOB_TIMEOUT_SECONDS"),
                DEFAULT_TRANSFER_JOB_TIMEOUT_SECONDS,
            ),
            process_job_timeout_seconds=_parse_positive_int(
                "PROCESS_JOB_TIMEOUT_SECONDS",
                env.get("PROCESS_JOB_TIMEOUT_SECONDS"),
                DEFAULT_PROCESS_JOB_TIMEOUT_SECONDS,
            ),
            health_heartbeat_stale_seconds=_parse_int_at_least(
                "HEALTH_HEARTBEAT_STALE_SECONDS",
                env.get("HEALTH_HEARTBEAT_STALE_SECONDS"),
                DEFAULT_HEALTH_HEARTBEAT_STALE_SECONDS,
                MIN_HEALTH_HEARTBEAT_STALE_SECONDS,
            ),
            health_slot_grace_seconds=_parse_int_at_least(
                "HEALTH_SLOT_GRACE_SECONDS",
                env.get("HEALTH_SLOT_GRACE_SECONDS"),
                DEFAULT_HEALTH_SLOT_GRACE_SECONDS,
                MIN_HEALTH_SLOT_GRACE_SECONDS,
            ),
        )
        check_job_timeouts(settings)
        return settings


def job_timeout_bounds(settings: Settings) -> list[tuple[str, int, str, int]]:
    """Every (timeout setting, value, stall setting, value) pair where the
    timeout must sit JOB_TIMEOUT_MARGIN_SECONDS below the stall window (#224).

    One table, read by ``check_job_timeouts`` at start-up and by the guard test
    that checks every registered job against it.
    """
    return [
        ("JOB_TIMEOUT_SECONDS", settings.job_timeout_seconds,
         "WEBHOOK_STALL_SECONDS", settings.webhook_stall_seconds),
        ("TRANSFER_JOB_TIMEOUT_SECONDS", settings.transfer_job_timeout_seconds,
         "INGEST_FETCH_STALL_SECONDS", settings.ingest_fetch_stall_seconds),
        ("TRANSFER_JOB_TIMEOUT_SECONDS", settings.transfer_job_timeout_seconds,
         "INGEST_STORED_STALL_SECONDS", settings.ingest_stored_stall_seconds),
        ("TRANSFER_JOB_TIMEOUT_SECONDS", settings.transfer_job_timeout_seconds,
         "DELIVERY_STALL_SECONDS", settings.delivery_stall_seconds),
        ("TRANSFER_JOB_TIMEOUT_SECONDS", settings.transfer_job_timeout_seconds,
         "FINALIZE_STALE_SECONDS", settings.finalize_stale_seconds),
        ("PROCESS_JOB_TIMEOUT_SECONDS", settings.process_job_timeout_seconds,
         "PROCESS_RUN_STALL_SECONDS", settings.process_run_stall_seconds),
    ]


def check_job_timeouts(settings: Settings) -> None:
    """Refuse a job timeout that a ledger sweep would overtake (#224).

    A sweep re-drives rows older than its stall window. If the job that owns
    them can still be running then, the same work runs twice. Raised at
    start-up, like the other cross-setting checks, so widening one setting
    without the other fails loudly instead of under load.
    """
    for timeout_name, timeout, stall_name, stall in job_timeout_bounds(settings):
        if timeout > stall - JOB_TIMEOUT_MARGIN_SECONDS:
            raise ValueError(
                f"{timeout_name} ({timeout}) must be at least"
                f" {JOB_TIMEOUT_MARGIN_SECONDS} s below {stall_name} ({stall}),"
                f" or the sweep re-drives work that is still running;"
                f" lower {timeout_name} or raise {stall_name}"
            )


class SizingWarning(NamedTuple):
    """A startup WARNING `main.run()` logs: the message is constant, the numbers ride in `extra`."""

    message: str
    extra: dict[str, int]


def sizing_warnings(settings: Settings) -> list[SizingWarning]:
    """Cross-setting invariants that do not error but degrade under load (M3-D).

    A pool smaller than the job slots plus the overlapping periodic ticks makes
    callers wait `pool.timeout` and raise PoolTimeout — invisible until the
    first load rehearsal, so it is said out loud at startup instead.
    """
    warnings: list[SizingWarning] = []
    required = settings.worker_concurrency + POOL_HEADROOM
    if settings.db_pool_max < required:
        warnings.append(
            SizingWarning(
                "DB_POOL_MAX is below WORKER_CONCURRENCY + 6; repo checkouts will wait"
                " and raise PoolTimeout under load",
                {
                    "db_pool_max": settings.db_pool_max,
                    "worker_concurrency": settings.worker_concurrency,
                    "required": required,
                },
            )
        )
    return warnings
