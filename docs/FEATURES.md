# Feature catalog

What's built, grouped by delivery phase. Status legend: ✅ done · 🚧 in progress · ⬜ not started. Each area links its detailed reference doc and the ADRs that shaped it. See [`../ROADMAP.md`](../ROADMAP.md) for the plan and [`ISSUES.md`](ISSUES.md) for known gaps.

---

## STAC client application (baseline)

The Astro (SSR) + React 19 STAC client that predates the platform phases
(Astro 6 at the time; migrated to Astro 7 — see "Pre-M5 hardening" below).

| Feature | Status | Entry points |
|---|---|---|
| Collections & Items CRUD | ✅ | `app/src/pages/{collections,items}*`, forms via React Hook Form + Zod (`app/src/lib/stac-api/schemas.ts`) |
| STAC search | ✅ | `app/src/pages/search.astro` |
| Map layers | ✅ | `StacMap`, `FootprintLayer`, `ExtentLayer`, `ItemGeometryEditor` (MapLibre GL via `packages/shared/src/lib/map/`) |
| Multi-catalog management | ✅ | `app/src/pages/catalogs/index.astro`, `app/src/stores/catalogStore.ts` (localStorage; built-in catalog is undeletable). Since UI-10 each non-built-in catalog gets a read-only browser at `/catalogs/[catalogId]/collections*` instead of taking over the product pages |
| Custom STAC extensions | ✅ | `/api/extensions*` routes, RJSF theme in `packages/shared`; import/preview external JSON Schemas |
| CORS proxy | ✅ | `/api/proxy` (`X-Proxy-Target`; requires a login (401 when anonymous; clients show "Sign in to browse external catalogs"); reaches only catalogs an operator registered at `/api/proxy-catalogs` (migration 035; 403 `proxy_target_not_registered` otherwise, shown as "Ask an operator to allow it"), plus the STAC Index list for the import dialog; rejects cross-site; optional `PROXY_AUTH_TOKEN`). Turning "Proxy through server" on in the catalog form or the StacIndex import registers the catalog for operators and admins; operators and admins see and remove registered catalogs on `/catalogs` (#309) |

State model: Nanostores (cross-island) · TanStack Query (server state, key factory `app/src/lib/query/keys.ts`) · React Hook Form + Zod (forms). See the `project-conventions` skill.

---

## Phase 0 — Foundations ✅

Local-first platform substrate; everything runs under `docker compose up`.

| Feature | Status | Entry points |
|---|---|---|
| npm-workspaces monorepo | ✅ | `app/`, `packages/shared/` (`@stac-higher/shared`), `services/pipeline/` |
| Full local stack | ✅ | `docker-compose.yml`: pgstac (:5433), stac-fastapi (:8082), stac-auth-proxy (:8081), Keycloak (:8180), MinIO (:9000/:9001), pipeline (:8083) |
| Pipeline service | ✅ | `services/pipeline/` — worker + scheduler + `/health` in one process; backend-agnostic `QueueBackend` (Procrastinate default, SQS reserved for Phase 8); no-op heartbeat proves the periodic path |
| Extension storage + migrations | ✅ | `stac_higher.*` schema in pgstac's Postgres; app-owned migrations run via middleware on first request |
| Built-in catalog | ✅ | seeded, undeletable entry pointing at the auth-proxy (`BUILTIN_CATALOG_PUBLIC_URL`, fallback `PUBLIC_*`) |

Decisions: [ADR 0001 — migration ownership](decisions/0001-migration-ownership.md).

---

## Phase 1 — Auth, RBAC & audit ✅

| Feature | Status | Entry points |
|---|---|---|
| OIDC login (PKCE) + claims mapping | ✅ | `app/src/lib/auth/*`, `/api/auth/{login,callback,logout,me}`; encrypted chunked session cookie |
| Dev-bypass identity | ✅ | `AUTH_MODE=bypass` (default in dev): static operator in `earth-observation` — unit tests / e2e need no IdP |
| RBAC permission guard | ✅ | `app/src/lib/authz/{permissions,guard}.ts`, wired in `src/middleware.ts`; operator/admin required for API mutations, reads stay open |
| Append-only audit log | ✅ | `stac_higher.audit_log` (trigger-enforced no UPDATE/DELETE/TRUNCATE), `app/src/lib/audit/log.ts` (redacts secrets); `/api/audit` (own-groups / admin-all) |
| Collection ownership/exposure settings | ✅ | `stac_higher.collection_settings` (sparse; unowned+public default), `app/src/lib/collections/settings.ts` |
| Auth-proxy enforcement (opt-in) | ✅ | `infra/compose.auth-enforced.yml` — authenticated transactions + audience check, reads public |

Reference: [`auth.md`](auth.md). Decisions: [ADR 0002 — proxy enforcement scope](decisions/0002-auth-proxy-enforcement.md), [ADR 0003 — pre-existing collection ownership](decisions/0003-preexisting-collections.md). Carried-forward item in [`ISSUES.md`](ISSUES.md).

---

## Cross-phase — BFF for built-in-catalog writes (ADR 0008) ✅

**Post-Phase-5 hardening — resolves I-50.** Under auth enforcement the browser cannot present a bearer
token (it lives in the httpOnly session cookie), so built-in-catalog
mutations route through `/api/catalog/[...path]`
(`app/src/pages/api/catalog/`): transaction endpoints only, writes only; the
route injects the session access token server-side and forwards to the
configured built-in catalog (`BUILTIN_CATALOG_URL` /
`BUILTIN_CATALOG_PUBLIC_URL`, fallback `PUBLIC_*`). `stacFetch` routes built-in writes there
unconditionally (dev pass-through included); the guard gates the paths
(operator+, `catalog_collection`/`catalog_item` resource types) so every UI
catalog mutation is audited. UI-path enforcement leg:
`tests/integration/bff-catalog-writes.test.mjs`.

---

## Phase 2 — Connections ✅

Group-owned ingest/delivery endpoints the pipeline reads from and writes to. Live-verified end-to-end (SFTP/FTP/S3 test-connections, egress block, TOFU mismatch) on 2026-07-16.

| Feature | Status | Entry points |
|---|---|---|
| Connections CRUD + Zod schemas | ✅ | `stac_higher.connections` (migration 004), `app/src/lib/connections/*`, `/api/connections*`. Anonymous s3 connections (G-1, 2026-09): `config.anonymous` → unsigned requests, no credentials required (`s3-connection-config.json` fixture) |
| Write-only credential envelope | ✅ | `0x01 ‖ 12B nonce ‖ AES-256-GCM(ct+tag)` of UTF-8 JSON; `CREDENTIALS_MASTER_KEY` (base64 32B, shared app↔pipeline). App encrypts (`crypto.ts`), pipeline decrypts (`envelope.py`); API returns only `credentials_set` |
| Protocol adapters | ✅ | `services/pipeline/.../adapters/`: s3 (boto3), sftp/ssh (asyncssh), ftp/ftps (aioftp); `StorageAdapter` ABC (`test/list/get/put/delete`); `stac-api` reserved |
| Egress SSRF policy | ✅ | `egress.py`: deny private/loopback/link-local/metadata + `EGRESS_ALLOW_HOSTS`; IP-pinning (DNS-rebind defence) + FTP PASV data-channel forced to control host |
| TOFU host-key pinning | ✅ | `adapters/tofu.py`: first-pin on success, hard-fail on mismatch; reset via `/api/connections/[id]/host-key/reset` |
| Test-connection bridge + health checks | ✅ | app inserts `connection_checks` → pipeline drain job (`* * * * *`) runs `test`; health sweep (`*/5`). Neither touches `connections.updated_at` |
| `/connections` UI | ✅ | `app/src/pages/connections.astro`, `app/src/components/connections/*`: badges, per-protocol wizard, test+poll, host-key reset |

Reference: [`connections.md`](connections.md). Decisions: [ADR 0001 — migration ownership](decisions/0001-migration-ownership.md), [ADR 0004 — app→pipeline bridge](decisions/0004-app-pipeline-bridge.md). Residuals/caveats in [`ISSUES.md`](ISSUES.md).

---

## Phase 3 — Object storage & asset service ✅

Item asset bytes live in platform object storage (MinIO locally / S3 in cloud) and are reached only through the app. Live-verified end-to-end on 2026-07-16 (upload → PUT to MinIO → asset route 302 → byte round-trip; staging TTL sweep deletes an expired upload and leaves canonical assets untouched).

| Feature | Status | Entry points |
|---|---|---|
| App storage abstraction | ✅ | `app/src/lib/storage/`: `config` (S3_* env, MinIO defaults), `keys` (§5.3 layout + path-traversal hardening), `client`, `presign` (offline GET/PUT signing), `resolve` (`resolveAssetTarget` — the `reference`-mode seam) |
| Asset access route | ✅ | `GET /api/assets/[collection]/[item]/[asset]` — auth check → 302 to presigned canonical URL (`no-store`); unauthenticated → 403. `{asset}` = filename (ADR 0005) |
| Upload presign route | ✅ | `POST /api/uploads` — operator+ (gated + audited), returns presigned PUT URLs + `/api/assets/...` hrefs; path-traversal rejected. Direct (`item`) mode is browser-session only (bearer → 403) and group-owned/archived-checked, audit row carries collection + item (#214) |
| Manual asset upload (flow C) | ✅ | `app/src/components/items/AssetUpload.tsx`, wired into `ItemForm.tsx` asset rows: pick file → presign → browser PUT → href written back; disabled until Item ID is set |
| Platform storage (pipeline) | ✅ | `services/pipeline/.../storage/platform.py`: egress-pinned boto3 client for the platform bucket + `cleanup_expired` |
| Staging TTL cleanup job | ✅ | `services/pipeline/.../jobs/staging_cleanup.py` (`0 * * * *`): sweeps `staging/` uploads older than `STAGING_TTL_SECONDS` (24h default); deterministic cutoff from the scheduled tick |

No new tables: the asset route derives keys from URL params; uploads derive from the request body. New deps: `@aws-sdk/client-s3`, `@aws-sdk/s3-request-presigner` (app). Decision: [ADR 0005 — asset service](decisions/0005-asset-service.md). Residuals/caveats in [`ISSUES.md`](ISSUES.md).

---

## Phase 4 — Ingest pipeline ✅

Poll-based ingest of files from source connections into built-in-catalog collections. Delivered in slices: **Slice A (app associations + Data-flow UI) done**; **Slice B (pipeline ingest chain) done** — **B1 (adapter list-metadata + `build_adapter`) done**, **B2+B3 (ingest repo + scheduler + DISCOVER/GROUP/FETCH copy-mode) done and live-verified** (2026-07-16: MinIO source file → poll → DISCOVER → GROUP → FETCH → canonical storage, byte-identical, idempotent), **B4 (EXTRACT/ITEMIZE) done** (pipeline unit tests + a DB integration test; ADR 0006), **B4a (best-effort geometry extraction + collection-extent fallback, ISSUE I-27) done** (226 pipeline unit tests, 2 skipped, after the 3D-bbox fix); a **`/simplify` quality pass** was applied across the B4/B4a slice (behavior-identical cleanups). **B5 (live end-to-end through EXTRACT/ITEMIZE) largely verified (2026-07-17)**: DB integration test, `raster_auto` e2e, netCDF, and collection-inheritance all live-verified. **Slice C (`storage_mode: reference`) done + merged, live-verified** — durably-reachable-source-only (no app decryption, no presigning of source bytes); private-source reference is deferred (ISSUES). **Live end-to-end (2026-07-20, Task 10):** a reference association ran the real scheduler poll → … → itemized (queryable `ST_Polygon` item, no canonical copy, `GET /api/assets` 302→source URL) and an SFTP copy association closed I-4 (first live SFTP `list`/`get` → canonical copy → itemize) — Phase 4's done-when is met. The in-container run found+fixed I-35 (pipeline image missing `libexpat1`).

| Feature | Status | Entry points |
|---|---|---|
| Association + ledger tables | ✅ | migration `005_ingest_associations_and_files`: `stac_higher.collection_connections` (both directions; app writes `ingest` this phase) + `stac_higher.ingest_files` ledger (app owns DDL; pipeline reads/writes rows — ADR 0001) |
| Ingest `config` Zod schema (§5.1) | ✅ | `app/src/lib/associations/schemas.ts` — cross-runtime contract (source_path, include/exclude, poll_frequency, storage_mode, grouping, metadata, post_ingest); nested defaults filled via function-defaults |
| Association CRUD API | ✅ | `GET/POST /api/collections/[id]/connections`, `GET/PUT/DELETE /api/collections/[id]/connections/[assocId]` — operator+ gated & audited; group ownership enforced in-route; `reference` mode restricted to s3 connections; duplicate (collection,connection,direction) → 409 |
| Data-flow tab (ingest half) | ✅ | `app/src/components/collections/IngestSection.tsx` + `IngestFormDialog.tsx` (extracted 2026-08-21 to mirror the delivery half), composed by `DataFlowTab.tsx` in `CollectionDetail.tsx` (built-in catalog only): add/edit ingest sources, enable/disable, remove |
| Adapter list-metadata + `build_adapter` (Slice B1) | ✅ | `services/pipeline/.../adapters/*` `list()` → `FileEntry` (path/size/mtime/etag/is_dir) across s3/sftp/ftp; `connections/build.py::build_adapter` (decrypt→adapter seam the ingest workers consume); `probe` refactored onto it |
| Ingest repo + scheduler + DISCOVER/GROUP/FETCH (Slice B2+B3) | ✅ | `services/pipeline/.../ingest/`: `IngestRepo` (+ `PgIngestRepo`, FakeRepo) mirroring `connections/repo.py`; `config.py` (Python §5.1 mirror + glob matching); `ingest_poll` scheduler (poll_frequency as N whole-minute ticks); `discover.py` settled-check state machine (size/fingerprint unchanged across 2 polls) + adapter-path normalization; `group.py` none/shared_basename + timeout; `fetch.py` copy-mode (buffered `get` → `platform.put_object` at `assets/{collection}/{item}/{filename}`, sha256 checksum); `jobs/ingest.py` chains the stages via the queue |
| EXTRACT + ITEMIZE (Slice B4) | ✅ | `services/pipeline/src/pipeline/ingest/extract.py` (`build_item` dispatcher + `raster_auto`/`sidecar`/`defaults_only` strategies, reading canonical-storage bytes via an in-memory `rasterio.MemoryFile`); `ingest/itemize.py` (`run_itemize` — re-reads `stored` ledger members, EXTRACT → stac-pydantic `validate_item` gate → pgstac upsert → post-ingest, idempotent against the ledger); `ingest/postingest.py` (`apply_post_ingest` — `leave`/`delete`/`move:<path>`, non-fatal); `stac/pgstac_writer.py` (`PgstacWriter` ABC + `PgPgstacWriter`, pypgstac `Methods.upsert`); wired into the queue as `jobs/ingest.py`'s `pipeline.ingest_itemize` task. Part of the full pipeline suite (226 passed, 2 skipped) + a DB integration test (`test_integration_itemize.py`, upsert→query→update, gated on `DATABASE_URL`). No Dockerfile change (bundled-GDAL rasterio wheels); pgstac image pinned to `v0.9.11`. [ADR 0006](decisions/0006-ingest-metadata-and-upsert.md) |
| Best-effort geometry + collection-extent fallback (Slice B4a, ISSUE I-27) | ✅ | `services/pipeline/.../ingest/extract.py`: `is_gdal_candidate`/`GDAL_CANDIDATE_EXTS` (raster + netCDF/GRIB/Zarr/HDF/VRT/IMG), `geometry_from_raster` (best-effort GDAL open → EPSG:4326 bbox polygon, netCDF subdataset-aware, never raises), `bbox_to_polygon`; `build_item` gains `collection_fallback` and resolves geometry strategy → best-effort GDAL → opt-in collection extent → fail-fast (`ExtractError`, never a null-geometry item); `properties["stac_higher:geometry_source"]` provenance. `ingest/itemize.py::_build_collection_fallback` reads `PgstacWriter.get_collection_bbox` when `metadata.defaults.geometry == "collection"`, degrading to a `global_fallback` world polygon for an unset/global extent. Cross-runtime opt-in: `app/src/lib/associations/schemas.ts` `metadataSchema.defaults.geometry`. **RESOLVED ISSUE I-27.** 226 pipeline unit tests, 2 skipped (up from 201; includes a 3D-bbox fix + a `/simplify` cleanup pass, behavior-identical) |
| `storage_mode: reference` (Slice C) | ✅ | Migration `006`: `ingest_files.source_href` (nullable). Schema guard: `ingestConfigSchema` (`app/src/lib/associations/schemas.ts`) rejects `post_ingest` delete/move when `storage_mode: reference` (source bytes are the catalog's asset). Pipeline: `S3Adapter.public_object_url` (credential-free stable URL, `connections/adapters/s3.py`); FETCH reference branch (`ingest/fetch.py` — records `source_href`, no copy, ledger settled→stored); GROUP forms groups identically to copy mode (`ingest/group.py`); EXTRACT byte-source seam (`MemberByteSource`/`CanonicalByteSource`/`SourceAdapterByteSource` in `ingest/extract.py`) so `build_item` reads source bytes without a canonical copy; ITEMIZE unchanged; `post_ingest` skips destructive actions in reference mode as defense-in-depth (`ingest/postingest.py`). App: `resolveAssetTarget` (`app/src/lib/storage/resolve.ts`) branches via `lookupReferenceHref` (`app/src/lib/storage/reference.ts`) to 302 straight to `source_href` — no presigning, no decryption, preserving the "app never decrypts" invariant (`crypto.ts`). **Durably-reachable sources only**; private-source reference is deferred (ISSUES). **Live-verified end-to-end (2026-07-20):** real scheduler-driven reference run → queryable item with no canonical copy, `GET /api/assets` 302→`source_href` (byte-identical on follow); plus an SFTP copy run (I-4). |

No new client deps in Slice A. Slice B1/B2+B3 added no deps (stdlib only). Slice B4 adds pipeline deps: `rio-stac`, `pystac`, `rasterio`, `defusedxml`, `stac-pydantic`, `pypgstac[psycopg]` (§ ADR 0006). Slice B4a adds no new deps — the bundled GDAL 3.12.1 (rasterio 1.5 wheel) already carries the netCDF/HDF5/GRIB/Zarr drivers it uses. Slice C adds no new deps. Decisions: [ADR 0001 — migration ownership](decisions/0001-migration-ownership.md), [ADR 0005 — asset service](decisions/0005-asset-service.md) (the `resolveAssetTarget` seam Slice C branches), [ADR 0006 — ingest metadata + pgstac upsert](decisions/0006-ingest-metadata-and-upsert.md). Residuals in [`ISSUES.md`](ISSUES.md) (I-17, I-18, I-20, I-22 through I-25, I-28 through I-31, I-32 through I-34; I-21, I-27, I-35 resolved; I-19/I-26 resolved for object stores by M3-C).

---

## Phase 5 — Delivery pipeline ✅

**Slice A — event outbox + dispatcher skeleton** (done, live-verified). The
event-driven bridge from catalog changes to delivery, matching only (no byte
transfer yet). Entry points:

- **Event outbox** — `stac_higher.item_events` + a row-level trigger on
  `pgstac.items` (`app/src/lib/db/migrate.ts`, migration `007_item_events_outbox`):
  one durable row per item change + a payload-less `NOTIFY item_events`.
  Ownership + mechanism rationale in [ADR 0007](decisions/0007-outbox-trigger-ownership.md).
- **Dispatcher** — `services/pipeline/src/pipeline/dispatcher/`: `repo.py`
  (`DispatchRepo`/`PgDispatchRepo` — claim/mark outbox rows, read deliver
  associations, `pgstac.get_item`), `loop.py` (`dispatch_once`: outbox drain →
  match → log). Registered as the poll-driven `pipeline.dispatch_poll` tick
  (`jobs/dispatch.py`, wired in `main.py`).
- **Delivery matching** — `services/pipeline/src/pipeline/delivery/matcher.py`:
  pure `match_item` applying CQL2 `item_filter` (via the `cql2` bindings,
  hardened against filters referencing absent properties) + `asset_keys`.
- **Delivery config contract (§5.1)** — Zod `deliveryConfigSchema`
  (`app/src/lib/associations/schemas.ts`) mirrored by
  `services/pipeline/src/pipeline/delivery/config.py`; the association create
  route (`/api/collections/[id]/connections`) is a direction-discriminated union,
  so delivery associations are creatable (operator+, group-owned).

**Slice B-i — delivery worker** (done, live-verified 2026-07-21). The byte-moving
core: an item change now lands its canonical asset bytes on an S3/MinIO
destination at a templated path, recorded in `delivery_log`. Entry points:

- **`delivery_log`** — `stac_higher.delivery_log` (migration `008_delivery_log`,
  app-owned DDL): one row per (association, item), `UNIQUE(association_id, item_id)`
  — the idempotency key a redelivery UPSERTs.
- **Path templates** — `services/pipeline/src/pipeline/delivery/path.py`
  (`render_path`): pure renderer over `{collection} {item_id} {filename} {yyyy}
  {mm} {dd}`; date tokens resolve from the item's `datetime`→`start_datetime`
  **in UTC**, and a date-token template against a date-less item fails loudly.
- **Atomic visibility** — `StorageAdapter.move()` + `put_atomic()`
  (`connections/adapters/`): SFTP/FTP `move` = server-side rename, S3 `move` =
  copy+delete; `put_atomic` writes `.part` then moves, but `S3Adapter` overrides
  it to a direct atomic PUT.
- **Delivery worker** — `services/pipeline/src/pipeline/delivery/worker.py`
  (`deliver_item`) + `repo.py` (`DeliveryRepo`/`PgDeliveryRepo` — `delivery_log`
  transitions + destination-target load): reads canonical bytes
  (`platform.get_object`), renders the dest path, `put_atomic`s to the
  destination, records `delivered`/`bytes`; a per-item failure marks `failed`
  and does not abort the batch (retry is B-iii).
- **Dispatcher fan-out** — `dispatcher/loop.py` `dispatch_once` now groups matches
  into one batched `pipeline.deliver` job **per association** (ROADMAP §1/§6.4),
  enqueues **before** draining the outbox (at-least-once), and the `deliver`
  handler (`jobs/dispatch.py`) loads the destination + runs each item through
  `deliver_item`.

Live-verified end-to-end (real code vs live pgstac + MinIO, 16/16 checks): a real
pypgstac upsert fired the outbox trigger → `dispatch_once` matched the deliver
association → `deliver_item` copied the canonical asset to the MinIO destination
at the rendered key **byte-identical** with a `delivered` `delivery_log` row
(`attempts=1`); a changed re-upsert redelivered into the **same** row
(`attempts=2`, overwrite byte-identical); and a delete drained with **no**
delivery (deletions never propagate). Live finding: via **pypgstac
`Loader.load_items(upsert)`** the outbox op is `insert` (new) / `update` (changed,
a single row — not delete+insert) / no-op (identical) / `delete` — the
transaction-API delete+insert of [ADR 0007](decisions/0007-outbox-trigger-ownership.md)
is a different write path; both are benign for delivery (see ISSUES).

**Slice B-ii — payloads, policies, reference source, S3→S3 copy** (done;
live-verified 23/23 on 2026-07-22 vs real pgstac + MinIO). Entry points:

- **`delivered_assets`** — migration `009_delivery_log_delivered_assets`
  (`app/src/lib/db/migrate.ts`) adds `delivery_log.delivered_assets` jsonb: a
  per-asset `{fingerprint, size, filename}` map. Fingerprints are
  `sha256:<hex>` for streamed bytes or `etag:<etag>/<size>` for a server-side
  copy; the two kinds compare unequal, so switching an association's transfer
  path costs at most one redundant redeliver (see [`ISSUES.md`](ISSUES.md)
  I-47). `upsert_pending`'s redelivery conflict branch now resets
  `attempts = 0` — **resolves I-44**.
- **Policy enforcement** — `services/pipeline/src/pipeline/delivery/worker.py`
  (`deliver_item`): an item-level `on_update` gate (`ignore` fires once per
  item, keyed off a prior `delivery_log` row's status, never the outbox
  `op` — I-37) and a per-asset `overwrite` policy (`never`/`always`/`if_newer`
  compared against `delivered_assets`, no destination round-trip).
- **Payload sidecars** — `services/pipeline/src/pipeline/delivery/payload.py`:
  a coreutils-format checksum per written asset (`{filename}.{algo}`), the
  item JSON rewritten on every processed event (`{item_id}.json`), and a
  completion marker (`{item_id}.done`, a JSON manifest) written **last** and
  only when something was actually written.
- **Reference-mode source** — the worker reads reference-mode asset bytes
  through the ingest source connection's adapter: ledger-first lookup
  (`DeliveryRepo.load_reference_sources` over `ingest_files`), the adapter
  built lazily per connection (`build_adapter`, decrypting only when invoked)
  and cached per item — no HTTP client involved.
- **S3→S3 server-side copy** — `services/pipeline/src/pipeline/delivery/transfer.py`
  (`can_server_side_copy`): true for an s3 destination whose endpoint
  normalizes equal to the platform's `STAGING_S3_ENDPOINT` (both `None` means
  real AWS); a malformed endpoint degrades to streaming. Gated once per job in
  `jobs/dispatch.py`; `adapter.copy_object_from` performs the `CopyObject`, and
  a copy failure logs a warning and falls back to streaming. A `sha256`
  payload checksum forces streaming (there's no hash without the bytes); `md5`
  can ride a single-part object's ETag (`platform.head_object`), but a
  multipart ETag isn't an md5 and falls back to streaming too.

**Slice B-iii — retry, dead-letter, crash recovery, concurrency** (done,
live-verified 2026-07-25). Migration `011_retry_deadletter_and_claims`;
delivery retry sweep → dead-letter at `retry.max_attempts`
(`jobs/dispatch.py` `delivery_retry_sweep`); ingest crash-recovery sweeps
(I-52, `ingest/scheduler.py`); atomic outbox claims (`item_events.claimed_at`,
I-40); per-event dispatcher isolation (I-39; since #220 an unexpected handling
error defers the event, only malformed data drains at once; since #252 the
retry budget is about an hour and a given-up change is stored, see the M3 table);
per-connection concurrency caps
(S3 bounded-gather; SFTP/FTP serial); SFTP/FTP `put` parent-dir creation.
Live: SFTP + FTP destination delivery (I-45), attempts 1→5 → `dead`,
dead-destination recovery, ledger recovery sweeps (evidence in ROADMAP §9).

**Slice C — NOTIFY-woken low latency + user-initiated backfill** (done,
live-verified 2026-07-25: 89 ms NOTIFY→dispatch, backfill bridge exercised).
Entry points:

- **NOTIFY listener** — `services/pipeline/src/pipeline/dispatcher/listener.py`
  (`run_dispatch_listener`): a dedicated `LISTEN item_events` connection wakes
  a drain-until-empty dispatch (`loop.py` `dispatch_until_empty`) per
  notification — the **primary** wake path (single-digit-second latency),
  run by `main.py` alongside the worker; the minute `dispatch_poll` cron stays
  as fallback. Reconnects with backoff; a catch-up wake fires on every
  (re)connect. Single-instance assumption documented in the module (I-40).
- **I-38 bounded visibility retry** — migration
  `012_dispatch_retry_and_backfills` adds `item_events.dispatch_attempts` +
  `next_dispatch_at`; `dispatch_once` releases a claimed event whose item is
  not yet visible (cool-off keeps it out of the claim window) up to
  `MAX_VISIBILITY_ATTEMPTS` before draining loudly — **resolves I-38**.
- **Backfill bridge** — `stac_higher.delivery_backfills` (migration 012;
  ADR 0004 bridge pattern): `POST
  /api/collections/[id]/connections/[assocId]/backfill` (operator+,
  group-owned, audited `backfill`, 409 on duplicates/disabled) inserts a
  'queued' row; `GET .../backfills/[backfillId]` polls it
  (`app/src/lib/associations/backfills.ts`). The duplicate 409 is
  database-enforced: migration 013's partial unique index is the
  `ON CONFLICT` arbiter, so concurrent requests cannot stack bulk work.
- **Backfill sweep** — `services/pipeline/src/pipeline/delivery/backfill.py`
  (`run_backfill`: page pgstac item ids by cursor → chunked bulk
  `pipeline.deliver` jobs, progress per chunk, stale-running crash resume) +
  `jobs/backfill.py` (`pipeline.delivery_backfill_sweep`, minute cron).

**Slice D — Data-flow tab delivery half (UI)** (done). Entry points:

- **Delivery section** — `app/src/components/collections/DeliverySection.tsx`
  (cards per deliver association: §5.1 config summary, enable/disable,
  backfill request + poll via the Slice C endpoints, delivery status panel
  with per-status counts and recent `delivery_log` rows, redeliver on dead
  rows) + `DeliveryFormDialog.tsx` (create/edit: path template, CQL2 item
  filter, asset keys, payload toggles, `on_update`, `overwrite`, retry,
  concurrency) + the shared `AssociationDeleteDialog.tsx` (ADR 0009 impact
  preview, now used by both halves). `DataFlowTab.tsx` renders both halves.
- **Delivery status API** — `GET
  /api/collections/[id]/connections/[assocId]/deliveries` (member+ with
  association visibility): recent rows + zero-filled per-status counts
  (`app/src/lib/associations/deliveries.ts`). Attempts are surfaced as
  **per-cycle** counts (I-44 semantics — a new item event or a redeliver
  starts a fresh cycle), and the UI labels them that way.
- **Redeliver (dead-letter recovery)** — `POST
  .../deliveries/[deliveryId]/redeliver` (operator+, audited `redeliver`):
  flips a `dead` row to `failed` with `attempts = 0` and a due
  `next_attempt_at`; the pipeline's retry sweep requeues it (ADR 0004 bridge
  pattern — the app never enqueues jobs). Status-guarded UPDATE, so a
  concurrent flip cannot double-fire.
- **Query layer** — `useDeliveries` (15s poll), `useRedeliver`,
  `useRequestBackfill` + `useBackfill` (3s poll to terminal status) in
  `app/src/lib/associations/queries.ts`; client functions in `api.ts`.
- Ride-alongs: FTP `root_path` help text in the connection form (B-iii live
  finding — non-chrooting servers need the absolute path). (`EmptyState`'s
  once-required `icon` prop, which crashed both empty Data-flow halves when
  omitted, has since been made optional with an Inbox default — 2026-08-21.)

Residuals in [`ISSUES.md`](ISSUES.md): I-36, I-40 through I-43, I-46 through I-48 (I-37, I-38, I-39, I-44, I-45, I-49 resolved — archived).

---

## Phase 6 — Operable platform (M2) ✅

Scope + slices: `docs/superpowers/specs/2026-08-18-m2-operable-platform-design.md`.
**All slices M2-0…M2-I complete. The M2-I rehearsal (2026-08-28) closed both
done-when legs live on the auth-enforced stack — evidence under the M2
milestone in ROADMAP §9 — and the phase promoted to `main`.**

- **M2-0 · deliver pre-record durability** — INSERT-only `pre_record` ahead of
  everything fallible in the deliver job, failure recording for config/adapter
  errors, and `sweep_stalled_deliveries` stall recovery. Story: ISSUES I-56.
- **M2-A · flow telemetry substrate** — the pipeline now writes
  `collection_connections.flow_stats` (§6.6): ingest settle/itemize bump
  cumulative `files`/`bytes`/`items`/`failed` + `last_activity_at` /
  `last_error_at` / `last_latency_seconds` (`pipeline/flow/stats.py`, hooks in
  `jobs/ingest.py`), and every `delivery_log` status transition maintains a
  live per-status `counts` snapshot **in the same transaction**
  (`delivery/repo.py`), seeded from the log on first write.
  `listDeliveries` serves its counts from the snapshot instead of aggregating
  the whole log (legacy aggregate kept only as the pre-seed fallback), and the
  app's redeliver flip carries its own dead→failed counter delta in one
  statement. The §5.1 `expectation` is now direction-aware
  (`expect_activity_within_seconds` / `deliver_within_seconds`) and editable
  in **both** Data-flow halves; golden fixtures
  `tests/contract-fixtures/{ingest,delivery}-expectation.json` pin the
  cross-runtime shape against `pipeline/flow/expectation.py`.
- **M2-B · alerts core** — migration **014** (`alerts` +
  `notification_channels`; the spec's numbering shifted by one after the CI
  slice took 013) with an open-alert dedup partial unique index on
  `(source, kind, connection, association)`. The pipeline's periodic
  `pipeline.flow_monitor` (`pipeline/flow/monitor.py` + `flow/repo.py`,
  `jobs/monitor.py`) reconciles the three §6.6 sources each minute — `flow`
  (declared §5.1 expectations vs the M2-A `flow_stats` rollup: ingest
  inactivity, delivery SLO incl. outstanding-late rows), `health` (connections
  in `status='error'`), `job_failure` (dead deliveries, retry-cap ingest
  failures, latest-backfill-failed) — raising `firing` rows, bumping
  `last_seen` on re-observation (acknowledged rows keep tracking), and
  auto-resolving its OWN kinds when the condition clears. App surface:
  `GET /api/alerts` (member+, group-scoped via the alert's connection) and
  audited operator+ `POST /api/alerts/[id]/ack` / `.../resolve`
  (state-guarded; a manual resolve with the condition still true re-fires as
  a NEW row, which is what re-notifies). Notification fan-out is M2-C. Since
  A-1 (2026-09-09) the shape carries `process_id` (effective) + `source_id`,
  so process alerts attribute to products, process pages and graph nodes
  (I-84).
- **M2-C · notification channels** ([ADR 0010](decisions/0010-alerting-notifications.md)) —
  migration **015**: `notification_deliveries` (the per-(alert, channel)
  webhook ledger), `alert_reads` (per-user read watermark),
  `alerts.channel_id` + `notified_at`, and the dedup index/CHECK grown to the
  channel leg (the pipeline's `sync_alerts` conflict target moved in
  lockstep). App: per-group channel CRUD at `/api/channels*`
  (`lib/notifications/`, operator+ mutations audited as
  `notification_channel`, webhook secret write-only → `has_secret`), plus the
  in-app read state (`GET /api/alerts/unread`, `POST /api/alerts/read` —
  member+, ungated). Pipeline: `pipeline/notify/` — the minute
  `pipeline.notify_sweep` fans firing un-notified alerts out to the owning
  group's webhook channels (never through the channel an alert is about) and
  drives ledger retry/stall recovery; `pipeline.webhook_notify` claims a row
  and POSTs `{"event":"alert.firing","alert":{…}}` through the connections
  egress policy (`resolve_pinned`, pinned-IP dial, HMAC-SHA256
  `X-StacHigher-Signature` when a secret is set); terminal failure
  dead-letters and raises a channel-anchored `webhook_failed` alert,
  auto-resolved by the next successful delivery. Webhook `config` contract
  fixture: `tests/contract-fixtures/webhook-channel-config.json`. In-app
  needs no dispatch — the alerts row + watermark IS the delivery (bell UI is
  M2-D). Email is a deferred third `kind`.
- **M2-D · `/monitoring` page + header alert bell** (spec §7) — one island
  (`components/monitoring/`) with three cards: **Alerts** (open/resolved
  views, operator ack/resolve with audited verbs, auto-advances the M2-C read
  watermark on open), **Data flows** (`GET /api/monitoring/flows`, the new
  cross-collection association list — direction, connection health,
  files/items/bytes, activity recency, delivery latency + per-status counts,
  and a late/on-time hint for the declared §5.1 window derived from the open
  alerts list — the monitor's own verdict, withheld when the alerts query
  has no data or its page is full; rows link to
  the collection's Data-flow tab), and **Notification channels** (list /
  add / remove, webhook secret never displayed). Header gains the
  **AlertBell** (30s-polled unread firing count, badge links to
  /monitoring) and a Monitoring nav link. e2e: `app/e2e/monitoring.spec.ts`
  (nav + bell, card render, resolved view, webhook channel create/delete
  round-trip).

- **M2-E · collection Settings tab** (spec §7) — a **Settings** tab on
  built-in-catalog collection pages (`SettingsTab.tsx`) finally exposing the
  migration-003 columns: owning group (ADR 0003 rules — unowned/public by
  default, transfers must target one of the caller's groups, admin excepted),
  `externally_writable`, `retention_days` (empty = keep forever),
  `gc_grace_days`, and `archived` (migration **016** adds the column; ADR
  0009's state — declarative until M2-F's GC honors it, and the UI copy says
  so). API: `GET`/`PUT /api/collections/[id]/settings` (PUT operator+, guard-
  audited as `collection_settings`, group rules via `canManageCollection`).
  e2e: `collection-settings.spec.ts` (persist-across-reload + client-side
  validation). The M2-F dry-run preview lands with the deletion jobs.

- **M2-F · retention & GC** ([ADR 0011](decisions/0011-retention-gc.md), closes
  I-51's GC half) — migration **017**: `stac_higher.asset_gc`, the single
  marked-then-collected queue (key-PREFIX marks; open-key unique index makes
  re-marking idempotent). Pipeline `pipeline/gc/`: `retention_gc` (five-minute
  sweep; mark-first-then-delete per expired item, archive expires everything)
  and `asset_collect` (`delete_prefix` under the platform bucket once the
  grace passes; errors keep the mark open). App: BFF deletes mark item /
  collection prefixes best-effort after upstream success; archived collections
  refuse item writes (409) and new associations (409); the Settings tab shows
  the counted dry-run (`/api/collections/[id]/settings/impact`) in a
  warn-and-proceed dialog before enabling/tightening retention or archiving.
  Reference-mode association delete now removes its items (dialog counts them
  and suggests disable-instead-of-delete). **W-2 (2026-09-02)** adds a second retention rule beside the age one: `collection_settings.retention_max_items` (migration 026) keeps the newest N items by item `datetime` (`ORDER BY datetime DESC, id DESC OFFSET N` — the id tiebreak keeps `OFFSET` deterministic); the two rules UNION in `list_expired_items`, `archived` overrides both, and nothing about the `retention` reason, the mark-then-collect order, the grace window or the collector changed — ADR 0011 is not amended.

- **M2-G · high-volume table hygiene** ([ADR 0012](decisions/0012-table-hygiene.md),
  amends I-36/I-11, closes I-12) — migration **018** partitions `item_events`
  + `audit_log` monthly via attach-don't-copy (legacy partition bounded at
  the migration month; PKs grow the partition key; audit append-only row
  triggers on the parent, TRUNCATE guard parent-level — partition DETACH+DROP
  is the sanctioned retention op). `RECONCILE_PARTITIONS_SQL` provisions two
  months ahead on every `runMigrations()`. Pipeline `pipeline/history/`:
  hourly `history_retention` sweep (checks age-out + stranded-running flip;
  soft-deleted-association ledger rows; itemless terminal deliveries).
  Migration validated end-to-end against a real Postgres (fresh AND with
  live rows via the dev DB e2e run).

- **M2-H · service telemetry** (spec §8) — `GET :8083/metrics` (Prometheus
  exposition, dedicated registry in `pipeline/metrics.py`; `prometheus-client`
  is the one new dependency). Every queue task/periodic tick is instrumented
  centrally at Procrastinate registration (`pipeline_job_runs_total` /
  `pipeline_job_seconds`); ingest stage counters ride the M2-A flow-stats
  hooks; delivery terminal transitions count outcomes/bytes/latency; webhook
  and alert counters land in the notify/monitor jobs. Structured-logging
  consistency pass: the two remaining %-style call sites (delivery matcher)
  moved to `extra={}` fields — the codebase now logs data exclusively as
  structured fields.

Residuals in [`ISSUES.md`](ISSUES.md): I-58 (M2-C notification semantics), I-59 (M2-F GC residuals); I-56 resolved (archived). Migration numbering note: the spec's 013/014/015 landed as 014–018 on disk after the CI slice took 013.

---

## Cross-phase — CI/CD (GitHub Actions, 2026-08-18) ✅

| Feature | Status | Entry points |
|---|---|---|
| CI gate | ✅ | `.github/workflows/ci.yml` — app job (the same app-scoped `astro check` + build + vitest that root `npm run verify` runs locally; aligned 2026-08-21 after the M2 promotion exposed the gap), proxy-policy job, pipeline job (ruff + pytest incl. the pgstac DB integration tests), Storybook build, and a Playwright e2e job against the compose stack |
| Security scanning | ✅ | `.github/workflows/security.yml` (npm audit — high-severity gate on prod deps since the Astro 7 upgrade resolved I-57 — plus gitleaks), `codeql.yml`, Trivy in `containers.yml` |
| Container images + releases | ✅ | All eight GHCR images incl. the derived auth-proxy, provenance + SBOM on `v*` builds, and `release-manifest.json` attached to each release — `containers.yml`, `release.yml`, `.github/scripts/release-manifest.mjs`, `docs/releases.md` |

---

## Cross-phase — Pre-M5 hardening (2026-08-29) ✅

| Feature | Status | Entry points |
|---|---|---|
| Astro 6 → 7 migration | ✅ | astro 7.2.9 / @astrojs/node 11.1.4 / @astrojs/react 6.0.4; zero source changes (verify + full e2e green). Resolves ISSUES I-57 (6.x XSS/sharp/node advisories); the `security.yml` npm-audit gate tightened critical→high. Gotcha documented in `AGENTS.md`: Astro 7 auto-daemonizes `astro dev` under AI agents — `ASTRO_DEV_BACKGROUND` in `app/playwright.config.ts` keeps the e2e webServer foreground. I-8 amended (root check no longer OOMs, still app-scoped-only) |
| OGC API serving (titiler-pgstac + tipg) | ✅ | `docs/serving.md`. Compose services `titiler` (:8084, per-collection raster tiles off pgstac) + `tipg` (:8085, vector Features/Tiles); migration `019` `collection_settings.serving_enabled`; Settings-tab toggle (operator+, audited) advertising the endpoints — link-level only until I-1 (ISSUES I-69); the tiler's cloud story for app-relative `/api/assets` hrefs is still a Phase 8 decision (ISSUES I-68). e2e: `collection-settings.spec.ts` serving-toggle spec. G-4 (2026-09): derived titiler image (`infra/titiler/`) maps `/api/assets` hrefs → `s3://` in both readers so canonical assets tile locally; compose builds it, CI build-verifies it |

---

## Phase 9 — Processes (M5) ✅ (gate met 2026-08-31)

Design spec approved 2026-08-29
(`docs/superpowers/specs/2026-08-29-phase9-processes-design.md`, slices
M5-0…M5-G + an OGC API — Processes stretch); ADRs 0013/0014 accepted;
I-60…I-66 settled. Implementation started 2026-08-30, after Phase 7's gate
(steering order, ROADMAP §9); **M5-G gate met 2026-08-31** — the §1 done-when
rehearsed live on the auth-enforced stack, evidence in ROADMAP §9 Phase 9.
Process-author contract: [`processes.md`](processes.md).

| Feature | Status | Entry points |
|---|---|---|
| Process data model (migrations 022/023) | ✅ | `app/src/lib/db/migrate.ts` — `processes`, `process_revisions`, `process_sources`, `process_outputs`, `process_runs`, `process_checks` (022) + `flow_stats_daily` (023). App-owned DDL (ADR 0001); the pipeline writes run state, source `flow_stats` and the daily rollup, never DDL. `process_runs` deliberately unpartitioned (ADR 0012 criteria — runs are `rerun` targets, the `delivery_log` argument); shape pinned by `app/src/__tests__/processes-migration.test.ts` |
| §5.6 cross-runtime shapes | ✅ | Zod write gate `app/src/lib/processes/schemas.ts` ↔ lenient reader `services/pipeline/src/pipeline/process/config.py`; golden fixtures `tests/contract-fixtures/process-{trigger,runtime,env,expectation}.json`, both suites consuming |
| `container` runtime refusal (slice 1) | ✅ | `processRuntimeWriteSchema` — the contract CARRIES the arm (pipeline parses it) while the app's write gate refuses it; user-supplied images stay out of the first accreditation scope (spec §4, ADR 0013). Pinned as `app: reject` / `pipeline: accept` in the runtime fixture |
| Process alert kinds declared | ✅ | `process_stalled` / `process_failed` / `process_rate_limited` added to the enum + `ALERT_KIND_LABEL`, and to the fixture's new `declared_kinds` list — declared and labelled, deliberately **unowned**. `MONITOR_KINDS` membership grants auto-resolve authority, so M5-E claims each kind for the writer that raises it (`process_rate_limited` is an enqueue-time event like the notify-owned `webhook_failed`); the partition test forces that to be a decision |
| App CRUD + editor UI (M5-A) | ✅ | `/api/processes*` (9 routes) over `app/src/lib/processes/{storage,access,api,queries,schemas}.ts`; `/processes` + `/processes/[id]` islands (`app/src/components/processes/`) with the **plain-textarea** editor (P9-C — no editor dependency in slice 1). Deploy is one transaction (insert revision + repoint `current_revision`); test runs go through the ADR 0004 `process_checks` bridge, so the app never touches the executor. Gates + audit actions (`deploy`, `test`) in `lib/authz/permissions.ts`; group ownership in-route |
| Executor + run-scoped creds (M5-B) | ✅ | `Executor` seam (`pipeline/process/executor.py`) + `DockerExecutor` over a least-privilege `docker-socket-proxy` (compose; `CONTAINERS=1 POST=1`), `MemoryExecutor` fake for handler tests. Per-run `Memory`/`NetworkMode`/`CapDrop`/`no-new-privileges` at create time, executor-enforced timeout kill, always-reap, plus the `pipeline.process_reap` leg (`process/reaper.py`, M3-W-1) that reconciles containers found by the `stac-higher.run-id` label against the ledger — listing first, ledger second — for the crash that skips the `finally`. STS run-scoped credentials bounded to `staging/runs/{run_id}/` with **no fallback to platform keys** (`process/credentials.py`); capped log capture to `logs/runs/{process_id}/{run_id}.log`, object before row (`process/logs.py`). Platform image: `services/process-runtime/`. Startup self-check refuses a raw-socket `DOCKER_HOST` |
| Triggers, runs, rate ceiling (M5-C) | ✅ | Dispatcher leg (`process/matcher.py` + the `enqueue_process_runs` hook in `dispatcher/loop.py`) batching one run per SOURCE per tick; cron leg (`process/cron.py`, evaluated per tick because sources are user data the periodic registry cannot hold); run ledger + claim/finish/stall SQL (`process/repo.py`, `process/sweep.py`); §7 rate ceiling with defer-and-coalesce (`process/rate.py`, `process/trigger.py` — a partial unique index makes coalescing true under concurrent dispatch); `process/runner.py` joins the executor to the ledger. Jobs: `pipeline.process_{trigger,run_tick,cron,sweep}`. App: `/api/processes/[id]/runs` + the audited `rerun` verb, and the runs panel on `/processes/[id]`. **Env + secrets (M3-W-2)**: the §5.6 `env` editor on `/processes/[id]` (`components/processes/EnvEditor.tsx` — literal rows or a `secret_ref` picker over the process group's connections, keys derived from `CREDENTIAL_KEYS`), and the deploy route re-checks every `secret_ref` against the PROCESS's group (`findUnresolvableSecretRef`). The connection-scoped secret namespace is the documented limit, not a gap — `docs/processes.md` |
| Output path via finalize (M5-D) | ✅ | `finalize/process_run.py` — the resolver/recorder pair the Phase 7 seam left as `NotImplementedError`. Outputs are DISCOVERED from the run's staging prefix (user code decides what it wrote), asset hrefs are sibling filenames, and the **neutral steps were not touched** — the ADR 0014 check criterion is now closed with the real hooks, not a stand-in. Rejection semantics are the process's own (I-80): a rejected output was never in the catalog, so nothing is deleted or restored; the run row's `error` lists each rejected item's reason code, id and detail (first 5, bounded — #351). Contract for process authors: [`docs/processes.md`](processes.md) |
| Cycle refusal (I-64) | ✅ | `app/src/lib/graph/{edges,storage}.ts` — one edge model shared by the write gate and (in M5-E) `/api/monitoring/graph`. Attaching a source, attaching an output, or RE-ENABLING a source is refused with the path when it would close a loop. Traversal is collection↔process only: a path through a connection is not statically decidable, so delivery→re-ingest stays permitted with the §7 ceiling as its backstop |
| Monitoring + graph (M5-E) | ✅ | The three process kinds claimed by the monitor (each an observed CONDITION, so auto-resolve falls out of absence): `process_stalled` per-SOURCE (I-63), `process_failed` and `process_rate_limited` per-process. Migration **024** adds both alert anchors in the migration-021 lockstep — CHECK, dedup index, BOTH pipeline `ON CONFLICT` targets **and** the auto-resolve comparison. `flow_stats_daily` daily rollup (`flow/daily{,_repo}.py`, delta-not-cumulative, ~400-day prune). `/api/monitoring/graph` (member+ scoped, shares `lib/graph/*` with the M5-D cycle check). `/metrics`: process run outcomes, duration, output items, rate deferrals |
| UI completion (M5-F) | ✅ | `/graph` pipeline view (columns, not a force-directed blob — the graph IS a pipeline; health joined client-side from the open-alert list like M2-D). Collection **lineage panel** in the Data-flow tab, derived from `/api/monitoring/graph` so panel and graph cannot disagree. `FlowStrip` 30-day strip (inline SVG, no charting dep) on the lineage panel and as a `/processes` sparkline. Run **log viewer** (302 to a presigned URL; the app never streams 10 MB of untrusted output). Dashboard **platform rollup**, which renders nothing when there is no platform surface. e2e: `app/e2e/processes.spec.ts` |
| UI test-run drain (#55) | ✅ | `pipeline.process_check_drain` (`services/pipeline/src/pipeline/jobs/process_checks.py`) drains the ADR 0004 `process_checks` bridge every minute, separate from the run tick: expire stale `pending` checks (`PROCESS_CHECK_MAX_AGE_SECONDS`, 15 min), start fresh ones as `is_test` runs on the check's revision via `trigger_run` (rate ceiling applies), finish checks by sweeping the run ledger, fail lost ones. A test run never publishes (`Reconciler._after_commit`). Vocabulary pinned by `tests/contract-fixtures/process-check.json` (`app/src/lib/processes/check-status.ts` ↔ `pipeline/process/checks.py`); finished checks pruned by the hourly history sweep (`PROCESS_CHECKS_RETENTION_DAYS`). Closes I-122. The run row marks a test run and names its requester (`requested_by`, read from the check; #256). Author contract: `docs/processes.md` "Test runs" |

---

## Phase 7 — Direct interaction (push ingest) ✅ (gate met 2026-08-30)

All implementation slices P7-B…P7-I merged and the **P7-Z live gate closed**
2026-08-30 (auth-enforced stack: real token → presigned PUT → brokered item
POST → finalize → exactly-once delivery; rejection tiers + `push_rejected`
alert; integration 14/14 non-skipped, e2e 32/32 — evidence in ROADMAP §9
Phase 7; two gate findings fixed on the spot, ISSUES I-80). Remaining
human work: the promotion PR and review of the provisionally-approved
design spec
(`docs/superpowers/specs/2026-08-29-phase7-push-ingest-design.md`).
Client docs: [`push-ingest.md`](push-ingest.md).

| Feature | Status | Entry points |
|---|---|---|
| Bearer-token auth on `/api/*` (P7-B) | ✅ | `app/src/lib/auth/bearer.ts` + `src/middleware.ts` (`resolveRequestAuth`: session wins, bearer only for anonymous `/api/*` in oidc mode, degrade-to-anonymous); JWKS via the cached discovery; same claims mapper → normal `CanonicalIdentity`; `locals.bearerToken` set for bearer identities. Dev realm client `stac-higher-push` (client-credentials). [`auth.md`](auth.md) "Bearer tokens" |
| Staged-upload mint + ledger + poll (P7-C) | ✅ | Migration **020** `stac_higher.staged_uploads`; `POST /api/uploads` staged mode (body without `item` → presigns into `staging/{upload_id}/`, `staging://` hrefs, `expires_at` = the single ledger clock); `GET /api/uploads/[uploadId]` (admin/group/creator; else 404); `app/src/lib/uploads/`; fixtures `staged-asset-href.json` + `push-upload-status.json` (incl. the pinned `PUSH_REJECTION_REASONS` set) |
| Brokered push write path (P7-D) | ✅ | `app/src/pages/api/catalog/[...path].ts` — bearer callers forward their own token; §4.1 precondition set on EVERY bearer write; synchronous staged pre-validation (`app/src/lib/push/prevalidate.ts` — Tier 0 4xxs before pgstac); `prior_item` snapshot on PUT (first-write-wins in SQL, never a staged doc); staged PATCH → 400; bearer collection-create → 403; `X-BFF-Auth` when `CATALOG_BFF_SHARED_SECRET` is set (`lib/push/config.ts`). Session callers byte-identical |
| Finalize (P7-E, ADR 0014 seam) | ✅ | `services/pipeline/src/pipeline/finalize/` (seam/steps/push resolver+recorder/repo/status/store/sweep) — validate (stac-pydantic via the lifted `pipeline/stac/validate.py`, the ITEMIZE gate) → checksum → server-side `copy_object` staging→canonical → rewrite hrefs → pypgstac upsert, **no producer branching in the steps** (pinned by behavioral + structural tests); jobs `pipeline.finalize` + 5-min `finalize_sweep` (stale claims, TTL expiry); §6.3 tiered rejection outcomes (insert-delete / brokered-restore / direct-leave-broken); `pipeline_finalize_items_total{producer,outcome}` + bytes counter |
| Dispatcher staged-gating + delete GC (P7-F) | ✅ | `pipeline/dispatcher/loop.py`: staged-href items enqueue finalize (before drain) and never match delivery — no double-fire on the rewrite; delete events mark `asset_gc` before draining (direct-path deletes join ADR 0011; transient mark failures take the I-38 defer path) |
| Proxy write policy (P7-G, ADR 0015) | ✅ | `services/proxy-policy/` (`ExternallyWritableItemsFilter`: role floor, `externally_writable` IN-set w/ 15s TTL cache, `POST /search` carve-out, `bulk_items` denied, `X-BFF-Auth` exemption — mandatory constant-time secret); direct collection writes refused 403 without `X-BFF-Auth`, any role (`RefuseDirectCollectionWritesMiddleware`, #215); derived image `infra/proxy-policy/Dockerfile`; enforced overlay only; pins auth-proxy v1.4.0 + stac-fastapi-pgstac 6.3.1; integration policy legs in `tests/integration/` (skip without the stack) |
| `push_rejected` alerting + hygiene (P7-H) | ✅ | Migration **021** (`alerts.collection_id` anchor + CHECK fourth leg + widened dedup index, both pipeline ON CONFLICT sites in lockstep); `MONITOR_KINDS` gains `push_rejected` (`evaluate_push_rejections`, `PUSH_ALERT_LOOKBACK_SECONDS` default 24 h, resolved-at floor); group via `collection_settings.group_id`; `history_retention` prunes terminal `staged_uploads`; fixture `alert-kinds.json` (both suites) |
| Client docs (P7-I) | ✅ | [`push-ingest.md`](push-ingest.md) — flow, brokered-vs-direct, rejection reasons, snapshot/lost-update semantics, limits |

No UI surface beyond the already-shipped Settings toggle. Decisions:
[ADR 0014 — process output path / finalize seam](decisions/0014-process-output-path.md)
(the P9-B obligation Phase 7's finalize satisfies),
[ADR 0015 — proxy write policy](decisions/0015-proxy-write-policy.md),
[ADR 0008 — BFF catalog writes](decisions/0008-bff-catalog-writes.md)
(amended: bearer brokering). Residuals in [`ISSUES.md`](ISSUES.md):
I-70 through I-79 (+ the I-13/I-14/I-15 amendments).

---

## Cross-phase — Product-centric UI remodel (ADR 0017, 2026-09-01) ✅

Presentation-layer only: no `/api/*` contract change, no migration, no route
rename. De-emphasized surfaces were relocated, not deleted — with ONE
deliberate exception the lead settled on 2026-09-01: UI-10 made the external-
catalog browser read-only, so create/edit/delete against a third-party STAC API
is gone (see I-89). Those writes bypassed the ADR 0008 BFF, the RBAC guard and
the audit log, which is why they were a bug wearing a feature's clothes.
Design brief: `docs/superpowers/specs/2026-08-31-ui-remodel-design.md`;
per-slice log and carried follow-ups: `docs/archive/UI-TODO.md`.

| Area | Status | Entry points |
|---|---|---|
| NOAA theme + light default | ✅ | `app/src/styles/global.css` ⇄ `packages/shared/src/styles/global.css` (byte-identical; `@theme static`), navy `#0D2A47` / federal blue `#005EA2`, health tokens, self-hosted Public Sans + IBM Plex Mono. Light is the default; the pre-hydration script moved into `<head>` |
| App shell | ✅ | `app/src/components/layout/{AppShell,SidebarNav,TopBar}.tsx` — navy rail (navy in BOTH themes), collapsed **More** group, stack-status footer, top-bar client-side global search. Replaced `Header.tsx` across all 20 islands |
| Home overview | ✅ | `app/src/components/layout/DashboardPage.tsx` + `overview.ts` (the shared derivations) |
| Product Overview tab | ✅ | `app/src/components/collections/ProductOverview.tsx` (built-in catalogs only) |
| Lineage strip | ✅ | `packages/shared/src/components/shared/LineageStrip.tsx` — one presentational component at mini / medium / full zoom |
| Processes dashboard + editor | ✅ | `app/src/components/processes/{ProcessesPage,ProcessDetailPage,CodeEditor,RunSparkline,health}.tsx` — CodeMirror 6 (closes I-65) |
| Connections restyle | ✅ | `app/src/components/connections/{ConnectionsPage,ConnectionForm}.tsx` — direction filter/badges derived from associations, type cards |
| Pipeline graph | ✅ | `app/src/components/monitoring/PipelineGraph.tsx` — **Pipelines \| Graph** (`?view=`, default Pipelines) + exact edge list. Pipelines is one searchable row per product, each drawing that collection's whole lineage as real edges (P-3) |
| Products pinned to the built-in catalog | ✅ | `app/src/stores/catalogStore.ts` — `$builtInCatalog` replaces the global `$activeCatalogId`/`$activeCatalog`/`setActiveCatalog`; the orphaned `stac-active-catalog` key is dropped on init. Every product surface (home, `/collections*`, items, top-bar search, stack-status footer) reads it, and `stacFetch`'s no-`endpointUrl` fallback points there so no write can inherit a browse selection past the ADR 0008 BFF |
| Shareable browse links | ✅ | `app/src/lib/browse/paths.ts` — browse URLs carry `?src=<catalog url>`, because the path's catalog id is a per-browser `randomUUID`. `resolveBrowseCatalog` matches by URL when `src` is present (ignoring the path id, which belongs to the sender), so a recipient browses under their own id; one who lacks the catalog is ASKED to add it — `BrowseFrame`'s prompt, `CatalogForm`'s `defaults` prop — and nothing is fetched until they accept. `parseSrc` rejects any non-http(s) `src` — UI-15 |
| Read-only catalog browser | ✅ | `app/src/components/browse/*` at `/catalogs/[catalogId]/collections[/[collectionId][/items[/[itemId]]]]` — entered from each catalog card's **Browse** link (the old "Set Active") and from external `/search` hits. No create/edit/delete, no Data flow / Settings. `CollectionMetadata.tsx` and `ItemDetailView.tsx` are the catalog-agnostic renderers both worlds share |

**Terminology seam (deliberate).** UI copy says *product* (built-in-catalog
collection), *source* (ingest association), *destination* (deliver
association), *pipeline graph*. Routes, `/api/*`, schema and code vocabulary
keep the canonical terms. External-catalog collections keep "collection" —
that surface really is a STAC browser, and since UI-10 it is a SEPARATE one
(`/catalogs/[catalogId]/collections*`) rather than a mode of the product
pages, so the product copy no longer branches at all. Read ADR 0017 before
"fixing" it.

**Health is derived once.** `overview.ts` turns the graph, flow and open-alert
reads into the shapes home, the product page and the graph render, so those
surfaces cannot disagree about whether something is healthy. Since A-1
(I-84), `/api/alerts` carries the effective `process_id`, so process-anchored
alerts tie to a product like any other anchor; the home page's residual "not
shown against a product" line now covers only channel-anchored alerts and
processes wired to no product.

**Two Tailwind v4 traps worth knowing** (both found by the in-browser pass):
`@theme` tree-shakes variables no generated utility references (which had
deleted the whole `--color-chart-*` ramp — hence `@theme static`), and
`packages/shared` is outside the app's source scan, so a class used only in a
shared component is never generated (hence `app/src/styles/app.css`, which
adds the `@source`). Storybook needed the FONT imports, not a second scan fix —
its Vite root already IS `packages/shared` (UI-12 verified both halves before
believing either).

---

## GOES GeoColor loop (G queue, 2026-09-01) ✅

Design spec approved 2026-09-01
(`docs/superpowers/specs/2026-09-01-goes-geocolor-loop-design.md`); runs in
parallel with M3. Slices G-1…G-8 all merged; owed live looks are GitHub issues labelled `queue: GOES demo (G)`.

| Slice | Status | Notes |
|---|---|---|
| Demo pipeline (`pipeline.demo`) | ✅ | `services/pipeline/src/pipeline/demo/` — rebuilds the whole G-queue loop from nothing in ~10s: a `demo-scenes` collection holding a real 1024² COG in canonical storage → `demo-downscale` (inline_python, `isolated`) reading its ADR 0018 input manifest and publishing a 4× thumbnail COG → `demo-thumbnails`, both serving-enabled so both tile. `seed` / `status` / `teardown`, idempotent, host-side against compose ports (the `pipeline.loadgen` split). Use after `docker compose down -v`. README in that directory |
| G-2 · Process inputs + network profile | ✅ | ADR 0018. The dispatcher records `{item_id, collection_id, op}` per triggering item; `run_one` plans (`process/inputs.py`, pure) → stages (`process/staging.py`: remote hrefs through the owning reference-mode association's adapter, else `connections/http_fetch.py`'s egress-checked public GET; manifest written LAST) → mints with **source-collection read grants** (`credentials.session_policy(read_prefixes)`, ≤ 8, I-90) → launches with `STAC_HIGHER_INPUT_PREFIX` / `STAC_HIGHER_INPUT_MANIFEST`. Producer-golden fixture `process-input-manifest.json`. Finalize skips `inputs/`; a relative output href that is not a plain filename now REJECTS the item. `runtime.network {level, hosts}` on both sides (fixture cases), `PROCESS_NETWORK_MAX` cap enforced by the route AND at launch (`check_network_cap`), deploy-card control with the higher levels disabled; slice 1 stores `isolated` only. Author contract: `docs/processes.md` |
| G-3 · Latency posture | ✅ | A triggered run now starts in seconds, not up to a minute. `trigger_run` enqueues `pipeline.process_run_now` for its own row (`repo.claim_run` — the claim_due_runs UPDATE with an id predicate, so the immediate job and the tick race safely); the tick becomes the recovery sweep for deferred, failed and lost rows. Migration **025** widens coalescing from rate-deferred to EVERY queued run per `(process_id, source_id)` (merging pre-existing duplicates first), pinned as a two-party text contract against the pipeline's `ON CONFLICT`. Ingest gains `settle` (`auto` \| `two_polls` \| `immediate`; `effective_settle` → immediate for s3, two polls for ftp/sftp), removing one poll interval from every s3 flow. The item-write → dispatcher hop needed nothing: it was already NOTIFY-driven |
| G-5 · Item raster preview | ✅ | `app/src/lib/serving/{urls,preview,queries}.ts` (one definition of the titiler base + URL shapes; `pickPreviewAsset` prefers the STAC `visual` role) and the shared `RasterTileLayer` (`packages/shared/src/components/map/`, + story). The product item page's Geometry tab overlays the item's tiles beneath its footprint when the collection advertises serving AND the tiler rendered it, with an *Open viewer* link; `retry: false` and no error surface, so every miss is silent. The catalog browser is untouched |
| G-6 · Extractors | ✅ | Migration **027**: `processes.kind` (`transform` \| `extractor`, create-only), the `extracting` ledger status plus `reason`/`extract_run_id`/`source_mtime` columns on `ingest_files` (the I-100 fix — DISCOVER persists the listed `mtime`, `file_mtime` prefers it), and `process_runs.association_id` with a second partial unique index for association-keyed coalescing (extractor runs coalesce like transforms, keyed on the association instead of a source). Ingest `metadata.strategy: "extractor"` names a `kind = 'extractor'` process in the same group; an association-triggered ITEMIZE now splits at the seam — a `complete_item` tail shared with an ordinary catalogue write, or a hand-off to the extractor as an unpublished draft (id/collection/assets fixed, `datetime`/`geometry` nullable). The extract finalize branch (`pipeline/finalize/extract_run.py`) validates each output document's immutable fields, calls `complete_item` per item, and fails the batch's remaining ledger rows with the run's error on a dead run; the `extracting` stall sweep (`sweep_stuck_extracting`) recovers rows whose run never finished. Reference-mode inputs are staged from the ingest ledger's `source_href` rather than granted a canonical read that would not resolve (Task 9b — closes a gap in G-2's planner, both run kinds). A display-only `extractor` graph edge runs process → collection (`lib/graph/edges.ts`) so the process appears on `/monitoring`. UI: process `kind` at create + a badge, an extractor detail card, and an extractor-process picker on the ingest form. `pipeline.loadgen --metadata extractor` seeds the pass-through extractor profile. Design record: spec §15 addendum. Author contract: `docs/processes.md` "Extractors" |
| Stalled source reads retried (#76) | ✅ | `S3Adapter.get` (`connections/adapters/s3.py`) downloads through s3transfer: 8 MB ranged parts, one at a time, each retried up to 5 times when its body stalls, instead of one body read outside botocore's retries. A NODD stall mid-granule used to fail the whole process run's staging (`process/staging.py`) and spend one of its attempts; it now re-fetches one part. Also covers the extractor's source reads and post-ingest copies. The client moves to botocore's `standard` retry mode. Tests drive the real adapter against `tests/_fake_nodd.py`, which can stall a download (`tests/test_s3_adapter_get.py`). `docs/connections.md` |
| Terminal ingest failures + dead extractor runs (#75) | ✅ | Migration **034** adds the `abandoned` ledger status (CHECK widened `NOT VALID` under a bounded lock wait). `GET …/ingest-files` lists an ingest association's failed or dismissed files; `POST …/ingest-files/retry` (failed → settled, fresh budget) and `…/dismiss` (failed → abandoned) are operator+ and audited (`lib/associations/ingest-files.ts`). Discover treats `abandoned` like `failed`: parked until the bytes change. `process_failed` counts a dead extractor run only while the latest version of a file stamped with its id is failed on an enabled, live association (`PgFlowMonitorRepo.list_dead_process_runs`), so both alerts can resolve without editing the database. UI: the failed-files panel on the ingest card (`IngestFailuresPanel.tsx`). Vocabulary pinned by `tests/contract-fixtures/ingest-file-status.json` |
| D-1 · `derived_from` lineage on process outputs | ✅ | The process-run finalize resolver (`finalize/process_run.py`) stamps one `derived_from` link per item in the run's input batch onto every output that carries none — the batch rides in the request's `provenance.input_items` (`jobs/process.py` reads the run row), inputs the planner recorded as `skipped` are excluded, an output that republishes an input never self-links, and a document that already has a `derived_from` link keeps its link set verbatim (the many-in/many-out override). Hrefs come from `storage/keys.py` `item_href` under `CATALOG_HREF_BASE` (default root-relative `/collections/…/items/…`, mirroring `ASSET_HREF_BASE`). Extractor and cron runs are untouched by construction. Neutral steps unchanged (ADR 0014). Author contract: `docs/processes.md` "Lineage" |
| D-2 · `derived_from` on the item page | ✅ | A "Derived from" chip row on the Properties tab of `ItemDetailView` (nothing rendered without such a link; upstream only). The view stays catalog-agnostic: it takes a `resolveLink` prop and the product page (`ItemDetail`) and the catalog browser (`BrowseItemPage`) each pass `resolveItemLink` from their own catalog context. `lib/browse/paths.ts` `resolveItemLink` maps a root-relative `/collections/{c}/items/{i}` href (D-1's default) onto the page's catalog and an absolute href onto any configured catalog by URL prefix, then hands `itemHref` the match (built-in → product page, other → browse page with `?src=`); anything unmatched is a plain external anchor, never a dead route. Tests: `browse-paths.test.ts`, `item-detail-lineage.test.tsx`. Downstream lineage (items derived from THIS one) is out of scope — a STAC API cannot search by link |
| G-7 · GOES worked example + live-gated e2e | ✅ | `goes-abi-metadata` (extractor) and `goes-geocolor` (process) in `services/pipeline/src/pipeline/demo/goes/`, on the CURRENT runtime image — rasterio's bundled GDAL reads the netCDF, numpy composites it, GDAL's COG driver writes it, rio-stac items it. `pipeline.demo goes-seed`/`goes-status`/`goes-teardown` (README GOES section) seed the same loop by hand against the live `noaa-goes19` bucket, `--include`-pinned to one granule or full-hour; `--deliver` adds the `stac-higher-deliveries` MinIO bucket (`minio-init`, `docs/connections.md`). `app/e2e/goes-loop.spec.ts`, gated on `E2E_LIVE_NODD=1` (`run-e2e` skill), drives the whole thing through the product's own API against a single newest-hour granule and polls four gates: the source item's scan-time datetime + `goes:*` properties, the output item's `visual` COG asset, a rendered tile, and delivery to the second bucket. Three corrections the plan didn't anticipate (spec §15 addendum): the runtime image's GDAL netCDF driver cannot open `/vsis3` paths at all, so both scripts download to local disk first; the built-in netCDF path derives no footprint for MCMIPC (I-101), so the extractor computes one from the `CMI_C02` subdataset itself; and the e2e spec scopes ingestion to one file with the ingest config's existing `include` glob rather than any new mechanism. Design record: spec §9, §15 addendum. Author contract: `docs/processes.md` "The GOES worked example" |
| NOAA product worked examples | ✅ | `services/pipeline/src/pipeline/demo/noaa_products/` (README there): four products from the lowest-level NODD files with extractors and processes only, on the `stactools` image — fire mask COG + fire-pixel GeoParquet from GOES-19 ABI **L1b** (`noaa-goes-fire`, which finds a scan's sibling band files and the previous scan by listing its copy-mode source collection's prefix), gridded GLM lightning per 20 s file and per 5 minutes (`noaa-glm-grid`, `noaa-glm-5min`, the latter a fan-in of fifteen files), and NOAA-21 VIIRS 375 m fire points as GeoParquet (`noaa-viirs-fire-points`). `python -m pipeline.demo.noaa_products.seed seed`/`status`/`stop`. Run live on the local stack 2026-12-18; simplifications and measurements in the README. Unit tests: `tests/test_noaa_products_demo.py` |
| G-8 · GeoColor night side | ✅ | The night branch of `geocolor.py`'s `compose()`, which G-7 shipped as spec §9 scoped it: the inverted C13 written to all three channels as grey and merged with the day side by `np.maximum`. Measured 2026-09-04, that made a night COG ~1 % colour pixels against 57 % for a daytime one — the "black and white" in the lead's feedback, and the true-colour path was never at fault. Two changes, both inside `compose()`: the inverted brightness temperature now interpolates a **NOAA-style ramp** (`NIGHT_WARM_RGB = (0.02, 0.05, 0.18)` deep blue for warm surfaces → `NIGHT_COLD_RGB` white for the coldest tops) instead of a grey, and day and night are blended by the **per-pixel solar zenith angle** across an 80°–96° twilight band instead of a maximum, so dusk fades rather than flips. `solar_zenith()` supplies the angle with no new dependency: pixel centres every 64 pixels reprojected to WGS84 — bisecting the batch to isolate the off-limb samples GDAL refuses outright (the failure `footprint()` already works around), then nearest-filling them so nothing meaningless smears into the on-disk pixels of the same cell — the NOAA low-precision sun position at the granule's **scan time**, and a bilinear upsample; one degree of zenith is ~110 km, so the sampling is two orders of magnitude finer than the band it feeds. `compose()` takes the angle as a fifth argument, since it cannot be derived from the radiances. City lights stay out (they need a static reference-asset input — I-106). Measured 2026-09-04 on three real `noaa-goes19` granules with the pre-G-8 `compose()` alongside for a same-granule before/after: night **0.0 % → 100.0 %** colour pixels, terminator (a third of the scene inside the twilight band) 13.9 % → 91.4 %, day 62.5 % → 62.5 % and **bit-identical** — zero pixels changed, so the true-colour path is provably untouched. Design record: spec §16 (§9 addendum). |
| Collection raster preview (Preview tab) | ✅ | `docs/serving.md` "Collection preview". A **Preview** tab on serving-enabled product pages animates the product one frame per timestep, off titiler-pgstac's collection mosaic with `datetime` pinned (`app/src/lib/serving/frames.ts` builds the axis from `GET /items?limit=N&sortby=-datetime`, keeping the catalog's datetime string VERBATIM — the filter matches the instant exactly; `collectionTileUrlTemplate` in `urls.ts` builds the templates with `{z}/{x}/{y}` left literal). Playback (shared `TimeSlider`, + story) waits on `map.areTilesLoaded()` rather than dropping frames — first pass at the tiler's pace, replays at full rate off the browser cache, 10 s cap — with the outgoing frame painted beneath the incoming one so a step never blanks, and exactly one frame warmed ahead (a deeper window starves the visible frame's own tile requests). Zoom limits come from the newest item's TileJSON, since the mosaic advertises 0–24. The tab is hidden unless serving is on and the recent items carry a tileable asset; frame count (25/50/100/200) and the asset (when several render) are pickable, plus an *Open viewer* link pinned to the current frame. Live-verified against the standing `goes-geocolor` demo (2026-09-04). Its frame window is the shared `RasterFrameStack` (V-1, 2026-09-04), alongside the id-namespaced `FootprintLayer` and the new `VectorTileLayer` the `/map` page builds on. |
| Map page (`/map`) | ✅ | V-2 (2026-09-07), spec `docs/superpowers/specs/2026-09-04-map-page-design.md`. `app/src/pages/map.astro` + `app/src/components/map/` — built-in-catalog products added as map layers from an Add-layer popover, with a layer list (visibility, opacity, order, remove), footprint hover tooltips and click-through to the item page. Layer state is the `app/src/lib/map/state.ts` reducer; draw order is chained through each layer's stable bottom layer id (a footprints fill, a raster stack's `${id}-anchor`), never a raster frame. V-3 (2026-09-14) added imagery layers (titiler-pgstac's collection mosaic with `datetime` pinned, the Imagery option offered only when the product advertises serving AND a five-item probe finds a tileable asset, with a per-row asset select) and the docked time bar: `app/src/lib/map/axis.ts` builds one axis from the union of every time-aware layer's frame instants and resolves each layer's own frame by hold-last, so a slow product stays on screen through a fast one's ticks; footprints draw the items of their current frame, playback waits on `map.areTilesLoaded()` with the shared 10 s cap, and the page-wide span (25/50/100/200) returns the axis to the newest tick. I-112 (backward scrub draw order) is fixed inside `RasterFrameStack` by chaining `beforeId` between mounted frames. V-4 (2026-09-14) added the Vector tiles section: `useTipgCollections` (`serving/queries.ts`, quiet, fetched only while the picker is open) lists tipg's `/collections`, each adding a `vector` layer that `VectorTileLayer` draws from `tipgTileJsonUrl(id)` (source layer `default`, verified against tipg 1.0.1); vector layers keep the camera and ignore the time axis. An unreachable tipg reads "no vector tiles published". `docs/serving.md` records the TileJSON path; spec §8's deferrals are I-126 |

## Ingest window + retention cap (W queue, 2026-09-02) 🔄

Design spec approved 2026-09-02
(`docs/superpowers/specs/2026-09-02-ingest-window-and-retention-cap-design.md`).
Measured that day: one GOES product on `noaa-goes19` is ~250,000 objects /
~12 TB and nothing in the ingest path bounded a listing, a fetch, or what was
kept. The window governs what comes **in** (W-1); retention governs what
**stays** (W-2, ADR 0011) — the two rules never contend for the same object.

| Slice | Status | Notes |
|---|---|---|
| W-1 · Ingest date window + prefix expansion + per-poll cap | ✅ | Three optional fields on the ingest `config` (cross-runtime: `ingestConfigSchema` ↔ `ingest/config.py` ↔ the `ingest-config.json` fixture; absent = today's behaviour). `window.begin`/`end` — RFC3339 or `-<n>[smhd]`, re-resolved every poll, half-open on `FileEntry.mtime`; `path_template` — `{Y}{m}{d}{j}{H}` expanded from the window into the prefixes to list (`INGEST_MAX_WINDOW_PREFIXES`, default 1000, refuses rather than truncates); `max_files_per_poll` — admits NEW files oldest-first. All the arithmetic is the pure `ingest/window.py` (takes `now`, no clock). DISCOVER lists per expanded prefix, gates on mtime (`undateable` entries skipped + logged once a window is set), caps admissions; counters `prefixes_listed`/`out_of_window`/`undateable`/`deferred_by_cap`. Zod checks shape + template tokens, the pipeline checks the bound grammar. Data flow form: a *Date window* fieldset + *Max files per poll*. NODD worked example: `source_path "ABI-L2-MCMIPC/"`, `path_template "{Y}/{j}/{H}/"`, `window {begin: "-6h"}` → six listings of ~12 keys instead of one of ~250,000. **Live gate met 2026-09-02** against the real `noaa-goes19` bucket: two hourly prefixes listed for a -1h window, 21 keys seen, 9 outside the window, 4 admitted per 60 s poll (8 → 4 → 1 deferred), 12 items catalogued in three polls. Findings logged as I-100 (`file_mtime` = settle time) and I-101 (`raster_auto` on GOES netCDF falls back to the collection extent) |
| W-2 · Retention count cap | ✅ | Migration **026**: `collection_settings.retention_max_items` (nullable, `CHECK >= 1` — "keep zero" is `archived`, not a cap). Pipeline `gc/repo.py`: `list_gc_collections` also visits count-capped collections; `list_expired_items` UNIONs "older than `retention_days`" with "beyond the newest N by `datetime DESC, id DESC`" (assembled per rule — `OFFSET NULL` is an error), `archived` clears the cap in that one place; the `retention` reason, grace and collector untouched. App: `collectionSettingsUpdateSchema` + storage + PUT route carry `retention_max_items`; the impact dry-run accepts `?retention_max_items=N` and answers `count(DISTINCT id)` over the union when both rules are given, so the dialog's number equals what the sweep deletes. Settings tab: a *Maximum items* input on the existing warn-and-proceed path (newly set or lowered → dry-run; raised or cleared → direct save). K-3's planned migration renumbered to 028 (027 was taken by G-6's extractors). **Live check met 2026-09-02**: cap 1 on `demo-scenes` with a second scene → dry-run `1 of 2`, the sweep marked the older prefix with reason `retention` and deleted the item, the collector removed the object (`errors 0`) |

## Built-in extractor library (X queue, 2026-09-04) 🔄

Design spec approved 2026-09-04
(`docs/superpowers/specs/2026-09-04-stactools-extractor-library-design.md`),
from the lead's feedback: an operator pointing a connection at a public
archive should pick "GOES ABI" from a list, not write a parser. The community
already maintains stactools packages for most of NOAA's archives; the platform
ships a curated set on a second runtime image and turns one pick into a
group-owned, read-only extractor process.

| Slice | Status | Notes |
|---|---|---|
| X-1 · Registry + both readers | ✅ | `tests/contract-fixtures/builtin-extractors.json` (style `registry` — the fixture is the DATA, not a shape, versioned with the image that installs it), read by `app/src/lib/extractors/schemas.ts` (strict Zod: a registry typo fails CI at review time) and `services/pipeline/src/pipeline/process/builtin.py` (lenient: a registry that grows a key cannot brick an older pipeline image). The import name both sides derive from `package` (`stactools-goes-glm` → `stactools.goes_glm`) is part of the contract — the image's build-time smoke test imports exactly that string. `pin_drift` compares registry and `Dockerfile.stactools` in **both** directions (an entry the image lacks, a pin the registry lacks, a version that differs), so the two cannot disagree about what a run imports; it is unit-tested against sample text and its assertion against the real Dockerfile arms itself when X-2 creates it. **The set is eleven, not the spec's fourteen**: `noaa-nwm`, `noaa-sst` and `hls` have never been published to PyPI — untagged repos only — so nothing can pin them (lead's call, I-107, spec §14). Packaging is deliberately open: both readers take a document, because neither build context contains `tests/` |
| X-2 · stactools image + wrapper + adapters | ✅ | `services/process-runtime/Dockerfile.stactools` extends the base runtime image with `stactools` + the eleven pins (a uv `--override pystac==1.15.1` because three packages cap pystac below the platform pin yet all eleven work on it — I-109; `setuptools<81` for `pkg_resources`); the build runs the registry-driven smoke `python -m stac_higher_stactools.smoke` (import every entry's module + adapter, installed version == pin), so a stale package fails the BUILD. **Built and proved locally 2026-09-04** (1.18 GB; seven adapters produced items inside the image as `runner`). `docker-bake.hcl` chains base → variant and supplies the `fixtures` context — **the packaging decision**: the registry is `COPY --from=fixtures` into the pipeline and runtime images (compose `additional_contexts`, CI `build-contexts`), path in `STAC_HIGHER_BUILTIN_REGISTRY`, `load_builtin_registry()` falling back to the checkout. Wrapper `stac_higher_stactools`: `run(builtin_id)` reads the manifest, stages each draft's assets under their basenames, calls `adapters.<adapter>.create(paths, draft)`, MERGES under §6.1 (keep id/collection/asset keys/hrefs; overlay properties, copy geometry/bbox/extensions; asset metadata by staged path or basename; added assets dropped and logged; `datetime` ← `start_datetime` when null), writes `{item_id}.json`; per-item failure, exit 1 only when nothing landed. Eleven adapters; nine unit-tested against the package's own fixture through the real `check_extract_output` (`tests/data/stactools/`), viirs + sentinel1 with doubles. `containers.yml` builds both runtime images via `docker/bake-action` |
| X-3 · Image alias | ✅ | `runtime.runtime_image: "default" \| "stactools"` on `runtimeLimits` (Zod enum, default `default`; lenient Python reader — every stored revision lacks it and reads as `default`), `PROCESS_RUNTIME_IMAGE_STACTOOLS` in settings/compose/.env.example, `resolve_runtime_image` at launch (`launch.py`) feeding `build_run_spec`, and the `PROCESS_NETWORK_MAX` dual pattern: the schema refuses an alias outside the set at the form, the pipeline reader refuses it as an unusable revision, and a KNOWN alias whose image the deployment left empty dies in `runner.py` naming the alias and the variable before anything is staged or minted. `runtime.image` stays `null` (ADR 0013 intact). `process-runtime.json` gains six cases + `runtime_image` in both golden defaults. K-1 note added to the K spec (profile `image` is a base; the alias selects the variant) |
| X-4 · Built-in processes in the app | ✅ | Migration **028** (`processes.builtin_id` + the live partial unique index per `(group_id, builtin_id)`); `GET /api/extractors/builtin` serves the registry BUNDLED at build time (`lib/extractors/registry.ts` imports the fixture; `app/Dockerfile` gets it through the `fixtures` build context like the other images); `POST /api/processes/builtin` create-or-reuse (operator+, audited `create`) inserts the extractor process + deploys revision 1 from `lib/extractors/template.ts` (two-line body on `runtime_image: "stactools"`, parsed through the write gate) in one transaction, converging on the index winner under a race; "Update to current" is `POST …/revisions {from_builtin: true}` (same `deploy` audit row) and a code deploy on a built-in is a 409. UI: read-only **Built-in** card replacing the code editor, `built-in` badges, and the ingest form's **Built-in** picker group (registry minus the group's instantiated ones, filtered by `supports` vs grouping) that resolves to a `process_id` before saving |
| X-5 · Live gates (lead) | ⬜ | Gate A against the standing GOES demo; gate B across the four remaining anonymous packages |

### Process compute — Kubernetes + Kueue + hardware profiles (K queue)

| Slice | Status | Notes |
|---|---|---|
| K-1 · hardware-profile contract | ✅ | `infra/hardware-profiles/local.json` — one JSON document both runtimes read via `PROCESS_HARDWARE_PROFILES_FILE` (unset: the checkout), packaged into both the app and pipeline images through a `hardware` named build context (the repo-root `.dockerignore` excludes `infra/`, same pattern as `fixtures`/X-2). `pipeline/process/hardware.py` (lenient) and `app/src/lib/processes/hardware.ts` (strict) parse the same shape: named profiles with `cpu`/`memory_mb`/optional `gpu_count` bounds, a queue-wait promise, an optional base `image`, and an opaque per-executor `backend` block (K-3 Docker, K-5 Kubernetes). The app's write gate rejects a revision's `hardware` block outside its profile's bounds or naming an unknown profile at deploy time (`hardwareBoundsError`, 400) — on every deploy path, hand-written and built-in alike; the pipeline re-checks the same bounds at launch (`check_hardware_bounds`) — a bounds violation or unknown profile dies naming the bound, an unreadable/missing profile document requeues without spending an attempt instead (Task 4 review; the file path comes from `Settings.process_hardware_profiles_file`). `GET /api/processes/hardware-profiles` serves the set minus each profile's `backend` (member+). `RunSpec` already carries `cpu`, `gpu_count`, the resolved `profile` and a `priority` (`interactive`/`triggered`) that nothing reads yet |
| K-2 · hardware picker | ✅ | The deploy form's **Hardware** fieldset (`components/processes/HardwareFieldset.tsx`): a native profile `<select>` grouped by tier (CPU / Large CPU / GPU), the profile's description + accelerator badge, CPU / memory / GPU-count inputs whose `min`/`max` come from the profile (GPU count only with an accelerator), a one-line summary, and a profile change resets the numbers to its defaults. Profiles come from `useHardwareProfiles()` (`hardwareKeys.profiles()`, outside `processKeys` so process mutations do not refetch it; `staleTime: Infinity`; a failed fetch says so) through the client-safe `lib/processes/hardware-public.ts` — types, formatters and the bounds check itself: `hardware.ts` (which imports `node:fs`) delegates `hardwareBoundsError` to it and type-asserts the two profile shapes agree, so the write gate and the form run one implementation. The form runs that check (plus the gate's shape rules: a cleared input, fractional memory or GPUs) and shows the bound inline with `aria-invalid` on the input and Deploy disabled with the reason. `CodeCard` now syncs the current revision's `hardware`, `memory_mb` and `timeout_seconds` into the form (`resourcesFromRevision` in `runtime-form.ts`) — before, every deploy form started at 512 MB / 900 s — so a revision its profile no longer admits shows up before a deploy (I-130 narrowed). Run rows show the pinned revision's hardware summary. The write gate and the launch re-check stay the enforcement (I-131 closed) |
| K-3 · Docker honours the profile | ✅ | Migration **029** (`029_process_runs_executor_phase`, between 028 and 030 in `MIGRATIONS`; applied by name, so a database already at 033 applies just it) adds `executor_backend`, `executor_handle`, `phase` (CHECK `pending_capacity`/`starting`/`running`, pinned by `tests/contract-fixtures/process-run-phase.json`), `phase_detail`, `submitted_at`, `cancel_requested_at` and `next_attempt_at` to `process_runs`; `cancelled` waits for K-4 (031). `DockerExecutor` sets `NanoCpus` from a process or test run's `cpu`, sends the profile's `backend.docker.device_requests` (`Count` = `gpu_count`) only when `GET /info` reports an `nvidia` runtime (socket proxy `INFO=1`, read-only, I-171), and a GPU run on a host without one, or a run asking for more CPUs than the host has, raises `HardwareUnavailable` → `dead`, naming the profile. Per-profile `capacity` is admitted in the claim: under a per-profile advisory lock, both claim statements count the admitted runs (`running` with `executor_backend` set) and stamp `executor_backend` on the claim, so no more than `capacity` runs are ever admitted on a profile, whatever the workers' clocks. A run on a full profile is not claimed: it stays `queued` as `pending_capacity` with `next_attempt_at = now + 15 s`, no attempt spent, and the tick skips that profile without spending its batch (retried by the minute tick, I-170). Extractor runs on the default `standard` profile are exempt from capacity and from `NanoCpus`; an extractor on any other profile is admitted and capped like a process run (ruling, I-170). Claims set `phase = starting`; finish, the requeues, the stall sweep and the audited re-run clear it. A malformed `backend.docker` block makes the profile file unusable (requeue as infrastructure). The run API returns `phase`/`phase_detail`; run rows show *Waiting for capacity* (tooltip: the profile and its limit) and *Starting*. K-1's deferred numeric type guards now run in both bounds checks, bound by seven new `bounds_cases` |
| K-4 · Submit-then-reconcile + cancel | ✅ | Migration **031** (`031_process_runs_cancelled`, between 030 and 032; applied by name): `cancelled` joins the status CHECK (re-added `NOT VALID`, a strict superset) and `credentials_expire_at` is added; `tests/contract-fixtures/process-run-status.json` binds the status vocabulary, the cancellable set and the cancel channel across both runtimes. The executor ABC is `submit / status / cancel / logs / reap / list_launched` plus an optional `watch()`; `wait` is gone. `run_one` submits and returns (fenced on the claim stamp, `QueuedRun.claimed_at`); `process/reconcile.py` writes every submitted run's verdict exactly once inside `repo.collecting()` (row lock across logs → verdict, reap after commit, `flow_stats` in the same transaction) and is woken by the Docker `/events` run watcher (RESYNC per connect; socket proxy `EVENTS=1`, `PING`/`VERSION` pinned off), `LISTEN process_run_cancel` and the run tick. Docker enforces the timeout on read (a `stac-higher.timeout-seconds` label). Every "no attempt spent" requeue restores the attempt and writes `next_attempt_at`; the stall sweep spares submitted runs; a `lost` run requeues with the backend's reason; a pending run whose credentials would expire is cancelled and resubmitted (dormant on Docker). Credentials last `max_queue_wait + timeout + grace` (mint and deploy gate now agree). Default-profile extractor runs are bounded by `PROCESS_EXTRACT_MAX_RUNNING` (default 4, Helm `processRuns.extractMaxRunning`). A finished run wakes the oldest run waiting for its pool. `POST /api/processes/[id]/runs/[runId]/cancel` (operator+, audited `cancel`) and run-row Cancel / *Cancelling…* / `cancelled` badge; cancelled runs can be re-run (closes I-81; ADR 0016 `dismiss` is implementable) |
| K-5 · Kubernetes executor + `build_executor` | ✅ | `PROCESS_EXECUTOR=kubernetes` (fixture `tests/contract-fixtures/process-executor.json`, read by the pipeline and the hardware-profiles route) selects `process/kubernetes_executor.py` through `process/factory.py`'s `build_executor(settings)`, the one place an executor is built (run path, reconciler, watcher, cancel listener, reaper, scan drain); the claim stamps the executor's backend and skips Docker capacities where Kueue owns admission. Stdlib API client (`process/kube_api.py`: token re-read per request, typed Status errors, chunked watch). One Job `stac-run-{run_id}-{hex6}` per submission plus an owned, immutable env Secret (and a `{job}-pull` Secret for a private user image); Kueue queue/priority labels (scans `triggered`); pod Pod Security `restricted` (uid 10001, read-only root, memory-backed `/tmp`, no token, no service links), requests = limits, the run's timeout on the POD so a timed-out pod keeps its log, `podFailurePolicy` FailJob on a disrupted pod. `status()` maps Job + Kueue Workload + pod onto K-4's phases (quota, preemption, an unschedulable pod ⇒ *Waiting for capacity*; disruption or a deleted Job ⇒ `lost`, no attempt; deadline/OOM/pull failures exit with reasons); `watch()` merges Job and Workload watches (bookmarks, resume, 410 ⇒ resync); cancel lowers a started pod's deadline (kept for logs) or deletes a never-started Job. Network isolation fails closed: no run starts without the runs namespace's `stac-higher-runs-default-deny` NetworkPolicy, pods carry `stac-higher.network-level`, and levels other than `isolated` are refused. Registry mirror map (`PROCESS_K8S_REGISTRY_MIRRORS`, from the chart) for platform images only. RBAC in `infra/kubernetes/`, enforced by the tests' fake API server and proven necessary by `test_kubernetes_rbac.py`. Reaper ceiling counts the longest queue wait; `/health` gains `executor`. Unit-tested against a fake API server only: the first real cluster is K-6's kind leg (I-178), EKS is R-11 |
| K-6 · Kueue manifests + kind CI leg | ✅ | `infra/kueue/`: Kueue v0.20.8 pinned with its manifests' sha256 (`kueue.env`); the controller configuration every cluster installs (`config/production.yaml`: `waitForPodsReady` 10 m, three requeues then deactivation, `batch/job` only, no queue-less Jobs) and a kind variant differing only in that timing; `common/` — WorkloadPriorityClasses `interactive`/`triggered`, LocalQueue `process-runs`, and two ValidatingAdmissionPolicies on the runs namespace (a Job must be shaped as the executor builds it: queue, known priority, the `(run-kind, network-level)` pair tied to the Job name, the run ServiceAccount without a token, `emptyDir` only, its environment only from its own Secret; the pipeline may change a pod only by lowering its deadline; every refusal 422 ⇒ a dead run), each rule mapped to K-5's pure twin by `tests/_admission_rules.py`; `kind/` — flavor `cpu-default` and a 1-CPU ClusterQueue. `infra/kubernetes/runs-default-deny.yaml` (the executor's isolation precondition). `infra/hardware-profiles/kind.json` (one 1-CPU profile). `scripts/check-kueue.sh` (kubeconform against Kueue's own CRDs; `--schemas-only` for the chart). `.github/workflows/kind.yml` (path-filtered + weekly, not required): kind v0.33.0 / Kubernetes 1.34.11, the real runtime image `kind load`ed, the executor suite run as the pipeline ServiceAccount — exact RBAC, TLS, token rotation, PSA, lifecycle, OOM, timeout and cancel (no disruption, log kept), quota wait, preemption through the real Reconciler (no attempt spent), eviction to deactivation, the Kueue webhook denial, every admission rule, NetworkPolicy enforcement then run isolation (no IMDS, API or internet); JUnit gate (no skips), recordings uploaded every run, diagnostics without Secrets on failure (`scripts/kind-up.sh`, `scripts/kind-diagnostics.sh`) |
| K-10 · Kubernetes without Kueue (postgres admission) | ✅ | `PROCESS_K8S_ADMISSION=kueue\|postgres` (default `kueue`, which is unchanged; any other value fails startup), the chart's `processRuns.admission` (a contradicting `pipeline.env` fails the render). In `postgres` mode the claim admits Kubernetes runs as on Docker: each profile's `backend.kubernetes.capacity` under K-3's per-profile lock (`Executor.claim_capacities` replaces the `enforces_local_capacity` flag; the extractor pool is unchanged), so a second run on a full profile reads *Waiting for capacity* and starts when a slot frees. Jobs carry no label or annotation in Kueue's domains, are never suspended, and no Workload is read or watched; image scans carry `PROCESS_K8S_SCAN_PLACEMENT` (the default family's placement, rendered by the chart; refused in kueue mode). Without `waitForPodsReady`, a Job with no started pod 300 s after its creation (no node, or no pod) is `lost` and deleted before its run is requeued without an attempt (`Executor.discard_lost`); a Job suspended by something else is a dead run naming the likely cause. `infra/kubernetes/postgres-admission/`: the admission policies without `[queue-label]`, `[priority-class]`, `[kueue-keys]` and `[suspended]`, plus `[no-kueue-keys]` (a mode mismatch is refused at create, either way) and `[not-suspended]`, and the pipeline's Role without its Kueue grant, both pinned to their Kueue-mode counterparts by static tests; both modes' policies carry `[single-pod]`. The chart renders no `kueue.x-k8s.io` object in this mode, derives each profile's capacity from its family's quota (or a family's explicit `capacity`) and no `queue`, renders a ResourceQuota on the runs namespace equal to the most the claim admits at once (every profile's capacity × its maxima, plus scan and extractor headroom, and a pod count), and its placement policy has no scan-without-placement branch. `.github/workflows/kind.yml` runs the executor suite in both modes (`scripts/kind-up.sh <out-dir> kueue\|postgres`); the postgres leg has no Kueue on the cluster and a pgstac service for the claim → executor → Reconciler capacity test (`tests/test_integration_kind_postgres.py`). No priorities or preemption in this mode (spec §7.5; limits: I-197) |
| K-11 · Runs on existing node pools | ✅ | A `processRuns` family may name a node pool the chart does not own: `processRuns.families.<name>.placement` (`nodeSelector`, at least one label; `tolerations`, `Equal` or `Exists`, any effect, no `tolerationSeconds`) is copied verbatim into every mapped profile's `backend.kubernetes` in place of the derived `stac-higher.io/flavor` label and `stac-higher.io/runs` taint, in both admission modes. The same family block drives the profiles, the ResourceFlavor (kueue mode: `nodeLabels` = the selector; the default family's flavor injects its tolerations so scans land on the pool, any other's carries them as `nodeTaints` and comes first in the ClusterQueue; the render simulates Kueue's flavor assignment and refuses any layout where a flavor other than a family's own could admit its pods, so beside a derived CPU family an explicit one needs postgres admission), the placement policy, `PROCESS_K8S_SCAN_PLACEMENT` (postgres mode) and the ResourceQuota. The render refuses a mix with `dedicatedNodes` / `extraTaints` / `nodePool` (so `cpu-default` cannot take one: add a family, point `defaultFamily` at it, disable `cpu-default`), any such family while the chart renders NodePools, one without `capacity` in postgres mode, a non-default one without a `NoSchedule`/`NoExecute` toleration in kueue mode, and two families with one placement. Scenario `infra/helm/stac-higher/tests/values/existing-pool.yaml` (postgres, no NodePools, a shared pool as the default family; `scripts/check-helm.sh`); render suite `app/src/__tests__/helm/existing-pools.test.ts`. The postgres kind leg carries a second family, `existing-pool`, runs a run of it and refuses its selector without its tolerations. No pipeline source change. Chart README "Two ways to place a family" (limits: I-195, I-198) |
| K-12 · A current Kubernetes version beside the floor | ✅ | The kind workflow's matrix crosses the admission mode with the Kubernetes version (`KIND_KUBERNETES=floor\|current`, four legs, the same modules and `min_tests` per mode, artifacts named by both): the floor, kind v0.33.0's `v1.34.11`, and current, its `v1.37.0` (the newest image it publishes; Kueue v0.20.8's own end-to-end range is 1.34 to 1.37), each digest-pinned with its kubectl in `infra/kind/versions.env`. `scripts/kind-up.sh` takes the version by `KIND_KUBERNETES` (default floor), renders the chart for it and writes the node image to `kind.env`, which `test_the_cluster_runs_the_pinned_node_image` checks against the API server. `scripts/check-helm.sh` lints and renders every scenario for 1.34.0 and 1.37.0 (`rendered/kube-1.37.0/`); helm.yml's kubeconform and `scripts/check-kueue.sh` validate against both versions' schemas. Chart README "Tested range"; what is not run: I-185 |

### Bring-your-own container images + scanning (C queue) 🔄

Spec: `docs/superpowers/specs/2026-09-13-container-images-scanning-design.md`
(approved 2026-09-27), ADR 0021; epic #56.

| Slice | Status | Notes |
|---|---|---|
| C-1 · Contracts, migration 030, write gate | ✅ | `runtime.kind` is `inline_python \| inline_python_on_image \| container`. Kinds 2–3 carry an immutable `image` snapshot `{id, reference, digest}` with `runtime_image: null`; `command` is kind 3 only; `code` is required for kinds 1–2 and refused for kind 3 (Zod `processes/schemas.ts`, Python `process/config.py`). Migration **030** adds `container_images` (the platform-wide registry: metadata only, status machine, verdict, exception columns, drift columns) and `image_scans` (the ADR 0004 ledger), widens the connections protocol CHECK to `registry`, and indexes `process_revisions` by snapshot image id. The revisions route's DB-backed `checkImageGate` (`lib/images/gate.ts`) replaces `CONTAINER_RUNTIME_REFUSAL`: 422 `image_not_approved` / `image_stale` / `image_group_mismatch` / `image_digest_mismatch`, or 503 `image_policy_unavailable`. It refuses everything until C-2's scanner approves something. The pipeline dies any kind 2/3 run naming ADR 0021 (`launch.check_user_image_launchable`, C-2's seam). Both runtimes read the image policy (`infra/image-policy/default.json`, `PROCESS_IMAGE_POLICY_FILE`, packaged into both images through an `imagepolicy` build context) and the Python side has the pure `evaluate()` (KEV → fixed CRITICAL → aged unfixed CRITICAL → fixed HIGH by EPSS). The `registry` connection protocol has a v2 check probe (`connections/registry.py`) and is refused as a data-flow connection. `process_image_flagged` is declared. Fixtures: `image-status`, `image-reference`, `image-policy`, `image-scan-result`, `registry-connection-config`, plus the three-kind `process-runtime` and `alert-kinds`. No executor change, no new screen |
| C-2 · Scanner image, drain, digest-pinned launch | ✅ | `services/image-scanner/` (Syft 1.52.0 + Grype 0.119.0, checksum-verified, DB baked, `boto3` at the runtime image's pin; bake target `image-scanner`, CI matrix, date tag). `pipeline.image_scan_drain` (`jobs/image_scans.py`, `images/drain.py`, `images/scan_launch.py`) runs one scan at a time as a platform run on `scanner-egress` with STS for `scans/{image_id}/{scan_id}/`, believes `result.json` only when it names this scan, evaluates, transitions (approved / rejected / flagged / scan_failed), folds duplicate digests, fails stalled scans. The scanner's `top` selection is policy-first (KEV, fixed CRITICAL, unfixed CRITICAL, fixed HIGH by EPSS, unfixed HIGH, then risk; ≤ 25, emitted by risk descending), which narrows but does not close `evaluate()`'s cap-based gap: a fixed CRITICAL, an unfixed CRITICAL or an unfixed HIGH that falls out of `top` still blocks, unnamed, off the `counts`/`fixed_counts` fallback — but a fixed HIGH blocked on EPSS has no such fallback (an EPSS outside `top` is unknowable, same as a null one) and is the one category that can go unevaluated, and only once 25 or more higher-tier findings already fill `top`. Launch path: `resolve_run_image` re-checks the row at launch (`image_not_approved` / `image_digest_mismatch` / `image_stale` / `image_group_mismatch`; `flagged` launches), `DockerExecutor` pulls by digest (`X-Registry-Auth` from the group credential or `REGISTRY_DOCKERHUB_*`) and forces uid `10001:10001` + a `/tmp` tmpfs, kind 2 gets the runner bootstrap, kind 3 `command` → `Cmd`. Socket proxy `IMAGES=1`. `/health` `image_policy`. The reaper judges scan containers against `image_scans`. No app change, no DDL |
| C-3 · API, `/images` dashboard, deploy-form chooser | ✅ | `/api/images` (list with `status`/`q`/`in_use`, 202 add with typed-reference normalization + `allowed_registries` + credential group/host checks + open-admission reuse, detail with group-scoped `in_use_by`, scan poll that survives the drain's dedup, findings 302), `rescan` (operator; admission retry when no SBOM), `exception` and `revoke` (admin, in-route; the exception reason reaches the audit row via `locals.auditDetail`), `GET /api/processes/image-policy`, `GET /api/internal/images/approved?digest=` (K-6 seam). Audit actions `create`/`rescan`/`exception`/`revoke` on `container_image`. `/images` page + detail sheet (`components/images/`), "Images" in the sidebar, the Add-image dialog (RHF + Zod, live scan status). The deploy card's Runtime chooser (platform image / custom image + your code / container image) with an image picker and a command field; the current revision's kind, image and command sync in; run rows show the pinned digest. Connection delete impact counts images. Overview: flagged/stale images in use on the Processes tile. Exception form, history diffs → C-4 |
| C-4 · Rescans, drift, flagged/stale, exceptions, retention | ✅ | `pipeline.image_rescan_tick` (`15 * * * *`, `images/lifecycle.py`): audited exception expiry (the latest scan re-evaluated against the current policy; pass stays approved, fail or unreadable → flagged; the four `exception_*` columns cleared; one `audit_log` row `exception_expired` by `pipeline`, compare-and-set) and one `rescan` row per approved/flagged image older than `rescan_interval_hours`. The drain stores each rescan's diff against the previous scan (`images/diff.py`, fixture `image-scan-diff.json`) and the pipeline's own tag-drift HEAD (`images/drift.py`, through `resolve_pinned`, the pull credential; the scanner stays credential-free on rescans). `process_image_flagged` has its writer (`images/alerts.py`, `alert-kinds.json` `image_kinds`): one alert per live enabled process whose current revision uses a flagged, revoked, gone or stale image, reconciled every minute; process-anchored alerts now route to the process's group webhooks; process health and the overview read it as degraded. Retention leg in `history_retention` (`images/retention.py`): each image's current SBOM pair and ten newest scans' objects kept, everything else under `scans/` older than 24 h deleted (dedup orphans included), refs of older rows nulled, rows past `HISTORY_RETENTION_DAYS` pruned. `/images`: scan history with diffs, drift and findings links; admin exception form (grant, or replace a live one) and revoke; "expired" keyed on the date. No DDL |
| C-5 · Live gate (lead) | ✅ | Entry points: `python -m pipeline.demo images-seed`, `infra/compose.strict-image-policy.yml`, README "Images loop". Walked live on the current stack: an existing image reused by digest on re-add, the GHCR runtime image rejected on fixed openssl/libssl3 CRITICALs then admin-exceptioned, `goes-geocolor-img` (a kind-2 twin of `goes-geocolor`) redeployed on the approved digest and published a COG, a KEV image rejected, a strict-policy rescan flagging an in-use image end to end (alert, refused deploy, run still launches, restore + auto-resolve), and only digest-pinned pulls reaching the daemon. Admission scans measured 82-109 s / up to 794 MiB peak for images to ~1 GB. #54 |

### Virtual Icechunk cube sink (Z queue) ✅

Spec: `docs/superpowers/specs/2026-10-03-virtual-cube-sink-design.md`
(approved 2026-10-05), ADR 0022; epic #83.

Run it: `docker compose --profile cube up -d` (cube-server on **:8086**), then
`uv run python -m pipeline.demo cube-seed` from `services/pipeline` (the
GOES-19 CMIPC C13 source `goes19-cmipc-c13` and the empty cube collection
`goes19-c13-cube`), then create the sink on `/collections/goes19-c13-cube` →
Settings → **Virtual cube**, and watch it on the collection's **Preview** tab.
The measured end-to-end run is the spec's §12 addendum.

| Slice | Status | Notes |
|---|---|---|
| Z-2 · Contracts, migration 032, sink API | ✅ | `/api/collections/[id]/cube-sink` (GET member+, PUT/PATCH/DELETE operator+ audited as `cube_sink`, group rule = the cube collection's, 422 `cube_collection_not_found` / `source_collection_not_found` / `no_reference_ingest` / `signed_source_unsupported`, 409 `cube_layout_locked`). Migration **032** adds `cube_sinks` and the `cube_appends` ledger. Fixtures `cube-sink-config` (Zod `lib/cubes/schemas.ts`, Python `pipeline/cubes/config.py`) and `cube-append-status`. The catalog BFF reserves item id `_cube` in cube collections (422 `reserved_item_id`) and deletes sinks with their collection. No pipeline job and no UI yet (Z-3, Z-4, Z-8) |
| Z-3 · Queue lock seam, dispatcher matching, `cube_kick` | ✅ | `QueueBackend.enqueue(..., lock=, queueing_lock=) -> Enqueued`; Procrastinate's `AlreadyEnqueued` becomes `Enqueued(coalesced=True)` inside the backend; the in-memory backend coalesces waiting jobs and runs same-lock jobs one at a time. The dispatcher feeds `cube_appends` from **insert** events only (`PgCubeRepo.enabled_sinks_for_source`, cached per claim on success only: a temporary lookup error defers the event; a permanent one is remembered for the rest of the claim (one query per claim): an absent table/schema means no sinks and gets one quiet warning, an undefined column/object or missing privilege skips the cube appends with one error and a per-event count in `pipeline_dispatch_dropped_parts_total`, #220/#252; no datetime → `skipped: no_datetime`) and enqueues one `pipeline.cube_append` per sink under `cube:{id}` before the drain. Recording the ledger rows and waking the sinks is a guarded step (#262): a permanent schema error skips those events' cube appends (one error per claim, counted), any other error defers only the events that fed a cube under the shared retry cap (at the cap they dispatch without it, counted `final_handling`); other events and collections are never held up. `pipeline.cube_kick` (5 min) first requeues a `cube_append` a dead worker left `doing` (`QueueBackend.retry_stalled`, or closes it `failed` when a waiting job covers the sink; one job is requeued at most 3 times — a per-job cap, not crash-loop protection, which Z-4 puts on the ledger rows), then re-enqueues sinks with pending rows older than 2 min. `cube_append` was a stub until Z-4 |
| Z-4 · `cube_append` + pipeline deps | ✅ | `pipeline.cube_append` (default queue, retry 3 × 30 s) claims ≤ 50 pending rows (`attempts` bumped first; > 6 → `failed: crash_loop`), resolves each item's one HDF source href through its reference association (`connections/sources.py::association_for_href`, shared with process staging), HEADs then parses 4 headers at a time off the event loop, and appends them virtually to `assets/{cube}/_cube/` (Icechunk, `num_updates_per_repo_info_file = 100`, one container per source bucket, explicit path-style endpoint after `resolve_pinned`). Duplicate `t` → `appended/duplicate`, late → `skipped`, layout mismatch → `skipped: unsupported_layout`; window trimmed in the same commit; `ConflictError` redone once. The first commit is recorded only while the sink keeps the app version read (#90); an unrecorded repository is provisional and reset to its root snapshot before writing. Deps: icechunk, virtualizarr[hdf], zarr, xarray, obstore, h5py, obspec-utils. Z-5's asset writer plugs into `AppendDeps.after_batch` (after every batch that reached the cube; must be idempotent). A grid or projection change is `skipped: unsupported_layout` (an append would rewrite `x`/`y`). Source errors split in two (`cubes/resolve.py::is_transport_error`): a file-specific error fails or skips only its row (missing → `skipped: source_missing`, layout → `skipped: unsupported_layout`; corrupt header, 403, signed source, a real egress block → `failed` with the error text) and the rest of the batch commits; a transport error (NODD 5xx, throttling, timeouts, refused connections, DNS) stops the batch (no further row is resolved or read) and ends the job before anything is written (`SourceTransportError`, `last_error` set, `AppendReport.in_transit`), without raising, so there is no queue retry: the job retries at the next 5-minute `cube_kick`. Only the oldest row that failed keeps its attempt, so a file that never becomes readable ends `crash_loop` alone after 6 tries (~25–30 min whether reads fail fast or time out after obstore's 3-min retry; wake-ups from new items shorten it), and an outage that clears costs one isolated run, then the batch appends as usual, no gap. While such a row is the oldest pending row, isolation works it alone and newer steps wait, so the cube stops advancing for that row's budget, and several bad keys stall it in sequence (I-145). Any other exception gives the claimed attempts back, so a platform-store outage never becomes `crash_loop` |
| Z-5 · Collection asset writer | ✅ | `pipeline/cubes/collection.py`: after every batch that reached the repository, `cube_append` publishes the cube on its collection — `assets.{asset_key}` (spec §3.3: `application/vnd.zarr+icechunk`, `version` = snapshot id, `stac_higher:virtual_chunk_prefixes`, `stac_higher:cube_sink_id`, exact-ns `stac_higher:time_values`), `extent.temporal`, Datacube `cube:dimensions` (`x`/`y` in projected metres, geostationary PROJJSON via rasterio) and the Datacube v2.2.0 extension; every other key is the user's. One transaction on a plain pool connection: `SELECT … FOR NO KEY UPDATE` under a 10 s `lock_timeout`, then only the sink's **recorded** tip (`cube_sinks.last_snapshot_id`, read under the lock; else `superseded`), merge, `pgstac.update_collection`; a stale cube asset (renamed `asset_key`, deleted sink) is removed; NaT steps are dropped from `time_values`; an unchanged document is not rewritten; no audit row, one `cube collection asset` log line. The hook (`AppendDeps.after_batch` = `production_after_batch(settings)`, shared with Z-6) now runs after the record and **after** the ledger (#128, reversing the original order): once the commit is recorded the rows are `appended` whatever the publish does, and a failed publish is caught, logged and set on `cube_sinks.last_error` (`publish failed: …`) with no release, no raise and so no re-parse loop. The next batch republishes (a later batch or successful publish clears `last_error`), or the hourly maintenance republish does, which raises `publish_failed` when it fails too and clears the append-time error when it succeeds. Shape: `docs/serving.md` |
| Z-6 · `cube_maintain` | ✅ | `pipeline.cube_maintain` (`23 * * * *`) enqueues one `pipeline.cube_maintain_sink` per enabled sink under the sink's `lock` and its own `queueing_lock` `cube-maintain:{id}` (`cube_kick` recovers a stalled one; its age trim makes it the sink's second writer, ADR 0023). `cubes/maintain.py`: prune terminal ledger rows older than 7 days; with a `window` only (ADR 0022), age-trim a stopped source in one recorded commit (only when nothing is pending and the tip is the recorded snapshot), then `expire_snapshots` + `garbage_collect` at `now − CUBE_SNAPSHOT_RETENTION_SECONDS` (1 h), lowered so every snapshot that was the tip within that window survives; republish the recorded tip through Z-5's `after_batch` (a failure is attention `publish_failed`; expiry also spares the snapshot the asset names); then `pipeline.cube_measure_sink`, with no lock, lists the prefix into per-kind object counts and bytes and merges them into the sink's current summary (#115). `last_maintenance` (shape in `monitoring.md`) has `status` `ok` / `attention` (≥ `CUBE_REPO_WARN_BYTES`, 1 GiB, or GC delete failures) / `failed`, and `last_maintained_at` is set on success only. Maintenance never creates a repository and never trims a provisional one (on a windowed sink, GC still collects the snapshots its reset orphaned). An unrecorded maintenance trim is healed on the next run, and an unrecorded tip raises attention `unrecorded_tip` |
| Z-7 · `cube-server` | ✅ | `infra/cube-server/` (`stac_higher_cube_server`, own `uv.lock`, digest-pinned non-root image built from its own context, CI matrix + `Cube server · ruff, pytest` job), compose service `cube-server` on **:8086**. `registry.py` polls enabled sinks every `CUBE_POLL_SECONDS` through migration **033**'s read-only `stac_higher_cube_reader` (five `cube_sinks` columns; compose login from the `cube-db-role` one-shot) and reopens a cube when `main`'s snapshot, variables, prefixes or append dim change; per-sink and DB failures keep what is open; `pending` / `empty` cubes are not served. Silo user `cube-reader` (the `cube-silo-user` one-shot) reads only `assets/*/_cube/*`; sources are anonymous `s3://` prefixes only. xpublish dataset-provider plugin keyed by cube collection id: `/datasets/{cube}/tiles/…` (xpublish-tiles) and `/datasets/{cube}/edr/…` (xpublish-edr) with geostationary scan angles kept in radians for tiles (xpublish-tiles masks quads at the Earth's limb only on that grid) and a metres view for every EDR route (#183), `Cache-Control` immutable on exact-`t` 200 tiles / 60 s otherwise / `no-store` on errors and on `render_errors` tiles, a z0 warm-up tile per (re)open, and a GET-only per-step tolerant `edr/position` (`null` steps + `x-cube-missing-steps`, CORS-exposed). `/health` reports error types only. Design: `serving.md` |
| Z-8a · Sink API readiness | ✅ | `cube-maintenance-summary.json` (style `producer-shapes`: pytest drives the real maintenance producer against it, vitest parses each document through the lenient `cubeMaintenanceSchema`), so `ApiCubeSink.last_maintenance` is a typed `CubeMaintenance`; the ledger vocabulary matches what the pipeline writes (`duplicate` on `appended` rows, `failed` = `crash_loop` or free text); `cubeSinkHealth` (`disabled > error > attention > stale > waiting > ok`) and `referenceSourceRefusal` in `app/src/lib/cubes/status.ts`; `GET /api/associations/reference-sources` (source picker, one row per source collection with the refusal PUT would give, `canManageCollection` group rule); `recent` ledger rows ordered by activity; PATCH `{enabled}` optimistic on the row version (409 `cube_sink_conflict`); 422 `unsupported_source_protocol` for a non-s3 reference source |
| Z-8 · Cube Preview + EDR chart | ✅ | `CollectionPreviewTab` takes a cube branch first for a collection with an `application/vnd.zarr+icechunk` asset (`CubePreview`, `lib/serving/cube-{frames,edr,retry}.ts`): frames from the asset's exact `stac_higher:time_values` (newest 24, a "full window" toggle), tiles from cube-server (`CUBE_SERVER_URL` through the runtime config, `cubeTileUrlTemplate`) through the shared `RasterFrameStack`/`TimeSlider`, preload progress, a 422 retry by remounting the frame, and a map click → EDR position CSV → `TimeSeriesChart` (plain SVG in `packages/shared`, nulls as gaps, `x-cube-missing-steps` reported). The Preview tab is advertised for a cube regardless of `serving_enabled` (the sink's `enabled` is the switch). The variable is the first `data` entry of the collection's `cube:variables` (#170), else `CMI`; style `raster/Greys` over 190–310 K, and only a `t`-selector 422 is retried. Frames mount after the map's `load` (StacMap fits `initialBounds` at construction, #176), and the window warms two frames at a time through hidden sources so first-pass playback is smooth (#182). Sink card: Z-8b (#168) |
| Z-8b · Sink card | ✅ | The Settings tab's **Virtual cube** card (`components/collections/CubeSinkCard.tsx` + `CubeSinkStatus.tsx`; hooks in `lib/cubes/queries.ts`, form model in `lib/cubes/form.ts` validated through `cubeSinkPutSchema`). Operator+: source picker from `GET /api/associations/reference-sources` (refused sources disabled with the reason), variables, window, enable switch (PATCH); anyone else sees the status block only. Status: the `cubeSinkHealth` badge and reasons, ledger counts, last error, last snapshot, last maintenance (publish outcome, bytes deleted, size vs warning) and recent ledger rows. A GET 404 is "no sink yet". `enabled` is always sent on PUT; source and layout fields lock once `last_snapshot_id` is set; every write is refused (controls disabled, reason shown) while it is null and ledger rows are pending; a 409 `cube_layout_locked` / `cube_sink_conflict` shows a reload prompt and re-seeds the form |
| Z-9 · Live gate | ✅ | End to end on the Docker stack, 2026-11-10: NODD GOES-19 CMIPC C13 → reference ingest (`cube-seed`: include `**/*M6C13*`, extractor `goes-abi-metadata-cmipc`, one file per 60 s poll, so arrival is in order and nothing is skipped `late`) → sink from the Settings card (72 steps) → appends of ~2 s per step, the window held at 72 with GC deleting expired snapshots, 2.3 MB of repository for 72 steps (no source bytes) → cube-server tiles (0.83 s cold z4, immutable) and EDR → the animated Preview and the time-series chart. Only items catalogued after the sink exists are appended (no backfill). Fixes the gate found: #172, #176, #180, #182, #184. Not exercised live: the crash-recovery timing and isolated take (#127), the publish-failure path (#128), the direct-read EDR comparison, the 7-hour soak and the NODD-outage timing. Measurements: spec §12 addendum |

## Pipeline graph views (P queue, 2026-09-04) ✅

Design spec approved 2026-09-04
(`docs/superpowers/specs/2026-09-04-pipeline-graph-views-design.md`), from the
lead's feedback against the standing GOES demo: the extractor was invisible,
two pipelines with the same column shape were indistinguishable, and "Not
wired" listed ghosts. A rendering change over data the platform already
serves — no new endpoint, no new dependency (`elkjs`, `dagre` and React Flow
were offered and declined).

| Slice | Status | Notes |
|---|---|---|
| P-1 · Ghost nodes | ✅ | `loadGraph`'s collection union joins `processes` and requires `deleted_at IS NULL` on the `process_sources` and `process_outputs` branches, matching `loadGraphEdges` — so the node set and the edge set can no longer disagree about what a live process is, and a soft-deleted process stops leaving degree-0 orphans. Test: `app/src/__tests__/graph-storage.test.ts`. Closes I-104 |
| P-2 · Lineage + layout | ✅ | `packages/shared/src/lib/graph/` — `lineage(graph, id)` (transitive closure both ways over the INDUCED edges; `extractor` followed upstream only, so two collections sharing an extractor stay separate) and `layeredLayout(graph, opts)` (longest-path ranks, an extractor ranked one column left of the product it points into, barycenter ordering in two sweeps, orthogonal paths with a fixed elbow). Total over a cycle — the M5-D gate only refuses the cycles it can see — with the back edge dropped from ranking and still drawn. Determinism is a tested property. `FIXTURE_GRAPH` = the GOES loop + a chained demo pipeline. 27 unit tests, no React |
| P-3 · Pipelines view | ✅ | `PipelineDag` (shared): SVG `<path>` per edge under absolutely-positioned `NodeChip`-style HTML nodes — text in SVG would mean hand-rolled truncation and no links or keyboard focus. `/graph` gains the **Pipelines \| Graph** switch (`?view=`, default Pipelines per spec §9.1) and a searchable one-row-per-product list, each row the product's WHOLE chain with the extractor badged and drawn into its product; rows cap downstream at 8 with "+k more" (`capLineage`, spec §8). `LineagePanel` swaps its two one-hop lists for the same row, keeping the 30-day strips beneath — one component, two surfaces. Storybook: `PipelineDag.stories.tsx`. e2e in `processes.spec.ts` |
| P-4 · Graph view | ✅ | The Graph tab is the same `PipelineDag` over the whole group-scoped graph, replacing M5-F's five columns. Clicking a node fades everything outside `lineage(node)` and offers an Open link; clicking the background clears. Degree-0 nodes stay out of the SVG and keep their "Not wired" row (spec §9.4) — a chip attached to nothing reads as a layout bug. Rendering the real platform exposed a layout defect fixed here: the barycenter passes batched their position update to the end of a sweep, so the backward pass ordered a rank against the forward pass's stale positions and crossed two independent chains' first hop for no reason (regression test in `graph-layout.test.ts`) |

## NOAA-scale readiness (M3 queue, 2026-09-01) 🔄

Spec: `docs/superpowers/specs/2026-09-01-m3-noaa-scale-design.md`; evidence
`2026-08-31-m3-scoping-notes.md`; remaining slices M3-D…M3-I are GitHub issues under epic #1 (`queue: scale readiness (M3)`).

| Feature | Status | Notes |
|---|---|---|
| M3-A · pgstac write path | ✅ | The writer's own pooled connections carry `pgstac.use_queue` as a SESSION GUC (`pipeline/db/pgstac_session.py`, `stac/pgstac_writer.py` — pypgstac's `PgstacDB(pool=…, use_queue=True)` seam; nothing in deployment config), so every item write queues its partition's statistics refresh instead of scanning the partition inline (measured 2–3.5 → ~22 items/s, S-A §1). `pgstac.update_collection_extent` is the OPPOSITE pairing, carried instead on the DRAINER's connection (`stac/query_queue.py`'s `DRAIN_CONNECTION_SQL`: `update_collection_extent` ON, `use_queue` explicitly FALSE) — `update_partition_stats`'s nested extent refresh runs in whichever session drains the queue, not the one that writes, so collection extents are maintained for the first time since Phase 4. `pipeline.pgstac_queue_drain` (`stac/query_queue.py`, `jobs/pgstac_drain.py`) drains the queue every minute locally (`PGSTAC_QUEUE_DRAINER=pipeline`) or only samples it where pg_cron does (`database`); depth + oldest age are gauges on `/metrics`, a stale queue is a WARNING, `query_queue_history` is pruned. Loadgen samples the queue and the partition count. ADR 0020 records the two pairings as an invariant. Live numbers: `TODO.md` follow-ups. |
| M3-B · connection pool | ✅ | Repo database access runs on a process-wide `psycopg_pool.AsyncConnectionPool` (`pipeline/db/pool.py`, M3-B, 2026-09-14): lazily opened on first use (`open(wait=True)` bounded by a 10 s warm-up timeout so the min-size fill cannot race the first checkout), keyed by DSN, sized by `DB_POOL_MIN`/`DB_POOL_MAX` (2/18 — at least `WORKER_CONCURRENCY + 6`), its `configure` hook carrying the pgstac session GUCs (ADR 0020). Twelve repos + two one-offs check out of it; Procrastinate's connector, the LISTEN connection, `setup()`/`check_connection()` and the pgstac queue drainer stay direct by design. `main.run()` closes both pools before the queue with each close isolated; pool stats are on `GET :8083/health` under `db_pool`, keyed `host:port/dbname` (no credentials). Measured: 19.5 → 0.10 new backend sessions per item, `ingest_itemize` 32 → 9 ms (README "Connection pooling"). |
| M3-C · bounded-memory byte path | ✅ | EXTRACT opens rasters in place (`/vsis3` `RasterLocation`, `ingest/raster_io.py`); copy-mode FETCH server-side-copies when the platform can read the source, else streams a bounded multipart upload (`ingest/transfer.py`); the envelope is `GDAL_CACHEMAX` + `FETCH_CHUNK_BYTES × FETCH_TRANSFER_CONCURRENCY` per job (README "Memory envelope"). Closes I-19/I-26 for object stores; I-83 remains. Measured: `TODO.md` follow-ups. |
| M3-F · GC at rate | ✅ (code; live measurement pending) | `asset_collect` (the only byte-deletion path) is a batched drain: `collect_tick` (`gc/sweep.py`) claims up to `GC_COLLECT_MARKS` due marks, lists their prefixes with `GC_COLLECT_LIST_CONCURRENCY` threads, runs the #223 catalog guard as ONE `existing_items` query, and deletes through `plan_delete_batches` — `DeleteObjects` batches of ≤1000 keys that never span two collections, every key re-checked against `storage.keys.key_within_collection`, unscoped marks refused before any listing; outcomes are written in two bulk statements and failures (listing, per-key `Errors`, a raising call) keep exactly the affected marks open. `jobs/gc.py::drain_collect_rounds` repeats rounds until one is short, resolves nothing, or `GC_COLLECT_TICK_BUDGET_SECONDS` is spent. `asset_gc_backlog` alert (monitor-owned, collection-anchored, auto-resolving; `GC_BACKLOG_ALERT_MARKS`/`_SECONDS`), metrics `pipeline_asset_gc_{objects_deleted,marks_collected}_total` and `pipeline_asset_gc_due_marks`. ADR 0011 ordering and grace unchanged. Residuals: ISSUES I-59. |
| M3-G · Queue-table retention | ✅ (code; live measurement pending) | Procrastinate's own tables are bounded. Both workers run with `delete_jobs=QUEUE_DELETE_JOBS` (`successful` by default: a succeeded job and its events go at finish; failed jobs are never deleted at finish). `jobs/queue_retention.py` (`pipeline.queue_retention`, hourly at :41) calls `delete_old_jobs` for succeeded / cancelled / aborted rows older than `QUEUE_RETENTION_HOURS` (24) and for failed rows older than `QUEUE_FAILED_RETENTION_HOURS` (720; `0` keeps failures forever), then sets `pipeline_queue_jobs_rows{status}` and counts `pipeline_queue_jobs_pruned_total{status}`. `QueueBackend` gains `delete_old_jobs` / `count_jobs_by_status` (no-ops off Postgres). The queue schema stays Procrastinate's (ADR 0001): DML only. |
| M3-D · concurrency | ✅ (2026-09-21) | Worker concurrency 12 across a `default` (8) and a `bytes` (4: FETCH/ITEMIZE/deliver) queue — two Procrastinate workers in one process, one stop handler for both (`queue/procrastinate_backend.py`); the FETCH claim is a compare-and-set (`IngestRepo.transition_ledger`); ITEMIZE's `flow_stats` writes are batched per `FLOW_STATS_FLUSH_SECONDS` (`flow/batcher.py`); the blocking-call executor is sized to the slots; `pipeline_jobs_in_flight{job}`. README "Concurrency (M3-D)" has the queue table, the honest memory envelope (delivery still buffers whole objects — I-134 / M3-K), the 40-connection budget and the shared-state audit. Measured 2026-09-21 (README "Concurrency (M3-D)" → "Measured"): 84.8 items/s at saturation, RSS flat 131–143 MiB, bytes queue at its 4 slots, no double FETCH; the deadlock that run exposed is I-135 (#43). |
| #252 · Given-up catalog changes are stored, alerted on and replayable | ✅ (code; live check pending) | A change the dispatcher gives up on is written to `stac_higher.dispatch_dead_letters` (migration 036) before it leaves the outbox (`dispatcher/loop.py`; an upsert on `event_id`; a failed write keeps a wholly given-up change in the outbox, while a partial give-up still dispatches its other parts and logs the unrecorded loss; an event that later completes closes its own open row as `dispatched`). Reasons: `bad_data` (now including `TypeError` / `AttributeError` / `KeyError` / `IndexError` from an odd item, stored at once), `retry_cap`, `schema_error` (a skipped cube append). `parts` records what is still owed, so a replay does not resend what already went out. The retry budget is `DISPATCH_GIVE_UP_SECONDS` (default 3600) of backed-off cool-offs (15 s doubling to 5 min) instead of 5 fixed retries; the I-38 visibility race keeps its short bound and is not stored. Replay: `POST /api/collections/[id]/dispatch-dead-letters/replay` flags rows, and `pipeline.dispatch_poll` runs them back through `dispatch_once` via `dispatcher/replay.py` (`ReplayDispatchRepo`); `.../dismiss` closes rows that will never succeed; `GET` lists them. Alert `dispatch_dead` (monitor-owned, collection-anchored) while a collection has open rows. Contract fixture `dispatch-dead-letters.json`. No UI panel yet (I-208). Runbook: `docs/monitoring.md` "Given-up catalog changes". |
| #224 · job timeouts | ✅ | Every queue registration states `timeout_seconds` (required; `queue/timeouts.py` wraps the handler in both backends, inside the metrics wrapper): an attempt past it is cancelled and fails with `JobTimedOut`, retried per its `RetrySpec`, counted as `pipeline_job_runs_total{outcome="timeout"}`. `JOB_TIMEOUT_SECONDS` (600) for most jobs, `TRANSFER_JOB_TIMEOUT_SECONDS` (1500) for FETCH/ITEMIZE/deliver and both finalize jobs, `PROCESS_JOB_TIMEOUT_SECONDS` (3000) for the run tick and immediate run; start-up refuses any that is not 120 s below the stall sweep re-driving the same rows (`check_job_timeouts`). Only `image_scan_drain` is exempt (I-124). The SFTP adapter sends keep-alives (15 s × 4) and bounds each metadata call to 60 s. A timed-out transfer comes back through its stall sweep, not the queue retry: I-202 |
| #329 · stuck-worker health check | ✅ (code; live checks pending) | `/health` is 503 when the every-minute heartbeat has not ticked for `HEALTH_HEARTBEAT_STALE_SECONDS` (300; also the start-up grace) or when a queue is stuck: every slot busy and none turned over within the queue's longest job timeout + `HEALTH_SLOT_GRACE_SECONDS` (300), so `bytes` 1800 s and `default` 3300 s by default. Both are reported under `liveness`. Slots are tracked in process (`queue/slots.py`: both backends hold a slot around every handler; no query). New `GET /livez` fails only for what a restart fixes: a stuck queue always, a stale heartbeat only while the queue database is reachable (its check is bounded to 3 s), so a database outage never restarts the pod. A stale heartbeat does not count while every `default` slot is busy (`waiting_for_slot`): the tick runs on that queue, and a full queue of long jobs is covered by the stuck-queue rule. The chart's liveness probe is `httpGet /livez` (20 s × 3 failures); readiness and the compose healthcheck stay on `/health`. One replica assumed (`health.py` docstring). Reference: `services/pipeline/README.md` "Health endpoint" |
| #226 · record-table indexes | ✅ (code; seeded `EXPLAIN` and throughput re-run pending) | The statements that run every minute on `ingest_files` and `delivery_log` read the rows in flight, not the history. Migration `037_record_table_status_indexes`: five partial indexes (`ingest_files_stalled_idx`, `ingest_files_link_status_idx`, `delivery_log_stalled_idx`, `delivery_log_outstanding_idx`, `delivery_log_dead_idx`), each on the statuses its queries ask for. GROUP's read of settled files and the monitor's two failed-file reads start from the status and drop superseded versions (`LATEST_VERSION_SQL`, the predicate the app's failed-files list already used) instead of `DISTINCT ON` over history. DISCOVER reads the ledger once per 1,000 listed files (`IngestRepo.get_latest_ledger_many`). The measured statements are constants in `ingest/repo.py`, `delivery/repo.py`, `flow/repo.py`; `python -m pipeline.loadgen.index_probe` seeds a scratch database and checks each plan (loadgen README "Record-table index probe"); `tests/test_integration_record_tables.py` (DB-gated) checks each statement can still use its index. Applying 037 to a large table: `backend.md`. What still grows with history: I-209 |
| #227 · crash recovery for every job | ✅ | `pipeline.stalled_job_recovery` (every minute, `jobs/stalled_jobs.py`) hands every task's `doing` jobs on a dead worker (heartbeat silent 300 s, or worker row gone) back to the queue through `retry_stalled(None)`: at most 3 recoveries per job on the one `attempts` budget that `RetrySpec` retries and timeouts also spend, a job a waiting `queueing_lock` covers is closed `failed`. Recovers work that lives only in a job's arguments (a process trigger's item batch). `tests/test_every_status_has_an_exit.py` parses every status CHECK from the app's migrations and fails until each status is terminal, has a periodic exit whose code selects it, or a waiver naming an issue (today: #325). Limitation: I-210 |

## Phase 8 — In progress 🔄

Cloud deployment, scale gate & visualization. See
[`../ROADMAP.md`](../ROADMAP.md).

**Planned (2026-09-02, ADR 0019 proposed):** process compute moves to
**Kubernetes Jobs + Kueue** (Fargate has no GPU) with operator-chosen
**hardware profiles** in the UI and a submit-then-reconcile executor. The
local-buildable half (K-1…K-7: profile contract, UI picker, Docker parity,
async executor + cancel, `KubernetesExecutor`, Kueue manifests + kind CI,
CUDA image) is the K queue — GitHub epic #2 (`queue: k8s compute (K)`); the EKS deployment (K-8) and the
gate (K-9) are Phase 8. Spec:
`docs/superpowers/specs/2026-09-02-process-compute-k8s-kueue-design.md`.

### Deployment artifacts (R queue)

| Feature | Status | Notes |
|---|---|---|
| R-12 · Several releases per cluster | ✅ | `infra/helm/stac-higher/` (README "Several releases in one cluster"): every name the runs plane puts outside the release namespace derives from that namespace (`<namespace>-runs`: the runs namespace and NodeClass by default, the four admission policies and bindings, NodePools, and in kueue mode the ClusterQueue, WorkloadPriorityClasses, ResourceFlavors and a derived family's `stac-higher.io/flavor` value); the release in namespace `stac-higher` keeps its names and renders byte-identical; the render refuses a release namespace or family name that could collide and any derived name past 63 characters; render tests prove that three releases (two of them named `stac-higher`) share no object in either admission mode and that a second release equals `infra/kubernetes/` and `infra/kueue/common/` once its names are mapped back. Pipeline: `PROCESS_K8S_PRIORITY_CLASSES` (kueue mode; the chart sets it outside namespace `stac-higher`) and `PROCESS_K8S_DEFAULT_DENY_POLICY`, both defaulting to the legacy names. `scripts/kueue-narrow-webhooks.py --namespace` repeats, once per kueue-mode release (one Kueue per cluster). Limits: I-190 |
| R-8 · Chart: process-runs plane | ✅ | `infra/helm/stac-higher/` (README "Process runs"): the runs namespace (Pod Security `restricted`), run ServiceAccount, the pipeline's Role/RoleBinding and the executor's default-deny, drift-tested against `infra/kubernetes/`; egress-only allow policies for `isolated` runs (DNS, the S3 prefix list) and scans (plus 443 outside link-local, RFC 1918 and CGNAT); K-6's LocalQueue, priority classes and three admission policies carried byte for byte from `infra/kueue/common/`, plus a chart-only placement policy binding a Job's node selector, tolerations and runtime class to the profile set (applied on the kind leg); ResourceFlavors, ClusterQueue, EKS Auto Mode NodeClass (`podPidsLimit`, `DefaultDeny`) and NodePools (limits = quota + headroom) and every profile's `backend.kubernetes` derived from one `processRuns.families` block; kind-equivalent values reproduce `infra/kueue/kind/`; the `process-k8s-cluster.json` contract fixture pins names, labels and the mirror rewrite on both sides. Limits: I-189…I-196 |
| R-10 · Demo seed in-cluster Job | ✅ | `python -m pipeline.demo --in-cluster`: endpoints from the Job's environment, the platform bucket through the pipeline's own client (default credential chain), no image build or check, `goes-seed --deliver` seals the Terraform demo-destination key, teardowns refused (ADR 0011); compose mode unchanged (`services/pipeline/src/pipeline/demo/README.md` "In-cluster mode"). Chart `demoSeed` (off by default): one plain Job named by a hash of its pod (chart-version labels excluded, so a chart-only release does not re-seed), `backoffLimit: 0` with `--wait-ready` absorbing start-up, one container per seed in a fixed order, the app policy admitting the seed pod when `images-seed` needs it, destination key via ExternalSecret or an existing Secret (chart README "Demo seed"). Limits: I-169 |
| R-9 · Chart release | ✅ | `containers.yml` publishes in order: `version` checks the tag (SemVer 2.0, shared with `release-manifest.mjs`), the images, then `chart` packages it via `scripts/package-chart.sh` (subcharts from `Chart.lock`, `version` = `appVersion` = tag without `v`, the archive rendered on its own), `chart-push` (v* tags only, after every image) pushes to `oci://ghcr.io/<owner>/charts/stac-higher`, and `release-manifest` records `chart.digest`. Non-tag runs upload a `0.0.0-dryrun.<run>` chart archive. Consuming a release from GitHub Actions or GitLab CI, the lead's release steps and half-failure cleanup: `docs/releases.md` |
| R-7 · Chart: catalog plane + cube-server | ✅ | `infra/helm/stac-higher/` (README "Catalog plane and cube-server"): eoapi-k8s fit-checked and not adopted (own templates; evidence in `docs/superpowers/plans/2026-11-24-r7-chart-catalog-plane.md`). stac-fastapi (`stac_api`) behind the derived auth-proxy in ADR 0015 enforced mode (`stac_proxy_policy`, BFF secret from a Secret, roles claim derived from `auth.claimsMapping`), titiler (amd64, `stac_reader`, its own ServiceAccount) and tipg (`stac_reader`), cube-server (`cube_server`, its own ServiceAccount); runtime ExternalSecrets per role (never hook copies), credential-free DSNs, digest-pinned third-party images through the same mirror, one Ingress per public host, NetworkPolicies (stac-api reachable only from the proxy); the app's BFF writes go to the in-cluster proxy |
| R-6 · Helm chart skeleton | ✅ | `infra/helm/stac-higher/` (README): app (Deployment/Service/HPA/Ingress, `/api/internal` blocked), pipeline (1 replica, Recreate, `PROCESS_EXECUTOR=kubernetes`), db-bootstrap → pgstac-migrate → app-migrate hook Jobs (Helm + Argo CD) creating the §7.2 roles, eks-cpu hardware profiles + image policy ConfigMap into both Deployments, ExternalSecrets or existing Secrets (never literal), stac-higher NetworkPolicies; render tests (vitest over `helm template`), pytest for the role SQL, `helm.yml` (lint on Helm 3 and 4, kubeconform, trivy) |
| R-3 · release artifacts | ✅ | Derived `auth-proxy` image published with `AUTH_BEARER_AUDIENCE_CLAIM` support; provenance + SBOM on `v*` images; `release-manifest.json` (image digests, chart and module refs) on each release and as a dry-run artifact on every Containers run. `docs/releases.md` |
| R-2 · Pipeline + cube-server: S3 credential chain, RDS TLS, credential cap at mint | ✅ | Blank `STAGING_S3_*` / `CUBE_S3_*` keys mean the default chain for boto3, STS, GDAL (via botocore) and Icechunk; keys come as a pair; compose is unchanged. A signed connection without keys is refused. `PROCESS_MAX_CREDENTIAL_SECONDS` refuses at mint (`credential_budget_exceeded`, dead run, scans too, fixture `process-credential-budget.json`). TLS is libpq's `PGSSLMODE`/`PGSSLROOTCERT` (no code). Library findings: `backend.md` "Deployment: S3 credentials and database TLS (R-2)". |
| **R-1 · app runtime config** | ✅ | Browser URLs injected at runtime (`app/src/lib/runtime-config/`, `window.__STAC_HIGHER_CONFIG__`, resolved in `middleware.ts` so a bad value is a 500 on page routes, API untouched — #194; `BUILTIN_CATALOG_PUBLIC_URL`/`TITILER_URL`/`TIPG_URL`/`CUBE_SERVER_URL`, `PUBLIC_*` fallbacks); S3 default credential chain; `PGSSLROOTCERT` TLS; `PROCESS_MAX_CREDENTIAL_SECONDS` deploy refusal (422 `credential_budget_exceeded`, fixture `process-credential-budget.json`); `AUTH_BEARER_AUDIENCE_CLAIM`; `node app/dist/server/migrate.mjs`. |
| R-5 · Terraform environment modules + helm_values | ✅ | database (RDS PostgreSQL 17, pgstac parameter group from eoapi-cdk, rds.force_ssl, managed master secret), identity (app/pipeline/titiler/cube-server roles + process-run role; Pod Identity or IRSA), optional cognito and demo-destination, and the stac-higher composition with the helm_values / helm_values_yaml contract (infra/terraform/README.md); example infra/examples/aws-eks/ calls the composition |
| R-4 · Terraform base modules | ✅ | kms, storage, secrets, registry under `infra/terraform/modules/` (entry: `infra/terraform/README.md`); placeholder root `infra/examples/aws-eks/`; CI workflow `.github/workflows/infra.yml` (fmt, partition check, tflint, validate + mock-provider tests on OpenTofu and Terraform at 1.10 and current, trivy) |
