// @vitest-environment node
// K-10 (#270): processRuns.admission: postgres — Postgres, not Kueue, admits process runs. The chart renders no
// Kueue object, K-10's admission-policy and Role variants, a placement policy without the scan-without-placement
// branch, every profile's backend.kubernetes.capacity and the pipeline's PROCESS_K8S_ADMISSION and
// PROCESS_K8S_SCAN_PLACEMENT. Plan docs/superpowers/plans/2026-12-04-k10-postgres-admission.md (D1, D3–D6, Task 4).
import { readFileSync, readdirSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import { parse } from "yaml";
import {
  CHART_DIR,
  REPO_DIR,
  VALUES_DIR,
  helmReady,
  loadYamlDir,
  renderChart,
  scenario,
  stripChartMetadata,
} from "../../../../infra/helm/stac-higher/tests/render.mjs";
import { hardwareProfileSetSchema } from "@/lib/processes/hardware";
import { GPU_FAMILY, GPU_PROFILE, asLegacy, release } from "./runs-fixtures";

type Doc = any;
type Opts = Parameters<typeof renderChart>[0];
const PG = { processRuns: { admission: "postgres" } };
/** Deep merge of plain objects (arrays and scalars replaced), as Helm merges values. */
function merge(a: any, b: any): any {
  if (!a || typeof a !== "object" || Array.isArray(a) || !b || typeof b !== "object" || Array.isArray(b)) return b;
  const out = { ...a };
  for (const [k, v] of Object.entries(b)) out[k] = k in a ? merge(a[k], v) : v;
  return out;
}
const pg = (values: object = {}) => merge(PG, values);
const base = (values: object): Opts => ({ valuesFiles: scenario("base"), values });
function render(values: object = {}, scen = "base"): Doc[] {
  const r = renderChart({ valuesFiles: scenario(scen), values });
  expect(r.ok, r.stderr).toBe(true);
  return r.docs;
}
function fails(values: object, ...needles: string[]) {
  const r = renderChart(base(values));
  expect(r.ok, `expected a failure naming ${needles.join(", ")}`).toBe(false);
  for (const n of needles) expect(r.stderr).toContain(n);
}
const configMap = (docs: Doc[], suffix: string) =>
  docs.find((d) => d.kind === "ConfigMap" && d.metadata.name === `stac-higher-${suffix}`);
const pipelineEnv = (docs: Doc[]) => configMap(docs, "env-pipeline").data;
const profilesOf = (docs: Doc[]) => JSON.parse(configMap(docs, "config-files").data["hardware-profiles.json"]);
const profile = (doc: any, id: string) => doc.profiles.find((p: any) => p.id === id);
const byKey = (docs: Doc[]) => Object.fromEntries(docs.map((d) => [`${d.kind}/${d.metadata.namespace ?? ""}/${d.metadata.name}`, d]));

const FIXTURE = JSON.parse(readFileSync(join(REPO_DIR, "tests/contract-fixtures/process-k8s-cluster.json"), "utf8"));
const EKS_CPU = JSON.parse(readFileSync(join(CHART_DIR, "files/hardware-profiles/eks-cpu.json"), "utf8"));
const KIND_JSON = JSON.parse(readFileSync(join(REPO_DIR, "infra/hardware-profiles/kind.json"), "utf8"));
/** K-10 review: in postgres admission mode the derived block has no queue (run Jobs name none), so the postgres
 * render reproduces kind.json without it; kind.json keeps its queue for the kueue leg (kueue.test.ts). */
const KIND_JSON_POSTGRES = (() => {
  const doc = structuredClone(KIND_JSON);
  for (const p of doc.profiles) delete p.backend.kubernetes.queue;
  return doc;
})();
/** The pipeline's default image-scan concurrency (the chart's ResourceQuota headroom when pipeline.env sets none). */
const PIPELINE_SCAN_CONCURRENCY = Number(
  /^DEFAULT_IMAGE_SCAN_CONCURRENCY = (\d+)$/m.exec(readFileSync(join(REPO_DIR, "services/pipeline/src/pipeline/config.py"), "utf8"))?.[1],
);
const IMAGE_POLICY = JSON.parse(readFileSync(join(CHART_DIR, "files/image-policy/default.json"), "utf8"));
const PG_DIR = join(REPO_DIR, "infra/kubernetes/postgres-admission");
const PLACEMENT = "stac-higher-runs-placement";
const RUNS_TOLERATION = { key: "stac-higher.io/runs", operator: "Equal", value: "true", effect: "NoSchedule" };
const DEFAULT_QUOTA = { cpu: 16, memoryGi: 64, gpus: 0 };

const gpuDoc = (gpu: object = GPU_PROFILE) => ({ version: 1, profiles: [...EKS_CPU.profiles, gpu] });
const gpuValues = (extra: object = {}) =>
  pg({
    config: { hardwareProfiles: gpuDoc() },
    processRuns: { families: { "gpu-l4": GPU_FAMILY }, profileFamilies: { "gpu-l4": "gpu-l4" }, ...extra },
  });

/** Plan D1: floor(min(quota.cpu / cpu.max, quota.memoryGi·1024 / memory_mb.max, quota.gpus / gpu_count.max)). */
function derived(p: any, q: { cpu: number; memoryGi: number; gpus?: number }): number {
  const ratios = [q.cpu / p.cpu.max, (q.memoryGi * 1024) / p.memory_mb.max];
  if (p.gpu_count) ratios.push((q.gpus ?? 0) / p.gpu_count.max);
  return Math.floor(Math.min(...ratios));
}

/** The objects K-10's infra/kubernetes/postgres-admission/ holds, as the chart renders them. */
const variantObjects = (docs: Doc[]) =>
  docs.filter(
    (d) =>
      (["ValidatingAdmissionPolicy", "ValidatingAdmissionPolicyBinding"].includes(d.kind) && d.metadata.name !== PLACEMENT) ||
      (d.kind === "Role" && d.metadata.namespace === FIXTURE.namespace),
  );
const placementVap = (docs: Doc[]) => docs.find((d) => d.kind === "ValidatingAdmissionPolicy" && d.metadata.name === PLACEMENT);
const placementList = (docs: Doc[]) =>
  JSON.parse(placementVap(docs).spec.variables.find((v: any) => v.name === "allowed").expression.replace(/dyn\(/g, "").replace(/\)/g, ""));

describe("postgres admission: carried files", () => {
  it("the chart's copy of the postgres admission policy is byte-identical", () => {
    const copy = join(CHART_DIR, "files/kubernetes/postgres-admission");
    expect(readdirSync(copy)).toEqual(["admission-policy.yaml"]);
    const want = readFileSync(join(PG_DIR, "admission-policy.yaml"));
    expect(readFileSync(join(copy, "admission-policy.yaml")).equals(want)).toBe(true);
  });

  it("kind-postgres.yaml is kind-kueue.yaml plus the mode, kind.json's capacity and the existing-pool family, minus the queue", () => {
    const kueue = parse(readFileSync(join(VALUES_DIR, "kind-kueue.yaml"), "utf8"));
    const postgres = parse(readFileSync(join(VALUES_DIR, "kind-postgres.yaml"), "utf8"));
    expect(postgres.processRuns.admission).toBe("postgres");
    expect(postgres.config.hardwareProfiles).toEqual(KIND_JSON_POSTGRES);
    // K-11 (plan D8): the postgres leg's explicit family, which states its capacity (plan D4). The kueue values have
    // none: beside cpu-default (no labels, no taints) Kueue could assign its runs cpu-default's flavor.
    expect(postgres.processRuns.families["existing-pool"].capacity).toBe(1);
    expect(kueue.processRuns.families).not.toHaveProperty("existing-pool");
    delete postgres.processRuns.families["existing-pool"];
    delete postgres.processRuns.admission;
    for (const p of postgres.config.hardwareProfiles.profiles) delete p.backend.kubernetes.capacity;
    for (const p of kueue.config.hardwareProfiles.profiles) delete p.backend.kubernetes.queue;
    expect(postgres).toEqual(kueue);
  });
});

describe.skipIf(!helmReady())("postgres admission: objects", () => {
  it("renders no Kueue object, in any configuration", () => {
    for (const values of [pg(), gpuValues(), pg({ processRuns: { clusterObjects: false } })]) {
      const docs = render(values);
      expect(docs.filter((d) => String(d.apiVersion).startsWith("kueue.x-k8s.io/")).map((d) => d.kind)).toEqual([]);
      expect(docs.filter((d) => ["LocalQueue", "WorkloadPriorityClass", "ResourceFlavor", "ClusterQueue"].includes(d.kind))).toEqual([]);
    }
    for (const scen of ["kind-postgres"]) {
      expect(render({}, scen).filter((d) => String(d.apiVersion).startsWith("kueue.x-k8s.io/"))).toEqual([]);
    }
  });

  it("the admission policies and the Role equal infra/kubernetes/postgres-admission (plan D4, D6)", () => {
    const want = loadYamlDir(PG_DIR);
    const got = variantObjects(render(pg())).map(stripChartMetadata);
    expect(byKey(got)).toEqual(byKey(want));
    expect(got).toHaveLength(want.length);
    const role = got.find((d: Doc) => d.kind === "Role");
    expect(role.rules.flatMap((r: any) => r.apiGroups)).not.toContain("kueue.x-k8s.io");
  });

  it("a second release's policies and Role equal infra/kubernetes/postgres-admission modulo its names (R-12)", () => {
    const want = loadYamlDir(PG_DIR);
    const r = renderChart(release("second", pg()));
    expect(r.ok, r.stderr).toBe(true);
    const got = variantObjects(asLegacy(r.docs.map(stripChartMetadata), "second") as Doc[]);
    expect(byKey(got)).toEqual(byKey(want));
    expect(got).toHaveLength(want.length);
  });

  it("the policies and the Role follow the namespace and the pipeline identity", () => {
    const docs = render(pg({ processRuns: { namespace: "other-jobs" }, identity: { serviceAccounts: { pipeline: "p2" } } }));
    for (const b of docs.filter((d) => d.kind === "ValidatingAdmissionPolicyBinding")) {
      expect(b.spec.matchResources.namespaceSelector.matchLabels, b.metadata.name).toEqual({ "kubernetes.io/metadata.name": "other-jobs" });
    }
    const upd = docs.find((d) => d.kind === "ValidatingAdmissionPolicy" && d.metadata.name === "stac-higher-runs-pod-updates");
    expect(upd.spec.matchConditions[0].expression).toBe("request.userInfo.username == 'system:serviceaccount:stac-higher:p2'");
    expect(docs.find((d) => d.kind === "Role").metadata.namespace).toBe("other-jobs");
  });

  it("names follow the fixture: the same policies as kueue mode", () => {
    const docs = render(pg());
    const vaps = docs.filter((d) => d.kind === "ValidatingAdmissionPolicy").map((d) => d.metadata.name);
    expect(vaps).toEqual([...FIXTURE.admissionPolicies, PLACEMENT]);
    const jobs = docs.find((d) => d.kind === "ValidatingAdmissionPolicy" && d.metadata.name === FIXTURE.admissionPolicies[0]);
    const ids = jobs.spec.validations.map((v: any) => /^\[([a-z-]+)\]/.exec(v.message)?.[1]);
    expect(ids).toContain("no-kueue-keys");
    for (const gone of ["queue-label", "priority-class", "kueue-keys", "suspended"]) expect(ids).not.toContain(gone);
  });

  it("clusterObjects: false renders no cluster-scoped object, and still the Role variant", () => {
    const docs = render(pg({ processRuns: { clusterObjects: false } }));
    expect(docs.filter((d) => d.kind.startsWith("ValidatingAdmissionPolicy"))).toEqual([]);
    expect(docs.filter((d) => !d.metadata.namespace && d.kind !== "Namespace").map((d) => d.kind)).toEqual([]);
    const role = docs.find((d) => d.kind === "Role");
    expect(stripChartMetadata(role)).toEqual(loadYamlDir(PG_DIR).find((d: Doc) => d.kind === "Role"));
  });
});

describe.skipIf(!helmReady())("postgres admission: placement (plan D5)", () => {
  it("every run Job, scans included, carries exactly one family's placement", () => {
    for (const values of [{}, gpuValues()]) {
      const kueueValues = structuredClone(values) as any;
      if (kueueValues.processRuns) delete kueueValues.processRuns.admission;
      const docs = render(pg(values));
      const vap = placementVap(docs);
      expect(vap.spec.variables.map((v: any) => v.name)).toEqual(["pod", "allowed"]);
      expect(vap.spec.validations).toHaveLength(1);
      const rule = vap.spec.validations[0];
      expect(rule.expression.startsWith("variables.allowed.exists(a,")).toBe(true);
      expect(rule.expression).not.toContain("isScan");
      expect(rule.message).toMatch(/^\[placement-profile\] /);
      expect(rule.message).not.toContain("scan may also carry none");
      expect(placementList(docs)).toEqual(placementList(render(kueueValues)));
    }
  });

  it("the kind families' placements are none and the existing pool's", () => {
    // cpu-default has no dedicated nodes; K-11's existing-pool family is placed explicitly (an Exists toleration's
    // value read as "").
    expect(placementList(render({}, "kind-postgres"))).toEqual([
      { nodeSelector: {}, tolerations: [], runtimeClassName: "" },
      {
        nodeSelector: { "kubernetes.io/os": "linux" },
        tolerations: [
          { key: "example.com/shared-pool", operator: "Exists", value: "", effect: "NoSchedule" },
          { key: "example.com/capacity", operator: "Equal", value: "spot", effect: "NoExecute" },
        ],
        runtimeClassName: "",
      },
    ]);
  });
});

describe.skipIf(!helmReady())("postgres admission: capacity (plan D1)", () => {
  it("every profile's capacity is derived from its family's quota", () => {
    const docs = render(pg());
    for (const src of EKS_CPU.profiles) {
      const block = profile(profilesOf(docs), src.id).backend.kubernetes;
      expect(block.capacity, src.id).toBe(derived(src, DEFAULT_QUOTA));
    }
    expect(profile(profilesOf(docs), "standard").backend.kubernetes.capacity).toBe(4);
    expect(profile(profilesOf(docs), "cpu-large").backend.kubernetes.capacity).toBe(2);
    const gpu = profilesOf(render(gpuValues()));
    expect(profile(gpu, "gpu-l4").backend.kubernetes.capacity).toBe(derived(GPU_PROFILE, GPU_FAMILY.quota));
    expect(profile(gpu, "standard").backend.kubernetes.capacity).toBe(4);
  });

  it("the gpu count bounds a GPU profile's capacity", () => {
    const big = { ...GPU_FAMILY, quota: { cpu: 64, memoryGi: 256, gpus: 3 } };
    const doc = profilesOf(render(gpuValues({ families: { "gpu-l4": big } })));
    expect(profile(doc, "gpu-l4").backend.kubernetes.capacity).toBe(3);
  });

  it("the block is kueue mode's plus capacity, minus the queue, and both sides still parse it", () => {
    for (const values of [{}, gpuValues()]) {
      const kueueValues = structuredClone(values) as any;
      if (kueueValues.processRuns) delete kueueValues.processRuns.admission;
      const doc = profilesOf(render(pg(values)));
      const kueue = profilesOf(render(kueueValues));
      expect(hardwareProfileSetSchema.safeParse(doc).success).toBe(true);
      for (const p of doc.profiles) {
        const { capacity, ...rest } = p.backend.kubernetes;
        expect(Number.isInteger(capacity) && capacity >= 1, p.id).toBe(true);
        expect(p.backend.kubernetes, p.id).not.toHaveProperty("queue");
        const { queue, ...kueueRest } = profile(kueue, p.id).backend.kubernetes;
        expect(queue, p.id).toBe("process-runs");
        expect(rest, p.id).toEqual(kueueRest);
      }
    }
  });

  it("an explicit family capacity wins over the derivation", () => {
    const doc = profilesOf(render(pg({ processRuns: { families: { "cpu-default": { capacity: 3 } } } })));
    expect(doc.profiles.map((p: any) => p.backend.kubernetes.capacity)).toEqual([3, 3]);
    const gpu = profilesOf(render(gpuValues({ families: { "gpu-l4": { ...GPU_FAMILY, capacity: 5 } } })));
    expect(profile(gpu, "gpu-l4").backend.kubernetes.capacity).toBe(5);
    expect(profile(gpu, "standard").backend.kubernetes.capacity).toBe(4);
  });

  it("a capacity that is not a positive integer is refused by the schema", () => {
    for (const capacity of [0, -1, 1.5, "2"]) {
      const r = renderChart(base(pg({ processRuns: { families: { "cpu-default": { capacity } } } })));
      expect(r.ok, String(capacity)).toBe(false);
      expect(r.stderr).toContain("capacity");
    }
  });

  it("an explicit capacity in kueue mode is refused: it would be ignored", () => {
    fails({ processRuns: { families: { "cpu-default": { capacity: 3 } } } }, "processRuns.families.cpu-default.capacity", "processRuns.admission");
  });

  it("a derivation of 0 fails naming the family, the profile and capacity", () => {
    const noGpus = { ...GPU_FAMILY, quota: { cpu: 16, memoryGi: 64, gpus: 0 } };
    fails(gpuValues({ families: { "gpu-l4": noGpus } }), "processRuns.families.gpu-l4.capacity", '"gpu-l4"');
  });

  it("a supplied backend.kubernetes must carry the derived capacity", () => {
    const block = profile(profilesOf(render(pg())), "standard").backend.kubernetes;
    const doc = structuredClone(EKS_CPU);
    const { capacity: _c, ...noCapacity } = block;
    doc.profiles[0].backend = { kubernetes: noCapacity };
    fails(pg({ config: { hardwareProfiles: doc } }), "config.hardwareProfiles", "standard");
    doc.profiles[0].backend = { kubernetes: block };
    expect(profile(profilesOf(render(pg({ config: { hardwareProfiles: doc } }))), "standard").backend.kubernetes).toEqual(block);
  });

  it("kind-postgres reproduces kind.json, capacity included, queue left out", () => {
    expect(profilesOf(render({}, "kind-postgres"))).toEqual(KIND_JSON_POSTGRES);
  });

  it("a supplied block with a queue is refused in postgres mode (the derived block has none)", () => {
    const block = profile(profilesOf(render(pg())), "standard").backend.kubernetes;
    const doc = structuredClone(EKS_CPU);
    doc.profiles[0].backend = { kubernetes: { ...block, queue: "process-runs" } };
    fails(pg({ config: { hardwareProfiles: doc } }), "config.hardwareProfiles", "standard");
  });
});

describe.skipIf(!helmReady())("postgres admission: pipeline settings", () => {
  it("the pipeline gets the mode and the default family's placement for scans (plan D3)", () => {
    for (const values of [pg(), gpuValues()]) {
      const docs = render(values);
      const env = pipelineEnv(docs);
      expect(env.PROCESS_K8S_ADMISSION).toBe("postgres");
      const placement = JSON.parse(env.PROCESS_K8S_SCAN_PLACEMENT);
      expect(placement).toEqual({ node_selector: { "stac-higher.io/flavor": "cpu-default" }, tolerations: [RUNS_TOLERATION], runtime_class: null });
      const { node_selector, tolerations, runtime_class } = profile(profilesOf(docs), "standard").backend.kubernetes;
      expect(placement).toEqual({ node_selector, tolerations, runtime_class });
    }
    const kind = JSON.parse(pipelineEnv(render({}, "kind-postgres")).PROCESS_K8S_SCAN_PLACEMENT);
    expect(kind).toEqual({ node_selector: {}, tolerations: [], runtime_class: null });
  });

  it("kueue mode sets neither (the pipeline's default is kueue)", () => {
    for (const scen of ["base", "kind-kueue", "gpu-family"]) {
      const env = pipelineEnv(render({}, scen));
      expect(env, scen).not.toHaveProperty("PROCESS_K8S_ADMISSION");
      expect(env, scen).not.toHaveProperty("PROCESS_K8S_SCAN_PLACEMENT");
    }
  });

  it("pipeline.env cannot contradict the mode or set the scan placement", () => {
    fails(pg({ pipeline: { env: { PROCESS_K8S_ADMISSION: "kueue" } } }), "pipeline.env.PROCESS_K8S_ADMISSION", "processRuns.admission");
    fails({ pipeline: { env: { PROCESS_K8S_ADMISSION: "postgres" } } }, "pipeline.env.PROCESS_K8S_ADMISSION", "processRuns.admission");
    for (const values of [{}, pg()]) {
      fails(merge(values, { pipeline: { env: { PROCESS_K8S_SCAN_PLACEMENT: "{}" } } }), "pipeline.env.PROCESS_K8S_SCAN_PLACEMENT");
    }
    expect(pipelineEnv(render(pg({ pipeline: { env: { PROCESS_K8S_ADMISSION: "postgres" } } }))).PROCESS_K8S_ADMISSION).toBe("postgres");
    expect(pipelineEnv(render({ pipeline: { env: { PROCESS_K8S_ADMISSION: "kueue" } } })).PROCESS_K8S_ADMISSION).toBe("kueue");
  });

  it("an unknown mode is refused by the schema", () => {
    const r = renderChart(base({ processRuns: { admission: "other" } }));
    expect(r.ok).toBe(false);
    expect(r.stderr).toContain("admission");
  });
});

describe.skipIf(!helmReady())("postgres admission: the runs namespace's ResourceQuota (K-10 review)", () => {
  const quotas = (docs: Doc[]) => docs.filter((d) => d.kind === "ResourceQuota");
  const hard = (docs: Doc[]) => {
    const [q] = quotas(docs);
    expect(q.metadata).toMatchObject({ name: "stac-higher-runs", namespace: FIXTURE.namespace });
    return q.spec.hard;
  };
  const cpuOf = (q: string) => (q.endsWith("m") ? Number(q.slice(0, -1)) / 1000 : Number(q));
  const miOf = (q: string) => {
    expect(q).toMatch(/^\d+Mi$/);
    return Number(q.slice(0, -2));
  };
  /**
   * The most the pipeline admits at once, from the RENDERED documents: every profile's capacity × its maxima, plus
   * the scans (IMAGE_SCAN_CONCURRENCY × 1 CPU and scan_limits.memory_mb) and the exempt extractors
   * (PROCESS_EXTRACT_MAX_RUNNING × standard's maxima). GPUs per extended resource; pods by count.
   */
  function admittedMaximum(docs: Doc[]) {
    const doc = profilesOf(docs);
    const env = pipelineEnv(docs);
    const policy = JSON.parse(configMap(docs, "config-files").data["image-policy.json"]);
    const scans = Number(env.IMAGE_SCAN_CONCURRENCY ?? PIPELINE_SCAN_CONCURRENCY);
    const extract = Number(env.PROCESS_EXTRACT_MAX_RUNNING);
    const std = profile(doc, "standard");
    let cpu = scans + extract * std.cpu.max;
    let mi = scans * policy.scan_limits.memory_mb + extract * std.memory_mb.max;
    let pods = scans + extract;
    const gpus: Record<string, number> = {};
    for (const p of doc.profiles) {
      const { capacity, extended_resources } = p.backend.kubernetes;
      cpu += capacity * p.cpu.max;
      mi += capacity * p.memory_mb.max;
      pods += capacity;
      for (const [res, field] of Object.entries(extended_resources ?? {})) {
        if (field === "gpu_count") gpus[res] = (gpus[res] ?? 0) + capacity * p.gpu_count.max;
      }
    }
    return { cpu, mi, pods, gpus };
  }
  /** The quota holds the admitted maximum, for every resource it names and every GPU resource. */
  function expectBackstop(docs: Doc[], what: string) {
    const h = hard(docs);
    const want = admittedMaximum(docs);
    expect(cpuOf(h["requests.cpu"]), what).toBeGreaterThanOrEqual(want.cpu);
    expect(cpuOf(h["limits.cpu"]), what).toBeGreaterThanOrEqual(want.cpu);
    expect(miOf(h["requests.memory"]), what).toBeGreaterThanOrEqual(want.mi);
    expect(miOf(h["limits.memory"]), what).toBeGreaterThanOrEqual(want.mi);
    expect(Number(h.pods), what).toBeGreaterThanOrEqual(want.pods);
    for (const [res, n] of Object.entries(want.gpus)) expect(Number(h[`requests.${res}`]), `${what} ${res}`).toBeGreaterThanOrEqual(n);
    return { h, want };
  }
  /** check-helm.sh's scenarios (kind-kueue's profile set names a queue; kind-postgres is its postgres twin). */
  const CHECK_HELM = (): [string, string[]][] => [
    ["base", scenario("base")],
    ["existing-secrets", scenario("existing-secrets")],
    ["irsa", scenario("irsa")],
    ["digests-mirror", scenario("digests-mirror")],
    ["existing-irsa", [...scenario("existing-secrets"), join(VALUES_DIR, "irsa.yaml")]],
    ["r5", [join(VALUES_DIR, "r5-helm-values.yaml"), join(VALUES_DIR, "r5-deployment.yaml")]],
    ["demo-seed", scenario("demo-seed")],
    ["example", [join(REPO_DIR, "infra/examples/aws-eks/values.yaml")]],
    ["kind-postgres", scenario("kind-postgres")],
    ["cluster-owned", scenario("cluster-owned")],
    ["gpu-family", scenario("gpu-family")],
    ["nodes-external", scenario("nodes-external")],
    ["existing-pool", scenario("existing-pool")],
  ];
  const STD = EKS_CPU.profiles.find((p: any) => p.id === "standard");

  it("pins the pipeline's scan concurrency default", () => {
    expect(PIPELINE_SCAN_CONCURRENCY).toBe(1);
  });

  it("is at least the admitted maximum in every check-helm scenario in postgres mode", () => {
    for (const [name, files] of CHECK_HELM()) {
      const r = renderChart({ valuesFiles: files, values: PG });
      expect(r.ok, `${name}: ${r.stderr}`).toBe(true);
      expectBackstop(r.docs, name);
    }
  });

  it("equals the admitted maximum on the defaults: no tighter scheduler (16 + 16 + 1 + 16 CPUs)", () => {
    const { h, want } = expectBackstop(render(pg()), "defaults");
    // standard 4 × 4 CPU, cpu-large 2 × 8 CPU, one scan, four standard extractors.
    expect(want).toEqual({ cpu: 49, mi: 4 * 16384 + 2 * 32768 + IMAGE_POLICY.scan_limits.memory_mb + 4 * 16384, pods: 11, gpus: {} });
    expect(h).toEqual({
      "requests.cpu": "49", "limits.cpu": "49", "requests.memory": "200704Mi", "limits.memory": "200704Mi", pods: "11",
    });
    expect(STD.cpu.max).toBe(4);
  });

  it("follows an explicit capacity, which needs no fit against the family quota", () => {
    const docs = render(pg({ processRuns: { families: { "cpu-default": { capacity: 50 } } } }));
    const { h } = expectBackstop(docs, "capacity 50");
    expect(h).toMatchObject({ "requests.cpu": String(50 * 4 + 50 * 8 + 1 + 4 * 4), pods: String(50 + 50 + 1 + 4) });
    // The family quota is not read for an explicit capacity on nodes the chart does not render.
    const tiny = { capacity: 2, quota: { cpu: 1, memoryGi: 1, gpus: 0 } };
    const r = renderChart(base(pg({ processRuns: { families: { "cpu-default": tiny }, nodes: { enabled: false } } })));
    expect(r.ok, r.stderr).toBe(true);
    expectBackstop(r.docs, "tiny quota");
    // With the chart's NodePools the quota still bounds one run (the NodePool limits are built from it).
    fails(pg({ processRuns: { families: { "cpu-default": tiny } } }), "processRuns.families.cpu-default.quota");
  });

  it("holds each GPU resource's admitted maximum", () => {
    for (const docs of [render(gpuValues()), render(PG, "gpu-family")]) {
      const { h, want } = expectBackstop(docs, "gpu");
      expect(Object.keys(want.gpus)).toEqual(["nvidia.com/gpu"]);
      expect(h["requests.nvidia.com/gpu"]).toBe(String(want.gpus["nvidia.com/gpu"]));
    }
    const big = { ...GPU_FAMILY, capacity: 3 };
    const two = { ...GPU_FAMILY, quota: { cpu: 64, memoryGi: 256, gpus: 4 } };
    const twoGpus = { ...GPU_PROFILE, id: "gpu-l4x2", gpu_count: { min: 1, max: 2, default: 1 } };
    const docs = render(pg({
      config: { hardwareProfiles: { version: 1, profiles: [...EKS_CPU.profiles, GPU_PROFILE, twoGpus] } },
      processRuns: { families: { "gpu-l4": big, "gpu-l4b": two }, profileFamilies: { "gpu-l4": "gpu-l4", "gpu-l4x2": "gpu-l4b" } },
    }));
    expectBackstop(docs, "two GPU families");
    // gpu-l4: capacity 3 × 1; gpu-l4x2: derived floor(min(64/16, 256 Gi/64 Gi, 4/2)) = 2, × 2.
    expect(hard(docs)["requests.nvidia.com/gpu"]).toBe(String(3 * 1 + 2 * 2));
  });

  it("follows extractMaxRunning, pipeline.env's IMAGE_SCAN_CONCURRENCY and the image policy", () => {
    const docs = render(pg({ processRuns: { extractMaxRunning: 2 }, pipeline: { env: { IMAGE_SCAN_CONCURRENCY: "3" } } }));
    const { h, want } = expectBackstop(docs, "extract 2, scans 3");
    expect(cpuOf(h["requests.cpu"])).toBe(want.cpu);
    expect(Number(h.pods)).toBe(4 + 2 + 3 + 2);
    const policy = { ...IMAGE_POLICY, scan_limits: { ...IMAGE_POLICY.scan_limits, memory_mb: 2048 } };
    const smaller = render(pg({ config: { imagePolicy: policy } }));
    expect(miOf(hard(smaller)["requests.memory"])).toBe(admittedMaximum(smaller).mi);
    fails(pg({ pipeline: { env: { IMAGE_SCAN_CONCURRENCY: "0" } } }), "pipeline.env.IMAGE_SCAN_CONCURRENCY");
  });

  it("a fractional CPU total is written in millicores", () => {
    const doc = structuredClone(EKS_CPU);
    doc.profiles.find((p: any) => p.id === "standard").cpu = { min: 0.25, max: 0.5, default: 0.5 };
    const docs = render(pg({ config: { hardwareProfiles: doc }, processRuns: { extractMaxRunning: 3 } }));
    const h = hard(docs);
    // standard: floor(min(16 / 0.5, 64 Gi / 16 Gi)) = 4 runs × 0.5; cpu-large 2 × 8; one scan; 3 extractors × 0.5.
    expect(h["requests.cpu"]).toBe("20500m");
    expect(h["limits.cpu"]).toBe("20500m");
    expect(cpuOf(h["requests.cpu"])).toBe(admittedMaximum(docs).cpu);
  });

  it("kind-postgres holds standard's one slot, one scan and four standard extractors", () => {
    const docs = render({}, "kind-postgres");
    const { h, want } = expectBackstop(docs, "kind-postgres");
    expect(want).toEqual({ cpu: 1 + 1 + 4, mi: 1024 + IMAGE_POLICY.scan_limits.memory_mb + 4 * 1024, pods: 6, gpus: {} });
    expect(h).toEqual({
      "requests.cpu": "6", "limits.cpu": "6", "requests.memory": "9216Mi", "limits.memory": "9216Mi", pods: "6",
    });
  });

  it("renders with clusterObjects: false (namespaced), and never in kueue mode", () => {
    expect(quotas(render(pg({ processRuns: { clusterObjects: false } })))).toHaveLength(1);
    for (const scen of ["base", "kind-kueue", "gpu-family"]) expect(quotas(render({}, scen)), scen).toEqual([]);
  });
});
