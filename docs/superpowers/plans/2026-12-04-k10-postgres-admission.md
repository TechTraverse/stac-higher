# K-10 · Process runs on Kubernetes without Kueue — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Tracking:** GitHub issue #270 (K-10) · epic #2 · **no migration**.

**Goal:** A setting `PROCESS_K8S_ADMISSION=kueue|postgres` (chart: `processRuns.admission`) lets the Kubernetes executor run with Postgres as the only queue: the claim admits each profile against a `backend.kubernetes.capacity`, Jobs carry no Kueue labels and are never suspended, no Workload is read or watched, image scans carry the default family's placement, the admission policies have a variant without the four Kueue rules, the chart renders no Kueue object, and the kind leg runs the executor in both modes. `kueue` stays the default and is unchanged.

**Architecture:** The claim already admits per profile under an advisory lock (`ProcessRepo._admit_and_claim`, K-3); only the source of the capacities changes, chosen by the executor instead of the `enforces_local_capacity` flag. The executor's mode is a constructor field read from settings. The Kueue-mode admission policy file stays byte-identical; the postgres variant is a second file that a static test proves equal to it minus four validations plus one. The chart picks objects and the policy file by mode. The kind workflow gains a matrix over the mode; the postgres leg installs no Kueue and gets a pgstac service so one test can drive claim → executor → reconcile.

**Tech Stack:** Python 3.13 pipeline (pytest, ruff), Helm chart (Go templates, `values.schema.json`, vitest render tests under `app/src/__tests__/helm/`), ValidatingAdmissionPolicy CEL, GitHub Actions kind leg. No new dependency.

**Spec:** `docs/superpowers/specs/2026-09-02-process-compute-k8s-kueue-design.md` §3.4, §7, §8 (amended in Task 6). Predecessor plans, read for names and rulings: `docs/superpowers/plans/2026-11-25-k5-kubernetes-executor.md`, `2026-11-26-k6-kueue-kind-ci.md`, `2026-11-26-r8-chart-process-runs.md`. Context: `infra/kubernetes/README.md`, `infra/kueue/README.md`, chart README "Process runs", `docs/ISSUES.md` I-178…I-196.

## Global Constraints

- **Worktree** `.claude/worktrees/k10-postgres-admission`, branch `feat/k10-postgres-admission`. `npm install` at the worktree root; `uv sync --extra dev` in `services/pipeline/`.
- **Gates per task:** pipeline: `uv run pytest -q` and `uv run ruff check .` in `services/pipeline/`; chart: `scripts/check-helm.sh` and `npm run verify` (runs the helm render suites); `infra/kueue/` or the new policy file: `scripts/check-kueue.sh`. Shell scripts: `bash -n`, and `shellcheck` if installed.
- **No local cluster, Docker, dev server or e2e.** `kind` is not installed; the kind leg runs only in CI on the PR, which is the real gate for Tasks 2, 3 and 5. Expect to iterate there. Never push; the lead pushes.
- **Kueue mode is unchanged.** Every file and render that exists today in `kueue` mode stays byte-identical, except where a task below says otherwise. `kueue` is the default everywhere.
- **Names:** setting `PROCESS_K8S_ADMISSION` (values `kueue`, `postgres`), `Settings.process_k8s_admission`; setting `PROCESS_K8S_SCAN_PLACEMENT`, `Settings.process_k8s_scan_placement`; chart value `processRuns.admission`; profile field `backend.kubernetes.capacity`; new policy file `infra/kubernetes/postgres-admission/admission-policy.yaml` (chart copy `infra/helm/stac-higher/files/kubernetes/postgres-admission/admission-policy.yaml`); new rule id `[no-kueue-keys]`; chart test values `infra/helm/stac-higher/tests/values/kind-postgres.yaml`; kind module `services/pipeline/tests/test_integration_kind_postgres.py`. Policy object names do not change between modes.
- **CEL:** Kubernetes compiles VAP CEL with homogeneous aggregate literals; wrap mixed-type list/map literal values in `dyn(...)` (see `stac-higher.runsPlacementsCel`).
- **Helm tests** never override a values key with `null` (CI's Helm 3.22 and 4.3 reject it against the schema).
- **Kind gate:** the JUnit gate fails on any skipped test and on a count below `KIND_MIN_TESTS`; kueue-only tests must not be *skipped* in the postgres leg; they live in a module that leg does not collect. `kind.yml`'s push and pull_request path lists stay identical.
- **Every admission rule** has a rule id, a violating mutation in `tests/_admission_rules.py`, a pure twin in `tests/test_kubernetes_rbac.py` and a kind case; the static tests require them to agree.
- **Public repo:** no account id, hostname, cluster name, private repository or person in any file, commit or PR text.
- **Docs** never carry status language. Commit after every task; messages end with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.

## Decisions (made for this plan; the PR lists them)

- **D1 Capacity source.** `backend.kubernetes.capacity`: positive integer or null (null = unbounded, as `backend.docker.capacity`). Used only in `postgres` mode. The chart derives it per profile in postgres mode as `floor(min(quota.cpu / cpu.max, quota.memoryGi·1024 / memory_mb.max, quota.gpus / gpu_count.max when the profile has GPUs))` of the profile's family, so concurrent runs of one profile at their maximum size fit the family quota; in kueue mode the chart emits no `capacity` key (the render is unchanged). Two profiles in one family each get their own count; their sum can exceed the quota, and the excess waits as *Waiting for a node* (row 15) bounded by the NodePool limits. Recorded in `docs/ISSUES.md`. **(Amended in review.)** A family may state `capacity` (integer ≥ 1) explicitly; it wins over the derivation, so a family on node pools the chart does not own (K-11, #271) states a number instead of relying on a quota that means nothing physical. A derivation that yields 0 (a GPU profile on a family with zero GPU quota, or fractional maxima that floor to 0) fails the render naming the family, the profile and the key, never a capacity of 0.
- **D2 Executor capacity hook.** `Executor.claim_capacities(profiles: HardwareProfileSet) -> dict[str, int | None] | None` replaces the `enforces_local_capacity` ClassVar: Docker and memory executors return `docker_capacities(profiles)`; Kubernetes returns None in `kueue` mode and `kubernetes_capacities(profiles)` in `postgres` mode. The extractor pool (`extract_capacity`) is unchanged.
- **D3 Scan placement.** `PROCESS_K8S_SCAN_PLACEMENT`: a JSON object with the `node_selector`, `tolerations`, `runtime_class` keys of `backend.kubernetes` (validated by the same code), default none. Applied to profile-less specs (image scans) in `postgres` mode only; setting it in `kueue` mode fails startup (K-11, #271, may lift that). The chart renders it from `processRuns.defaultFamily`'s derived block in postgres mode.
- **D4 Policy variant.** `infra/kueue/common/admission-policy.yaml` is unchanged. The postgres file holds the same three policies and bindings; its Job policy lacks `[queue-label]`, `[priority-class]`, `[kueue-keys]` and `[suspended]` and adds `[no-kueue-keys]`: no label or annotation in the `kueue.x-k8s.io` domain (or a subdomain) on the Job or its pod template. A mismatch between pipeline mode and cluster mode is then refused at create, in both directions (`[queue-label]` refuses a postgres-mode Job; `[no-kueue-keys]` refuses a kueue-mode Job).
- **D5 Placement policy.** In postgres mode the chart's `stac-higher-runs-placement` drops the "a scan may carry no placement" branch: every run Job, scans included, carries exactly one family's placement (a family with no dedicated nodes has the empty placement, so kind is unaffected).
- **D6 RBAC (amended in review).** In postgres mode the pipeline's Role carries no `kueue.x-k8s.io` grant: `infra/kubernetes/postgres-admission/pipeline-role.yaml` is `pipeline-role.yaml` minus exactly those rules (a static test proves it), the necessity and sufficiency tests run in both modes, and the chart and the postgres kind setup use the variant.
- **D7 No preemption or priorities in postgres mode.** Documented in spec §7, the chart README, `docs/FEATURES.md` and `docs/ISSUES.md`.

## Review Focus

1. **Mode mismatch between pipeline and cluster** (pipeline `kueue`, cluster rendered for `postgres`, or the reverse): the first Job is refused with a rule id and the run dies naming it, never a silent hang. Pinned by Task 3's kind cases and Task 4's render check of `pipeline.env.PROCESS_K8S_ADMISSION`.
2. **A hand-made profile file without `backend.kubernetes.capacity` in postgres mode:** runs are unbounded, as on Docker with no capacity; the chart always derives one. Pinned by a Task 1 unit test (null → no gating) and the docs.
3. **A run submitted in kueue mode still in flight when the deployment switches to postgres** (a suspended Job with no Workload watch): it reads `pending_capacity` forever. Covered by I-182 (switching strands runs); Task 6 adds the admission mode to I-182's wording. No code.
4. **The one-slot profile under concurrent claims** (tick and run-now racing): the advisory lock admits exactly one. Pinned by Task 1's pgstac test with a kubernetes capacity of 1.
5. **A scan in postgres mode on dedicated, tainted runs nodes:** it must carry the default family's label and toleration or it never schedules. Pinned by Task 2's manifest test and Task 4's render test of `PROCESS_K8S_SCAN_PLACEMENT`.

---

### Task 1: Settings, profile capacity and the claim's capacity source

**Files:**
- Modify: `services/pipeline/src/pipeline/config.py` (parse `PROCESS_K8S_ADMISSION`, `PROCESS_K8S_SCAN_PLACEMENT`; document both in the module docstring next to `PROCESS_K8S_DEFAULT_QUEUE`)
- Modify: `services/pipeline/src/pipeline/process/hardware.py` (`KubernetesBackend.capacity`, parse it; `kubernetes_capacities`; expose a placement parser for D3)
- Modify: `services/pipeline/src/pipeline/process/executor.py`, `docker_executor.py`, `memory_executor.py`, `kubernetes_executor.py` (D2), `services/pipeline/src/pipeline/jobs/process.py` (`_claim_admission`)
- Modify: `infra/hardware-profiles/kind.json` (`"capacity": 1` on `standard`), `tests/contract-fixtures/hardware-profiles.json` if it carries `backend.kubernetes` (keep the app side passing: run `npm run verify`)
- Test: `services/pipeline/tests/test_config.py` (or the module that tests `PROCESS_K8S_*` today), `test_hardware_profiles.py` (or equivalent), `test_process_capacity.py`, `test_integration_process_capacity.py`

**Interfaces:**
- Produces: `Settings.process_k8s_admission: Literal["kueue", "postgres"]` (default `"kueue"`); `Settings.process_k8s_scan_placement: KubernetesBackend | None` (None when unset); `KubernetesBackend.capacity: int | None = None`; `hardware.kubernetes_capacities(profiles: HardwareProfileSet) -> dict[str, int | None]`; `hardware.parse_scan_placement(raw: str) -> KubernetesBackend` (only `node_selector`, `tolerations`, `runtime_class` allowed; any other key is an error); `Executor.claim_capacities(self, profiles: HardwareProfileSet) -> dict[str, int | None] | None`; `KubernetesExecutor.admission: str` (set in `from_settings`).

- [ ] **Step 1: Failing tests.** Config: unset → `"kueue"`; `"postgres"` → `"postgres"`; `"Kueue"`, `"none"`, `""`-with-spaces → `SettingsError` naming `PROCESS_K8S_ADMISSION` and both allowed values (follow how `PROCESS_EXECUTOR`'s unknown value fails). `PROCESS_K8S_SCAN_PLACEMENT='{"node_selector":{"stac-higher.io/flavor":"cpu-default"},"tolerations":[{"key":"stac-higher.io/runs","operator":"Equal","value":"true","effect":"NoSchedule"}]}'` with postgres → parsed block; with kueue → error naming both settings; invalid JSON, a `queue` or `capacity` key, a bad toleration → error. Hardware: `capacity` absent/null → None; `2` and `2.0` → 2; `0`, `-1`, `1.5`, `"2"` → `HardwareProfileError` naming the profile and `backend.kubernetes.capacity`. `kubernetes_capacities` maps every profile id. Claim: `_claim_admission` with a Kubernetes executor in kueue mode returns `capacities=None`; in postgres mode `{"standard": 1}` for `kind.json`; Docker unchanged.
- [ ] **Step 2: Run them; they fail.** `uv run pytest -q tests/<the modules above>`.
- [ ] **Step 3: Implement.** Remove `enforces_local_capacity` and replace every reader with `claim_capacities` (grep the tests too). Keep the docstrings' K-ids style.
- [ ] **Step 4: pgstac test.** In `test_integration_process_capacity.py`, add `test_a_kubernetes_profile_with_one_slot_admits_one_run` mirroring the existing Docker one-slot test but with `capacities=kubernetes_capacities(...)` and `backend="kubernetes"`: two queued runs on `standard`, one claim succeeds, the other is `queued` with `phase='pending_capacity'` and the `capacity_detail` text. (It runs in CI's pgstac job; locally it skips without a database — say so in the report.)
- [ ] **Step 5: Gates.** `uv run pytest -q && uv run ruff check .`; `npm run verify` if a contract fixture changed. All pass.
- [ ] **Step 6: Commit** `K-10: PROCESS_K8S_ADMISSION and backend.kubernetes.capacity; the executor names the claim's capacities`.

### Task 2: The executor in postgres mode

**Files:**
- Modify: `services/pipeline/src/pipeline/process/kubernetes_manifests.py` (`JobContext` gains `admission: str = "kueue"` and `scan_placement: KubernetesBackend | None = None`; `build_job` omits `QUEUE_LABEL` and `PRIORITY_LABEL` in postgres mode; `_block` returns `ctx.scan_placement` for a profile-less spec in postgres mode)
- Modify: `services/pipeline/src/pipeline/process/kubernetes_executor.py` (postgres mode: `status()` never reads a Workload; `watch()` never lists or watches Workloads; module docstring names both modes)
- Modify: `services/pipeline/tests/_fake_kube.py` only if its `kueue=False` path lacks something the tests need
- Test: `test_kubernetes_manifests.py`, `test_kubernetes_executor.py`, `test_kubernetes_executor_watch.py`, `test_kubernetes_rbac.py`

**Interfaces:**
- Consumes: Task 1's settings and `KubernetesBackend`.
- Produces: `build_job(spec, *, name, ctx, pull_secret)` signature unchanged; postgres-mode Jobs have no `kueue.x-k8s.io/*` key anywhere and no `spec.suspend`.

- [ ] **Step 1: Failing tests.** Manifests: postgres-mode process Job has the run labels and no Kueue label; kueue-mode Job is byte-identical to today's (compare with the existing expected dict); postgres-mode scan Job carries the scan placement's `nodeSelector`/`tolerations`/`runtimeClassName`; kueue-mode scan Job carries none (unchanged). Executor against the fake with `fake.kueue = False` and postgres mode: submit → `starting`, pod runs → `running`, exit 0 → `exited`; `status()` issues no request under `/apis/kueue.x-k8s.io/` (assert on the fake's request log); `watch()` opens only the Job watch. RBAC: `test_kubernetes_rbac.py` checks every Job the executor builds in postgres mode against the postgres rule set (Task 3 adds the rule set; until then, against the kueue rules minus the four, and Task 3 switches it to the registry).
- [ ] **Step 2: Run; they fail.**
- [ ] **Step 3: Implement.** `from_settings` passes `admission` and `scan_placement` into the executor and its `JobContext`.
- [ ] **Step 4: Gates** `uv run pytest -q && uv run ruff check .`: pass.
- [ ] **Step 5: Commit** `K-10: in postgres mode the executor submits plain Jobs and reads no Workload`.

### Task 3: The postgres-mode admission policy

**Files:**
- Create: `infra/kubernetes/postgres-admission/admission-policy.yaml`
- Modify: `services/pipeline/tests/_admission_rules.py` (each rule records the modes it applies to: `("kueue", "postgres")`, `("kueue",)` for the four, `("postgres",)` for `[no-kueue-keys]`; its violation for `[no-kueue-keys]` adds `kueue.x-k8s.io/queue-name` to a postgres-mode Job)
- Modify: `services/pipeline/tests/test_kubernetes_rbac.py` (the pure twin of `[no-kueue-keys]`; twins evaluated per mode), the static test module that ties CEL to twins today (`test_kueue_manifests.py`), `scripts/check-kueue.sh` (kubeconform the new file too)
- Modify: `infra/kubernetes/README.md` (the directory's second admission file; `kubectl apply -f infra/kubernetes/` still applies only the five objects)

**Interfaces:**
- Produces: the file path above; `_admission_rules.RULES` entries with a `modes` field; a helper `rules_for(mode: str)` used by Tasks 2 and 5.

- [ ] **Step 1: Failing static tests** in the module that already parses `infra/kueue/common/admission-policy.yaml`: `test_the_postgres_policy_is_the_kueue_policy_without_its_kueue_rules` — parse both files; the pod-updates and secrets policies and every binding are equal; the Job policy is equal except `validations`, where postgres = kueue minus the four rule ids plus exactly one `[no-kueue-keys]` validation, order otherwise preserved. Every rule id in the postgres file is in `_admission_rules` with `postgres` in its modes, and vice versa.
- [ ] **Step 2: Run; they fail.**
- [ ] **Step 3: Write the file** (copy, delete the four validations, add `[no-kueue-keys]`: no key of `object.metadata.labels`, `object.metadata.annotations`, `object.spec.template.metadata.labels` or `.annotations` equal to or ending in `kueue.x-k8s.io/…` domain, i.e. whose prefix before `/` is `kueue.x-k8s.io` or ends with `.kueue.x-k8s.io`; message `"[no-kueue-keys] A run Job may carry no kueue.x-k8s.io label or annotation: this namespace's runs are admitted by the pipeline, not Kueue."`). Reuse `[kueue-keys]`' CEL shape so both compile the same way.
- [ ] **Step 4: Gates** `uv run pytest -q && uv run ruff check .`; `scripts/check-kueue.sh`: pass.
- [ ] **Step 5: Commit** `K-10: an admission policy variant for runs admitted by Postgres`.

### Task 4: The chart in postgres mode

**Files:**
- Modify: `infra/helm/stac-higher/values.yaml` (`processRuns.admission: kueue # kueue | postgres -> PROCESS_K8S_ADMISSION (pipeline); postgres: no Kueue objects, capacity from the family quota (README "Process runs")`), `values.schema.json` (enum)
- Create: `infra/helm/stac-higher/files/kubernetes/postgres-admission/admission-policy.yaml` (byte copy of Task 3's file)
- Modify: `templates/config-env.yaml` (pipeline `PROCESS_K8S_ADMISSION`; in postgres mode `PROCESS_K8S_SCAN_PLACEMENT` = the default family's derived block's `node_selector`, `tolerations`, `runtime_class` as JSON; omit `PROCESS_K8S_DEFAULT_QUEUE` in postgres mode only if the executor would otherwise need it — it does not), `templates/runs-kueue.yaml` and `templates/runs-cluster-kueue.yaml` (render nothing Kueue in postgres mode: LocalQueue, WorkloadPriorityClasses, ResourceFlavors, ClusterQueue), the template that renders K-6's admission policies (pick the file by mode via `stac-higher.runsCommonFile` or a sibling helper), `templates/runs-placement-policy.yaml` / `_runs.tpl` `stac-higher.runsPlacementCel` (D5), `_runs.tpl` `stac-higher.runsBackendBlock` (D1: `capacity` only in postgres mode; needs the profile's maxima, so compute it where profiles meet families, `stac-higher.runsProfileDoc`), `stac-higher.validateRuns` (fail when `pipeline.env.PROCESS_K8S_ADMISSION` is set and differs from `processRuns.admission`; fail when `processRuns.admission` is postgres and `pipeline.env.PROCESS_K8S_SCAN_PLACEMENT` is set)
- Create: `infra/helm/stac-higher/tests/values/kind-postgres.yaml` (kind-kueue.yaml's values plus `processRuns.admission: postgres`)
- Test: `app/src/__tests__/helm/kueue.test.ts`, `runs.test.ts`, `pipeline.test.ts` (or `config.test.ts`), `readme.test.ts` if it pins README text; `scripts/check-helm.sh` scenarios if it enumerates values files
- Modify: `templates/runs-rbac.yaml` (postgres mode: the Role from the variant, with a drift test against `infra/kubernetes/postgres-admission/pipeline-role.yaml`), `values.yaml`/schema (`processRuns.families.<name>.capacity`: integer ≥ 1 or absent)
- Modify: chart `README.md` "Process runs": the mode, what each renders, capacity derivation and the explicit `capacity`, no preemption or priorities, Kueue not a prerequisite in postgres mode; which cluster-scoped objects postgres mode still needs (the admission policies, their bindings and the placement policy) and that `clusterObjects: false` leaves them to whoever owns cluster-scoped objects

**Interfaces:**
- Consumes: Task 3's file; Task 1's setting names; profile field `capacity`.

- [ ] **Step 1: Failing render tests.** Default render (kueue) is unchanged: existing snapshots/drift tests pass untouched. Postgres render: no object with `apiVersion` starting `kueue.x-k8s.io/`; the Job admission policy equals the carried postgres file with the namespace and identities substituted (drift test against `infra/kubernetes/postgres-admission/`); the placement policy's CEL has no scan-without-placement branch; every profile's `backend.kubernetes.capacity` equals D1's formula (default `eks-cpu.json` profiles against `cpu-default`'s quota; one GPU-family case from `gpu-family.yaml`); pipeline env has `PROCESS_K8S_ADMISSION=postgres` and `PROCESS_K8S_SCAN_PLACEMENT` equal to `cpu-default`'s placement. Failures: `processRuns.admission: other` refused by the schema; `pipeline.env.PROCESS_K8S_ADMISSION: kueue` with `admission: postgres` refused with a message naming both; a supplied profile document whose `backend.kubernetes` lacks the derived `capacity` in postgres mode refused (the existing equality rule); a family with explicit `capacity: 3` gives its profiles 3; `capacity: 0` refused by the schema; a GPU profile mapped to a family with `quota.gpus: 0` and no explicit capacity refused naming the family and `capacity`; postgres Role has no `kueue.x-k8s.io` rule and equals the variant file.
- [ ] **Step 2: Run; they fail.** `npm run verify` (or the helm vitest project alone).
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Gates** `scripts/check-helm.sh` and `npm run verify`: pass.
- [ ] **Step 5: Commit** `K-10: the chart's postgres admission mode renders no Kueue object`.

### Task 5: The kind leg in both modes

**Files:**
- Modify: `scripts/kind-up.sh` (`scripts/kind-up.sh <out-dir> [kueue|postgres]`, default kueue; postgres: no Kueue install, applies `infra/kubernetes/` then `infra/kubernetes/postgres-admission/`, renders the placement policy with `tests/values/kind-postgres.yaml`, waits only for policies (no queues); its enforcement probe uses a violation both modes refuse (a Job without `serviceAccountName`, refused by `[service-account]`); writes `PROCESS_K8S_ADMISSION` and, in postgres mode, `DATABASE_URL` to `kind.env` when the caller exports it)
- Modify: `.github/workflows/kind.yml` (matrix `admission: [kueue, postgres]` on the cluster job, job name includes it; postgres leg: a `pgstac` service container exactly as `ci.yml`'s pipeline job (same pinned image, port, credentials), Node setup + `npm ci` + `npm run db:migrate` as `ci.yml` does, then pytest on `test_integration_kind_executor.py test_integration_kind_postgres.py`; kueue leg unchanged: `test_integration_kind_executor.py test_integration_kind_kueue.py`; `KIND_MIN_TESTS` per leg from the matrix; add `infra/kubernetes/postgres-admission/**` is covered by `infra/kubernetes/**` — add `infra/helm/stac-higher/tests/values/kind-postgres.yaml` and the new test module to BOTH path lists; evidence/diagnostics artifact names include the mode)
- Modify: `services/pipeline/tests/_kind.py` (`ADMISSION = os.environ.get("PROCESS_K8S_ADMISSION", "kueue")`; `executor()`/`settings()` pass it; `clean_namespace()` skips Workloads in postgres mode)
- Modify: `services/pipeline/tests/test_integration_kind_executor.py` (move every test that needs Kueue — at least `test_kueue_serves_the_executors_api_version` and `test_a_fresh_submission_reads_waiting_until_kueue_has_its_workload`; audit the rest — into `test_integration_kind_kueue.py`; the remaining tests pass in both modes)
- Create: `services/pipeline/tests/test_integration_kind_postgres.py`
- Modify: `scripts/kind-diagnostics.sh` if it fails without Kueue's CRDs

**Interfaces:**
- Consumes: Tasks 1–4. `_admission_rules.rules_for(mode)`.

- [ ] **Step 1: Write `test_integration_kind_postgres.py`** (module-level `pytestmark = _kind.skip_unless_kind`, `_kind.require()`, plus a module guard that fails — not skips — when `_kind.ADMISSION != "postgres"` or `DATABASE_URL` is unset): `test_kueue_is_not_installed` (no `kueue.x-k8s.io` API group); `test_a_scan_carries_the_default_familys_placement_and_runs` (scan spec, exits 0, its pod's nodeSelector/tolerations equal the configured scan placement); `test_each_job_rule_refuses_its_violation[rule]` parametrized over `rules_for("postgres")` and `test_each_secret_rule_refuses_its_violation`, as the kueue module does; `test_a_kueue_labelled_job_is_refused` (`[no-kueue-keys]`, the mode-mismatch case); `test_the_charts_placement_policy_refuses_a_scan_without_placement` only if the kind family has a non-empty placement — it does not, so instead `test_the_charts_placement_policy_refuses_a_foreign_placement`; `test_a_second_run_on_a_one_slot_profile_waits_then_starts` — with the pgstac DB: seed two queued runs on `standard` (reuse the seeding helpers of `test_integration_process_capacity.py`), claim with `claim_capacities` of a postgres-mode executor, submit the claimed one; the second claim returns nothing and the row reads `phase='pending_capacity'` with the capacity detail ("Waiting for capacity" in the UI); after the first run exits and is recorded, the second claims and reaches `running`. Run, cancel and timeout are covered by `test_integration_kind_executor.py` running in this leg.
- [ ] **Step 2: Local checks.** `uv run pytest -q` (kind modules skip locally), `uv run ruff check .`, `bash -n scripts/kind-up.sh`, `shellcheck` if present, `npx --yes @action-validator/cli .github/workflows/kind.yml` or `actionlint` if installed. Count the tests each leg collects (`KIND_INTEGRATION=1` is not available locally; count by reading the modules and parametrize lists) and set `KIND_MIN_TESTS` per leg; the kueue leg's number changes only by moved-in tests (none lost).
- [ ] **Step 3: Commit** `K-10: the kind leg runs the executor with and without Kueue`.

### Task 6: Docs

**Files:** `docs/superpowers/specs/2026-09-02-process-compute-k8s-kueue-design.md` (§7 opening: Kueue is optional; a new §7.5 "Without Kueue: Postgres admits", D1–D7 in prose; §8 the second kind leg), `docs/FEATURES.md` (the process-compute entry: the mode, entry points `PROCESS_K8S_ADMISSION`, `processRuns.admission`), `infra/kueue/README.md` (one paragraph: not needed in postgres mode, pointer to the variant), `docs/ISSUES.md` (new entry in the K section: no priorities or preemption in postgres mode; per-profile capacity can sum past the family quota (D1); nothing on the cluster bounds the count of Jobs the pipeline identity creates beyond the NodePool limits, unlike Kueue's quota (I-184 cross-reference); amend I-195 (postgres mode places scans by `PROCESS_K8S_SCAN_PLACEMENT`), I-182 (switching the admission mode strands runs in flight), I-190 (postgres mode renders no Kueue cluster object))

- [ ] **Step 1: Write the docs.** No status words ("done", "now", "landed").
- [ ] **Step 2: Gates** `npm run verify` (readme tests) pass.
- [ ] **Step 3: Commit** `K-10: docs for the postgres admission mode`.

### Lead steps (not a subagent's)

Push, open the PR (`Closes #270`), iterate on CI until every check is green including both kind legs, run a whole-branch review, hand the PR to the reviewing session.
