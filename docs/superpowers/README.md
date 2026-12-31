# Design specs and implementation plans

Dated documents, newest last. A **spec** is the approved design for an area or
queue (each queue's GitHub `epic` issue cites its spec); a **plan** is the
step-by-step implementation plan for one slice or issue. Treat both as
records of what was decided and planned, not of what the
code does today (for that, see [`../FEATURES.md`](../FEATURES.md) and the
reference docs). Short codes such as `K-5` are explained in
[`../GLOSSARY.md`](../GLOSSARY.md).

This index carries no status, by the repo's link rule: whether a slice shipped
is on its issue, its milestone and the epic's sub-issue bar. "Tracking" is the
issue or epic that holds that status.

## Specs (`specs/`)

| File | What it is | Tracking |
|---|---|---|
| [`2026-07-13-ai-workflow-restructure-design.md`](specs/2026-07-13-ai-workflow-restructure-design.md) | AI Workflow Restructure — Design | none (predates the GitHub queues) |
| [`2026-07-17-phase4-b4-extract-itemize-design.md`](specs/2026-07-17-phase4-b4-extract-itemize-design.md) | Phase 4 · Slice B4 — EXTRACT + ITEMIZE | none (predates the GitHub queues) |
| [`2026-07-20-phase4-slice-c-reference-mode-design.md`](specs/2026-07-20-phase4-slice-c-reference-mode-design.md) | Phase 4 Slice C — `storage_mode: reference` | none (predates the GitHub queues) |
| [`2026-07-21-phase5-delivery-design.md`](specs/2026-07-21-phase5-delivery-design.md) | Phase 5 — Delivery Pipeline | none (predates the GitHub queues) |
| [`2026-07-21-phase5-slice-bi-delivery-workers-design.md`](specs/2026-07-21-phase5-slice-bi-delivery-workers-design.md) | Phase 5 Slice B-i — Delivery worker (thin vertical slice) | none (predates the GitHub queues) |
| [`2026-07-22-phase5-slice-bii-payloads-policies-design.md`](specs/2026-07-22-phase5-slice-bii-payloads-policies-design.md) | Phase 5 Slice B-ii — delivery payloads, update/overwrite policy, reference source, S3→S3 copy | none (predates the GitHub queues) |
| [`2026-08-18-m2-operable-platform-design.md`](specs/2026-08-18-m2-operable-platform-design.md) | M2 — Operable platform (Phase 6) | none (predates the GitHub queues) |
| [`2026-08-29-phase7-push-ingest-design.md`](specs/2026-08-29-phase7-push-ingest-design.md) | Phase 7 — Direct interaction (push ingest) | none (predates the GitHub queues) |
| [`2026-08-29-phase9-processes-design.md`](specs/2026-08-29-phase9-processes-design.md) | Phase 9 — Processes (M5) design | none (predates the GitHub queues) |
| [`2026-08-29-phase9-scoping-notes.md`](specs/2026-08-29-phase9-scoping-notes.md) | Phase 9 scoping notes (P9-B…P9-E, 2026-08-29) | none (inputs to the Phase 9 spec) |
| [`2026-08-31-m3-scoping-notes.md`](specs/2026-08-31-m3-scoping-notes.md) | M3 scoping notes (seeded 2026-08-31) | epic #1 (inputs to the M3 spec) |
| [`2026-08-31-ui-remodel-design.md`](specs/2026-08-31-ui-remodel-design.md) | UI Remodel — product-centric shell, NOAA theme | none (UI remodel, ADR 0017) |
| [`2026-09-01-goes-geocolor-loop-design.md`](specs/2026-09-01-goes-geocolor-loop-design.md) | GOES GeoColor loop — process inputs, extractors, tiling | milestone "GOES GeoColor demo (G)" |
| [`2026-09-01-m3-noaa-scale-design.md`](specs/2026-09-01-m3-noaa-scale-design.md) | M3 — NOAA-scale readiness | epic #1 |
| [`2026-09-02-ingest-window-and-retention-cap-design.md`](specs/2026-09-02-ingest-window-and-retention-cap-design.md) | Ingest date window + retention cap | milestone "ingest window (W)" |
| [`2026-09-02-process-compute-k8s-kueue-design.md`](specs/2026-09-02-process-compute-k8s-kueue-design.md) | Process compute — Kubernetes Jobs + Kueue, hardware profiles | epic #2 |
| [`2026-09-04-map-page-design.md`](specs/2026-09-04-map-page-design.md) | Map page — the catalog's products as map layers | milestone "map page (V)" |
| [`2026-09-04-pipeline-graph-views-design.md`](specs/2026-09-04-pipeline-graph-views-design.md) | Pipeline graph — per-product lineage lines + a full graph view | milestone "pipeline graph (P)" |
| [`2026-09-04-stactools-extractor-library-design.md`](specs/2026-09-04-stactools-extractor-library-design.md) | Built-in extractor library — stactools packages as one-click extractors | epic #3 |
| [`2026-09-13-container-images-scanning-design.md`](specs/2026-09-13-container-images-scanning-design.md) | Bring-your-own container images + image scanning | epic #56 |
| [`2026-10-03-virtual-cube-sink-design.md`](specs/2026-10-03-virtual-cube-sink-design.md) | Virtual cube sink | epic #83 |
| [`2026-11-02-deployment-artifacts-design.md`](specs/2026-11-02-deployment-artifacts-design.md) | Deployment artifacts (Phase 8, part 1) | epic #136 |
| [`2026-12-18-run-inputs-design.md`](specs/2026-12-18-run-inputs-design.md) | Declared run inputs: history, reference layers, windows, joins (draft) | #347 |

## Plans (`plans/`)

| File | What it is | Tracking |
|---|---|---|
| [`2026-07-17-phase4-b4-extract-itemize.md`](plans/2026-07-17-phase4-b4-extract-itemize.md) | Phase 4 · Slice B4 — EXTRACT + ITEMIZE | none (predates the GitHub queues) |
| [`2026-07-20-phase4-slice-c-reference-mode.md`](plans/2026-07-20-phase4-slice-c-reference-mode.md) | Phase 4 Slice C — `storage_mode: reference` | none (predates the GitHub queues) |
| [`2026-07-21-phase5-slice-a-outbox-dispatcher.md`](plans/2026-07-21-phase5-slice-a-outbox-dispatcher.md) | Phase 5 Slice A — Event Outbox + Dispatcher Skeleton | none (predates the GitHub queues) |
| [`2026-07-21-phase5-slice-bi-delivery-worker.md`](plans/2026-07-21-phase5-slice-bi-delivery-worker.md) | Phase 5 Slice B-i — Delivery Worker | none (predates the GitHub queues) |
| [`2026-07-22-phase5-slice-bii-payloads-policies.md`](plans/2026-07-22-phase5-slice-bii-payloads-policies.md) | Phase 5 Slice B-ii Implementation Plan — delivery payloads, on_update/overwrite, reference source, S3→S3 copy | none (predates the GitHub queues) |
| [`2026-09-01-goes-g1-anonymous-s3.md`](plans/2026-09-01-goes-g1-anonymous-s3.md) | G-1 · Anonymous S3 Connections | milestone "GOES GeoColor demo (G)" |
| [`2026-09-01-goes-g2-process-inputs.md`](plans/2026-09-01-goes-g2-process-inputs.md) | G-2 · Process Inputs + Network Profile | milestone "GOES GeoColor demo (G)" |
| [`2026-09-01-goes-g4-titiler-hrefmap.md`](plans/2026-09-01-goes-g4-titiler-hrefmap.md) | G-4 · Tile Server Href Mapping | milestone "GOES GeoColor demo (G)" |
| [`2026-09-02-goes-g3-latency.md`](plans/2026-09-02-goes-g3-latency.md) | G-3 · Latency Posture | milestone "GOES GeoColor demo (G)" |
| [`2026-09-02-goes-g5-raster-preview.md`](plans/2026-09-02-goes-g5-raster-preview.md) | G-5 · Raster Preview Layer | milestone "GOES GeoColor demo (G)" |
| [`2026-09-02-goes-g6-extractors.md`](plans/2026-09-02-goes-g6-extractors.md) | G-6 · Extractors | milestone "GOES GeoColor demo (G)" |
| [`2026-09-02-goes-g7-worked-example.md`](plans/2026-09-02-goes-g7-worked-example.md) | G-7 · GOES Worked Example + Live-Gated E2E | milestone "GOES GeoColor demo (G)" |
| [`2026-09-02-w1-ingest-window.md`](plans/2026-09-02-w1-ingest-window.md) | W-1 · Ingest Date Window | milestone "ingest window (W)" |
| [`2026-09-02-w2-retention-cap.md`](plans/2026-09-02-w2-retention-cap.md) | W-2 · Retention Count Cap | milestone "ingest window (W)" |
| [`2026-09-04-v1-shared-map-pieces.md`](plans/2026-09-04-v1-shared-map-pieces.md) | V-1 · Shared Map Pieces + Preview Refactor | milestone "map page (V)" |
| [`2026-09-07-m3-a-pgstac-write-path.md`](plans/2026-09-07-m3-a-pgstac-write-path.md) | M3-A · pgstac Write Path | epic #1 (M3-A) |
| [`2026-09-07-m3-b-connection-pool.md`](plans/2026-09-07-m3-b-connection-pool.md) | M3-B · Connection Pool | epic #1 (M3-B) |
| [`2026-09-07-v2-map-page-shell.md`](plans/2026-09-07-v2-map-page-shell.md) | V-2 · Map Page Shell, State and Footprint Layers | milestone "map page (V)" |
| [`2026-09-07-v3-map-imagery-time-axis.md`](plans/2026-09-07-v3-map-imagery-time-axis.md) | V-3 · Imagery Layers + the Shared Time Axis | milestone "map page (V)" |
| [`2026-09-09-a1-alert-process-anchors.md`](plans/2026-09-09-a1-alert-process-anchors.md) | A-1 · I-84: `/api/alerts` gains `process_id` + `source_id` | I-84 in ISSUES.md |
| [`2026-09-09-m3-b0-harness-hygiene.md`](plans/2026-09-09-m3-b0-harness-hygiene.md) | M3-B0 · Harness hygiene + ADR 0020 | epic #1 (M3-B0) |
| [`2026-09-09-m3-c-bounded-memory-byte-path.md`](plans/2026-09-09-m3-c-bounded-memory-byte-path.md) | M3-C · Bounded-memory byte path | epic #1 (M3-C) |
| [`2026-09-14-k1-hardware-profiles.md`](plans/2026-09-14-k1-hardware-profiles.md) | K-1 · Hardware-profile contract + runtime `hardware` block | epic #2 (K-1) |
| [`2026-09-14-m3-d-concurrency.md`](plans/2026-09-14-m3-d-concurrency.md) | M3-D · Concurrency | #4, epic #1 |
| [`2026-09-14-v4-tipg-vector-layers.md`](plans/2026-09-14-v4-tipg-vector-layers.md) | V-4 · tipg vector layers + docs | milestone "map page (V)" |
| [`2026-09-15-k2-hardware-picker.md`](plans/2026-09-15-k2-hardware-picker.md) | K-2 · Hardware Picker in the UI | #10, epic #2 |
| [`2026-09-15-k3-docker-profile-capacity.md`](plans/2026-09-15-k3-docker-profile-capacity.md) | K-3 · DockerExecutor Honours the Profile | #11, epic #2 |
| [`2026-09-15-m3-f-gc-at-rate.md`](plans/2026-09-15-m3-f-gc-at-rate.md) | M3-F · GC at Rate | #5, epic #1 |
| [`2026-09-15-m3-g-queue-table-retention.md`](plans/2026-09-15-m3-g-queue-table-retention.md) | M3-G · Queue-Table Retention | #6, epic #1 |
| [`2026-09-27-c1-image-contracts.md`](plans/2026-09-27-c1-image-contracts.md) | C-1 · Image Contracts, Migration 030 and the Write Gate | #50, epic #56 |
| [`2026-09-27-c2-scanner-drain.md`](plans/2026-09-27-c2-scanner-drain.md) | C-2 · Scanner Image, Scan Drain and Digest-Pinned Launch | #51, epic #56 |
| [`2026-09-27-c3-images-dashboard.md`](plans/2026-09-27-c3-images-dashboard.md) | C-3 · Images API, `/images` Dashboard and the Runtime Chooser | #52, epic #56 |
| [`2026-09-27-c4-rescans-drift.md`](plans/2026-09-27-c4-rescans-drift.md) | C-4 · Rescans, Drift, Flagged/Stale Alerts, Exceptions and Retention | #53, epic #56 |
| [`2026-09-30-c-pin-base-images.md`](plans/2026-09-30-c-pin-base-images.md) | C follow-up: pin every base image by digest, move the scanned runtime to trixie | #60, epic #56 |
| [`2026-09-30-c5-images-live-gate.md`](plans/2026-09-30-c5-images-live-gate.md) | C-5 images live gate: a replicable images loop (`pipeline.demo images-*`) | #54, epic #56 |
| [`2026-10-05-z2-cube-sink-contracts.md`](plans/2026-10-05-z2-cube-sink-contracts.md) | Z-2 · Cube Sink Contracts, Migration 032 and the Sink API | #88, epic #83 |
| [`2026-10-06-z3-cube-dispatch.md`](plans/2026-10-06-z3-cube-dispatch.md) | Z-3 · Queue Lock Seam, Dispatcher Matching and `cube_kick` | #89, epic #83 |
| [`2026-10-07-z4-cube-append.md`](plans/2026-10-07-z4-cube-append.md) | Z-4 · `cube_append`: Virtual Appends With a Rolling Window | #90, epic #83 |
| [`2026-10-09-z5-cube-collection-asset.md`](plans/2026-10-09-z5-cube-collection-asset.md) | Z-5 · The Cube's Collection Asset | #101, epic #83 |
| [`2026-10-09-z6-cube-maintain.md`](plans/2026-10-09-z6-cube-maintain.md) | Z-6 · `cube_maintain`: expiry, GC, ledger prune and size readout | #92, epic #83 |
| [`2026-11-02-z6-maintain-followups.md`](plans/2026-11-02-z6-maintain-followups.md) | Z-6 follow-ups: cube maintenance lock hold, failed republish, reads (#115) | #115, epic #83 |
| [`2026-11-02-z7-cube-server.md`](plans/2026-11-02-z7-cube-server.md) | Z-7 · cube-server: Tiles and EDR for Registered Cubes | epic #83 (Z-7) |
| [`2026-11-03-r1-app-runtime-config.md`](plans/2026-11-03-r1-app-runtime-config.md) | R-1: App runtime config, S3 credential chain, RDS TLS, credential budget, audience claim, migrate CLI | #137, epic #136 |
| [`2026-11-03-r2-pipeline-aws-creds.md`](plans/2026-11-03-r2-pipeline-aws-creds.md) | R-2 · Pipeline + cube-server: S3 credential chain, RDS TLS, credential cap at mint | #138, epic #136 |
| [`2026-11-03-r3-release-artifacts.md`](plans/2026-11-03-r3-release-artifacts.md) | R-3 Release Artifacts | #139, epic #136 |
| [`2026-11-03-r4-terraform-base.md`](plans/2026-11-03-r4-terraform-base.md) | R-4 · Terraform base modules (kms, storage, secrets, registry) + CI validation + example skeleton | #140, epic #136 |
| [`2026-11-03-r5-terraform-env.md`](plans/2026-11-03-r5-terraform-env.md) | R-5 · Terraform database, identity, cognito, demo-destination + `stac-higher` composition with `helm_values` | #141, epic #136 |
| [`2026-11-03-r6-helm-chart.md`](plans/2026-11-03-r6-helm-chart.md) | R-6 · Helm chart skeleton: app, pipeline, db-bootstrap + migrate Jobs, config, secrets, ingress, NetworkPolicies, render tests | #142, epic #136 |
| [`2026-11-03-z8a-sink-api-readiness.md`](plans/2026-11-03-z8a-sink-api-readiness.md) | Z-8a · Sink API readiness for the UI | #129, epic #83 |
| [`2026-11-10-z8-cube-preview-and-sink-card.md`](plans/2026-11-10-z8-cube-preview-and-sink-card.md) | Z-8 cube Preview + sink card | #94, #168, epic #83 |
| [`2026-11-24-r10-demo-seed-job.md`](plans/2026-11-24-r10-demo-seed-job.md) | R-10 · Demo seed as an in-cluster Job against a deployed stack | #146, epic #136 |
| [`2026-11-24-r7-chart-catalog-plane.md`](plans/2026-11-24-r7-chart-catalog-plane.md) | R-7 · Chart: catalog plane (stac-api, auth-proxy, titiler, tipg) + cube-server | #143, epic #136 |
| [`2026-11-24-r9-chart-release.md`](plans/2026-11-24-r9-chart-release.md) | R-9 Chart Release | #145, epic #136 |
| [`2026-11-25-k4-submit-reconcile-cancel.md`](plans/2026-11-25-k4-submit-reconcile-cancel.md) | K-4 · Submit-then-Reconcile Executor with Run Cancel | #12, epic #2 |
| [`2026-11-25-k5-kubernetes-executor.md`](plans/2026-11-25-k5-kubernetes-executor.md) | K-5 · Kubernetes Executor and the Executor Factory | #13, epic #2 |
| [`2026-11-26-k6-kueue-kind-ci.md`](plans/2026-11-26-k6-kueue-kind-ci.md) | K-6 · Kueue Manifests and a kind CI Leg | #14, epic #2 |
| [`2026-11-26-r8-chart-process-runs.md`](plans/2026-11-26-r8-chart-process-runs.md) | R-8 · Chart: the process-runs plane (runs namespace, RBAC, NetworkPolicies, Kueue and NodePool objects, registry mirror map) | #144, epic #136 |
| [`2026-12-02-issue-55-process-check-drain.md`](plans/2026-12-02-issue-55-process-check-drain.md) | #55 · Drain `process_checks` so a UI test run actually runs | #55 |
| [`2026-12-03-issue-219-app-db-handling.md`](plans/2026-12-03-issue-219-app-db-handling.md) | #219: app database handling — pool errors, timeouts, required DATABASE_URL, items-table lock | #219 |
| [`2026-12-04-k10-postgres-admission.md`](plans/2026-12-04-k10-postgres-admission.md) | K-10 · Process runs on Kubernetes without Kueue | #270, epic #2 |
| [`2026-12-04-k11-existing-node-pools.md`](plans/2026-12-04-k11-existing-node-pools.md) | K-11 · Process runs on existing node pools | #271, epic #2 |
| [`2026-12-04-r12-multi-release.md`](plans/2026-12-04-r12-multi-release.md) | R-12 · More than one release per cluster | #272, epic #136 |
| [`2026-12-08-issue-75-extractor-recovery.md`](plans/2026-12-08-issue-75-extractor-recovery.md) | #75: recover terminally failed ingest files and dead extractor runs | #75 |
| [`2026-12-09-issue-232-error-detail.md`](plans/2026-12-09-issue-232-error-detail.md) | Issue 232: show the catalog's reason in error messages | #232 |
| [`2026-12-09-issue-258-collection-summaries.md`](plans/2026-12-09-issue-258-collection-summaries.md) | Collection form: keep extension panels' stray fields out of `summaries` | #258 |
| [`2026-12-09-issue-262-append-stall.md`](plans/2026-12-09-issue-262-append-stall.md) | Plan: a failed cube-append recording must not stall dispatching | #262 |
| [`2026-12-09-issue-76-staging-read-retry.md`](plans/2026-12-09-issue-76-staging-read-retry.md) | #76: retry stalled S3 body reads so GOES staging stops dead-lettering runs | #76 |

## Adding one

Put a new spec under `specs/` (named `YYYY-MM-DD-<topic>-design.md`) with `**Tracking:** epic #N` in its header, and a plan under `plans/` that cites its issue and the spec section. Then add a row here. The `writing-plans` skill and the **Slice** issue template describe the contents.
