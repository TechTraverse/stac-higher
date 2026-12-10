# Glossary: the short codes

Specs, plans, ADRs, commit messages and issue titles cite short identifiers
such as `K-5`, `M3-G`, `Z-8b`, `R-11`, `P9-F` and `I-122`. They stay as
stable identifiers, so this page says what each prefix means and where the
thing it names is defined. It carries no status: live status is in the GitHub
milestones and the epics' sub-issue bars (see [`../CONTRIBUTING.md`](../CONTRIBUTING.md)).

## Queue slices: `<letter>-<n>`

A work queue is a milestone + an `epic` issue + a `queue: <name> (<code>)`
label. The issue title ends with a slice code: the letter is the queue, the
number is the slice's position in the queue's spec (`K-5` is the fifth slice
of the K spec). A lowercase suffix is a sub-slice of that slice (`Z-8b` is
the second part of `Z-8`; `Z-8a` is the first). The pinned **Start here**
issue on GitHub maps each code to its milestone and epic.

| Code | Queue | Where the slices are defined |
|---|---|---|
| `M3-A`..`M3-S` | NOAA-scale readiness (scale to ~60 items/s, measured). Slice letters, not numbers | [`superpowers/specs/2026-09-01-m3-noaa-scale-design.md`](superpowers/specs/2026-09-01-m3-noaa-scale-design.md), slice table |
| `K-1`.. | Process compute on Kubernetes + Kueue, hardware profiles | [`superpowers/specs/2026-09-02-process-compute-k8s-kueue-design.md`](superpowers/specs/2026-09-02-process-compute-k8s-kueue-design.md) §14; [ADR 0019](decisions/0019-process-compute-kubernetes-kueue.md) |
| `X-1`.. | Built-in extractors (curated stactools packages) | [`superpowers/specs/2026-09-04-stactools-extractor-library-design.md`](superpowers/specs/2026-09-04-stactools-extractor-library-design.md) §13 |
| `G-1`.. | GOES GeoColor demo loop | [`superpowers/specs/2026-09-01-goes-geocolor-loop-design.md`](superpowers/specs/2026-09-01-goes-geocolor-loop-design.md) |
| `C-1`.. | Container images (bring-your-own process images, scanned) | [`superpowers/specs/2026-09-13-container-images-scanning-design.md`](superpowers/specs/2026-09-13-container-images-scanning-design.md); [ADR 0021](decisions/0021-user-images-scan-then-approve.md) |
| `Z-1`.. | Virtual (Icechunk) cube sink | [`superpowers/specs/2026-10-03-virtual-cube-sink-design.md`](superpowers/specs/2026-10-03-virtual-cube-sink-design.md); [ADR 0022](decisions/0022-virtual-cube-sink.md), [0023](decisions/0023-cube-maintenance-trim-writer.md) |
| `R-1`.. | Deployment artifacts (images, Helm chart, Terraform modules, release manifest) | [`superpowers/specs/2026-11-02-deployment-artifacts-design.md`](superpowers/specs/2026-11-02-deployment-artifacts-design.md); [ADR 0024](decisions/0024-deployment-artifacts.md) |
| `W-1`.. | Ingest window and retention cap | [`superpowers/specs/2026-09-02-ingest-window-and-retention-cap-design.md`](superpowers/specs/2026-09-02-ingest-window-and-retention-cap-design.md) |
| `D-1`.. | Item lineage (`derived_from` links on process outputs); decided by the lead, no spec | cited in [`FEATURES.md`](FEATURES.md) |
| `V-1`.. | Map page: products as map layers on one time axis | [`superpowers/specs/2026-09-04-map-page-design.md`](superpowers/specs/2026-09-04-map-page-design.md) |
| `P-1`.. | Pipeline graph: lineage lines and the full graph view | [`superpowers/specs/2026-09-04-pipeline-graph-views-design.md`](superpowers/specs/2026-09-04-pipeline-graph-views-design.md) |

Note the two unrelated `P`s: the `P` queue (pipeline graph) uses `P-<n>`;
`P7-` and `P9-` (below) are phase prefixes with a letter after the digit.

## Named milestones and phases: `M1`..`M5`, `Phase 0`..`Phase 9`

Defined in [`../ROADMAP.md`](../ROADMAP.md) §9 ("Phases" and "Named
milestones"). The phases are the dependency spine; the milestones are the
gates the project steers by.

| Code | Meaning |
|---|---|
| `Phase 0`..`Phase 9` | Delivery phases: foundations, auth, connections, object storage, ingest, delivery, observability, direct interaction (push ingest), cloud deployment, processes |
| `M1` | Demoable core loop (ingest one S3 bucket into the built-in catalog, deliver) |
| `M2` | Operable platform (Phase 6): monitoring, alerts, `/metrics` |
| `M3` | NOAA-scale readiness: the same name as the M3 queue above |
| `M4` | Production deployment (Phases 7 and 8 as the target requires) |
| `M5` | Processes (Phase 9) |

## Slice prefixes inside a phase

These were the slice names of work that predates the GitHub queues. They
appear in the roadmap, [`FEATURES.md`](FEATURES.md), ADRs and older specs and
plans.

| Prefix | Meaning | Defined in |
|---|---|---|
| `M2-0`..`M2-I` | Slices of the M2 (Phase 6) operable platform; `M2-I` is the rehearsal | [`superpowers/specs/2026-08-18-m2-operable-platform-design.md`](superpowers/specs/2026-08-18-m2-operable-platform-design.md), slice table |
| `P7-B`..`P7-Z` | Slices of Phase 7 (push ingest); `P7-Z` is the rehearsal | [`superpowers/specs/2026-08-29-phase7-push-ingest-design.md`](superpowers/specs/2026-08-29-phase7-push-ingest-design.md), slice table |
| `P9-A`..`P9-F` | Pre-implementation tasks of Phase 9 (processes): investigations and the design spec itself (`P9-F` is the design spec; `P9-A` the executor-backend investigation) | [`superpowers/specs/2026-08-29-phase9-processes-design.md`](superpowers/specs/2026-08-29-phase9-processes-design.md), [`superpowers/specs/2026-08-29-phase9-scoping-notes.md`](superpowers/specs/2026-08-29-phase9-scoping-notes.md) |
| `M5-0`..`M5-G` | Implementation slices of Phase 9 (processes); `M5-G` is the rehearsal | [`../ROADMAP.md`](../ROADMAP.md) §9 Phase 9 and its slice log |
| `A`, `B1`..`B5`, `C` | Slices of Phase 4 (ingest): `A` associations and the Data-flow UI, `B1`..`B5` the pipeline chain (`B4a` a sub-slice), `C` reference mode | [`FEATURES.md`](FEATURES.md) Phase 4; [`superpowers/specs/2026-07-17-phase4-b4-extract-itemize-design.md`](superpowers/specs/2026-07-17-phase4-b4-extract-itemize-design.md) |
| `A`, `B-i`, `B-ii`, `B-iii`.. | Slices of Phase 5 (delivery): outbox and dispatcher, delivery workers, payloads and policies | [`superpowers/specs/2026-07-21-phase5-delivery-design.md`](superpowers/specs/2026-07-21-phase5-delivery-design.md); [`FEATURES.md`](FEATURES.md) Phase 5 |
| `UI-1`..`UI-15` | The UI remodel's slices | [`superpowers/specs/2026-08-31-ui-remodel-design.md`](superpowers/specs/2026-08-31-ui-remodel-design.md); [ADR 0017](decisions/0017-product-centric-ui-shell.md) |

Phase 9's `P9-` and `M5-` prefixes name different things on purpose: `P9-` is
the design phase, `M5-` the build. The "C" in `C-1`..`C-5` (container images
queue) is not the Phase 4 "Slice C".

## Other identifiers

| Form | Meaning | Where |
|---|---|---|
| `I-<n>` (`I-1`, `I-122`) | An entry in the limitations, deferrals and residual-risk file. Numbers are not in file order; resolved entries move to the archive and leave a stub | [`ISSUES.md`](ISSUES.md), [`ISSUES-ARCHIVE.md`](ISSUES-ARCHIVE.md) |
| `ADR NNNN` | An architecture decision record | [`decisions/`](decisions/README.md) |
| `#<n>` | A GitHub issue or pull request in this repository | GitHub |
| `epic #<n>` | A queue's parent issue: spec to read, settled decisions, slice order | the queue's milestone; the pinned **Start here** issue |
| `§<n>` | A section of [`../ROADMAP.md`](../ROADMAP.md) unless the text names another document | |
| Migration `0NN` | A numbered `stac_higher` schema migration in `app/src/lib/db/migrate.ts`; numbers are reserved on the issue (`migration` label) | [ADR 0001](decisions/0001-migration-ownership.md) |

## Labels

`ready`, `blocked`, `lead-only`, `migration`, `ci`, `epic` and `agent:go` are
explained in [`../CONTRIBUTING.md`](../CONTRIBUTING.md#labels).
