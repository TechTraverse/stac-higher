# Writing a process

A **process** is code the platform runs when items land in a source collection
(or on a schedule), which publishes new items into an output collection. This
is the contract your code is held to.

Related: [ADR 0013](decisions/0013-process-executor-isolation.md) (isolation),
[ADR 0014](decisions/0014-process-output-path.md) (output path), and the
Phase 9 design spec.

## Where your code runs

In its own container, on a platform-built image, with:

- **no network.** Every process runs `isolated` this slice — platform
  storage only; the items that triggered you are staged in (see "What your
  run receives" and "Network access" below).
- **no platform credentials.** No database URL, no master key, no
  platform object-store keys. Your environment contains exactly: the env
  entries on your revision, storage credentials scoped to your own run and
  to reading your source collections, and the variables below.
- **memory and wall-clock limits** from your revision's runtime settings,
  enforced by the platform. Exceeding the timeout kills the run.

Two variables always present:

| Variable | Meaning |
|---|---|
| `STAC_HIGHER_RUN_ID` | This run's id — matches the run row in the UI |
| `STAC_HIGHER_PROCESS_ID` | The process this run belongs to |

Storage credentials arrive under the standard AWS names (`AWS_ACCESS_KEY_ID`,
`AWS_SECRET_ACCESS_KEY`, `AWS_SESSION_TOKEN`, `AWS_ENDPOINT_URL`), so ordinary
tooling picks them up with no special casing. They are valid **only** for your
run's output prefix, named in:

| Variable | Meaning |
|---|---|
| `STAC_HIGHER_OUTPUT_BUCKET` | The bucket to write to |
| `STAC_HIGHER_OUTPUT_PREFIX` | `staging/runs/{run_id}/` — the only place you may write |

You can list, read and write inside that prefix, and **read** the canonical
prefixes of your process's source collections (`assets/{collection}/…`) — or,
for an extractor, of the collection its association ingests into — nowhere
else. Attempting anything outside that fails as a permissions error, not a
silent no-op.

### Running on Kubernetes

A deployment on a cluster runs each run as a Kubernetes Job
(`PROCESS_EXECUTOR=kubernetes`), admitted by Kueue or, in a deployment
without Kueue (`PROCESS_K8S_ADMISSION=postgres`), by the platform itself
against each hardware profile's limit, as on Docker. What changes for your
code:

- ***Waiting for capacity*** means the deployment's quota (or, without
  Kueue, the profile's limit) is full **or** a node is being started for
  your run (minutes for a GPU node). The tooltip carries the cluster's own
  words. Without Kueue the wait for a node is bounded: a run whose pod has
  not started five minutes after it was submitted goes back to the queue,
  spends no attempt, and is submitted again (a slow GPU node usually takes
  it on that second try).
- **Preemption** (with Kueue only; without it there is none and test runs
  wait their turn). A test run (*interactive*) may preempt a triggered run when
  the quota is full. The preempted run goes back to waiting, spends no
  attempt, and later **restarts from the beginning** in a fresh pod; output
  it printed before the preemption is not kept. A run whose node fails or is
  reclaimed is requeued the same way.
- **The root filesystem is read-only.** Write to `/tmp` (and, on the
  platform image, the working directory `/home/runner`); both are in memory,
  sized by `memory_mb` and counted against it, so filling them is an
  out-of-memory kill. On your own image `HOME` is `/tmp`, and its own
  `WORKDIR` is not writable.
- **Network:** `isolated` only. A revision asking for more is refused on a
  cluster, never run with different access (see "Network access").
- **The timeout and Cancel behave as on Docker:** your process gets SIGTERM
  and 10 s to exit. The timeout counts from when the pod starts, which is
  before your image is pulled, so a large image uses some of it.
- **Long logs lose their beginning.** The cluster rotates a container's log
  at 10 MiB and serves only the newest file, so a run that prints more than
  that keeps the later output, not the start. Docker keeps up to three
  10 MiB log files per run, so the same holds past about 30 MiB of output;
  from what is kept, the stored log is the first `PROCESS_LOG_MAX_BYTES`
  (10 MB by default) and ends with a truncation marker when there was more.
- **Images.** A private image is pulled from its registry directly with the
  credential you configured; the platform's images come through the
  deployment's registry mirror. An image that cannot be pulled fails the
  run about 5 minutes after it was scheduled.

## What your run receives

Before your container starts, the platform stages the items that triggered
the run and writes a manifest describing them:

| Variable | Meaning |
|---|---|
| `STAC_HIGHER_INPUT_PREFIX` | `staging/runs/{run_id}/inputs/` — read-only from your point of view |
| `STAC_HIGHER_INPUT_MANIFEST` | the key of this batch's `manifest.json` |

```python
import json, os, boto3
s3 = boto3.client("s3")
bucket = os.environ["STAC_HIGHER_OUTPUT_BUCKET"]
manifest = json.loads(
    s3.get_object(Bucket=bucket, Key=os.environ["STAC_HIGHER_INPUT_MANIFEST"])["Body"].read()
)
for entry in manifest["items"]:
    item = entry["item"]                      # the full STAC item
    for name, asset in entry["assets"].items():
        obj = s3.get_object(Bucket=asset["bucket"], Key=asset["key"])   # or rasterio: /vsis3/{bucket}/{key}
```

Every asset has a `bucket` and `key` your credentials can read, whether the
bytes are platform-held (`staged: false`, the canonical object) or were
fetched from elsewhere for this run (`staged: true`, a copy under your inputs
prefix). `href` is the catalog's own href, for provenance. `op` is the event
that triggered the run (`insert` | `update`). An item deleted between trigger
and run appears under `skipped`, not `items`. A cron run has an empty
`items` list. Assets with a relative or missing href are omitted from
`assets` — they are not locations you can read. A canonical `/api/assets/...`
href can still arrive `staged: true`: when its item is reference-mode, the
bytes live at the connection's own source rather than the platform bucket, so
the pipeline stages a copy from the ingest ledger's `source_href` instead of
granting a read to a canonical key that does not exist. An asset the
platform ingested also carries `source`: where the file sits at its own
source — the source URL for a reference-mode file, `/` plus the full path on
the connection for a copied one (`/hrrr.20261213/conus/hrrr.t12z.wrfsfcf00.grib2`).
`href` is canonical in both modes, so `source` is the only place the
directory a file was found in survives; read a date, region or product
layout that lives in the path from there. It is absent for a file the ingest
ledger does not know (an item written through the catalog API, an asset with
an external href). The manifest's
top-level `kind` is `"transform"` for an ordinary process run or `"extract"`
for an extractor run (see "Extractors" below).

The manifest shape is pinned by
`tests/contract-fixtures/process-input-manifest.json` and ADR 0018; new keys
may appear in later versions, so ignore what you do not know.

## Runtime image

An `inline_python` revision runs on a **platform-built** image and picks
WHICH one with an alias. (To run on your own image, see
[Bring your own image](#bring-your-own-image).)

```json
"runtime_image": "default"
```

| Alias | Image | Use |
|---|---|---|
| `default` | `PROCESS_RUNTIME_IMAGE` | Python 3.12 + the blessed set (boto3, pystac, rio-stac, rasterio). The default, and what every revision deployed before the field existed reads as. |
| `stactools` | `PROCESS_RUNTIME_IMAGE_STACTOOLS` | The default plus `stactools` and the built-in extractor library's packages (`docs/processes.md` "Built-in extractors"). |

The alias is resolved at launch, on the pipeline side. A deployment that
ships no image for an alias sets its variable empty, and a run asking for
that alias dies naming the alias and the variable — it never launches on a
different image, where an `import` would fail less clearly. The set of
aliases is fixed in both runtimes' schemas; a value outside it is refused at
the deploy form and, should it ever reach the ledger, dies as an unusable
revision. (K-1's hardware profiles will carry an image BASE; the alias
selects the variant, so a GPU profile and `stactools` compose.)

## Hardware

A revision names the hardware its runs ask for as a **profile** plus numbers
inside that profile's bounds:

```json
"hardware": { "profile": "standard", "cpu": 1, "gpu_count": 0 }
```

with `memory_mb` and `timeout_seconds` beside it at the top level of
`runtime`. Profiles are defined per deployment (`PROCESS_HARDWARE_PROFILES_FILE`;
an operator picks, nobody edits them in the UI) and listed by
`GET /api/processes/hardware-profiles`: each has a tier (CPU, Large CPU,
GPU), an optional accelerator, inclusive `cpu` / `memory_mb` / `gpu_count`
bounds with defaults, and the longest a run will wait for capacity.

The deploy form's **Hardware** fieldset groups the profiles by tier, shows
the chosen one's description and accelerator, bounds the CPU and memory
inputs (and a GPU count, only for a profile with an accelerator) from it,
and summarises the choice in one line — `4 vCPU · 16 GB · 1× L4 · waits up
to 2 h`. Changing the profile resets the numbers to its defaults; the
timeout is not a profile bound and is left alone. The form starts from what
the current revision deployed — its hardware, memory and timeout — so a
deploy edits the live settings rather than resetting them. A revision stored
before profiles existed reads as `standard` at 1 CPU, no GPU; one pinned to
a profile this deployment no longer defines shows it as *not in this
deployment*.

Out-of-bounds values are refused twice: at deploy (400 naming the bound)
and again by the pipeline at launch (the run dies with the same message), so
a profile set that shrinks after a deploy cannot silently launch an
oversized run. The form runs the deploy check itself first and shows the
bound under the fieldset, with **Deploy** disabled until the value fits — so
a revision whose numbers its profile no longer admits shows up when you open
it, though its runs keep dying at launch until you redeploy it. Every run row shows the hardware its
pinned revision asked for.

On the Docker backend the numbers are limits, not hints: `memory_mb` caps
memory, `cpu` caps CPU time (fractional values work — `0.25` is a quarter
of a core; extractor runs on `standard` are not CPU-capped), and a run with `gpu_count` above 0 gets that many GPUs through
the profile's device requests. A GPU run needs a Docker host with the NVIDIA
container runtime; on any other host (Docker Desktop on macOS never has one)
it **dies at launch** naming the profile, because no amount of waiting
provides the hardware. A run asking for more CPUs than the host has dies the
same way.

Every Docker run also has a **ceiling of 1024 processes and threads** (a
fork bomb or runaway thread pool hits it inside the container, not the
host), and its output is rotated by the Docker log driver (3 files of 10 MiB)
so a job that prints in a loop cannot fill the host's disk. On the platform
image the root filesystem is **read-only**, as on a cluster: write to `/tmp`
or the working directory (`/home/runner`), both in memory and sized by
`memory_mb`. A run on your own image keeps a writable root (see below).

## Bring your own image

A process can also run on an image you supply (ADR 0021). The runtime `kind`
picks one of three shapes. The Lambda console's choice between "code" and
"container image" is the model.

| `kind` | What runs | `code` | `image` | `runtime_image` | `command` |
|---|---|---|---|---|---|
| `inline_python` | your code on a platform image | required | `null` | `default` \| `stactools` | — |
| `inline_python_on_image` | your code on **your** image (the image is the dependency bundle) | required | snapshot | `null` | — |
| `container` | **your image's own entrypoint** (the image is the process) | refused | snapshot | `null` | optional |

`image` is an immutable **snapshot** of a registry row, taken at deploy time:

```json
"image": { "id": "…uuid…", "reference": "ghcr.io/org/satpy-runtime", "digest": "sha256:…" }
```

`reference` is the normalized repository: lowercase, with an explicit
registry host and no tag (`docker.io/library/python` for a bare `python`).
`digest` is the manifest digest that runs. **Only that digest ever runs.** A
tag is resolved once, when the image is added, and is never followed
afterwards. A later rescan, revocation or deletion never rewrites a stored
revision.

`command` (kind 3 only) replaces the image's `CMD`: a non-empty list of up to
64 non-blank strings. It never replaces `ENTRYPOINT` or `USER`.

### What your image must provide

- **Kind 2:** `python3` (≥ 3.10) on `PATH`, and nothing else. The platform
  injects its runner and your code through the environment, not a mount, so
  no platform package or particular base image is needed.
- **Kind 3:** an entrypoint that speaks the run contract in this document: it
  reads its inputs from the environment and exits 0/1/2.

### What every user image gets, whatever its own config says

The platform's hardening applies, not the image's: all capabilities dropped,
`no-new-privileges`, the revision's memory/CPU/timeout, the run's network
profile, and **user `10001:10001`** whatever the image's `USER` says. An
image whose files that uid cannot read fails at run time. Writable scratch is
`/tmp` (a tmpfs sized with the memory limit) plus the run's output prefix.
`HOME` is `/tmp` unless the revision's env sets it (uid 10001 has no home
directory). The executor enforces all of it (C-2): the image runs only as
`{reference}@{digest}`, pulled by digest when the daemon lacks it, and a
kind-2 image's entrypoint is replaced by the platform's one-line bootstrap
(`python3 -c ...`), which decodes the platform runner and your code from the
environment. A kind-3 image keeps its own `ENTRYPOINT`; `command` replaces
its `CMD`.

At **launch** the pipeline re-checks the registry row, independently of the
deploy gate: a run dies with `image_not_approved` (the row is missing or not
`approved`/`flagged`), `image_digest_mismatch`, `image_stale` (not scanned
within the policy window; an exception does not cover this), or
`image_group_mismatch` (the registry credential it is pulled with was
deleted or no longer matches the registry). A `flagged` image still
launches: a rescan that newly fails blocks new deploys, not running
pipelines. A pull the registry refuses spends one of the run's attempts. A
missing image policy or master key requeues the run without spending one.

`ReadonlyRootfs` is **not** forced for kinds 2-3 (nor for kind 1): a user
image's own `VOLUME`s still mount as anonymous volumes, reaped with the
container (the executor removes with `v=1`), so nothing outlives the run,
but the image's declared scratch space is writable for its lifetime.

### When a deploy is refused

The deploy answers **422** with a `code` when the snapshot's image is not
usable:

| `code` | Meaning |
|---|---|
| `image_not_approved` | The image is not in the registry, or is `pending`, `scanning`, `rejected`, `flagged`, `revoked` or `scan_failed`. Only `approved` deploys. |
| `image_digest_mismatch` | The registry row with that id has a different reference or digest than the snapshot. |
| `image_stale` | The image has not been scanned within the policy's window (30 days by default, the FedRAMP rule). An exception does not cover staleness. |
| `image_group_mismatch` | The image is pulled with a `registry` connection that belongs to another group. |

A **503** `image_policy_unavailable` means the deployment's image policy
(`PROCESS_IMAGE_POLICY_FILE`) is missing or invalid. User images fail closed,
and inline revisions are unaffected.

An image is approved by a **scan**: an SBOM (Syft) and a vulnerability match
(Grype, with CISA KEV and EPSS) evaluated against the deployment's policy.
The default policy blocks any KEV entry, a fixed CRITICAL, an unfixed
CRITICAL published more than 30 days ago, and a fixed HIGH with EPSS ≥ 0.1. A
failing image needs an admin's expiring, audited exception.
When an exception expires and the image's latest scan still fails the
policy, new deploys naming it are refused (`image_not_approved`, "exception
expired") until a rescan passes or an admin grants a new exception; revisions
already deployed keep launching.

Images live on the **Images** page (`/images`): add one by reference
(`python:3.12-slim` is stored as `docker.io/library/python`, tag
`3.12-slim`; adding by digest is not supported, because the scan resolves
the tag and pins the digest it scanned), watch its scan, see its findings,
policy reasons, who uses it, and request a rescan. On a process, the deploy
form's **Runtime** choice picks the kind: *Platform image* (kind 1, with the
`default`/`stactools` variant), *Custom image + your code* (kind 2) or
*Container image* (kind 3, code editor hidden, optional command shown as the
array it becomes). The picker offers only approved, fresh images your
process's group may use; others are listed disabled with the reason.

The scanner runs as a platform container per scan (Syft for the SBOM, Grype
for the match, its vulnerability DB baked into the scanner image and
refreshed at scan start where the deployment allows). A passing scan
approves the image; a failing one rejects it with the policy's reasons; a
scan that cannot finish leaves the image `scan_failed`.

Approvals are kept honest over time (C-4). Every approved or flagged image
is rescanned against a fresh vulnerability database once its
`rescan_interval_hours` (24 by default) are up. A rescan reads the stored
SBOM and pulls nothing. Each rescan records what changed since the
previous one ("+2 high, −1 medium since …") and whether the tag you added
now points at another digest. A moved tag is informational: your runs keep
the digest that was scanned, and adding the reference again scans the new
one. If a rescan newly fails an image, it goes **flagged**: new deploys are
refused, triggered runs keep launching, and each process whose current
revision uses it gets a `process_image_flagged` alert (degraded, not
failing). An image not scanned for `scan_window_days` (30) is **stale**,
and its runs are refused until a rescan passes. An admin exception (a
reason and at most `exception_max_days`, 90) approves a rejected or flagged
image. A new grant replaces a live exception, and revoking the image ends
it. When an exception expires, the latest scan is re-checked against the
current policy: the image stays approved if it passes and goes flagged if
not. Every grant and every expiry is in the audit log.

### Private registries

Pull credentials are a group-owned `registry` connection (`{host}` plus
`{username, password}`; [`connections.md`](connections.md)). An image added
with a group's credential can be used only by that group's processes.

## Network access

A revision's runtime carries a `network` block:

```json
"network": { "level": "isolated", "hosts": [] }
```

| Level | Meaning |
|---|---|
| `isolated` | Platform storage only. Inputs are staged in. **The only level accepted this slice, and the default.** |
| `inputs` | `isolated` plus egress to the hosts of the input assets' hrefs (derived at launch; inputs no longer staged). Arrives with the egress proxy. |
| `hosts` | `isolated` plus the `hosts` you list (bare hostnames). Arrives with the egress proxy. |
| `open` | Unrestricted egress. Arrives with the egress proxy. |

`hosts` must be non-empty for `hosts` and empty otherwise. The deployment
sets a ceiling, `PROCESS_NETWORK_MAX` (default `isolated`): a deploy above it
is refused at the form, and the pipeline refuses to launch a revision above
it regardless — it fails the run naming the level and the cap rather than
silently running with less network than you asked for.

## How to publish an item

Write, into your output prefix:

1. **One `.json` object per item** — a STAC item document.
2. **The asset files it references**, as siblings in the same prefix.

Asset hrefs are **plain filenames**, resolved against your prefix:

```python
import json, os, boto3

bucket = os.environ["STAC_HIGHER_OUTPUT_BUCKET"]
prefix = os.environ["STAC_HIGHER_OUTPUT_PREFIX"]
s3 = boto3.client("s3")

s3.put_object(Bucket=bucket, Key=f"{prefix}mask.tif", Body=raster_bytes)
s3.put_object(
    Bucket=bucket,
    Key=f"{prefix}S2A_001_mask.json",
    Body=json.dumps({
        "type": "Feature",
        "stac_version": "1.0.0",
        "id": "S2A_001_mask",
        "collection": "cloud-masks",          # must be an OUTPUT of this process
        "geometry": {...},
        "properties": {"datetime": "2026-08-31T00:00:00Z"},
        "assets": {"data": {"href": "mask.tif"}},   # sibling filename
        "links": [],
    }).encode(),
)
```

The platform then validates each document, checksums and moves the assets into
canonical storage, rewrites the hrefs to the asset service, and upserts the
item. You never write to the catalog directly, and the published href is
always `/api/assets/{collection}/{item}/{filename}` — never a storage URL.

Outputs may be **any size**, and a multipart upload (boto3's `upload_file`,
which switches to multipart above 8 MB) is fine: the platform verifies the
canonical copy by size — and by ETag equality when the source is a single-part
upload, since a multipart ETag is not comparable with the copy's. A sha256 of
the staged bytes is recorded separately for the item's checksum record; it is
not used to re-verify the copy.

An **absolute** href (`https://…`, `s3://…`) is left exactly as written: that
is how you publish a reference-style item whose bytes live elsewhere.

### Lineage

Every published output gets one **`derived_from`** link per item in the
run's input batch, unless you wrote your own. The platform stamps them at
finalize, from the same batch your manifest describes:

```json
{"rel": "derived_from", "href": "/collections/goes-abi-mcmipc/items/OR_ABI-…", "type": "application/geo+json"}
```

Hrefs are root-relative to the catalog by default (`CATALOG_HREF_BASE` on
the pipeline makes them absolute). Inputs listed under the manifest's
`skipped` are never cited, and an output that republishes one of its own
inputs is not linked to itself. A cron run has no input batch and gets no
links.

That default is **batch-level**: runs coalesce, so a batch may hold several
inputs, and the platform knows the set of inputs and the set of outputs —
not which produced which. One-in/one-out and many-in/one-out are therefore
exact. If your process is **many-in/many-out** (three scenes in, three masks
out), write the links yourself: put a `derived_from` link on each output
naming only its real sources, using `manifest["items"][n]["item"]["collection"]`
and `["id"]`. Any document that already carries a `derived_from` link is
published with its link set exactly as written — the platform adds nothing.

## Extractors

A process created with **kind: extractor** is not wired to source and output
collections. It is selected on an **ingest association** (a collection's Data
flow tab → metadata strategy *extractor process*), and the platform hands it
every item that association brings in — **before** the item is catalogued —
so it can fix up what the built-in extraction could not infer: the datetime
from a filename, a footprint from a projection the platform does not read,
product-specific properties.

Your run receives the same manifest as a transform, with two differences:

- `kind` is `"extract"`.
- each `items[].item` is a **draft**: the id, collection and assets the
  platform built, a `datetime` that may be `null`, and a `geometry` that may
  be `null`. Asset `bucket`/`key` work as for a transform (reference-mode
  files are staged in for you).

Write **one `{item_id}.json` per input item** into your output prefix, and
nothing else — no asset files. The platform then validates and catalogues
each document as the ingest would have. These must not change, or the item
is refused with the reason on its ingest ledger row:

- `id` and `collection`;
- the set of asset keys, and every asset `href`.

Everything else is yours — with two exceptions that are also required:
`geometry` and `properties.datetime` **must both be set (non-null)**; an
output that leaves either null is refused with the reason on its ledger row,
same as an immutability violation. `bbox`, any other `properties`, and
per-asset metadata are all optional. An input with no output document is
refused too.

**Failure.** If the run fails, times out, or dies, every file in its batch
is marked `failed` on the ingest ledger with the run's error — there is no
fallback to the draft — and the ingest retries the file like any other
failure. A dead extractor run is **not** re-run from the process page — the
re-run verb is refused for extractors (409), because the ingest sweep already
owns that retry and re-running would execute against ledger rows the run no
longer holds.

Once a file has used its retry budget it stays `failed` and raises
`ingest_failed`. The ingest card on the collection's Data-flow tab lists
those files: **Retry** sends them back through the pipeline with a fresh
budget, **Dismiss** parks them as `abandoned` (nothing retries them and no
alert counts them; a file comes back only if its source bytes change). A
dead extractor run raises `process_failed` only while a file it handled is
still failed, so a later successful run, a retry, a dismiss or new source
bytes clear it (#75).

Defaults for an extractor: **600 runs/hour** (applied whether you create the
process through the UI or the API) and a **120 s timeout** — that one is a
default of the deploy FORM only, so an API caller posting a revision should
set `runtime.timeout_seconds` explicitly (the schema default is 900 s).
On a deployment with a credential cap, `timeout_seconds` plus the hardware
profile's queue wait plus the grace must fit the cap, or the deploy is refused
with 422 `credential_budget_exceeded`. On AWS the cap is 3600 s.
Back-to-back files coalesce into one run while a run is still queued.

**Built-in extractors.** The platform ships a library of extractors backed
by [stactools packages](https://github.com/stactools-packages) — GOES ABI,
GLM, HRRR, MRMS, CDR, VIIRS, MODIS, Landsat, Sentinel-1/2, NAIP — on a second
runtime image. Their body is two lines:

```python
from stac_higher_stactools import run
run("stactools-goes")
```

`run` stages each draft's files, calls the package, and **merges** the item
it builds onto the draft under exactly the rules above (the draft's id,
collection, asset keys and hrefs win; properties, geometry, bbox, extensions
and per-asset metadata are copied; assets the package adds — COGs,
thumbnails — are dropped and logged). Which packages exist, and what each
needs from the group, is the registry
`tests/contract-fixtures/builtin-extractors.json`, served by
`GET /api/extractors/builtin`.

You do not write that body yourself. In a collection's Data flow form, the
**Extractor process** picker lists your group's extractors and, under
**Built-in**, the registry entries your group has not instantiated yet
(filtered by what the package can build against the form's grouping rule —
a `grouped` package such as Sentinel-2 needs `shared_basename`, a
`single_file` one such as GOES ABI needs `none`). Picking one creates a
group-owned process for it (or reuses the one the group already has) and
stores its id exactly as a hand-written extractor is stored; nothing
downstream tells them apart. The process page shows a read-only **Built-in**
card instead of the editor: the code cannot be changed, and its revision
moves only through **Update to current** — a new revision from the registry
the platform currently ships, which is how a package upgrade reaches an
existing built-in process after the image is rebuilt. Enable/disable and
soft-delete work as for any process (still a 409 while an association names
it).

**Grouped packages and their sidecars.** A `grouped` package receives
every file of one product in one draft, so its association needs
`shared_basename` and an include glob that matches all of them. HRRR
(`stactools-noaa-hrrr`) needs the GRIB2 and its index: include
`**/hrrr.t04z.wrfsfcf00.grib2*` (or a wider `**/hrrr.*.wrfsfcf*.grib2*`),
grouping `shared_basename`. `shared_basename` groups files that share a
stem (`scene.tif` + `scene.xml`) and, since X-7, a file whose name is
another settled file's full name plus `.idx`, `.aux.xml`, `.sha256` or
`.md5` (`x.grib2.idx`, `x.tif.aux.xml`, and the checksum files delivery
writes). The item id is the primary's stem: `hrrr.t04z.wrfsfcf00` for the
pair above. A sidecar with no primary beside it stays an item of its own,
named as before (`y.grib2.idx` → `y.grib2`). A file that settles after its
product was emitted also becomes an item of its own, so set
`timeout_seconds` above the gap between the files' arrival (gate B used
60 s for HRRR).

**Packages that read the source path.** Five built-in extractors take a
parameter from the directory a file was found in, through the manifest's
`source`: HRRR the cycle date (`hrrr.YYYYMMDD/`), NAIP the state
(`/<state>/<year>/`), MRMS QPE the region (`/CONUS/`, `/ALASKA/`, …; CONUS
when the path names none), and Sentinel-1/2 the `.SAFE/` product tree. It
works in copy and in reference mode. The directory has to be part of what the
platform sees: the association's `source_path` plus the path below it, so a
`source_path` of `hrrr.20261213/conus/` or of the bucket root both carry the
date.

**A standing association over a bucket whose dated directories sit at the
root.** HRRR keeps `hrrr.YYYYMMDD/conus/` directly under the bucket, so write
the root as `source_path: "/"` and put the directory in the template:

```json
{
  "source_path": "/",
  "path_template": "hrrr.{Y}{m}{d}/conus/",
  "window": { "begin": "-1d" },
  "include": ["**/hrrr.t*z.wrfsfcf00.grib2*"]
}
```

On S3 the leading `/` is not part of the key, so the association lists
`hrrr.20261214/conus/` and the manifest `source` still reads
`/hrrr.20261214/conus/...`. With a `path_template`, `source_path` must be `/`
or end with `/`; a partial name such as `hrrr.` is refused when the
association is saved, because the template is appended to it as a directory.
A tick whose template prefixes list nothing at all logs a warning naming the
association and the first prefix, so a template that matches no directory is
not mistaken for a quiet source.

A minimal extractor:

```python
import json, os, boto3

s3 = boto3.client("s3")
bucket = os.environ["STAC_HIGHER_OUTPUT_BUCKET"]
prefix = os.environ["STAC_HIGHER_OUTPUT_PREFIX"]
manifest = json.loads(
    s3.get_object(Bucket=bucket, Key=os.environ["STAC_HIGHER_INPUT_MANIFEST"])["Body"].read()
)
for entry in manifest["items"]:
    item = entry["item"]
    item["properties"]["datetime"] = "2026-09-03T04:01:17Z"   # from the filename, say
    item["geometry"] = {"type": "Point", "coordinates": [-75.0, 0.0]}
    item["bbox"] = [-75.0, 0.0, -75.0, 0.0]
    s3.put_object(Bucket=bucket, Key=f"{prefix}{item['id']}.json", Body=json.dumps(item).encode())
```

## The GOES worked example

The loop the platform was built to run: GOES-19 ABI CONUS files from NOAA's
open bucket, catalogued in place, fixed up by an extractor, turned into a
true-colour COG by a process, served as tiles, delivered onward. The code is
checked in and runnable:

| Piece | Where |
|---|---|
| `goes-abi-metadata` (extractor) | `services/pipeline/src/pipeline/demo/goes/extractor.py` |
| `goes-geocolor` (process) | `services/pipeline/src/pipeline/demo/goes/geocolor.py` |
| Seed the whole loop on the local stack | `uv run python -m pipeline.demo goes-seed` (`services/pipeline/src/pipeline/demo/README.md`) |
| The automated one-file proof | `app/e2e/goes-loop.spec.ts` with `E2E_LIVE_NODD=1` |

**The source.** An anonymous s3 connection to `noaa-goes19`; a reference-mode
ingest association over `ABI-L2-MCMIPC/` with `path_template {Y}/{j}/{H}/`,
a `-1h` window and a per-poll cap, so a 250,000-object product is listed two
prefixes at a time; `metadata.strategy: extractor` naming `goes-abi-metadata`.

**The extractor** sets the three things the platform cannot infer from a
GOES netCDF. The scan start is in the filename, not in any modified time:

```python
SCAN_TOKEN = re.compile(r"_s(\d{14})")          # _sYYYYDDDHHMMSSt

def scan_time(filename):
    digits = SCAN_TOKEN.search(filename).group(1)
    base = dt.datetime.strptime(digits[:13], "%Y%j%H%M%S").replace(tzinfo=dt.UTC)
    return base + dt.timedelta(milliseconds=100 * int(digits[13]))
```

The footprint comes from a band subdataset — the file itself carries no
georeferencing, only `NETCDF:"file":CMI_C02` does — reprojected from the
geostationary CRS with densified edges so the limb curves. GDAL fails the
whole bulk reprojection the instant one vertex falls off the Earth's disk
rather than returning it as infinities, so the extractor bisects the ring
and retries each half until it isolates and drops just the off-limb
vertices. And the file is downloaded to local disk first: **GDAL's netCDF
driver cannot read `/vsis3` paths in the runtime image** (it needs Linux
userfaultfd), so `s3.download_file(asset["bucket"], asset["key"], path)`
then `rasterio.open(f'NETCDF:"{path}":CMI_C02')`. Everything else —
platform, instruments, `goes:*` — is read off the container's global
attributes (`dataset.tags()["NC_GLOBAL#scene_id"]`).

**The process** is a couple of hundred lines: read C01/C02/C03/C13 as reflectance
and brightness temperature (`values = raw * scale + offset`, fill → NaN),
compose, write, publish. Everything stays in **float32** — four float64 bands
of a full-disk grid plus compose's intermediates run past the revision's
declared memory, and every uint16 CMI value is exact in float32 anyway.

Abridged (`geocolor.py` is the source of truth — it carries the explicit
float32 casts this quote drops):

```python
def compose(c01, c02, c03, c13, zenith):
    red, blue, veggie = (np.clip(np.nan_to_num(b), 0, 1) for b in (c02, c01, c03))
    green = np.clip(0.45 * red + 0.10 * veggie + 0.45 * blue, 0, 1)   # synthetic green
    rgb = np.stack([red, green, blue]) ** (1 / 2.2)                     # gamma
    night = 1 - np.clip((np.nan_to_num(c13, nan=313.0) - 90.0) / (313.0 - 90.0), 0, 1)
    alpha = np.clip((zenith - 80.0) / (96.0 - 80.0), 0, 1)               # twilight band
    for band, (warm, cold) in enumerate(zip((0.02, 0.05, 0.18), (1.0, 1.0, 1.0))):
        rgb[band] = rgb[band] * (1 - alpha) + (warm + night * (cold - warm)) * alpha
    mask = np.isfinite(c02) & np.isfinite(c13)
    return np.where(mask[None], rgb * 255, 0).round().astype("uint8"), (mask * 255).astype("uint8")
```

The night layer is a **ramp, not a grey**: the inverted C13 runs from a deep
blue for warm surfaces and low cloud to white for the coldest tops, which is
what makes a night granule read as an image rather than a monochrome plate.
And the two layers are mixed by the **per-pixel solar zenith angle** rather
than by a maximum, so the terminator fades over a twilight band instead of
flipping. `solar_zenith(crs, transform, shape, when)` supplies that angle: it
reprojects pixel centres every 64 pixels to WGS84 — bisecting the batch to
isolate the off-limb samples GDAL refuses outright, then filling them from
their nearest finite neighbour — evaluates the NOAA low-precision sun position
at the granule's **scan time** (not "now": a run may be minutes behind the
granule), and bilinearly upsamples. One degree of zenith is about 110 km, so a
64-pixel cell is two orders of magnitude finer than the 80–96 degree band it
feeds, and the whole thing costs a few hundred reprojected points instead of
one per pixel. City lights are deliberately absent — they need a static
reference asset the platform cannot yet hand a run (I-106).

The COG is written in the file's native geostationary CRS (`driver="COG"`,
deflate, 512 blocks, `overviews="AUTO"`, an internal mask for off-disk
pixels — the tile server reprojects), and the item comes from rio-stac with
`with_proj=True`, so `proj:wkt2` carries the WKT2 of a CRS that has no EPSG
code. Its **footprint is the source item's**, not rio-stac's: rio-stac
reprojects the raster's own bounds to make a geometry, and on the real
geostationary grid that fails exactly the way the extractor's does (`Full
reprojection failed, but partial is possible if you define
OGR_ENABLE_PARTIAL_REPROJECTION`), so the call runs with that option set, and — because on some GDAL builds
the option alone still raises — is retried with an identity `geographic_crs`
when it does; either way the geometry and bbox the extractor already computed
for the same pixel grid are substituted afterwards, so nothing rio-stac
derived from the bounds ever reaches the catalog. Its id is the source id
plus `-geocolor`, its one asset is `visual`
with the relative href `{out_id}.tif` — a per-item filename, not a shared
`visual.tif`, since a batch of more than one output would otherwise
overwrite a shared name — and its collection is whatever the seeder
substituted for `__OUTPUT_COLLECTION__`.

The revision asks for 2048 MB, sized for MCMIP**C** (CONUS, 1500²). A
full-disk product (MCMIPF, 5424²) is roughly thirteen times the pixels and
needs a correspondingly larger `memory_mb`.

This is the CIMSS/goes2go true-colour recipe, labelled "GeoColor-style":
no Rayleigh correction, no city lights. CIRA's GeoColor proper needs lookup
tables that are not published; a Satpy runtime image is the documented next
step.

## Environment and secrets

A revision carries an `env` list, edited on the process page and deployed with
the code. Each entry is **either** a literal value **or** a secret reference —
never both, and never neither:

```json
[
  { "name": "TILE_SIZE", "value": "512" },
  {
    "name": "SOURCE_TOKEN",
    "secret_ref": { "connection_id": "…uuid…", "key": "secret_access_key" }
  }
]
```

- A **literal** is stored in the revision exactly as written and is visible to
  anyone who can read the process. It is for non-secret configuration.
  **Never put a secret in `value`.** A `value` beside a `secret_ref` is
  rejected outright rather than resolved by precedence, precisely so a
  plaintext secret cannot survive next to the reference that replaced it.
- A **secret reference** names a key inside a connection's encrypted
  credentials. Nothing is resolved when you deploy: the pipeline decrypts it at
  run launch and injects it straight into the run container's environment. It
  never enters the platform worker's own process, never comes back through the
  API, and never appears in audit detail.

Names must be POSIX environment-variable identifiers (`[A-Za-z_][A-Za-z0-9_]*`)
and must be unique within the revision.

### What a secret reference can reach — and why that is the whole namespace

A `secret_ref` points into a **connection's** credentials envelope, so the keys
you can name are exactly that protocol's credential fields:

| Protocol | Keys |
|---|---|
| `s3` | `access_key_id`, `secret_access_key`, `session_token` |
| `ssh`, `sftp` | `username`, `password`, `private_key`, `passphrase` |
| `ftp`, `ftps` | `username`, `password` |
| `registry` | `username`, `password` |

and the connection must belong to **the process's own group**. The deploy is
refused otherwise — a missing connection and one in another group give the same
answer, so the form cannot be used to discover what exists elsewhere.

This limit is deliberate, not an unfinished edge. The platform has one place
where operator secrets are already encrypted, group-owned, audited and
rotatable, and that is `connections`. A general-purpose secret store is a
separate decision (a new owner, a new lifecycle, a new blast radius) — it would
be introduced as such, not by quietly widening what `{connection_id, key}`
means. If your process needs a credential that is not a connection's, say so:
that is a feature request, not a workaround to invent.

If a reference cannot be resolved at launch, the run is marked **dead**
immediately rather than started with the variable unset — user code must never
silently receive an empty string where a credential was intended.

## Rules that will surprise you

- **Only a successful run publishes.** A non-zero exit means nothing is
  published, even if you wrote perfectly good files — they age out of staging.
  Half-publishing a crashed run's intent would put items in the catalog that no
  successful run stands behind.
- **You may only publish into the process's configured output collections.**
  Naming any other collection rejects that item, so a typo cannot write into
  someone else's collection.
- **An item referencing a file you did not write is rejected**, because
  publishing it would put a broken asset href in the catalog. Its siblings are
  unaffected — rejection is per item.
- **A rejected item is simply not published.** Nothing is deleted and nothing
  is rolled back: your outputs were never in the catalog to begin with. (This
  differs from push ingest, whose items are already in the catalog when
  finalize runs.) **The reason is on the run**: its error line on the process
  page (the run's `error` in the API) reads
  `1 of 3 output items were rejected: invalid_item: <item id>: <what was wrong>`,
  one `reason: id: detail` entry per rejected item. It lists the first 5
  rejected items, each entry cut to 360 characters (a cut entry ends in `…`),
  then `(+N more)`. Your run's own log does not carry it — finalize runs after
  your code has exited.
- **A run that writes no `.json` at all is a success**, recorded as publishing
  nothing. A filter process that emits nothing for a batch is normal.
- **If every output is rejected, the run is marked dead** even though your code
  exited 0 — otherwise the flow would report as healthy while publishing
  nothing. Its error line lists the reasons the same way
  (`all 1 output items were rejected: invalid_item: …`).
- **Relative hrefs must be plain filenames.** `../x.tif` and `a/b.tif` are
  not treated as your files — an item naming one is **rejected**, because
  publishing it verbatim would put a dangling href in the catalog.
- **Inputs are not outputs.** Nothing under `inputs/` is published, and an
  output item cannot name an input file (`inputs/…`) as its asset — copy the
  bytes if you need them published.

## When does a run start?

Within seconds of the triggering item landing. The catalog write wakes the
dispatcher over a Postgres `NOTIFY`, the dispatcher queues your run, and the
run is handed straight to the executor — no clock in between. A one-minute
sweep (the run tick) still exists, but only to recover a run whose immediate
job was lost, to release one the rate ceiling deferred or that waited for
capacity, and to retry a failed one.

Items that arrive for the same source while a run is still **queued** join
that run's batch rather than starting another. Once a run is claimed it is
out of reach, so anything arriving after that starts the next run — you never
lose items to a batch already executing, and you never see the same item in
two runs.

A run can also wait for **capacity**: each hardware profile carries how many
of its runs one Docker host runs at once (the deployment's profile file,
`backend.docker.capacity`; the local set allows 2 `standard` and 1
`cpu-large`). When that many are already running, the run is not started: it
stays queued as *Waiting for capacity* (the tooltip names the profile and the
limit), without spending an attempt, and the one-minute run tick tries it
again from 15 s later. A slot that frees is therefore taken within about a
minute and a quarter. Waiting runs have no queue order: the tick takes the
oldest first, but a newly triggered run can take a freed slot before them. A
full profile never holds back runs on other profiles. **Extractor** runs (see
"Extractors") on the default `standard` profile, which includes every
built-in extractor, are exempt: they never wait for capacity, never count
toward it, and are not CPU-capped; instead the deployment allows at most
`PROCESS_EXTRACT_MAX_RUNNING` of them at once (default 4), and past that
they wait as *Waiting for capacity* too. An extractor whose revision picks
any other profile is treated like any other run on that profile. When a run
finishes, the oldest run waiting for its slot is started straight away, not
at the next tick. A claimed run shows *Starting* until the executor reports
it running, then the `running` badge alone, then its verdict. The queue
position the spec puts in the tooltip is not shown yet. On a cluster with
Kueue the per-profile host limits do not apply: the wait is Kueue holding
the run for quota (or a node starting), the run is already `running` with
*Waiting for capacity*, and it then shows *Starting* while its pod pulls the
image. Its duration includes that wait. On a cluster without Kueue each
profile's limit for the whole cluster (`backend.kubernetes.capacity`)
applies exactly as described above for Docker, and a run past it waits
`queued`.

## Cancelling a run

Operators (and admins) of the process's group can cancel a run from its row
(Cancel, then confirm). What happens depends on its status:

- **Queued** or **failed** (waiting for a retry): it becomes `cancelled` at
  once. Nothing was running.
- **Running**: the row shows *Cancelling…* while the pipeline stops it —
  within seconds, at most a minute. Your code gets SIGTERM and 10 seconds
  to exit before SIGKILL. Its log is kept (the Log link works), and the row
  ends `cancelled`.
- Anything else (succeeded, dead, cancelled) cannot be cancelled.

A cancel wins: if the run exits on its own between your click and the stop,
even successfully, it still ends `cancelled` and nothing it wrote is
published (its staged outputs age out). A `cancelled` run does not count
for or against the process's health. You can re-run it like a dead run (the
same revision). An **extractor** run can be cancelled too; its files are
picked up again by the ingest sweep. Every cancel is audited.

## Test runs ("Run once")

The **Run once** button on a process page runs the revision that was current
when you clicked it, once, with no input items, in the same isolated
container a triggered run uses. What to expect:

- **It starts within about a minute**, not seconds: the request is picked up
  by a one-minute pipeline job (`pipeline.process_check_drain`), which turns
  it into an ordinary run flagged as a test. The run appears in the runs
  list like any other.
- **The run says who asked for it.** In the runs list a test run carries a
  **Test run** badge and "requested by …": *you* for your own, otherwise the
  requester's identity-provider subject id (the same id the audit log
  records; the platform has no directory to turn it into a name).
  `GET /api/processes/[id]/runs` returns it as `requested_by`, which is
  `null` for triggered and cron runs. It is read from the test request, so
  once the finished request is pruned (`PROCESS_CHECKS_RETENTION_DAYS`,
  30 days) the run still shows **Test run** but no longer says who asked.
  The audit log keeps the `test` entry on the process (who and when, not
  which run). A re-run of a test run still names whoever clicked
  **Run once**, not who re-ran it; the re-run has its own audit entry.
- **It never publishes.** Whatever your code writes to its staging prefix
  stays there and is never added to the catalog, emitted or delivered; the
  staged files age out with the rest of staging. The result's `output_items`
  is how many item documents (`*.json` outside `inputs/`) the run wrote to
  its staging prefix, so you can check your code without touching the output
  collection. Nothing validates them: a document finalize would reject still
  counts.
- **The card ends `done` or `failed`.** `done` means the run succeeded;
  `failed` means it died or was cancelled. The result shows `run_id`,
  `run_status`, `output_items` and the run's `error`. A run that fails and
  still has attempts left keeps the card `running` while it retries.
- **It counts toward `max_runs_per_hour`.** A test over the ceiling is
  deferred like any run, and the card stays `running` until it gets to run.
  On a cluster it runs at *interactive* priority (see "Running on
  Kubernetes").
- **A request not started within 15 minutes expires** (for example while
  the executor is down) and the card shows `failed` with "expired": click
  again once the deployment is healthy. An expired request is never started
  later. A request that does start runs the revision it was made for, even
  if you deployed another one in the meantime.
- A **disabled** process can be tested (that is how you check it before
  enabling it); a **deleted** one cannot.

Finished test requests are kept for 30 days. Deployment settings:
`PROCESS_CHECK_MAX_AGE_SECONDS` (the 15 minutes),
`PROCESS_CHECK_LOST_GRACE_SECONDS` and `PROCESS_CHECKS_RETENTION_DAYS`
(`services/pipeline/README.md`).

## Rate ceiling

Each process has a `max_runs_per_hour`. A trigger over the ceiling does not
drop work: the run is **deferred**, and further triggers **coalesce** into that
one deferred run rather than queueing more. A deferred run is deliberately NOT
dispatched immediately — that is the ceiling doing its job. A sustained breach
shows as a "rate limited" badge on the run.

## Failure and retry

**Code size.** A revision's inline `code` may be at most **90,000 bytes**
(UTF-8; counted in bytes, not characters). The code reaches the run as one
base64 environment string, and Linux caps a single environment string at
about 128 KB. Deploying a larger revision answers 400 with that message, and a
revision stored before the cap that is still larger dies at run time with the
same explanation, without spending attempts. Large data and libraries belong
in your image or the object store.

A failed run retries on its revision's `retry.max_attempts` budget, then goes
`dead`. A run whose inputs could not be staged (a remote file unreachable)
fails the same way — the ledger `error` names the item and asset — and no
container ever started. A platform runtime image missing from the Docker
daemon (create answers `404 No such image`) fails the same way, and the error
names the image and the `docker buildx bake` command that builds it. What
the Docker backend says when it cannot create or start a run decides what
happens next:

| The backend says | The run |
| --- | --- |
| it cannot be reached, or answers 502/503/504 | requeued, no attempt spent |
| the run's configuration is invalid (400), or its command cannot be executed ("executable file not found", "permission denied", "exec format error") | dies at once; the error says what the runtime could not do |
| a policy denial (403), a name conflict (409), any other 4xx, or a 5xx it will not explain | spends an attempt, retries on the budget, then dies with a generic "the container runtime refused to create/start this run" |

A container that was created but did not start is removed. Only an outage
requeues for free, so a run that can never start ends `dead` and raises
`process_failed` rather than queuing forever. A revision whose
`network.level` exceeds the deployment cap dies immediately: that is configuration, not a fault. A dead run can be re-run from the UI — which re-executes **the same
revision that failed**, not whatever is current. If you deployed a fix, trigger
a new run; re-running an old row will run the old code. **Extractor** runs are
the exception: re-run is refused for them, and their files are retried by the
ingest failed-retry sweep instead (see "Extractors").

A worker restart no longer touches a running run: the run keeps running in
its container, and the restarted worker collects its verdict and log exactly
once (the run tick and the container events both lead there). A run longer
than an hour is therefore never mistaken for a stranded one. The timeout is
enforced by the platform and may overrun by up to a minute. A container
that disappears under a running run (removed by hand, say) sends the run
back to `queued` without spending an attempt.

A run stranded by a worker crash before its container started is returned to
`queued` by the stall sweep, so the crash direction is safe: a run may
execute twice, never zero times. The container that crash left behind is removed separately, by the
orphan reaper — so a second attempt does not collide with the first attempt's
leftovers. If a newer trigger queued a run for the same source (or ingest
association) meanwhile, the returning run folds into it instead: its items
join that run's batch, its extracting files move with them, and its own row is
removed. The same happens to a run that could not start.
