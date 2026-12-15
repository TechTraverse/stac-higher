# Cross-runtime config contract fixtures (ISSUE I-53)

The §5.1 ingest/delivery config shapes are validated twice: by Zod on the app's
write path (`app/src/lib/associations/schemas.ts`) and by the Python pipeline's
readers (`services/pipeline/src/pipeline/{ingest,delivery}/config.py`). These
golden fixtures are the single source of truth that keeps the two honest —
**both** test suites consume them:

- `app/src/__tests__/contract-fixtures.test.ts` (vitest)
- `services/pipeline/tests/test_contract_fixtures.py` (pytest)

## The rule

**A new or changed cross-runtime config shape ⇒ a new or updated fixture here.**
Change a schema field, default, or enum on either side and the other side's
suite fails until the fixture (and the other validator) is updated with it.

## File format

One JSON file per shape — the §5.1 configs (`ingest-config.json`,
`delivery-config.json`), the direction-specific expectations since M2-A
(`ingest-expectation.json`, `delivery-expectation.json`, validated by
`schemas.ts`'s expectation schemas and `pipeline/flow/expectation.py`), and
the webhook channel config since M2-C (`webhook-channel-config.json`,
validated by `app/src/lib/notifications/schemas.ts` and
`pipeline/notify/config.py`), and the s3 connection `config` since G-1
(`s3-connection-config.json`, validated by `connections/schemas.ts`'s
`s3ConfigSchema` and `pipeline/connections/adapters/s3.py`'s
`parse_s3_config`):

- `minimal` — the smallest valid document a client can submit.
- `defaults` — the defaults-applied document the app writes for `minimal`
  (asserted deep-equal against Zod's parse output; the pytest suite asserts
  each §5.1 default in the parsed dataclass against these values, so a default
  drifting on either side fails one of the suites).
- `cases[]` — `{ name, config, app, pipeline }` where `app`/`pipeline` is
  `"accept"` or `"reject"`.

## Additional fixture styles (Phase 7)

Not every cross-runtime contract is a config document; the Phase 7 spec (§10)
adds fixtures whose files carry a top-level `"style"` marker instead of the
`minimal`/`defaults`/`cases[]` config format:

### `grammar-cases` — `staged-asset-href.json`

A string grammar (`staging://{upload_id}/{filename}`), minted by the app and
parsed by the pipeline (dispatcher detect + finalize resolve). Each case is
`{ name, href, detected, parse }`:

- `detected` — the outcome of the shared detection rule (a case-sensitive
  `staging://` prefix check). An undetected href is simply *not staged* —
  ordinary external asset hrefs pass through untouched, never an error.
- `parse` — the expected `{ upload_id, filename }` from strict parsing, or
  `null` when BOTH sides must reject (traversal segments, directory
  separators, missing filename, unsafe characters). Consumers also assert
  the round-trip: re-minting from a successful parse reproduces the href.

### `status-contract` — `push-upload-status.json`

The `staged_uploads.status` enum + `result` jsonb — the write-gate/lenient-
reader asymmetry INVERTED: the **pipeline** is the strict writer (finalize
recorder + sweeps), the **app** is the lenient Zod reader on the poll route
(`GET /api/uploads/{uploadId}`). The file pins `statuses`, `terminal`, and the
closed `reasons` string set; `cases[]` is `{ name, doc, app, pipeline }` where
`doc` is `{status, result, error}` as served, `app: accept` means the reader
parses it and `pipeline: accept` means the writer may produce it. Cases with
`app: accept` / `pipeline: reject` encode the direction: the reader must
survive a newer writer (unknown result keys, unknown future reason strings),
while both sides reject broken shapes (unknown status, missing reason, wrong
container types).

### `pinned-enum` — `alert-kinds.json`

A bare closed enum with no document shape at all (P7-H — the first change to
the alert `kind` enum since the fixture was deferred in M2). The file pins:

- `kinds` — the full closed enum, in canonical order. Every consumer that
  branches on or displays a kind must recognize all of them (the vitest
  consumer asserts the monitoring UI's label map covers the whole enum, so a
  new kind cannot land unlabeled).
- one list per **writer** (`monitor_kinds`, `image_kinds` since C-4,
  `notify_kinds`) plus
  `declared_kinds`, the waiting room for kinds that exist in the enum but have
  no writer yet — the single-writer ownership partition. Each writer-side
  constant
  (`MONITOR_KINDS`, `IMAGE_ALERT_KINDS`, `WEBHOOK_FAILED_KIND`) is asserted equal to its list, and
  the lists must partition `kinds` exactly: adding a kind on either side
  without updating the fixture (or claiming a kind in two writers) fails a
  suite. Growing the enum means appending here and to a list in the same
  change — a writer's, or `declared_kinds` when the writer is not decided yet.
  Phase 9 (M5-0) declared `process_stalled`, `process_failed` and
  `process_rate_limited` that way. Ownership is deliberately not a formality:
  `monitor_kinds` membership grants the flow monitor auto-resolve authority
  over a kind, so claiming one before its evaluator exists would let the
  monitor silently close alerts another writer raised. M5-E moves each process
  kind to whichever writer actually raises it, and the partition test is what
  makes that a decision rather than an accident.

## Additional fixture styles (Phase 9)

### `discriminated-union` — `process-trigger.json`, `process-runtime.json`

The §5.6 `trigger` and `runtime` shapes are unions on a `kind` discriminator,
so a single `minimal`/`defaults` pair cannot describe them. These files replace
that pair with:

- `discriminator` — the field the union switches on (`kind`).
- `variants` — one `{ minimal, defaults }` pair **per arm**, keyed by the
  discriminator value. Both suites assert each arm's `minimal` parses to
  exactly its `defaults`.

`cases[]` keeps the ordinary `{ name, config, app, pipeline }` format across
both arms.

`process-runtime.json` also carries `runtime_image` (X-3): an ALIAS of a
platform-built image (`default` | `stactools`), absent ⇒ `default` on both
sides because every revision stored before it lacks it, and an alias outside
the set reject/reject — the pipeline resolves a known alias through
`PROCESS_RUNTIME_IMAGE*` at launch and dies the run by name when the
deployment has left that image empty.

**`process-runtime.json` carries three kinds since C-1** (container-images spec §3): `inline_python`, `inline_python_on_image` and `container`, one `{minimal, defaults}` pair each. The `container` arm is no longer refused by the shape. Whether a snapshot's image may be deployed is decided by the DB-backed check in the revisions route (422 with `image_not_approved` / `image_stale` / `image_group_mismatch` / `image_digest_mismatch`), which a fixture cannot express, so every well-formed kind 2/3 case is accept/accept. `image` is the snapshot `{id, reference, digest}` (grammar pinned by `image-reference.json`). `runtime_image` is null on kinds 2 and 3, reject/reject when violated, because a lenient reader silently ignoring it would run something other than what the revision says. `command` exists only on kind 3 (a non-empty list of non-blank strings, at most 64): a malformed value there is reject/reject, but on kinds 1 and 2 the key itself is only unknown-key noise (app reject, pipeline accept).

### `process-env.json` and `process-expectation.json`

Ordinary `minimal`/`defaults`/`cases[]` documents. `env` is an ARRAY envelope
(`[{name, value} | {name, secret_ref}]`); a `secret_ref` is
`{connection_id, key}`, a pointer into the §5.2 encrypted-credentials envelope
resolved pipeline-side at launch and injected only into the run container's
environment. A `value` + `secret_ref` collision is `reject`/`reject` on both
sides rather than a precedence rule, because a plaintext secret sitting beside
a reference is a leak a precedence rule would quietly preserve.

## Additional fixture styles (GOES loop, G-2)

### `producer-golden` — `process-input-manifest.json`

The manifest the pipeline writes to
`staging/runs/{run_id}/inputs/{batch_id}/manifest.json` before a process run
starts (GOES spec §3.1, ADR 0018). It is *cross-runtime* in the sense that
matters — user code inside the run container reads it — but the app never
touches it, so **only the pytest suite consumes this file**:
`services/pipeline/tests/test_process_inputs.py` asserts that
`plan_inputs()` produces exactly `expected` from `given`. The document has:

- `given` — the planner's inputs: run/process/batch ids, the bucket, the
  asset href base, the process's source collections, the run's `input_items`
  refs, and the pgstac documents keyed `"{collection}/{item_id}"`.
- `expected` — `manifest_key`, the sorted `read_prefixes` (one canonical
  `assets/{collection}/` prefix per source collection), the `fetches` the
  launcher must perform, and the `manifest` itself.
- **`$ref` convention**: an `item` inside `expected.manifest.items[]` is
  written as `{ "$ref": "given.documents.<key>" }` and the test substitutes the
  named `given.documents` entry — the manifest carries the document verbatim,
  so repeating it would only invite drift.

`version` bumps are additive: a reader must ignore keys it does not know.

`process-extract-manifest.json` is the extractor twin (G-6): `kind: extract`,
`items[].item` is the ref's own `draft` (`$ref: given.refs.<n>.draft`) rather
than a pgstac document — an extractor's item is not catalogued yet — and
`read_prefixes` come from the refs' collections rather than `process_sources`.
Note its draft asset key is a filename **stem** (what `build_assets` produces)
while the staged filename comes from the href's tail, so the two differ by the
extension on purpose.
`given.source_hrefs` (optional, `{collection}/{item_id}` → `{filename: href}`)
is what the ledger says about reference-mode assets; a canonical href with a
matching entry is staged from that source and keeps its catalog href in the
manifest.

## Additional fixture styles (X queue, X-1)

### `registry` — `builtin-extractors.json`

The built-in extractor library (X-queue spec §5): the curated stactools
packages an operator picks in the Data flow form instead of writing an
extractor. Unlike every other fixture here it is not a *shape* both sides
validate — **it is the data itself**, versioned with the runtime image that
installs the packages it names. Consumers:
`app/src/lib/extractors/schemas.ts` (the picker and the process template) and
`services/pipeline/src/pipeline/process/builtin.py` (adapter dispatch and the
launch-time check).

The file has no `minimal`/`defaults` pair, because a registry entry has no
defaults to apply — the document IS the golden value:

- `extractors[]` — the registry, in the picker's order. Each entry is
  `{id, label, package, version, adapter, supports, products, access, runtime,
  extensions}`. `version` is a **concrete** pin (a range would make the pin
  check meaningless), `package` is always in the `stactools-` namespace, and
  the import name both runtimes derive from it (`stactools-goes-glm` →
  `stactools.goes_glm`) is part of the contract — the image's build-time
  import smoke test uses exactly that string.
- `cases[]` — the ordinary `{name, config, app, pipeline}` format, run against
  ONE entry rather than the whole document.

The `app`/`pipeline` asymmetry holds with the writer being a person editing
the registry rather than a form: Zod rejects unknown keys, so a typo fails CI
at review time, while the Python reader ignores them, so a registry that grows
a key cannot brick a pipeline image built before it.

**The pin check** (`pin_drift` in the Python module, exercised by
`services/pipeline/tests/test_builtin_extractors.py`) compares the registry's
`package==version` pairs against `services/process-runtime/Dockerfile.stactools`
in both directions — a registry entry the image does not install, an image pin
the registry does not name, or a version that differs — so the two cannot
disagree about what a run will import. That file lands with X-2; until it
exists the check against the real Dockerfile skips and the drift logic itself
is covered against sample text.

**Packaging (settled by X-2 for the pipeline and runtime images).** Both
readers take a *document*, and the file reaches each image as a
`COPY --from=fixtures builtin-extractors.json` out of a **named build
context** pointing at this directory — compose `build.additional_contexts`
for the pipeline, `build-contexts` in `containers.yml`, and
`services/process-runtime/docker-bake.hcl` for the runtime images — with the
copy's path published in `STAC_HIGHER_BUILTIN_REGISTRY`, which both
`pipeline.process.builtin.load_builtin_registry` and the image's
`stac_higher_stactools.registry` read (falling back to the checkout when
unset). One file, no vendored copy to drift. The **app** (X-4) imports the
file at BUILD time (`app/src/lib/extractors/registry.ts`, bundled by Vite —
no runtime read, no env var), and `app/Dockerfile` copies it out of the same
`fixtures` context to the path that import resolves to before `npm run
build`, so `GET /api/extractors/builtin` serves exactly the registry the
image was built with.

The lead's curated set was fourteen packages. Three — `noaa-nwm`, `noaa-sst`
and `hls` — exist only as untagged GitHub repos under `stactools-packages`
and have never been published to PyPI, so they carry no pinnable release and
are not in the registry (I-107).

## Additional fixture styles (K queue, K-1)

- `hardware-profiles.json` — style `document`. `document` is a sample
  hardware-profile set (process-compute spec §3.2); `cases[]` are
  `{ name, document, app, pipeline }` over the profile-set parsers
  (`app/src/lib/processes/hardware.ts` `hardwareProfileSetSchema`, strict;
  `pipeline/process/hardware.py` `parse_hardware_profiles`, lenient — the
  established direction), where `"document": "$document"` means the
  top-level sample; `bounds_cases[]` are `{ name, hardware, memory_mb, app,
  pipeline, reason }` evaluated against the sample by
  `hardwareBoundsError()` / `check_hardware_bounds()` — `reason` is the
  message both sides produce (empty on accept). The deployment sets are
  NOT fixtures: `infra/hardware-profiles/{local,kind,eks}.json`.
  Since K-3, `bounds_cases[]` also carry non-numeric values (a string cpu,
  a boolean or fractional `gpu_count`, a fractional `memory_mb`): both
  checks refuse them with the same message before comparing bounds. Two
  K-3 `cases[]` pin the `backend.docker` block: opaque to the app (accept),
  parsed with the document by the pipeline, which rejects a malformed block
  (an unusable profile file requeues runs as infrastructure) and accepts an
  integral float `capacity`.
- `process-run-phase.json` (K-3) is style `pinned-enum`. `phases` is the
  `process_runs.phase` vocabulary in canonical order. Three things consume
  it: migration 029's CHECK constraint (`processes-migration.test.ts`), the
  app's `ProcessRunPhase` (`processes-run-phase.test.ts`) and the
  pipeline's `PHASES` in `pipeline/process/ledger.py`
  (`test_process_hardware.py`).
- `process-run-status.json` (K-4) is style `pinned-enum`. `statuses` is the
  `process_runs.status` vocabulary in canonical order (migration 031's
  `process_runs_status_check`, `processes-migration.test.ts`); `terminal`,
  `cancellable` and `cancel_channel` are the cancel verb's contract. The
  app's `ProcessRunStatus`, `CANCELLABLE_RUN_STATUSES` and
  `PROCESS_RUN_CANCEL_CHANNEL` (`contract-fixtures.test.ts`) and the
  pipeline's `STATUSES`, `TERMINAL_STATUSES`, `CANCELLABLE_STATUSES` and
  `CANCEL_CHANNEL` in `pipeline/process/ledger.py`
  (`test_contract_fixtures.py`) consume it.
- `ingest-file-status.json` (#75) is style `pinned-enum`. `statuses` is the
  `ingest_files.status` vocabulary in canonical order (migration 034's
  `ingest_files_status_check`); `alert_counted` is what `ingest_failed`
  counts; `operator_moves` are the app's retry and dismiss verbs on an
  ingest association's failed files. The app's `INGEST_FILE_STATUSES`,
  `ALERT_COUNTED_INGEST_STATUSES` and `INGEST_FILE_MOVES`
  (`contract-fixtures.test.ts`, which also checks migration 034's CHECK) and
  the pipeline's `STATUSES` / `STATUS_*` in `pipeline/ingest/repo.py`
  (`test_contract_fixtures.py`) consume it.
- `dispatch-dead-letters.json` (#252) is style `pinned-enum`. `reasons`,
  `parts` and `resolutions` are the vocabulary of
  `stac_higher.dispatch_dead_letters` (migration 036's CHECK lists), the
  stored record of catalog changes the dispatcher gave up on. The app's
  `DEAD_LETTER_REASONS`, `DEAD_LETTER_PARTS` and `DEAD_LETTER_RESOLUTIONS`
  in `lib/dispatch/dead-letters.ts` (`contract-fixtures.test.ts`, which also
  checks the migration) and the pipeline's `REASONS`, `PARTS` and
  `RESOLUTIONS` in `pipeline/dispatcher/repo.py`
  (`test_contract_fixtures.py`) consume it.
- `process-executor.json` (K-5) is style `pinned-enum`. `backends` is the
  `PROCESS_EXECUTOR` vocabulary (and what `process_runs.executor_backend`
  holds); `default` is the backend used when the variable is unset. The
  pipeline's `PROCESS_EXECUTORS` / `DEFAULT_PROCESS_EXECUTOR` in
  `pipeline/config.py` (`test_contract_fixtures.py`) and the app's
  `PROCESS_EXECUTOR_BACKENDS` / `DEFAULT_EXECUTOR_BACKEND` in
  `app/src/lib/processes/executor.ts` (`contract-fixtures.test.ts`) consume it.
- `process-check.json` (#55) is style `pinned-enum`. `statuses` is the
  `process_checks.status` vocabulary in canonical order (migration 022's
  CHECK); `terminal` is where the test-run card stops polling and the
  pipeline never rewrites a verdict; `result_keys` are a finished check's
  `result` keys, in order. The app's `PROCESS_CHECK_STATUSES`,
  `TERMINAL_CHECK_STATUSES` and `ProcessCheckResult` in
  `app/src/lib/processes/check-status.ts` (`contract-fixtures.test.ts`, which
  also checks the migration CHECK) and the pipeline's `CHECK_STATUSES`,
  `CHECK_TERMINAL`, `RESULT_KEYS` and `run_result` in
  `pipeline/process/checks.py` (`test_contract_fixtures.py`) consume it.

## Additional fixture styles (R queue, R-1/R-2)

- `process-credential-budget.json` — a settings contract (no `style` marker). It pins the deployment cap `PROCESS_MAX_CREDENTIAL_SECONDS` (unset = no limit), the grace setting `PROCESS_CREDENTIAL_GRACE_SECONDS` and its default (300 s), the deploy refusal (422, `code` `credential_budget_exceeded`) and the mint refusal's error. Each `cases[]` entry gives the three budget inputs and the cap, with `deploy_allowed` (the app's deploy gate, `app/src/lib/processes/credential-budget.ts`: `max_queue_wait_seconds + timeout_seconds + grace ≤ cap`) and `mint_allowed` (the pipeline's STS mint, `pipeline/process/credentials.py`, which since K-4 counts the same sum). Both suites check that the two agree on every case; vitest checks `deploy_allowed`, pytest checks `mint_allowed`. `parse_cases[]` (#157) are `{ name, variable, raw, result }`: the env value (`null` = unset) and either the parsed seconds (`null` = no limit) or `"reject"`, which both sides must raise with an error naming `variable`; `cap_min_seconds` is the cap's floor (the STS minimum). The app's `getMaxCredentialSeconds` / `getCredentialGraceSeconds` and the pipeline's `Settings.from_env` both consume them.

## Additional fixture styles (R queue, R-8)

- `process-k8s-cluster.json` is style `pinned-constants`: a flat set of values that two sides assert against their OWN constants or output, with no accept/reject cases. It pins what the Kubernetes executor and the Helm chart must agree on for the runs plane: the runs namespace, the run ServiceAccount, the pipeline's Role, the LocalQueue and ClusterQueue, Kueue's API version, the two priority classes and their values, K-6's three admission-policy names, the default-deny NetworkPolicy, the two run labels, and each allow policy's exact `matchLabels`. `mirrors` and `mirrorCases[]` (`ref` → `pulled`) pin the registry mirror rewrite. pytest (`test_contract_fixtures.py`) checks the executor's constants, `run_labels`, `isolation_problem`, `infra/kubernetes/pipeline-role.yaml`, `tests/_admission_rules.POLICIES`, `_parse_registry_mirrors` and `rewrite_image` over every case. vitest (`app/src/__tests__/helm/{runs,kueue,config}.test.ts`) checks the rendered chart: object names, labels and priorities, the `PROCESS_K8S_REGISTRY_MIRRORS` JSON, and the chart's own pull rewrite (`stac-higher.mirrorRef`) over the digest-pinned cases.

## Why `app` and `pipeline` expectations can differ

The contract is deliberately asymmetric. Zod is the **strict write gatekeeper**
(rejects unknown keys, enforces floors and cross-field rules) — nothing invalid
should ever reach the DB. The Python parsers are **lenient readers** that
re-apply defaults and coerce, so the pipeline stays robust against rows that
predate a default or were written by hand. Cases where the writer rejects but
the reader tolerates are annotated `"app": "reject", "pipeline": "accept"`.
Anything both sides must reject (missing/blank required fields, unknown enum
values, wrong container types) is `reject`/`reject` — those are the documents
that would otherwise become silently dead flows or a stalled dispatcher.

## Additional fixture styles (C queue, C-1)

- `image-status.json` is style `pinned-enum`. It holds the `container_images.status`, `image_scans.kind`/`.status` vocabularies, the statuses a new revision may snapshot (`deploy_statuses`) or a run may launch on (`launch_statuses`), and the deploy gate's four 422 reasons. Three things consume it: `app/src/lib/images/status.ts` (whose `IMAGE_STATUS_LABEL` must cover every status), `pipeline/images/status.py`, and migration 030's CHECK constraints (`images-migration.test.ts`).
- `image-reference.json` is style `grammar-cases`, like `staged-asset-href.json`. It pins the grammar of a STORED image reference (normalized, lowercase, with an explicit registry host and no tag or digest) and of a manifest digest (sha256 only). Both sides must agree on each `reference`/`digest` boolean. Consumers: `app/src/lib/images/reference.ts` and `pipeline/images/reference.py`.
- `image-policy.json` is style `document`. `document` must equal `infra/image-policy/default.json`. `cases[]` apply `patch` / `block_patch` / `remove` / `block_remove` to it and are run through `imagePolicySchema` (strict) and `parse_image_policy` (unknown keys ignored, otherwise strict). `registry_cases[]` pin the host-pattern rule on both sides: `*` is one DNS label, the host is case-folded, and a port matches literally. `evaluate_cases[]` are pytest-only (the pipeline is the only evaluator).
- `image-scan-result.json` is style `document`. It is the scanner's `result.json` (spec §6.4). A case is `doc` (used as-is), or `patch` merged onto `document` minus the `remove` keys. The pipeline parser is the STRICT side (untrusted input: `version == 1`, `top` ≤ 25, digests and the reference grammar). The app reader is lenient (a newer `version` and unknown keys pass). A failed scan is `{version, kind, reference, tag, error}`.
- `image-scan-diff.json` is style `producer-golden` (C-4). It is the diff the scan drain stores beside the verdict in `image_scans.result.diff` for a rescan (spec §8.2): `{previous_scan_id, new, resolved, newly_fixed, new_kev, verdict_changed, counts_delta}`. `given` holds patches over `image-scan-result.json`'s `document` for the previous and current scans, and pytest asserts `scan_diff(given)` equals `document`. `cases[]` (`patch`/`remove` over `document`) run through `parse_scan_diff` and the app's `imageScanDiffSchema`. Both ignore unknown keys. The comparison is over the summaries (`top` plus the complete `kev`), which is why `counts_delta` exists.
- `registry-connection-config.json` uses the ordinary `minimal`/`defaults`/`cases[]` format. It is the `registry` connection's `{host}`: strict and lowercase-only in `registryConfigSchema`, stripped and case-folded in `parse_registry_config`. Both validators reuse the image reference grammar's host fragment (`IMAGE_HOST_RE` in `reference.ts`/`reference.py`) rather than a separate host regex, so a single-label host such as `myregistry:5000` (no dot, not `localhost`) is rejected on both sides just as it would be as an image reference's registry host.

## Additional fixture styles (Z queue, Z-2)

- `cube-sink-config.json` uses the ordinary `minimal`/`defaults`/`cases[]` format. It is `stac_higher.cube_sinks.config` (virtual cube spec §3.1, ADR 0022): strict in `app/src/lib/cubes/schemas.ts` `cubeSinkConfigSchema`, lenient in `pipeline/cubes/config.py` `parse_cube_sink_config`. The reader ignores unknown keys and drops repeated names, but rejects everything that would make an append wrong: an unknown or reserved parser (`grib`), a `window` with neither bound, a bound out of range, and `append_dim` missing from `loadable_variables`. `window` is absent from `defaults` on purpose: no window means no trim and no GC.
- `cube-append-status.json` is style `pinned-enum`. It holds the `cube_appends.status` vocabulary, its terminal subset and the reason sets as the pipeline writes them: the closed `skip_reasons`; `appended_reasons` (`duplicate`: the step was already in the cube, a no-op that counts as appended); `failed_reasons` (the closed `crash_loop`, but a failed row may also carry free error text) with `failed_reason_max_chars` (500) as the text's cap. Three things consume it: `app/src/lib/cubes/status.ts` (whose label maps must cover every closed reason; unknown failed text is shown verbatim), `pipeline/cubes/config.py`, and migration 032's CHECK constraint (`cubes-migration.test.ts`, statuses only).
- `cube-maintenance-summary.json` is style `producer-shapes` (Z-8a, below). It is `stac_higher.cube_sinks.last_maintenance` (docs/monitoring.md "Cube repositories").

### `producer-shapes` — `cube-maintenance-summary.json`

A JSON column only the pipeline writes and only the app reads, so there is no pipeline reader to run accept/reject cases through. The cross-runtime check that can fail is on the *producer*, and the file pins both ends:

- Vocabulary lists — `statuses`, `attention`, `measure_reasons`, `publish_outcomes`, `size_kinds`, `gc_counts`, `duration_phases`. pytest (`test_contract_fixtures.py`) compares each with the constants in `pipeline/cubes/maintain.py`, so a new attention reason cannot land unpinned; vitest compares them with `app/src/lib/cubes/status.ts`.
- `documents` — named, illustrative summaries (`windowed`, `windowless`, `no_repository`, `failed`, `publish_failed`, `measure_failed`). pytest (`test_cube_maintenance_fixture.py`) drives each named scenario through the real `run_cube_maintain` / `run_cube_measure` and asserts the produced summary has the same key tree and JSON types as its document, and the same value for the enum-like fields (`status`, `attention`, `window`, `repository`, `healed`, `published`, `publish_outcome`, `trimmed`, `ledger_pruned`, `warn_bytes`). Timestamps, durations and byte counts are illustrative. vitest parses each document with `cubeMaintenanceSchema` and expects it back unchanged, so a key the reader forgot fails (the schema strips unknown keys).
- `cases[]` are app-only: `{ name, base, patch?, remove?, app }`, where the document `base` with `patch` merged over it and the `remove` keys deleted must be accepted or rejected (`app`) by `cubeMaintenanceSchema`. The reader is lenient where a newer writer could grow (unknown keys, attention reasons, publish outcomes and size kinds) and strict on `status` and on types.

A key is *absent* when the run never reached it (no repository, a failed run, a readout not landed yet) and `null` only where the document says so; the reader keeps the two apart.
