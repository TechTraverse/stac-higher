# Backend — local stack, app environment, and Astro API routes

The operational reference for the platform behind the STAC client: what
`docker compose up -d` starts, the environment the Astro app reads, and every
Astro server route with its access rule. Per-area design docs are linked from
[`README.md`](README.md); this file is the map, not the narrative.

## Local stack (`docker compose up -d`, repo root)

| Service | Port | Notes |
|---|---|---|
| **pgstac** (PostgreSQL + PostGIS) | :5433 | Also backs the app's `stac_higher.*` schema (`DATABASE_URL` overrides the default connection string; app migrations run on the first API request via middleware). The `pgstac-migrate` one-shot migrates a persisted volume's pgstac schema to the pinned version on every `up` — the pgstac image only installs its schema on fresh volumes (ADR 0001, I-54). |
| **stac-fastapi-pgstac** | :8082 | Transaction extension enabled (full CRUD). |
| **stac-auth-proxy** | :8081 | In front of stac-fastapi. Pass-through by default (`DEFAULT_PUBLIC=true`, no login needed). The client's **built-in catalog** points here (`BUILTIN_CATALOG_PUBLIC_URL`, default `http://localhost:8081`) and is seeded as an undeletable entry on `/catalogs`. |
| **Keycloak** | :8180 | admin/admin, realm `stac-higher` imported from `infra/keycloak/realm-stac-higher.json`. Realm import is **skipped once the realm exists in the persisted volume** — edits to the realm file only take effect after `docker compose down -v`. |
| **MinIO** | :9000 API / :9001 console | minioadmin/minioadmin, bucket `stac-higher`. |
| **pipeline** (`services/pipeline`, Python) | :8083 | Queue worker + scheduler; `/health` (full report), `/livez` (stuck workers only: the Kubernetes liveness probe), Prometheus `/metrics` (`docs/monitoring.md`). Reference: `services/pipeline/README.md`. |
| **docker-socket-proxy** | internal | The least-privilege seam through which the pipeline launches process-run containers (`CONTAINERS=1 IMAGES=1 INFO=1 POST=1`, everything else 403 — ADR 0013; `INFO` since K-3, the read-only `GET /info` the executor probes for an NVIDIA runtime and the CPU count before a launch (it also discloses daemon metadata; the proxy is reachable from every service on the default compose network, not only the pipeline, I-171); `IMAGES` since C-2 for pull-by-digest, ADR 0021: the pipeline can now pull and delete images on the daemon, and it pulls only digests that exist as an approved/flagged `container_images` row. Residual: the proxy has no way to permit pull alone — `IMAGES=1` also allows push, tag, delete, load and the `fromSrc` URL import; the executor's own digest-pin check, and being the proxy's only client, is what keeps that extra surface from being exercised). The pipeline never holds `/var/run/docker.sock`; `DOCKER_HOST` must be the proxy or the executor refuses to start. Runs attach to the internal `process-runs` network (or `none`, the default) and execute the platform image from `services/process-runtime/` — two images built together by `docker buildx bake -f services/process-runtime/docker-bake.hcl` from the repo root: the base and the `stactools` variant carrying the built-in extractor library (X-2; the bake file also supplies the `fixtures` context through which `tests/contract-fixtures/builtin-extractors.json` reaches the pipeline and runtime images). |
| **image scanner** | none (a run) | Not a service: `services/image-scanner/` is a platform image (Syft 1.52.0 + Grype 0.119.0, vulnerability DB baked at build) that the pipeline's `pipeline.image_scan_drain` launches once per `image_scans` row through the same executor as a process run (C-2, ADR 0021). It runs on the `scanner-egress` network (egress-capable, MinIO attached, nothing else), gets an STS credential bounded to `scans/{image_id}/{scan_id}/`, and writes the SBOM pair, the Grype findings and `result.json` there. Build: `docker buildx bake -f services/process-runtime/docker-bake.hcl image-scanner`. `allowed_registries` is enforced in software because the network cannot filter by host (I-123). |
| **titiler-pgstac** | :8084 | OGC API Tiles for rasters, per STAC collection off pgstac. Derived image (`infra/titiler/`) maps platform `/api/assets/...` hrefs to the bucket (G-4). |
| **tipg** | :8085 | OGC API Features/Tiles for vector tables in the shared PostGIS. |
| **cube-server** (profile `cube`) | :8086 | Not started by plain `docker compose up -d`; bring it up with `docker compose --profile cube up -d` (also starts the two one-shots). XYZ tiles + OGC EDR for registered virtual Icechunk cubes (`infra/cube-server/`, Z-7; design in [`serving.md`](serving.md) "the cube-server"). Read-only: DB login `cube_server` (member of migration 033's `stac_higher_cube_reader`, created by the `cube-db-role` one-shot from `infra/cube-server/compose-db-role.sql`) and Silo user `cube-reader` (policy `cube-read`, created by the `cube-silo-user` one-shot, reads only `assets/*/_cube/*`). Env: `CUBE_DB_DSN`, `CUBE_S3_ENDPOINT`, `CUBE_S3_ACCESS_KEY_ID`, `CUBE_S3_SECRET_ACCESS_KEY` (both optional, set both or neither: unset = the default AWS credential chain), `CUBE_S3_REGION` (default `us-east-1`), `PLATFORM_ASSET_BUCKET`, `CUBE_POLL_SECONDS` (15), `CUBE_CORS_ORIGINS` (`*`); libpq's `PGSSLMODE` / `PGSSLROOTCERT` apply to `CUBE_DB_DSN`. |

**Ports are loopback-only (#239).** Every published port is bound to
`127.0.0.1`: the stack ships default credentials (Postgres `password`, Keycloak
`admin`, Silo `minioadmin`) and an unauthenticated catalog write API, so it must
not listen on shared Wi-Fi. Service-to-service traffic uses the compose network
and is unaffected. When another machine really must reach the stack, layer the
opt-in overlay (it restores all-interface binding; trusted networks only, and
the browser-facing `localhost` URLs then need pointing at this host):

    docker compose -f docker-compose.yml -f docker-compose.lan.yml up -d

**Container logs are capped.** Every service, one-shot init jobs included, uses
the `x-logging` block at the top of `docker-compose.yml` (json-file, 10 MB x 3
files, so about 30 MB per container). Process-run containers are not compose
services and are covered by #222. No `mem_limit`s are set: the repo has no
per-service memory measurement to justify a number, and a guessed limit would
OOM-kill Postgres or the pipeline under the load harness.

**The runtime images are not built by `up`.** The images that run user code
(`stac-higher-process-runtime`, `stac-higher-process-runtime-stactools`) and
the image scanner sit behind the build-only profile `runtime-images`; a missing
one shows up as a graph with no items. Build them once, and after changing
`services/process-runtime/` or `services/image-scanner/`:

    docker compose --profile runtime-images build

Plain `docker compose up -d` neither builds nor starts them. (`docker buildx
bake -f services/process-runtime/docker-bake.hcl` builds the same images and is
what CI uses.)

### Freeing disk space

Logs are capped, but images, build cache and volumes are not. In order of how
much they usually give back, safest first:

- `docker system df` shows where the space is.
- `docker builder prune` drops build cache; `docker image prune` drops dangling
  images (re-run `docker compose build` costs time, loses no data).
- Finished process-run containers: `docker container prune` removes stopped
  containers, including old run containers the pipeline left for log reading.
- Data volumes (`pgdata`, `minio-data`, `keycloak-data`) hold the catalog and
  assets. Removing them (`docker compose down -v`) wipes the stack; afterwards
  rebuild the demos (`uv run python -m pipeline.demo seed`, see the demo
  README). Never prune volumes on a machine that also runs other stacks.
- A long-running GOES loop fills `minio-data` fastest: pause it after demos.

**In a cluster** the Helm chart runs stac-fastapi, the auth-proxy (enforced
with `auth.mode: oidc`, pass-through with `bypass`), titiler, tipg and the
cube-server, each with its own database role and public host, and creates the
cube-server's login in its db-bootstrap hook instead of the `cube-db-role`
one-shot: [`../infra/helm/stac-higher/README.md`](../infra/helm/stac-higher/README.md)
"Catalog plane and cube-server".

**The cube services are opt-in.** `cube-server`, `cube-db-role` and
`cube-silo-user` sit behind the compose profile `cube`: `docker compose
--profile cube up -d` starts them (add `--build` to rebuild the image); plain
`docker compose up -d`, and the CI e2e job, do not (#130). Stop them with
`docker compose --profile cube down` or `stop cube-server`.

**The cube reader role outside compose.** Migration 033 creates the NOLOGIN
group `stac_higher_cube_reader` with `USAGE` on `stac_higher` and
`SELECT (id, cube_collection_id, enabled, config, source_prefixes)` on
`stac_higher.cube_sinks`. If the app's DB user lacks `CREATEROLE` (a managed
database), the migration only raises a Postgres WARNING (visible in the
database server's log, not the app's); run, as an admin:

```sql
CREATE ROLE stac_higher_cube_reader NOLOGIN;
GRANT USAGE ON SCHEMA stac_higher TO stac_higher_cube_reader;
GRANT SELECT (id, cube_collection_id, enabled, config, source_prefixes)
  ON stac_higher.cube_sinks TO stac_higher_cube_reader;
CREATE ROLE cube_server LOGIN PASSWORD '<secret>' IN ROLE stac_higher_cube_reader;
```

OGC serving is **link-level** exposure only: the per-collection
`serving_enabled` toggle (migration 019) controls whether the collection page
advertises the endpoints; nothing gates the services until I-1. Two UI
surfaces read it — the item page's raster overlay (G-5) and the product page's
**Preview** tab. Design + caveats: [`serving.md`](serving.md).

### Auth-enforced overlay

Opt-in enforcement (authenticated transactions + audience check, reads still
public, plus the ADR 0015 per-collection `externally_writable` write policy
via a derived proxy image; direct collection writes without `X-BFF-Auth` are
refused 403, so collections are written only through the BFF, #215):

```sh
export CATALOG_BFF_SHARED_SECRET=$(openssl rand -hex 32)   # or .env; mandatory — the app process needs it too
docker compose -f docker-compose.yml -f infra/compose.auth-enforced.yml up -d --build --wait
```

The derived proxy image is also published as `stac-higher-auth-proxy` (see
[`releases.md`](releases.md)) and honours `AUTH_BEARER_AUDIENCE_CLAIM`
([`auth.md`](auth.md)).

See [`decisions/0002-auth-proxy-enforcement.md`](decisions/0002-auth-proxy-enforcement.md)
and [`decisions/0015-proxy-write-policy.md`](decisions/0015-proxy-write-policy.md).

Manual-testing overlay: `infra/compose.strict-image-policy.yml` runs the
pipeline on a stricter image policy (C-5); recipe in
`services/pipeline/src/pipeline/demo/README.md` "Images loop".

### Base images (pinned by digest)

Every `FROM` and every third-party compose `image:` is `tag@sha256:<index digest>`
(GitHub #60); `services/pipeline/tests/test_base_image_pins.py` fails CI on an
unpinned one. Dependabot's `docker` and `docker-compose` entries refresh the
digests weekly. Workflow service images (`.github/workflows/*.yml`) are pinned
too and are bumped by hand alongside the compose pin, because Dependabot does
not refresh them. To bump by hand (an urgent CVE):

    docker buildx imagetools inspect python:3.12-slim-trixie --format '{{json .Manifest}}'

Take `.digest`, the multi-arch index, never a per-platform manifest. Replace it
everywhere the tag appears (`git grep -n 'python:3.12-slim-trixie@'`), rebuild,
and for the process-runtime images re-add the new `:latest` digest on
`/images`: the runtime is scanned under the default policy like any user image.

## App environment

| Variable | Purpose |
|---|---|
| **Browser runtime config**: `BUILTIN_CATALOG_PUBLIC_URL` (fallback `PUBLIC_BUILTIN_CATALOG_URL`; default `http://localhost:8081`), `TITILER_URL` (`PUBLIC_TITILER_URL`; `http://localhost:8084`), `TIPG_URL` (`PUBLIC_TIPG_URL`; `http://localhost:8085`), `CUBE_SERVER_URL` (`http://localhost:8086`), `PROCESS_NETWORK_MAX` (`PUBLIC_PROCESS_NETWORK_MAX`; `isolated`) | Read by the server per request and injected into every page as `window.__STAC_HIGHER_CONFIG__`, so a change needs a restart, not a rebuild. Read from `process.env` only: `astro dev` does not load `app/.env` into it for these names or their `PUBLIC_*` fallbacks, so export them in the dev server's shell (`set -a; source ../.env; set +a` before `npm run dev`). A non-http(s) URL makes every page route answer **500** before the page renders, with the variable named in the server log (the body stays generic); API routes are unaffected. The chart's readiness probe (`GET /`) therefore fails on a bad value. |
| `BUILTIN_CATALOG_URL` | Server-side BFF forward target; falls back to the public catalog URL. In a cluster it is the internal service address, and that host must then be in `SAFE_FETCH_ALLOW_HOSTS`, because `forwardUpstream` and `snapshotPriorItem` go through `safeFetch`. |
| `DATABASE_URL` | The app's database. **Required in production** (a production build, or `NODE_ENV=production` as the app image sets): unset or blank, the first database use fails with `DATABASE_URL is not set; …`, and the app-migrate Job exits 1 before any pod rolls (#219). Outside production it defaults to the local compose database (port 5433). Keep `sslmode`/`sslrootcert` and the timeout parameters below out of it: parameters in the URL override `PGSSLROOTCERT` and the `DATABASE_*_MS` variables. |
| `DATABASE_CONNECT_TIMEOUT_MS`, `DATABASE_STATEMENT_TIMEOUT_MS`, `DATABASE_IDLE_IN_TRANSACTION_TIMEOUT_MS` | Whole milliseconds, at most `2147483647` (about 24.8 days, the most Node and Postgres take; #287); defaults `10000`, `30000`, `60000` (#219). Connect: waiting for a pooled or new connection. Statement: one SQL statement, server side, lock waits included. Idle in transaction: a session idle inside an open transaction is ended, releasing its locks. `0` sets no limit from the app (the database's own setting then applies); anything else malformed fails the first database use, naming the variable. Migrations lift the statement limit for their own transaction; connection and association delete raise it to 10 min for their `ingest_files` scans and updates (impact counts, reference scan, soft-delete transaction), and the soft-delete transaction waits at most 10 s for a row lock, answering `409 { retryable: true }` when an ingest holds the rows (`lib/db/bulk.ts`). The 10 min figure is an estimate, not yet measured on a large connection (#283). A connection the database drops (restart, failover) is logged as `[db] connection error: …` and replaced; it no longer crashes the process. The statement and idle limits are sent as connection startup parameters, which RDS accepts; a pooler put in front (PgBouncer, RDS Proxy) must pass them through (`connection.ts` note (c)). |
| `PGSSLROOTCERT` | Path to the CA bundle for database TLS (on RDS, the region's bundle, mounted from the chart's `database.caBundle` ConfigMap, spec §7.2). Set → TLS with certificate and hostname verification (libpq clients — the pipeline, cube-server — also need `PGSSLMODE=verify-full`). Unset → today's behaviour. An unreadable or empty file fails the first query, naming the path. |
| `S3_ENDPOINT`, `S3_BUCKET`, `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY`, `S3_REGION`, `S3_FORCE_PATH_STYLE` | Object storage (MinIO defaults work locally). Credentials: both keys empty or unset → the AWS SDK default credential chain (Pod Identity / IRSA on EKS); nothing S3 set at all → compose MinIO `minioadmin`; exactly one key set → error on first storage use. With a MinIO `S3_ENDPOINT` you must also set both keys (`minioadmin`): an endpoint without keys selects the AWS default chain, so a laptop would sign MinIO URLs with the developer's AWS profile. `S3_ENDPOINT` must be **browser-reachable** — `app/src/lib/storage/` presigns offline and never streams bytes (ADR 0005). |
| `CREDENTIALS_MASTER_KEY` | AES-256-GCM key for write-only connection credentials — dev key command in [`connections.md`](connections.md). |
| `CATALOG_BFF_SHARED_SECRET` | Stamps `X-BFF-Auth` on BFF writes so the enforced proxy exempts app writes (ADR 0015). |
| `SAFE_FETCH_ALLOW_HOSTS` | `safeFetch` blocks private/loopback targets; for dev against local pgstac it must be `localhost,127.0.0.1` (the `.env.example` value), exported into the dev server's shell like the master key (`set -a; source ../.env; set +a` before `npm run dev`); without it, creating a collection 403s. `SAFE_FETCH_LOG=0` silences its logs. |
| `PROXY_AUTH_TOKEN` | Optional; makes `/api/proxy` require an `X-Proxy-Auth` header (on top of the login it always requires). `/api/proxy` always rejects `Sec-Fetch-Site: cross-site`. Every `/api/proxy` response, refusals included, carries `Cache-Control: no-store`; the upstream's `Cache-Control`, `ETag` and `Last-Modified` are not passed on (#267). |
| Auth (`AUTH_MODE`, OIDC issuer/client, claims mapping, `AUTH_BEARER_AUDIENCE_CLAIM`) | Full reference: [`auth.md`](auth.md). Dev-bypass is the default in dev — a static operator identity, so unit tests and e2e need no IdP. |
| `STAGING_*` | Pipeline-side TTL sweep of abandoned `staging/` uploads. |
| `CUBE_SNAPSHOT_RETENTION_SECONDS`, `CUBE_REPO_WARN_BYTES` | Pipeline-side cube maintenance (Z-6): snapshots older than the retention (default `3600`, at least `300`) are expired and garbage-collected on sinks with a window; a repository at or above the byte threshold (default 1 GiB) makes the sink's `last_maintenance.status` `attention`. Reference: [`monitoring.md`](monitoring.md) "Cube repositories". |
| `PROCESS_MAX_CREDENTIAL_SECONDS` / `PROCESS_CREDENTIAL_GRACE_SECONDS` | Integer seconds. The cap is unset = no limit, otherwise at least 900; set it to `3600` on AWS (the STS role-chaining cap). A revision whose profile `max_queue_wait_seconds` + `timeout_seconds` + grace exceeds the cap is refused at deploy with **422** `credential_budget_exceeded` (R-1); the pipeline refuses at mint (R-2). The grace is shared with the pipeline (default 300). A malformed value fails the deploy with the variable named. |
| `PROCESS_CHECK_MAX_AGE_SECONDS`, `PROCESS_CHECK_LOST_GRACE_SECONDS`, `PROCESS_CHECKS_RETENTION_DAYS` | Pipeline-side "Run once" drain (#55): a test request not started within the max age (default `900`) fails as expired; one claimed but never given a run fails as lost after the max age plus the grace (default `600`); finished requests are deleted after the retention (default `30` days). Whole numbers >= 1. Reference: [`processes.md`](processes.md) "Test runs". |
| `PROCESS_HARDWARE_PROFILES_FILE` | Path to the deployment's hardware-profile document (K-1); validated strictly at deploy time and served (minus `backend`) on `GET /api/processes/hardware-profiles`. Unset means the repo checkout's `infra/hardware-profiles/local.json`. |
| `PROCESS_IMAGE_POLICY_FILE` | Path to the deployment's image policy (C-1, container-images spec §7): allowed registries, size cap, block rules, scan window. It is read only when a revision names a user image (`inline_python_on_image` / `container`). A missing or invalid file makes those deploys fail closed (503 `image_policy_unavailable`), and inline deploys never read it. Unset means the repo checkout's `infra/image-policy/default.json`. The app (`app/src/lib/images/policy.ts`) caches the parsed policy in memory for the life of the process, keyed by path, so editing the file on disk needs an app restart to take effect; the pipeline side (`pipeline/images/policy.py`) reads and reparses the file on every call, so it always sees the current contents. |
| `INTERNAL_API_TOKEN` | Shared secret for `/api/internal/*` (C-3). **Not optional**: `/api/internal/images/approved` fails closed — unset or empty, it answers 404 as if the route did not exist; set, a caller must send it as `X-Internal-Token` (constant-time compare) or gets 401. A deployment must configure it before wiring the K-6 admission policy to this seam, in addition to never routing `/api/internal/*` from its public ingress. |

## Deployment: S3 credentials and database TLS (R-2)

**S3 credentials.** Blank `STAGING_S3_ACCESS_KEY_ID` / `STAGING_S3_SECRET_ACCESS_KEY` (pipeline) and `CUBE_S3_ACCESS_KEY_ID` / `CUBE_S3_SECRET_ACCESS_KEY` (cube-server) mean the default AWS credential chain. Keys come as a pair: one without the other fails startup. Compose keeps the MinIO keys, so the local stack is unchanged. A signed user connection never uses the chain: it is refused when it has no keys of its own, so it cannot be signed with the pipeline's identity. The pinned client libraries support Pod Identity and IRSA as follows.

| Workload · Client | Pinned version | Pod Identity (container credentials full URI + token file) | IRSA (web identity) | Evidence |
|---|---|---|---|---|
| pipeline · boto3/botocore (platform S3, STS, and the credentials behind EXTRACT's GDAL reads) | 1.43.49 | yes | yes | `ContainerProvider` allows `169.254.170.23` / `fd00:ec2::23` and reads `AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE`; `AssumeRoleWithWebIdentityProvider` is present. |
| pipeline · rasterio / GDAL (platform `/vsis3`) | rasterio 1.5.0 | n/a | n/a | Credentials come from botocore through `AWSSession(session=...)`, so GDAL's own chain is not used and its version does not matter here. |
| pipeline · Icechunk (cube writer) | 2.3.0 (aws-config 1.8.15) | yes | yes | `ecs.rs` allows `169.254.170.23` / `fd00:ec2::23` and reads the token file; the strings `AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE` and `AWS_WEB_IDENTITY_TOKEN_FILE` are in the binary. `None` keys select `S3Credentials.FromEnv`; blank strings raise, hence the normalisation. |
| pipeline · obstore | 0.11.1 (object_store 0.14.1) | yes | yes | Config keys `aws_container_credentials_full_uri`, `aws_container_authorization_token_file`, `aws_web_identity_token_file`. Used only unsigned, for anonymous cube sources, so no platform credential reaches it. |
| cube-server · Icechunk | 2.3.0 (aws-config 1.8.15) | yes | yes | As the pipeline Icechunk row. |
| titiler · titiler-pgstac 1.7.2 base, rasterio 1.4.3 wheel (GDAL 3.9.3) | GDAL 3.9.3 | yes (GDAL 3.9 or later, OSGeo/gdal#9877; `libgdal` carries `AWS_CONTAINER_CREDENTIALS_FULL_URI` / `AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE`) | yes (`AssumeRoleWithWebIdentity`) | The image has no boto3, so rasterio hands GDAL nothing and GDAL's own chain applies. The chart must not set `AWS_ACCESS_KEY_ID` for titiler on AWS. |
| app | `@aws-sdk/client-s3` v3 (presigning) | pinned in `app/package.json` | yes | yes | The SDK default provider chain runs when both `S3_ACCESS_KEY_ID`/`S3_SECRET_ACCESS_KEY` are empty (`app/src/lib/storage/config.ts`); refreshable Pod Identity / IRSA credentials are handled by the SDK. Nothing S3 set at all → compose MinIO keys (R-1). |

No workload needs the IRSA toggle for a library gap. The toggle remains for the role-chaining question (spec section 8, R-11).

**Run credential budget.** `PROCESS_MAX_CREDENTIAL_SECONDS` bounds the lifetime of any run credential the pipeline mints. On AWS, STS role chaining caps a session at one hour, so set `3600`. A run's credentials last its hardware profile's `max_queue_wait_seconds` + its `timeout_seconds` + `PROCESS_CREDENTIAL_GRACE_SECONDS` (at least 900 s). A revision whose sum exceeds the cap is refused at deploy (422, `credential_budget_exceeded`), and the pipeline's mint refuses the same sum, never clamping it, so a run ends dead rather than starting with a credential that would expire under it. The deploy gate and the mint agree on every case of the shared fixture `tests/contract-fixtures/process-credential-budget.json`. Image scans are included, with no queue wait. Unset means no limit. If the cap is unset or above what the role allows, STS itself refuses the `DurationSeconds` and the run also ends dead with `credential_budget_exceeded`, naming the cap to set (never an endless requeue). Both settings are parsed the same way by the app and the pipeline: digits only, no sign; a blank grace means 300; a bad value fails startup naming the variable.

**Database TLS.** Set `PGSSLMODE=verify-full` and `PGSSLROOTCERT=<path to the RDS CA bundle>` (for example `/etc/rds/ca-bundle.pem`), or put both keys in the DSN as `?sslmode=verify-full&sslrootcert=/etc/rds/ca-bundle.pem`. libpq reads them for every connection the pipeline makes: the async pool, Procrastinate, the LISTEN connection, the query-queue drainer, pypgstac's `PgstacDB` (it passes the DSN through), and `pypgstac migrate`, which with no `--dsn` reads `PG*` variables. The cube-server's `CUBE_DB_DSN` behaves the same. `sslrootcert=system` (libpq 16 or later) uses the OS trust store instead. Unset keeps today's behaviour. Pinned by both `test_db_tls.py` files (`services/pipeline/tests/`, `infra/cube-server/tests/`).

**Migrations as a command**: `node app/dist/server/migrate.mjs` in the app image (`npm run migrate --workspace app` locally after a build) applies `runMigrations()` and exits 0/1. It is used by the chart's app-migrate Job. The first-request path stays (advisory-locked, so both can race safely).

**Migration 037 on a large database.** 037 adds five partial indexes to `ingest_files` and `delivery_log` (#226). Migrations run in one transaction, so they are built with a plain `CREATE INDEX`: reads continue, but every write to the table waits until the migration commits, and each build reads its whole table once. That is milliseconds on a small table and minutes at tens of millions of rows. On a database that size, build them by hand **before** deploying the release that carries 037, one statement at a time, outside a transaction:

```sql
CREATE INDEX CONCURRENTLY IF NOT EXISTS ingest_files_stalled_idx
  ON stac_higher.ingest_files (status, updated_at)
  WHERE status IN ('fetching', 'stored', 'extracting', 'failed');
CREATE INDEX CONCURRENTLY IF NOT EXISTS ingest_files_link_status_idx
  ON stac_higher.ingest_files (association_id, status)
  WHERE status IN ('settled', 'failed');
CREATE INDEX CONCURRENTLY IF NOT EXISTS delivery_log_stalled_idx
  ON stac_higher.delivery_log (updated_at)
  WHERE status IN ('pending', 'delivering');
CREATE INDEX CONCURRENTLY IF NOT EXISTS delivery_log_outstanding_idx
  ON stac_higher.delivery_log (association_id, (COALESCE(item_created_at, created_at)))
  WHERE status IN ('pending', 'delivering', 'failed');
CREATE INDEX CONCURRENTLY IF NOT EXISTS delivery_log_dead_idx
  ON stac_higher.delivery_log (association_id)
  WHERE status = 'dead';
```

The migration's `IF NOT EXISTS` then finds them and does nothing. A concurrent build that fails leaves an **invalid** index under the same name, which `IF NOT EXISTS` also accepts: check, and drop and rebuild any row this returns.

```sql
SELECT c.relname FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
 WHERE NOT i.indisvalid AND i.indrelid IN ('stac_higher.ingest_files'::regclass, 'stac_higher.delivery_log'::regclass);
```

These statements must stay identical to the migration's (`record-table-indexes-migration.test.ts` pins the migration's text).

## Deployment: process runs on a cluster (K-5)

On a cluster there is no socket proxy. `PROCESS_EXECUTOR=kubernetes` (set by
the chart) makes the pipeline run every process run and image scan as a
Kubernetes Job in `stac-higher-runs`, admitted by Kueue, using its own
ServiceAccount's token against the API server. What it may do there is
exactly `infra/kubernetes/pipeline-role.yaml` (namespaced; no direct read
of a Secret: a compromised pipeline identity could still reach one through a
Job it creates until K-6's admission policy bounds what that Job may be,
I-184). It starts nothing until the runs namespace has the NetworkPolicy
`stac-higher-runs-default-deny`; `/health`'s `executor` key says which
executor runs and whether it is reachable. Details: `services/pipeline/README.md`
"Kubernetes executor (K-5)"; the objects a cluster needs: `infra/kubernetes/README.md`
and I-160.

## Astro server routes

Access shorthand: **member+** = any member of the owning group (admin sees
all); **operator+** = `operator`/`admin` role, and the mutation writes an
`audit_log` row (see [`auth.md`](auth.md) "RBAC & audit"). App→pipeline
requests are rows the pipeline drains (ADR 0004).

| Route | Method(s) | Purpose |
|---|---|---|
| `/api/proxy` | ALL | CORS proxy (`X-Proxy-Target` header). Requires login (401 + `X-Proxy-Login-Required: 1` when anonymous). The target must lie inside a registered catalog (`/api/proxy-catalogs`): same scheme, host and effective port, and a path equal to or below the catalog's at a segment boundary, compared on the parsed URL; the parsed href is what gets fetched. Otherwise 403 `{ error, code: "proxy_target_not_registered" }`. The one built-in exception is the STAC Index list `https://stacindex.org/api/catalogs`, GET only. `X-Proxy-Endpoint` is no longer read (#265) |
| `/api/proxy-catalogs` | GET, POST | List (any signed-in caller) / register (operator+, audited as `proxy_catalog` create with the `url` and `name` in `detail`) the external catalogs the proxy may reach. Global list (migration 035). The URL is normalized (lowercase host, default port and trailing slash dropped) and refused when it is not http(s), carries credentials, a query or a fragment, or is a literal private/loopback address (400 `invalid_url`). Idempotent: 201 new, 200 already registered. The proxy reads the list through a 15 s in-process cache, dropped on every register/delete in that process |
| `/api/proxy-catalogs/[id]` | DELETE | Remove a registered catalog (operator+, audited as `proxy_catalog` delete with the removed `url` and `name` in `detail`; hard delete). The `/catalogs` page lists the registered catalogs and offers Remove to operators and admins |
| `/api/extensions` | GET, POST | List / create extensions |
| `/api/extensions/[id]` | GET, PUT, DELETE | Get / update / delete an extension |
| `/api/extensions/[id]/schema` | GET | Serve extension as JSON Schema |
| `/api/extensions/import` | POST | Fetch + store external JSON Schema |
| `/api/extensions/preview` | POST | Preview external schema metadata |
| `/api/extensions/resolve-schema` | POST | Fetch + cache a JSON Schema (5-min TTL) |
| `/api/auth/login` | GET | Start OIDC login (PKCE redirect to the IdP) |
| `/api/auth/callback` | GET | OIDC redirect URI — code exchange, sets the session cookie |
| `/api/auth/logout` | GET | Clear session + IdP end-session redirect |
| `/api/auth/me` | GET | Current canonical identity (`locals.auth`) |
| `/api/audit` | GET | Paginated audit log (operator: own groups; admin: all) |
| `/api/connections` | GET, POST | List (member+: own groups; admin: all) / create (operator+) connections — credentials write-only, never returned |
| `/api/connections/[id]` | GET, PUT, DELETE | Get / update / delete a connection (group-owned; PUT replaces credentials wholesale) |
| `/api/connections/[id]/test` | POST | Request a connectivity test (inserts a `connection_checks` row the pipeline drains — ADR 0004) |
| `/api/connections/[id]/checks/[checkId]` | GET | Poll a test request |
| `/api/connections/[id]/host-key/reset` | POST | Clear the TOFU host-key pin so the next test re-pins (ssh/sftp) |
| `/api/uploads` | POST | Mint presigned PUT URLs for asset uploads (operator+). Body **with** `item` = canonical mode (trusted browser UI, ADR 0005 — returns `/api/assets/...` hrefs; bearer-token callers refused 403 `canonical_uploads_session_only`; owning-group + not-`archived` checked before any link is minted; audit detail carries `collection` + `item`); body **without** `item` = staged push mode (Phase 7 §4.1 — presigns into `staging/`, inserts a `staged_uploads` ledger row, returns `staging://` hrefs; requires `externally_writable`, not `archived`, owning-group membership) |
| `/api/uploads/[uploadId]` | GET | Poll a staged-upload session (`pending → finalizing → finalized \| rejected \| expired` + `result`) — the API-visible outcome of a push. Authenticated; admin, session group, or creator; others 404 — Phase 7 |
| `/api/assets/[collection]/[item]/[asset]` | GET | Authorize → 302 to a short-lived presigned URL for the canonical asset object (`{asset}` = filename) |
| `/api/collections/[id]/settings` | GET, PUT | Collection platform settings (ownership, `externally_writable`, retention/GC knobs, `archived`): GET member+, PUT operator+ audited (`collection_settings`) with the ADR 0003 group rules — M2-E |
| `/api/collections/[id]/settings/impact` | GET | Counted dry-run for the Settings warn-and-proceed dialog (`?retention_days=N` \| `?archived=true` → total/expired item counts; null counts when pgstac is absent) — M2-F, ADR 0011 |
| `/api/collections/[id]/cube-sink` | GET, PUT, PATCH, DELETE | Virtual cube sink on the cube collection `[id]` (ADR 0022, virtual cube spec §7). GET member+ (sink + ledger counts and the last 20 rows **by activity**, `updated_at`; `last_maintenance` is typed `CubeMaintenance`, its shape pinned by `cube-maintenance-summary.json`); PUT/PATCH/DELETE operator+ audited (`cube_sink`). Group rule = the cube collection's (outside your groups → 404). Source checks on PUT **and on enabling via PATCH**: the caller manages the source (a foreign source reads as `source_collection_not_found`), then 422 `code` `cube_collection_not_found`, `source_collection_not_found`, `no_reference_ingest`, `unsupported_source_protocol` (a reference ingest on a non-s3 connection), `signed_source_unsupported`. PATCH is optimistic like PUT: each attempt re-reads the row, re-checks it when enabling and writes only at that version, then 409 `cube_sink_conflict`. PUT and PATCH 409 `first_append_pending` while the sink has no snapshot yet and a ledger row is `pending` (any write bumps the version, making the pipeline redo the first append; a PUT that creates the sink is unaffected). PUT 409 `reserved_item_id` if the cube collection holds an item `_cube`; once the repository exists (`last_snapshot_id`), 409 `cube_layout_locked` for a changed source or layout. Before that, a source change resets the old source's prefixes, error and ledger. The PUT write is optimistic (#98): it applies only if the row's app `version` (returned on the sink) and repository existence are what it checked, re-checks once, then 409 `cube_sink_conflict` (retryable). DELETE only while no repository exists (else 409 `cube_repository_exists`: disable the sink, or delete the cube collection) — Z-2 |
| `/api/associations/reference-sources` | GET | Cube sink source picker (Z-8 card): collections with an enabled reference-mode ingest association, one row each with title, associations (protocol, anonymous) and the 422 refusal code PUT `/cube-sink` would give (`null` = eligible). member+: collections you can manage (owned by your groups, or unowned); admin: all — Z-8a |
| `/api/collections/[id]/connections` | GET, POST | List / create ingest associations for a built-in-catalog collection (member+ scoped list; operator+ create, group-owned — Phase 4) |
| `/api/collections/[id]/connections/[assocId]` | GET, PUT, DELETE | Get / update (enabled, `config`, expectation) / delete an association. PUT needs the right to use the link's connection (its group, or admin; else 403, #216) in both directions, except a bare `{ "enabled": false }`; DELETE needs only collection management |
| `/api/collections/[id]/connections/[assocId]/backfill` | POST | Request a backfill of existing items into a deliver association (operator+ who may use the link's connection — its group or admin, else 403 (#216); audited; inserts a `delivery_backfills` row the pipeline drains — Slice C) |
| `/api/collections/[id]/connections/[assocId]/backfills/[backfillId]` | GET | Poll a backfill request |
| `/api/collections/[id]/connections/[assocId]/deliveries` | GET | Delivery status for a deliver association (member+): recent `delivery_log` rows + per-status counts — Slice D |
| `/api/collections/[id]/connections/[assocId]/deliveries/[deliveryId]/redeliver` | POST | Dead-letter recovery (operator+ who may use the link's connection, else 403 (#216); audited `redeliver`): flip a `dead` row back into the retry path; the pipeline's retry sweep requeues it — Slice D |
| `/api/collections/[id]/connections/[assocId]/ingest-files` | GET | An ingest association's failed (`?status=failed`, default) or dismissed (`?status=abandoned`) files: latest-version ledger rows, newest change first, `limit` 1..200 (50) and a keyset `cursor`; returns `{ files, total, next_cursor }`. Member+ with association visibility; ingest associations only (400) — #75 |
| `/api/collections/[id]/connections/[assocId]/ingest-files/retry` | POST | Terminal-failure recovery (operator+, audited `retry`): body `{ file_ids: [...] }` or `{ all: true }`; latest-version `failed` rows go back to `settled` with `retries = 0` and no reason, so the next poll re-drives them. Returns `{ retried: n }`. Ingest only (400), enabled association only (409) — #75 |
| `/api/collections/[id]/connections/[assocId]/ingest-files/dismiss` | POST | Give up on files that will never succeed (operator+, audited `dismiss`): same body; latest-version `failed` rows become `abandoned` (reason kept), which no sweep moves and no alert counts; a file returns only if its source bytes change. Returns `{ dismissed: n }`. Ingest only (400), enabled association only (409) — #75 |
| `/api/collections/[id]/dispatch-dead-letters` | GET | Catalog changes of the collection that the pipeline's dispatcher gave up on (#252; `stac_higher.dispatch_dead_letters`): `?state=open` (default) or `resolved`, `limit` 1..200 (50), latest failure first. Returns `{ dead_letters, total }`; each row has the change (`event_id`, `item_id`, `op`), `reason`, `parts` still owed (null = all), `error`, `attempts`, the replay request and the resolution (`replayed`, `dismissed`, or `dispatched` when the pipeline finished the change itself). Member+ under the collection's group rule (else 404) |
| `/api/collections/[id]/dispatch-dead-letters/replay` | POST | Ask the pipeline to handle given-up changes again (operator+, audited `replay` against the collection): body `{ ids: [...] }` or `{ all: true }`; flags open rows, which the pipeline's minute poll drains (ADR 0004). Returns `{ requested: n }` |
| `/api/collections/[id]/dispatch-dead-letters/dismiss` | POST | Close given-up changes without replaying them (operator+, audited `dismiss`): same body; open rows resolve as `dismissed` and the `dispatch_dead` alert stops counting them. Returns `{ dismissed: n }` |
| `/api/alerts` | GET | List alerts (member+: own groups via the alert's connection; admin: all). Filters: `?state=firing\|acknowledged\|resolved\|open`, `?limit` — M2-B |
| `/api/alerts/[id]/ack` | POST | Acknowledge a firing alert (operator+, audited `ack`; suppresses notification, not detection — the pipeline keeps bumping `last_seen`) |
| `/api/alerts/[id]/resolve` | POST | Manually resolve an open alert (operator+, audited `resolve`); if the condition persists the monitor raises a NEW row, which re-notifies |
| `/api/alerts/unread` | GET | The caller's unread firing-alert count (member+; feeds the M2-D header bell) — M2-C |
| `/api/alerts/read` | POST | Advance the caller's own read watermark (member+; deliberately NOT operator-gated/audited — personal UI state) — M2-C |
| `/api/channels` | GET, POST | List (member+: own groups; admin: all) / create (operator+) per-group notification channels (`in_app` \| `webhook`); webhook signing secret is write-only (`has_secret`) — M2-C, ADR 0010 |
| `/api/channels/[id]` | GET, PUT, DELETE | Get / replace-config / delete a channel (group-owned; PUT replaces `config` wholesale, kind+group immutable) |
| `/api/monitoring/history` | GET | Daily flow-stats strip from `flow_stats_daily` (`?subject_kind=association\|process&subject_id&days`, window clamped server-side); member+ via the subject's owner — M5-F |
| `/api/monitoring/graph` | GET | The pipeline graph: typed nodes (connection / collection / process) + edges (ingest, deliver, process_source, process_output), member+ scoped. Shares `lib/graph/*` with the M5-D cycle check, so the picture and the write gate cannot disagree — M5-E |
| `/api/monitoring/flows` | GET | Cross-collection association list with `flow_stats` + expectation (member+: own groups; admin: all) — feeds `/monitoring` (M2-D) |
| `/api/processes/builtin` | POST | Create-or-reuse a group's built-in extractor process (operator+, audited `create`; X-4). **422** `credential_budget_exceeded` when the template's profile `max_queue_wait_seconds` + `timeout_seconds` + grace exceeds `PROCESS_MAX_CREDENTIAL_SECONDS` (R-1) |
| `/api/processes` | GET, POST | List (member+: own groups; admin: all) / create (operator+, audited) group-owned processes — Phase 9 M5-A |
| `/api/processes/hardware-profiles` | GET | The deployment's hardware profiles minus their backend blocks, plus the executor backend (member+; K-1) |
| `/api/processes/image-policy` | GET | The deployment's image policy minus `scan_limits` (member+; 503 `image_policy_unavailable` when unreadable) — C-3 |
| `/api/images` | GET, POST | The platform-wide image registry (C-3, ADR 0021). GET (member+): `?status`, `?q`, `?in_use`; rows carry computed `stale` and `in_use_by`. POST (operator+, audited `create` on `container_image`): `{reference, tag?, registry_connection_id?}` → the typed reference is normalized, its host checked against `allowed_registries` (422 `registry_not_allowed`), a credential must be a `registry` connection of the caller's group for that host and enabled (422 `registry_connection_disabled` otherwise); INSERTs a `pending` row + an `admission` scan and answers **202** `{id, image_id, scan_id, deduplicated}` (an open admission of the same reference/tag/credential is reused). The app never touches a registry |
| `/api/images/[id]` | GET | One image, its last ten scans, and the processes in the caller's groups whose current revision uses it (`in_use_elsewhere` counts the rest) — member+; 400 `invalid_id` for a malformed id |
| `/api/images/[id]/scans/[scanId]` | GET | Poll a scan by the 202's ids; returns `{scan, image}` with the image the scan belongs to now (the drain may de-duplicate by digest) — member+; 400 `invalid_id` for a malformed id |
| `/api/images/[id]/scans/[scanId]/findings` | GET | Authorize → 302 to a short-lived presigned URL for the full Grype JSON (`findings_ref`) — member+; 400 `invalid_id` for a malformed id |
| `/api/images/[id]/rescan` | POST | Request a scan (operator+, audited `rescan`): a `rescan` row, or an `admission` retry for an image that never scanned successfully (`scan_failed` → `pending`); 409 `scan_pending` / `image_revoked`; 400 `invalid_id` for a malformed id |
| `/api/images/[id]/exception` | POST | **Admin** (checked in-route; audited `exception` with the reason): `{reason, expires_at}`, expiry ≤ `exception_max_days`; rejected/flagged → approved, or REPLACES the exception an approved image carries (live or expired, C-4); 409 `image_not_exceptionable` otherwise; 400 `invalid_id` for a malformed id |
| `/api/images/[id]/revoke` | POST | **Admin** (checked in-route; audited `revoke`): any status → `revoked` (terminal), ending a live exception; 400 `invalid_id` for a malformed id |
| `/api/internal/images/approved` | GET | `?digest=sha256:…` → `{approved}`: could a run on that digest LAUNCH (approved/flagged, scanned inside the window). No session. Fails closed: 404 unless `INTERNAL_API_TOKEN` is set, then requires a matching `X-Internal-Token` (401 otherwise, constant-time compare). A deployment should also keep `/api/internal/*` off its public ingress. For the K-6 admission policy (spec §12) |
| `/api/processes/[id]` | GET, PUT, DELETE | Get / update / soft-delete a process. `current_revision` is NOT updatable — only a deploy moves it |
| `/api/processes/[id]/revisions` | GET, POST | List immutable revision snapshots / **deploy** (operator+, audited `deploy`): insert a revision + repoint `current_revision` in one transaction. `runtime.kind` is `inline_python` \| `inline_python_on_image` \| `container`. A kind 2/3 snapshot must name an approved, fresh, digest-equal image the process's group may use: otherwise **422** with `code` `image_not_approved` \| `image_stale` \| `image_group_mismatch` \| `image_digest_mismatch`, or **503** `image_policy_unavailable` when the policy cannot be read (C-1, ADR 0021). Also **422** `credential_budget_exceeded` when the hardware profile's `max_queue_wait_seconds` + `timeout_seconds` + grace exceeds `PROCESS_MAX_CREDENTIAL_SECONDS` (R-1); the same gate applies to "Update to current" (`{ from_builtin: true }`) |
| `/api/processes/[id]/sources` | GET, POST | List / attach a trigger source (operator+ who can also manage the collection; archived collections refused) |
| `/api/processes/[id]/sources/[sourceId]` | PUT, DELETE | Update trigger/expectation/enabled, or detach. `collection_id` is immutable (unique key + M5-D cycle edge) |
| `/api/processes/[id]/outputs` | GET, POST | List / attach an output collection (operator+, same collection rules) |
| `/api/processes/[id]/outputs/[outputId]` | DELETE | Detach an output; already-published items are untouched |
| `/api/processes/[id]/test` | POST | Request a test run (operator+, audited `test`) — inserts a `process_checks` row the pipeline drains (ADR 0004; `pipeline.process_check_drain`, #55) into a flagged test run that never publishes; 409 when nothing is deployed |
| `/api/processes/[id]/checks/[checkId]` | GET | Poll a test-run request (member+ of the owning group) |
| `/api/processes/[id]/runs` | GET | The run ledger (member+), newest first; `?limit` clamped server-side. Each run carries `requested_by`: the subject id that requested a test run, `null` for triggered/cron runs and once the request is pruned (#256) |
| `/api/processes/[id]/runs/[runId]/rerun` | POST | Dead-run recovery (operator+, audited `rerun`): flip a `dead` or `cancelled` row back to `queued` for the pipeline's run tick. Only dead or cancelled rows (K-4); any other run is a 409 naming its status, and an EXTRACTOR run is a 409 outright (its files are retried by the ingest sweep — G-6). The pinned revision is NOT changed — a re-run re-executes what failed — M5-C |
| `/api/processes/[id]/runs/[runId]/cancel` | POST | Stop a run (operator+, audited `cancel` on the process; K-4, closes I-81). 202 `{ run, outcome }`: a `queued` or retry-pending `failed` run flips to `cancelled` at once (`outcome: "cancelled"`); a `running` run gets `cancel_requested_at` and a `pg_notify('process_run_cancel', '')` in the same statement, and the pipeline stops it (SIGTERM, SIGKILL after 10 s), keeps its log and lands it `cancelled` (`"cancel_requested"`). A cancel wins over a run that exits meanwhile. Any other status is a 409 `run_not_cancellable` naming it; an unknown run is a 404. Extractor runs are cancellable. The app never touches the executor (ADR 0004) — K-4 |
| `/api/processes/[id]/runs/[runId]/log` | GET | Authorize → 302 to a short-lived presigned URL for the run log (member+ of the OWNING GROUP — stricter than the asset route, since a run log is arbitrary operator output). A run with no `log_ref` is a 404 — M5-F |
| `/api/catalog/[...path]` | POST, PUT, PATCH, DELETE | BFF for built-in-catalog writes (ADR 0008): transaction endpoints only; operator+, audited. Session callers get the session access token injected server-side; **bearer callers get their own token forwarded — the Phase 7 §4.3 brokered push path** (precondition set on every bearer write, synchronous staged pre-validation, `prior_item` snapshot on PUT, staged PATCH → 400, bearer collection-create → 403; `X-BFF-Auth` stamped when `CATALOG_BFF_SHARED_SECRET` is set). **Session callers writing to an existing collection are held to the same group-ownership rule (`canManageCollection`, ADR 0003; non-member operator → 403, unreadable settings → 503; #213)** — `externally_writable` and no-create stay bearer-only. Reads stay direct. Item id `_cube` (raw or percent-encoded) is reserved in every collection → 422 `reserved_item_id`, and no GC mark is ever written for an item `_cube` (its prefix is a cube repository's; enforced in `markAssetGc` and in the pipeline's one shared insert, `gc/repo.py::insert_asset_gc_mark`, which every pipeline mark goes through; pipeline item keys refuse `_cube` too). Deleting a collection deletes the sink whose cube it was and disables (`last_error = source_collection_deleted`) the sinks it sourced (Z-2). Client docs: [`push-ingest.md`](push-ingest.md) |

## Extension data model

Rows in `stac_higher.extensions` — `id` (UUID), `name`, `prefix`, `version`,
`description`, `schema` (JSONB), `source` (`local`/`external`), `source_url`.
Attaching an extension adds its schema URL to `stac_extensions`;
`ExtensionFields` renders RJSF fields; on save, properties merge into
`item.properties` (items) or `collection.summaries` (collections).

## Where each area is documented

| Area | Doc |
|---|---|
| Auth, claims mapping, dev-bypass, RBAC & audit | [`auth.md`](auth.md) |
| Connections, credential encryption, TOFU host keys, app→pipeline bridge | [`connections.md`](connections.md), ADR 0004 |
| Object storage, asset service, key layout | ADR 0005 |
| Ingest associations, ledger, contract fixtures | `tests/contract-fixtures/README.md`, [`FEATURES.md`](FEATURES.md) Phase 4 |
| Alerts, channels, webhooks, retention & GC, table hygiene, metrics | [`monitoring.md`](monitoring.md), ADRs 0010–0012 |
| Push ingest (staged uploads, brokered BFF, finalize, rejection reasons) | [`push-ingest.md`](push-ingest.md), ADRs 0014/0015 |
| Processes, inputs, network profiles, extractors, process alerts | [`processes.md`](processes.md), ADRs 0013/0018 |
| OGC serving | [`serving.md`](serving.md) |
| Deploying to AWS (Terraform/OpenTofu modules, Helm chart) | [`../infra/terraform/README.md`](../infra/terraform/README.md), [`../infra/helm/stac-higher/README.md`](../infra/helm/stac-higher/README.md), ADR 0024 |
