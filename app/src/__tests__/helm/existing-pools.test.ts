// @vitest-environment node
// K-11 (#271): a processRuns family on a node pool the chart does not own, placed by `placement` (a node selector
// and tolerations, used verbatim) instead of the derived stac-higher.io/flavor label and stac-higher.io/runs taint.
// Plan docs/superpowers/plans/2026-12-04-k11-existing-node-pools.md (D1–D8).
import { spawnSync } from "node:child_process";
import { cpSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import { parse } from "yaml";
import {
  CHART_DIR,
  KUBE_VERSION,
  REPO_DIR,
  VALUES_DIR,
  helmReady,
  loadYamlDir,
  renderChart,
  scenario,
  stripChartMetadata,
} from "../../../../infra/helm/stac-higher/tests/render.mjs";
import { hardwareProfileSetSchema } from "@/lib/processes/hardware";
import { GPU_FAMILY, GPU_PROFILE, POOL, shared } from "./runs-fixtures";

type Opts = Parameters<typeof renderChart>[0];
const base = (values: object): Opts => ({ valuesFiles: scenario("base"), values });

/** The render fails with a `fail` message that starts with the key path (as runs.test.ts' failsNaming). */
function failsNaming(values: object, key: string, ...needles: string[]) {
  const r = renderChart(base(values));
  expect(r.ok, `expected a failure naming ${key}`).toBe(false);
  const k = key.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  expect(r.stderr, key).toMatch(new RegExp(`(\\): |error calling fail: )${k}`));
  for (const n of needles) expect(r.stderr).toContain(n);
}
function renders(values: object, what = "") {
  const r = renderChart(base(values));
  expect(r.ok, `${what}: ${r.stderr}`).toBe(true);
  return r.docs;
}
const RUNS_TOLERATION = { key: "stac-higher.io/runs", operator: "Equal", value: "true", effect: "NoSchedule" };
const QUOTA = { cpu: 8, memoryGi: 32, gpus: 0 };

describe.skipIf(!helmReady())("explicit placement: values contract", () => {
  it("accepts any valid label key and any valid taint key, Exists or Equal, every effect", () => {
    const placement = {
      nodeSelector: { "example.com/pool": "shared", "node.kubernetes.io/instance-type": "m7i.xlarge", "stac-higher.io/flavor": "x" },
      tolerations: [
        { key: "example.com/pool", operator: "Exists", effect: "NoSchedule" },
        { key: "example.com/soft", operator: "Equal", value: "yes", effect: "PreferNoSchedule" },
        { key: "example.com/spot", operator: "Exists", effect: "NoExecute" },
        { key: "example.com/empty", operator: "Equal", effect: "NoSchedule" },
        { key: "stac-higher.io/runs", operator: "Equal", value: "true", effect: "NoSchedule" },
      ],
    };
    renders(shared(), "kueue");
    renders(shared({}, "postgres"), "postgres");
    renders(shared({ placement }), "kueue, every shape");
    renders(shared({ placement }, "postgres"), "postgres, every shape");
    renders(shared({ placement: { nodeSelector: POOL.nodeSelector, tolerations: [] } }), "an untainted pool");
  });

  it("the schema refuses a malformed placement", () => {
    const tol = POOL.tolerations[0];
    const bad: object[] = [
      { nodeSelector: {}, tolerations: [] },
      { tolerations: POOL.tolerations },
      { nodeSelector: { "bad key!": "x" } },
      { nodeSelector: { "example.com/pool": "bad value!" } },
      { nodeSelector: { "example.com/pool": "x".repeat(64) } },
      { ...POOL, tolerations: [{ key: tol.key, operator: "Equal", value: "shared" }] },
      { ...POOL, tolerations: [{ ...tol, effect: "" }] },
      { ...POOL, tolerations: [{ ...tol, operator: "In" }] },
      { ...POOL, tolerations: [{ ...tol, key: "" }] },
      { ...POOL, tolerations: [{ key: "example.com/spot", operator: "Exists", value: "x", effect: "NoExecute" }] },
      { ...POOL, tolerations: [{ ...tol, tolerationSeconds: 30 }] },
      { ...POOL, tolerations: [{ ...tol, other: "x" }] },
      { ...POOL, affinity: {} },
    ];
    for (const placement of bad) {
      const r = renderChart(base(shared({ placement })));
      expect(r.ok, JSON.stringify(placement)).toBe(false);
      expect(r.stderr, JSON.stringify(placement)).toContain("placement");
    }
  });

  it("a family has the derived placement or an explicit one, never a mix", () => {
    for (const family of [{ dedicatedNodes: true }, { dedicatedNodes: false }, { extraTaints: [] }, { nodePool: { headroom: { cpu: 1 } } }]) {
      failsNaming(shared(family), "processRuns.families.shared.placement", Object.keys(family)[0]);
    }
    failsNaming(
      { processRuns: { nodes: { enabled: false }, families: { "cpu-default": { placement: POOL } } } },
      "processRuns.families.cpu-default.placement",
      "processRuns.defaultFamily",
      "enabled: false",
    );
  });

  it("an explicit placement needs the chart to render no NodePool", () => {
    failsNaming(shared({}, "kueue", false, { nodes: { enabled: true } }), "processRuns.families.shared.placement", "processRuns.nodes.enabled");
    renders(shared({}, "kueue", false, { nodes: { enabled: true }, clusterObjects: false }), "clusterObjects: false");
  });

  it("postgres mode: an explicit family states its capacity", () => {
    failsNaming(shared({}, "postgres", false), "processRuns.families.shared.capacity", "placement");
    // Kueue mode: K-10's refusal, unchanged.
    failsNaming(shared({ capacity: 2 }), "processRuns.families.shared.capacity", "processRuns.admission");
  });

  it("families are told apart by their placement", () => {
    // Two explicit families with one placement: the second (sorted) is named, and the first.
    failsNaming(
      shared({}, "kueue", false, { families: { "pool-b": { placement: POOL, quota: QUOTA } } }),
      "processRuns.families.shared.placement",
      "processRuns.families.pool-b",
    );
    // An explicit family spelling out cpu-default's derived placement.
    const derived = { nodeSelector: { "stac-higher.io/flavor": "cpu-default" }, tolerations: [RUNS_TOLERATION] };
    failsNaming(
      shared({ placement: derived }, "kueue", false, { families: { "cpu-default": { enabled: true } } }),
      "processRuns.families.shared.placement",
      "processRuns.families.cpu-default",
    );
    // Tolerations in another order are the same placement.
    failsNaming(
      shared({}, "kueue", false, { families: { "pool-b": { placement: { ...POOL, tolerations: [...POOL.tolerations].reverse() }, quota: QUOTA } } }),
      "processRuns.families.shared.placement",
      "processRuns.families.pool-b",
    );
    // The kind postgres shape: a default family without dedicated nodes beside an explicit family (D7: only families
    // without placement must be dedicated to be told apart). In kueue mode Kueue could assign the explicit family's
    // runs the default's flavor (no labels, no taints), which the render refuses.
    failsNaming(
      shared({}, "kueue", false, { defaultFamily: "cpu-default", families: { "cpu-default": { enabled: true, dedicatedNodes: false } } }),
      "processRuns.families",
      "Kueue would admit shared's runs on flavor cpu-default",
    );
    renders(
      shared({}, "postgres", true, { defaultFamily: "cpu-default", families: { "cpu-default": { enabled: true, dedicatedNodes: false } } }),
      "kind shape, postgres",
    );
    // Two families without placement still need dedicatedNodes.
    failsNaming(
      { processRuns: { nodes: { enabled: false }, families: { "cpu-default": { dedicatedNodes: false }, other: { quota: { cpu: 1, memoryGi: 1 } } } } },
      "processRuns.families.cpu-default.dedicatedNodes",
    );
  });
});

type Doc = any;
const configMap = (docs: Doc[], suffix: string) =>
  docs.find((d) => d.kind === "ConfigMap" && d.metadata.name === `stac-higher-${suffix}`);
const profilesOf = (docs: Doc[]) => JSON.parse(configMap(docs, "config-files").data["hardware-profiles.json"]);
const blockOf = (docs: Doc[], id: string) => profilesOf(docs).profiles.find((p: any) => p.id === id).backend.kubernetes;
const pipelineEnv = (docs: Doc[]) => configMap(docs, "env-pipeline").data;
const flavor = (docs: Doc[], name: string) => docs.find((d) => d.kind === "ResourceFlavor" && d.metadata.name === name);
const PLACEMENT = "stac-higher-runs-placement";
const placementVap = (docs: Doc[]) => docs.find((d) => d.kind === "ValidatingAdmissionPolicy" && d.metadata.name === PLACEMENT);
/** The placement policy's `allowed` literal as data (kueue.test.ts' parser: every value is wrapped in dyn(...)). */
const placementList = (docs: Doc[]) =>
  JSON.parse(placementVap(docs).spec.variables.find((v: any) => v.name === "allowed").expression.replace(/dyn\(/g, "").replace(/\)/g, ""));
/** A placement as the policy reads it: absent toleration fields as the API reads them. */
const normalised = (p: { nodeSelector: object; tolerations: any[] }, runtimeClassName = "") => ({
  nodeSelector: p.nodeSelector,
  tolerations: p.tolerations.map((t) => ({ key: t.key ?? "", operator: t.operator ?? "Equal", value: t.value ?? "", effect: t.effect ?? "" })),
  runtimeClassName,
});
const blockPlacement = (b: any) => normalised({ nodeSelector: b.node_selector, tolerations: b.tolerations }, b.runtime_class ?? "");
/** A toleration tolerates a taint (Kubernetes' rule; nodes.test.ts). */
const tolerates = (t: any, taint: any) =>
  (t.key === undefined || t.key === taint.key) &&
  (!t.effect || t.effect === taint.effect) &&
  ((t.operator ?? "Equal") === "Exists" || (t.value ?? "") === (taint.value ?? ""));
/** Every profile of `ids` carries `placement` verbatim, and the placement policy allows it. */
function agreement(docs: Doc[], ids: string[], placement: { nodeSelector: object; tolerations: object[] }) {
  for (const id of ids) {
    const b = blockOf(docs, id);
    expect(b.node_selector, id).toEqual(placement.nodeSelector);
    expect(b.tolerations, id).toEqual(placement.tolerations);
  }
  expect(placementList(docs)).toContainEqual(normalised(placement));
}
const IMAGE_POLICY = JSON.parse(readFileSync(join(CHART_DIR, "files/image-policy/default.json"), "utf8"));
const EKS_CPU = JSON.parse(readFileSync(join(CHART_DIR, "files/hardware-profiles/eks-cpu.json"), "utf8"));
const POOL_B = {
  nodeSelector: { "example.com/pool": "b" },
  tolerations: [
    { key: "example.com/pool", operator: "Equal", value: "b", effect: "NoSchedule" },
    { key: "example.com/spot", operator: "Exists", effect: "NoExecute" },
  ],
};
/** A third pool on the same label key as POOL and POOL_B, with its own taint. */
const POOL_A = {
  nodeSelector: { "example.com/pool": "a" },
  tolerations: [{ key: "example.com/pool", operator: "Equal", value: "a", effect: "NoSchedule" }],
};
/** `shared` plus family pool-b on POOL_B, which cpu-large maps to. */
const withPoolB = (admission: "kueue" | "postgres" = "kueue") =>
  shared({}, admission, admission === "postgres", {
    families: { "pool-b": { placement: POOL_B, quota: { cpu: 8, memoryGi: 32 }, ...(admission === "postgres" ? { capacity: 1 } : {}) } },
    profileFamilies: { "cpu-large": "pool-b" },
  });
function render(values: object, scen = "base"): Doc[] {
  const r = renderChart({ valuesFiles: scenario(scen), values });
  expect(r.ok, r.stderr).toBe(true);
  return r.docs;
}

describe.skipIf(!helmReady())("explicit placement: one source, both modes", () => {
  it("every profile of the default explicit family carries the placement verbatim, in both modes", () => {
    const kueue = render(shared());
    const want = { node_selector: POOL.nodeSelector, tolerations: POOL.tolerations, runtime_class: null, extended_resources: {} };
    for (const id of ["standard", "cpu-large"]) expect(blockOf(kueue, id), id).toEqual({ queue: "process-runs", ...want });
    const postgres = render(shared({}, "postgres"));
    for (const id of ["standard", "cpu-large"]) expect(blockOf(postgres, id), id).toEqual({ ...want, capacity: 2 });
    for (const docs of [kueue, postgres]) {
      expect(hardwareProfileSetSchema.safeParse(profilesOf(docs)).success).toBe(true);
      agreement(docs, ["standard", "cpu-large"], POOL);
    }
  });

  it("kueue mode: the default explicit family's flavor carries its labels and injects its tolerations", () => {
    const docs = render(shared());
    expect(flavor(docs, "shared").spec).toEqual({ nodeLabels: POOL.nodeSelector, tolerations: POOL.tolerations });
    expect(flavor(docs, "cpu-default")).toBeUndefined();
    const cq = docs.find((d) => d.kind === "ClusterQueue");
    expect(cq.spec.resourceGroups[0].flavors[0]).toEqual({
      name: "shared",
      resources: [{ name: "cpu", nominalQuota: "8" }, { name: "memory", nominalQuota: "32Gi" }],
    });
  });

  it("kueue mode: another explicit family's tolerations are its flavor's nodeTaints", () => {
    const docs = render(withPoolB());
    const taints = [
      { key: "example.com/pool", value: "b", effect: "NoSchedule" },
      { key: "example.com/spot", effect: "NoExecute" },
    ];
    expect(flavor(docs, "pool-b").spec).toEqual({ nodeLabels: POOL_B.nodeSelector, nodeTaints: taints });
    expect(flavor(docs, "shared").spec).toEqual({ nodeLabels: POOL.nodeSelector, tolerations: POOL.tolerations });
    const large = blockOf(docs, "cpu-large");
    for (const taint of taints) expect(large.tolerations.some((t: any) => tolerates(t, taint)), taint.key).toBe(true);
    // standard (family shared) tolerates the Spot taint both pools carry, never pool-b's own: Kueue never assigns
    // it pool-b's flavor, and neither does a scan (no tolerations at all).
    const std = blockOf(docs, "standard");
    expect(std.tolerations.some((t: any) => tolerates(t, taints[0])), "standard tolerates pool-b's taint").toBe(false);
    expect(taints.every((taint) => std.tolerations.some((t: any) => tolerates(t, taint)))).toBe(false);
    agreement(docs, ["cpu-large"], POOL_B);
    agreement(docs, ["standard"], POOL);
  });

  it("the placement policy allows exactly the families' blocks, in both modes", () => {
    const kueue = render(withPoolB());
    const postgres = render(withPoolB("postgres"));
    const blocks: string[] = profilesOf(kueue).profiles.map((p: any) => JSON.stringify(blockPlacement(p.backend.kubernetes)));
    expect(placementList(kueue)).toEqual([...new Set(blocks)].map((x) => JSON.parse(x)));
    expect(placementList(kueue)).toEqual([normalised(POOL), normalised(POOL_B)]);
    expect(placementList(postgres)).toEqual(placementList(kueue));
    expect(placementVap(postgres).spec.validations[0].expression).not.toContain("isScan");
  });

  it("kueue mode: explicit families other than the default come first in the ClusterQueue", () => {
    // Kueue matches a pod only against the label keys of the flavor it tries, so a flavor labelling nothing the
    // pod constrains fits it unless its nodeTaints are untolerated: an explicit family's own runs must reach its
    // (tainted) flavor before the default's.
    const names = (docs: Doc[]) => docs.find((d) => d.kind === "ClusterQueue").spec.resourceGroups[0].flavors.map((f: any) => f.name);
    expect(names(render(withPoolB()))).toEqual(["pool-b", "shared"]);
    expect(names(render(shared()))).toEqual(["shared"]);
    // All-explicit CPU families on distinct tainted pools (one label key, other values) and a derived GPU family:
    // the explicit non-default first, then the default, then the derived family.
    const mixed = {
      config: { hardwareProfiles: { version: 1, profiles: [...EKS_CPU.profiles, GPU_PROFILE] } },
      ...shared({}, "kueue", false, {
        families: { "gpu-l4": GPU_FAMILY, "a-pool": { placement: POOL_A, quota: { cpu: 8, memoryGi: 32 } } },
        profileFamilies: { "gpu-l4": "gpu-l4", "cpu-large": "a-pool" },
      }),
    };
    expect(names(render(mixed))).toEqual(["a-pool", "shared", "gpu-l4"]);
    // The ResourceFlavor documents and the placement policy keep the default-first order.
    const docs = render(mixed);
    expect(docs.filter((d) => d.kind === "ResourceFlavor").map((d) => d.metadata.name)).toEqual(["shared", "a-pool", "gpu-l4"]);
  });

  it("kueue mode: an explicit family other than the default must be tainted", () => {
    const untainted = (tolerations: object[], admission: "kueue" | "postgres" = "kueue") =>
      shared({}, admission, admission === "postgres", {
        families: { "pool-b": { placement: { ...POOL_B, tolerations }, quota: { cpu: 8, memoryGi: 32 }, ...(admission === "postgres" ? { capacity: 1 } : {}) } },
      });
    const soft = [{ key: "example.com/pool", operator: "Equal", value: "b", effect: "PreferNoSchedule" }];
    for (const tolerations of [[], soft]) {
      failsNaming(untainted(tolerations), "processRuns.families.pool-b.placement.tolerations", "NoSchedule or NoExecute", "kueue admission mode");
      renders(untainted(tolerations, "postgres"), "postgres needs no taint");
    }
    renders(untainted([...soft, { key: "example.com/spot", operator: "Exists", effect: "NoExecute" }]), "one NoExecute is enough");
    // The default family may be untainted (its flavor injects its tolerations; it is never skipped for a taint).
    renders(shared({ placement: { nodeSelector: POOL.nodeSelector, tolerations: [] } }), "untainted default");
  });

  it("kueue mode: the render refuses a layout Kueue would assign to the wrong flavor", () => {
    const misplaced = (f: string, g: string) =>
      `processRuns.families: Kueue would admit ${f}'s runs on flavor ${g} when ${f}'s own flavor is full or not first`;
    // The review's case: an explicit non-default pool-e (cpu-large mapped to it) beside the derived default cpu-default.
    // pool-e comes first, but when it is full Kueue tries cpu-default (whose label key pool-e's pods do not
    // constrain, with no taint), fits, injects stac-higher.io/flavor=cpu-default, and the pod never schedules.
    const poolE = (admission: "kueue" | "postgres") =>
      shared({}, admission, admission === "postgres", {
        defaultFamily: "cpu-default",
        families: { "cpu-default": { enabled: true }, shared: { enabled: false }, "pool-e": { placement: POOL_B, quota: { cpu: 8, memoryGi: 32 }, ...(admission === "postgres" ? { capacity: 1 } : {}) } },
        profileFamilies: { "cpu-large": "pool-e" },
      });
    failsNaming(poolE("kueue"), "processRuns.families", misplaced("pool-e", "cpu-default"), "[stac-higher.io/flavor]", "processRuns.admission: postgres");
    renders(poolE("postgres"), "pool-e, postgres");
    // An explicit default next to a derived, dedicated CPU family: the default flavor labels only the pool's key,
    // which that family's pods do not constrain, and has no taint, so Kueue would assign it to them first.
    const derivedBeside = (admission: "kueue" | "postgres") =>
      shared({}, admission, admission === "postgres", {
        families: { "cpu-b": { dedicatedNodes: true, quota: { cpu: 8, memoryGi: 32 }, ...(admission === "postgres" ? { capacity: 1 } : {}) } },
        profileFamilies: { "cpu-large": "cpu-b" },
      });
    failsNaming(derivedBeside("kueue"), "processRuns.families", misplaced("cpu-b", "shared"), "[example.com/pool]", "processRuns.admission: postgres");
    renders(derivedBeside("postgres"), "postgres: no Kueue");
    // Two explicit families A (b-pool) and B (a-pool): B labels a key A's pods do not constrain and A tolerates every
    // taint B has. Every violation is named in one failure.
    const spot = { key: "example.com/spot", operator: "Exists", effect: "NoExecute" };
    const ab = (aSelector: Record<string, string>) =>
      shared({ placement: { nodeSelector: { "example.com/pool": "shared" }, tolerations: [POOL.tolerations[0]] } }, "kueue", false, {
        families: {
          "a-pool": { placement: { nodeSelector: aSelector, tolerations: [spot] }, quota: { cpu: 8, memoryGi: 32 } },
          "b-pool": {
            placement: {
              nodeSelector: { "example.com/pool": "b" },
              tolerations: [spot, { key: "example.com/pool", operator: "Equal", value: "b", effect: "NoSchedule" }],
            },
            quota: { cpu: 8, memoryGi: 32 },
          },
        },
      });
    failsNaming(ab({ "example.com/zone": "a" }), "processRuns.families", misplaced("b-pool", "a-pool"), "[example.com/zone]", misplaced("a-pool", "shared"));
    // Naming the pools' common key with its own value makes every other flavor reject each family's pods.
    renders(ab({ "example.com/pool": "a", "example.com/zone": "a" }), "a-pool names example.com/pool");
    // A scan must land on the default family's flavor: a default with a taint a scan lacks fails.
    const taintedDefault = { processRuns: { families: { "cpu-default": { extraTaints: [{ key: "example.com/x", effect: "NoSchedule" }] } } } };
    failsNaming(taintedDefault, "processRuns.families", "image scans on no flavor", "cpu-default");
    failsNaming(
      { processRuns: { families: { "cpu-default": { extraTaints: [{ key: "example.com/x", effect: "NoSchedule" }] }, other: { quota: { cpu: 16, memoryGi: 64 }, nodePool: { requirements: [{ key: "kubernetes.io/arch", operator: "In", values: ["amd64"] }] } } } } },
      "processRuns.families",
      "image scans on flavor other when the default family cpu-default's flavor is full or not first",
    );
  });

  it("kueue mode: the render accepts layouts Kueue assigns to their own flavors", () => {
    // An explicit default with a derived GPU family: the default flavor has no GPU quota, so it does not cover a GPU pod.
    const gpu = {
      config: { hardwareProfiles: { version: 1, profiles: [...EKS_CPU.profiles, GPU_PROFILE] } },
      ...shared({}, "kueue", false, { families: { "gpu-l4": GPU_FAMILY }, profileFamilies: { "gpu-l4": "gpu-l4" } }),
    };
    const docs = render(gpu);
    expect(docs.find((d) => d.kind === "ClusterQueue").spec.resourceGroups[0].flavors.map((f: any) => f.name)).toEqual(["shared", "gpu-l4"]);
    // A non-default explicit family with a taint beside an explicit default on the same label key; all-explicit
    // families on distinct tainted pools.
    render(withPoolB());
    render(shared({}, "kueue", false, {
      families: {
        "pool-b": { placement: POOL_B, quota: { cpu: 8, memoryGi: 32 } },
        "a-pool": { placement: POOL_A, quota: { cpu: 8, memoryGi: 32 } },
      },
      profileFamilies: { "cpu-large": "a-pool" },
    }));
    // Every check-helm scenario in kueue mode, kind-kueue included.
    for (const scen of ["base", "existing-secrets", "irsa", "digests-mirror", "demo-seed", "kind-kueue", "cluster-owned", "gpu-family", "nodes-external"]) {
      render({}, scen);
    }
    // kind-postgres.yaml's families in kueue mode are refused: existing-pool beside cpu-default (no labels, no
    // taints). That is why kind-kueue.yaml has no such family.
    const pgKind = parse(readFileSync(join(VALUES_DIR, "kind-postgres.yaml"), "utf8"));
    delete pgKind.processRuns.admission;
    delete pgKind.processRuns.families["existing-pool"].capacity;
    for (const p of pgKind.config.hardwareProfiles.profiles) {
      delete p.backend.kubernetes.capacity;
      p.backend.kubernetes.queue = "process-runs";
    }
    const r = renderChart({ valuesFiles: [join(VALUES_DIR, "base.yaml")], values: pgKind });
    expect(r.ok).toBe(false);
    expect(r.stderr).toContain("Kueue would admit existing-pool's runs on flavor cpu-default");
  });

  it("postgres mode: scans carry the default explicit family's placement", () => {
    for (const docs of [render(shared({}, "postgres")), render(withPoolB("postgres"))]) {
      const scan = JSON.parse(pipelineEnv(docs).PROCESS_K8S_SCAN_PLACEMENT);
      expect(scan).toEqual({ node_selector: POOL.nodeSelector, tolerations: POOL.tolerations, runtime_class: null });
      expect(placementList(docs)).toContainEqual(blockPlacement(scan));
    }
  });

  it("postgres mode: the ResourceQuota holds what the explicit capacity admits", () => {
    const docs = render({}, "existing-pool");
    const [q] = docs.filter((d) => d.kind === "ResourceQuota");
    // standard 2 × 4 CPU, cpu-large 2 × 8 CPU, one scan, four standard extractors × 4 CPU.
    const mi = 2 * 16384 + 2 * 32768 + IMAGE_POLICY.scan_limits.memory_mb + 4 * 16384;
    expect(q.spec.hard).toEqual({
      "requests.cpu": "41", "limits.cpu": "41", "requests.memory": `${mi}Mi`, "limits.memory": `${mi}Mi`, pods: "9",
    });
  });

  it("renders no NodeClass or NodePool", () => {
    for (const docs of [render(shared()), render(shared({}, "postgres")), render({}, "existing-pool")]) {
      expect(docs.filter((d) => d.kind === "NodeClass" || d.kind === "NodePool")).toEqual([]);
    }
  });

  it("a GPU family can name an existing pool", () => {
    const { extraTaints: _t, nodePool: _n, ...gpuFamily } = GPU_FAMILY;
    const gpuPlacement = {
      nodeSelector: { "example.com/gpu": "l4" },
      tolerations: [{ key: "nvidia.com/gpu", operator: "Exists", effect: "NoSchedule" }],
    };
    const values = (admission: "kueue" | "postgres") => ({
      config: { hardwareProfiles: { version: 1, profiles: [...EKS_CPU.profiles, GPU_PROFILE] } },
      ...shared({}, admission, admission === "postgres", {
        families: { "gpu-pool": { ...gpuFamily, placement: gpuPlacement, ...(admission === "postgres" ? { capacity: 1 } : {}) } },
        profileFamilies: { "gpu-l4": "gpu-pool" },
      }),
    });
    const kueue = render(values("kueue"));
    expect(blockOf(kueue, "gpu-l4")).toEqual({
      queue: "process-runs",
      node_selector: gpuPlacement.nodeSelector,
      tolerations: gpuPlacement.tolerations,
      runtime_class: null,
      extended_resources: { "nvidia.com/gpu": "gpu_count" },
    });
    expect(flavor(kueue, "gpu-pool").spec).toEqual({ nodeLabels: gpuPlacement.nodeSelector, nodeTaints: [{ key: "nvidia.com/gpu", effect: "NoSchedule" }] });
    expect(kueue.find((d) => d.kind === "ClusterQueue").spec.resourceGroups[0].coveredResources).toEqual(["cpu", "memory", "nvidia.com/gpu"]);
    agreement(kueue, ["gpu-l4"], gpuPlacement);
    const postgres = render(values("postgres"));
    expect(postgres.find((d) => d.kind === "ResourceQuota").spec.hard["requests.nvidia.com/gpu"]).toBe("1");
    agreement(postgres, ["gpu-l4"], gpuPlacement);
  });

  it("the existing-pool scenario is the first deployment's shape", () => {
    const file = parse(readFileSync(join(VALUES_DIR, "existing-pool.yaml"), "utf8"));
    expect(file.processRuns).toEqual(shared({}, "postgres").processRuns);
    const docs = render({}, "existing-pool");
    expect(pipelineEnv(docs).PROCESS_K8S_ADMISSION).toBe("postgres");
    expect(docs.filter((d) => String(d.apiVersion).startsWith("kueue.x-k8s.io/")).map((d) => d.kind)).toEqual([]);
    for (const p of profilesOf(docs).profiles) expect(p.backend.kubernetes.node_selector, p.id).toEqual({ "example.com/pool": "shared" });
  });
});

describe.skipIf(!helmReady())("explicit placement: the kind legs (plan D8)", () => {
  it("only the postgres kind values carry the existing pool; kind-kueue stays one family", () => {
    const kueueRuns = parse(readFileSync(join(VALUES_DIR, "kind-kueue.yaml"), "utf8")).processRuns;
    const pgRuns = parse(readFileSync(join(VALUES_DIR, "kind-postgres.yaml"), "utf8")).processRuns;
    expect(Object.keys(kueueRuns.families)).toEqual(["cpu-default"]);
    expect(pgRuns.families["existing-pool"]).toEqual({
      placement: {
        nodeSelector: { "kubernetes.io/os": "linux" },
        tolerations: [
          { key: "example.com/shared-pool", operator: "Exists", effect: "NoSchedule" },
          { key: "example.com/capacity", operator: "Equal", value: "spot", effect: "NoExecute" },
        ],
      },
      quota: { cpu: 1, memoryGi: 4, gpus: 0 },
      capacity: 1,
    });
    // kind-kueue renders exactly infra/kueue/kind's one flavor and ClusterQueue.
    const docs = render({}, "kind-kueue");
    const want = loadYamlDir(join(REPO_DIR, "infra/kueue/kind"));
    const kueueObjects = (all: Doc[]) => all.filter((d) => ["ResourceFlavor", "ClusterQueue"].includes(d.kind)).map(stripChartMetadata);
    expect(kueueObjects(docs)).toEqual(want);
    // No profile maps to it, so every kind.json profile stays on cpu-default (no placement) in both legs.
    for (const scen of ["kind-kueue", "kind-postgres"]) {
      for (const p of profilesOf(render({}, scen)).profiles) expect(p.backend.kubernetes.node_selector, `${scen} ${p.id}`).toEqual({});
    }
  });
});

/**
 * Calls stac-higher.runsFlavorAdmits on hand-made flavors through a probe template in a temporary copy of the chart
 * (no values file can produce a flavor whose own tolerations meet its own nodeTaints). Returns one verdict per case.
 */
function flavorAdmits(cases: { spec: object; selector?: object; tolerations?: object[] }[]): boolean[] {
  const tmp = mkdtempSync(join(tmpdir(), "k11-probe-"));
  try {
    const chart = join(tmp, "chart");
    cpSync(CHART_DIR, chart, { recursive: true });
    const json = JSON.stringify(cases.map((c) => ({ spec: c.spec, selector: c.selector ?? {}, tolerations: c.tolerations ?? [] })));
    writeFileSync(
      join(chart, "templates", "zz-probe.yaml"),
      "{{- $out := list -}}\n" +
        "{{- range $c := `" + json + "` | fromJsonArray -}}\n" +
        '{{- $out = append $out (include "stac-higher.runsFlavorAdmits" $c) -}}\n' +
        "{{- end }}\n" +
        "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: probe\ndata:\n  out: {{ toJson $out | quote }}\n",
    );
    const r = spawnSync(
      "helm",
      ["template", "x", chart, "--namespace", "stac-higher", "--kube-version", KUBE_VERSION, "-f", join(VALUES_DIR, "base.yaml"), "--show-only", "templates/zz-probe.yaml"],
      { encoding: "utf8" },
    );
    expect(r.status, r.stderr).toBe(0);
    return (JSON.parse(parse(r.stdout).data.out) as string[]).map((x) => x === "true");
  } finally {
    rmSync(tmp, { recursive: true, force: true });
  }
}

describe.skipIf(!helmReady())("explicit placement: the flavor simulation's rules", () => {
  it("a taint is tolerated by the pod's tolerations plus the flavor's own, as Kueue reads them", () => {
    const taint = { key: "example.com/t", value: "x", effect: "NoSchedule" };
    const exists = { key: "example.com/t", operator: "Exists", effect: "NoSchedule" };
    expect(
      flavorAdmits([
        // The flavor's own toleration of its own taint admits a pod that has none (review B).
        { spec: { nodeTaints: [taint], tolerations: [exists] } },
        { spec: { nodeTaints: [taint] } },
        { spec: { nodeTaints: [taint] }, tolerations: [exists] },
        // An empty-key Exists tolerates every taint; Equal needs the value; an empty effect matches every effect.
        { spec: { nodeTaints: [taint] }, tolerations: [{ operator: "Exists" }] },
        { spec: { nodeTaints: [taint] }, tolerations: [{ key: "example.com/t", operator: "Equal", value: "y", effect: "NoSchedule" }] },
        { spec: { nodeTaints: [taint] }, tolerations: [{ key: "example.com/t", operator: "Equal", value: "x" }] },
        // PreferNoSchedule is ignored.
        { spec: { nodeTaints: [{ key: "example.com/soft", effect: "PreferNoSchedule" }] } },
        // Only the flavor's own label keys are read: a conflicting value refuses, an unnamed key does not.
        { spec: { nodeLabels: { "example.com/pool": "a" } }, selector: { "example.com/pool": "b" } },
        { spec: { nodeLabels: { "example.com/pool": "a" } }, selector: { "example.com/zone": "b" } },
      ]),
    ).toEqual([true, false, true, true, false, true, true, false, true]);
  });
});
