# STAC Higher

A platform for **ingesting, cataloging and disseminating geospatial products**.
Files arrive through connections (S3, SFTP, FTP, push), become
[STAC](https://stacspec.org/) items in a built-in catalog backed by
platform-owned object storage, can be transformed by operator-authored
processes, and are pushed out to delivery destinations in near real time. It
runs locally with one `docker compose up` and is built to be cloud-portable
(AWS first, GovCloud-compatible) for gov/defense-adjacent deployments.

It started as a STAC client (browse, search, edit collections and items across
several catalogs on a map) and that client is still the front door.

## What it does

| Area | In one line | Reference |
|---|---|---|
| Catalog client | Browse, search, create and edit STAC collections and items; map footprints; multi-catalog; custom extensions via JSON Schema forms | [`docs/FEATURES.md`](docs/FEATURES.md) |
| Connections | Group-owned source and destination endpoints with encrypted, write-only credentials, host-key pinning and an egress policy | [`docs/connections.md`](docs/connections.md) |
| Ingest | Poll a connection, group files into products, extract metadata, upsert items; `copy` bytes into platform storage or `reference` them in place; date windows and retention caps | [`docs/FEATURES.md`](docs/FEATURES.md) Phase 4, [`docs/push-ingest.md`](docs/push-ingest.md) |
| Processes | Operator-authored Python that turns input items into output items in an isolated container; built-in extractors from curated stactools packages; lineage links | [`docs/processes.md`](docs/processes.md) |
| Delivery | Event-driven fan-out of assets (plus optional item JSON, checksums, markers) to destinations, single-digit-second latency plus transfer | [`docs/FEATURES.md`](docs/FEATURES.md) Phase 5 |
| Monitoring | Flow telemetry, alerts, notification channels and webhooks, Prometheus metrics, retention and GC | [`docs/monitoring.md`](docs/monitoring.md) |
| Serving | OGC API Tiles and Features for the catalog's rasters and vectors; a map page that stacks products on one time axis | [`docs/serving.md`](docs/serving.md) |
| Auth | OIDC login with pluggable claims mapping, group-scoped RBAC, append-only audit log | [`docs/auth.md`](docs/auth.md) |

The long-term plan and locked decisions (live status is in the GitHub milestones): [`ROADMAP.md`](ROADMAP.md).

## Tech stack

- **App** (`app/`): [Astro 7](https://astro.build/) server-rendered pages, each mounting one [React 19](https://react.dev/) island. State in three tiers: [nanostores](https://github.com/nanostores/nanostores) for cross-island persistence, [TanStack Query](https://tanstack.com/query) for server state, [React Hook Form](https://react-hook-form.com/) + [Zod](https://zod.dev/) for forms. UI from [shadcn/ui](https://ui.shadcn.com/) (Radix + Tailwind), maps with [MapLibre GL](https://maplibre.org/) via `react-map-gl`. The app also hosts the platform's API routes (`app/src/pages/api/`) and owns the database schema.
- **Shared package** (`packages/shared/`): components, hooks, stores, map utilities and the RJSF form theme, with Storybook.
- **Pipeline** (`services/pipeline/`): Python worker and scheduler. [Procrastinate](https://procrastinate.readthedocs.io/) (Postgres LISTEN/NOTIFY) behind a queue interface, [rio-stac](https://github.com/developmentseed/rio-stac) / [pystac](https://pystac.readthedocs.io/) for metadata, [obstore](https://github.com/developmentseed/obstore) and fsspec/paramiko for I/O, GDAL through rasterio.
- **Process runtime** (`services/process-runtime/`): the container image user processes run in, plus a stactools variant.
- **Backend services** (`docker-compose.yml`, `infra/`): [pgstac](https://github.com/stac-utils/pgstac) on PostGIS, [stac-fastapi-pgstac](https://github.com/stac-utils/stac-fastapi-pgstac), [stac-auth-proxy](https://github.com/developmentseed/stac-auth-proxy), Keycloak, MinIO, [titiler-pgstac](https://github.com/stac-utils/titiler-pgstac), [tipg](https://github.com/developmentseed/tipg). Ports and credentials: [`docs/backend.md`](docs/backend.md).

## Architecture in brief

Postgres (pgstac) is the system of record for both the STAC catalog and the platform's own `stac_higher.*` tables. The app owns every migration; the pipeline reads and writes rows. Catalog writes go through the app's BFF routes to the built-in catalog only. Item changes land in a durable outbox table that wakes the delivery dispatcher. Ingest, processing and delivery are batch-oriented jobs on the queue; bytes are copied server-side whenever both ends are object storage. User processes run in isolated containers with run-scoped credentials and never see platform secrets.

- Target architecture, data model and flows: [`ROADMAP.md`](ROADMAP.md) §3–§6
- The rules and the reasoning behind them: [`docs/decisions/`](docs/decisions/README.md) (ADRs)
- Local stack, environment and the full API route table: [`docs/backend.md`](docs/backend.md)
- Conventions for code in this repo: [`.agents/skills/project-conventions/SKILL.md`](.agents/skills/project-conventions/SKILL.md) and [`.agents/skills/backend-invariants/SKILL.md`](.agents/skills/backend-invariants/SKILL.md)

The diagram below is copied from [`ROADMAP.md`](ROADMAP.md) §3, which stays the source of truth: edit it there and mirror it here.

```mermaid
flowchart TB
    subgraph clients["Users and external clients (OIDC)"]
        UI_USER["Browser users"]
        EXT["External API clients"]
    end

    subgraph idp["Identity"]
        KC["Keycloak / pluggable IdP<br/>app-side claims mapping"]
    end

    subgraph control["Control plane (TypeScript)"]
        APP["Astro app — UI + API<br/>connections CRUD · associations ·<br/>uploads · asset access ·<br/>monitoring · audit"]
    end

    subgraph catalog["Catalog plane"]
        SAP["stac-auth-proxy<br/>OIDC + CQL2 filtering"]
        SF["stac-fastapi-pgstac<br/>built-in catalog"]
    end

    subgraph data["Data plane (Python) — services/pipeline"]
        SCHED["Ingest scheduler"]
        IW["Ingest workers<br/>discover → group → fetch →<br/>extract → itemize (batched)"]
        DW["Delivery workers<br/>fan-out per item-batch × destination"]
        GC["Retention GC"]
        HC["Health checks and<br/>flow monitor"]
        ADP["Connection adapters<br/>ssh · sftp · ftp · ftps · s3<br/>(stac-api reserved)"]
    end

    subgraph store["State"]
        PG[("PostgreSQL<br/>pgstac schema +<br/>stac_higher schema +<br/>job queue + outbox")]
        OS[("Object storage<br/>MinIO / S3")]
    end

    subgraph external["External systems"]
        SRC["Sources<br/>FTP/SFTP/SSH/S3 servers"]
        DST["Destinations<br/>FTP/SFTP/SSH/S3 servers"]
    end

    UI_USER --> APP
    EXT --> SAP
    EXT -- "presigned upload" --> OS
    APP <--> KC
    SAP <--> KC
    APP --> SAP
    SAP --> SF
    SF <--> PG
    APP <--> PG
    APP -- "presigned redirect" --> OS

    PG -- "outbox + NOTIFY<br/>(item events)" --> DW
    PG <--> SCHED
    PG <--> IW
    PG <--> DW
    PG <--> GC
    PG <--> HC
    SCHED --> IW
    IW --> ADP
    DW --> ADP
    HC --> ADP
    ADP <--> SRC
    ADP <--> DST
    IW --> OS
    DW --> OS
    GC --> OS
```

## Quick start

### Prerequisites

| Tool | Why | Version |
|---|---|---|
| [Node.js](https://nodejs.org/) + npm | the app, shared package and tests | `>= 22.12.0` (`engines` in `package.json`) |
| [Docker](https://www.docker.com/) with Compose and `buildx` | the local backend stack and the process-runtime image build | a current Docker Engine or Docker Desktop |
| [uv](https://docs.astral.sh/uv/) + Python | pipeline tests and the demo seeding commands, only if you touch `services/pipeline/` | Python `>= 3.12` (uv installs it) |
| [`gh`](https://cli.github.com/) | picking up issues and opening PRs, only if you contribute | any recent |

### Run it

```bash
npm run setup               # .env with a generated development key (never overwrites one)
npm install                 # repo root only — one lockfile, workspace symlinks
docker compose up -d        # pgstac, STAC API, auth proxy, Keycloak, MinIO, pipeline, tilers
cd app && set -a && source ../.env && set +a && npm run dev   # http://localhost:4321
```

`npm run setup` writes `.env` from `.env.example`. On the first run it
generates a development `CREDENTIALS_MASTER_KEY` and says so; keep that
`.env`, because changing the key makes saved connections unreadable, and
never use the key outside local development. The pipeline refuses to start
without a usable key. The dev server reads its settings from the shell, so
start it as above. That gives it the master key, which encrypts stored
connection credentials, and `SAFE_FETCH_ALLOW_HOSTS`, without which creating
a collection 403s. Compose reads the same `.env` for the pipeline. How to generate the key, check it, and
what breaks when it is wrong:
[`docs/connections.md`](docs/connections.md#the-master-key-credentials_master_key).

### Build the process-runtime images (only for processes and extractors)

`docker compose up -d` does not build the images that process runs execute in
(the base runtime and the stactools variant used by the built-in extractors).
Without them, a process or extractor run cannot start (typically a graph with no
items in it). Build them once, from the repo root:

```bash
docker buildx bake -f services/process-runtime/docker-bake.hcl
```

Details and the image scanner target: [`docs/backend.md`](docs/backend.md)
(the `docker-socket-proxy` and `image scanner` rows).

### What you should see

- `docker compose ps` lists the services running (the one-shot migration
  containers exit; that is expected). Ports are in [`docs/backend.md`](docs/backend.md).
- The pipeline answers `curl http://localhost:8083/health`.
- <http://localhost:4321> shows the product overview. With no `OIDC_*`
  settings the app runs in dev-bypass mode and is already signed in as a
  static operator ([`docs/auth.md`](docs/auth.md)); no login page appears.
- Under **More → Catalogs**, an undeletable **Built-in Catalog** entry points
  at `http://localhost:8081`. A fresh database has no collections yet:
  create one, or seed the demo pipeline
  (`uv run python -m pipeline.demo seed` from `services/pipeline/`).

### Run the checks

`npm run verify` at the repo root runs the CI gates (typecheck, build, unit
tests). Pipeline tests: `uv run pytest` and `uv run ruff check .` from
`services/pipeline/`. E2E: `npm run test:e2e:ci` from `app/` with the stack up.

## Contributing

Work is tracked in GitHub Issues, grouped into queues with a milestone and an
epic each. Start at the pinned **Start here** issue, pick something labelled
`ready`, branch off `main` in a worktree, and open a PR. The mechanics, labels
and the one link rule between docs and issues: [`CONTRIBUTING.md`](CONTRIBUTING.md).

AI coding agents (Claude Code, Codex, opencode, Cursor) read
[`AGENTS.md`](AGENTS.md) and the skills under [`.agents/skills/`](.agents/skills/);
how those pieces fit is in [`docs/AI-STRATEGY.md`](docs/AI-STRATEGY.md).

## Documentation

[`docs/README.md`](docs/README.md) is the index (the short codes you will meet, such as `K-5` or `I-122`, are explained in [`docs/GLOSSARY.md`](docs/GLOSSARY.md)): what's built
([`FEATURES.md`](docs/FEATURES.md)), decisions ([`decisions/`](docs/decisions/README.md)),
known limitations ([`ISSUES.md`](docs/ISSUES.md)), and the dated design specs
and implementation plans ([`docs/superpowers/`](docs/superpowers/)).

## License

See [`LICENSE`](LICENSE).
