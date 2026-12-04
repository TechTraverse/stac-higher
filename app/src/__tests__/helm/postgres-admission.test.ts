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
import { GPU_FAMILY, GPU_PROFILE } from "./runs-fixtures";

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

  it("kind-postgres.yaml is kind-kueue.yaml plus the mode and kind.json's capacity, minus the queue", () => {
    const kueue = parse(readFileSync(join(VALUES_DIR, "kind-kueue.yaml"), "utf8"));
    const postgres = parse(readFileSync(join(VALUES_DIR, "kind-postgres.yaml"), "utf8"));
    expect(postgres.processRuns.admission).toBe("postgres");
    expect(postgres.config.hardwareProfiles).toEqual(KIND_JSON_POSTGRES);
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

  it("the policies and the Role follow the namespace and the pipeline identity", () => {
    const docs = render(pg({ processRuns: { namespace: "other-runs" }, identity: { serviceAccounts: { pipeline: "p2" } } }));
    for (const b of docs.filter((d) => d.kind === "ValidatingAdmissionPolicyBinding")) {
      expect(b.spec.matchResources.namespaceSelector.matchLabels, b.metadata.name).toEqual({ "kubernetes.io/metadata.name": "other-runs" });
    }
    const upd = docs.find((d) => d.kind === "ValidatingAdmissionPolicy" && d.metadata.name === "stac-higher-runs-pod-updates");
    expect(upd.spec.matchConditions[0].expression).toBe("request.userInfo.username == 'system:serviceaccount:stac-higher:p2'");
    expect(docs.find((d) => d.kind === "Role").metadata.namespace).toBe("other-runs");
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

  it("the kind family's one placement is none (no dedicated nodes)", () => {
    expect(placementList(render({}, "kind-postgres"))).toEqual([{ nodeSelector: {}, tolerations: [], runtimeClassName: "" }]);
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
  /** Families' quota + scans × (1 CPU, scan_limits.memory_mb) + extractMaxRunning × standard's maxima. */
  function expected(families: { cpu: number; memoryGi: number }[], std: any, scans: number, extract: number) {
    const cpu = families.reduce((n, q) => n + q.cpu, 0) + scans + extract * std.cpu.max;
    const mi = families.reduce((n, q) => n + q.memoryGi * 1024, 0) + scans * IMAGE_POLICY.scan_limits.memory_mb + extract * std.memory_mb.max;
    return { cpu: String(cpu), memory: `${mi}Mi` };
  }
  const STD = EKS_CPU.profiles.find((p: any) => p.id === "standard");

  it("pins the pipeline's scan concurrency default", () => {
    expect(PIPELINE_SCAN_CONCURRENCY).toBe(1);
  });

  it("holds every family's quota plus the scans' and the exempt extractors' headroom", () => {
    const want = expected([DEFAULT_QUOTA], STD, PIPELINE_SCAN_CONCURRENCY, 4);
    expect(want).toEqual({ cpu: "33", memory: "135168Mi" }); // 16 + 1 + 4 × 4; 64 Gi + 4096 + 4 × 16384 Mi
    expect(hard(render(pg()))).toEqual({
      "requests.cpu": want.cpu, "limits.cpu": want.cpu, "requests.memory": want.memory, "limits.memory": want.memory,
    });
  });

  it("adds each GPU family's quota and one requests.<gpuResource> per GPU resource", () => {
    const want = expected([DEFAULT_QUOTA, GPU_FAMILY.quota], STD, 1, 4);
    expect(hard(render(gpuValues()))).toEqual({
      "requests.cpu": want.cpu, "limits.cpu": want.cpu, "requests.memory": want.memory, "limits.memory": want.memory,
      "requests.nvidia.com/gpu": String(GPU_FAMILY.quota.gpus),
    });
    const two = { ...GPU_FAMILY, quota: { cpu: 8, memoryGi: 32, gpus: 3 } };
    const docs = render(gpuValues({ families: { "gpu-l4": GPU_FAMILY, "gpu-l4b": two } }));
    expect(hard(docs)["requests.nvidia.com/gpu"]).toBe("5");
  });

  it("follows extractMaxRunning, pipeline.env's IMAGE_SCAN_CONCURRENCY and the image policy", () => {
    const want = expected([DEFAULT_QUOTA], STD, 3, 2);
    const docs = render(pg({ processRuns: { extractMaxRunning: 2 }, pipeline: { env: { IMAGE_SCAN_CONCURRENCY: "3" } } }));
    expect(hard(docs)).toMatchObject({ "requests.cpu": want.cpu, "requests.memory": want.memory });
    const policy = { ...IMAGE_POLICY, scan_limits: { ...IMAGE_POLICY.scan_limits, memory_mb: 2048 } };
    expect(hard(render(pg({ config: { imagePolicy: policy } })))["requests.memory"]).toBe(`${64 * 1024 + 2048 + 4 * 16384}Mi`);
    fails(pg({ pipeline: { env: { IMAGE_SCAN_CONCURRENCY: "0" } } }), "pipeline.env.IMAGE_SCAN_CONCURRENCY");
  });

  it("a fractional CPU total is written in millicores", () => {
    const doc = structuredClone(EKS_CPU);
    doc.profiles.find((p: any) => p.id === "standard").cpu = { min: 0.25, max: 0.5, default: 0.5 };
    const h = hard(render(pg({ config: { hardwareProfiles: doc }, processRuns: { extractMaxRunning: 3 } })));
    expect(h["requests.cpu"]).toBe("18500m"); // 16 + 1 + 3 × 0.5
    expect(h["limits.cpu"]).toBe("18500m");
  });

  it("kind-postgres holds the kind quota, one scan and four standard extractors", () => {
    const std = KIND_JSON.profiles.find((p: any) => p.id === "standard");
    const want = expected([{ cpu: 1, memoryGi: 4 }], std, 1, 4);
    expect(want).toEqual({ cpu: "6", memory: "12288Mi" });
    expect(hard(render({}, "kind-postgres"))).toEqual({
      "requests.cpu": "6", "limits.cpu": "6", "requests.memory": "12288Mi", "limits.memory": "12288Mi",
    });
  });

  it("renders with clusterObjects: false (namespaced), and never in kueue mode", () => {
    expect(quotas(render(pg({ processRuns: { clusterObjects: false } })))).toHaveLength(1);
    for (const scen of ["base", "kind-kueue", "gpu-family"]) expect(quotas(render({}, scen)), scen).toEqual([]);
  });
});
