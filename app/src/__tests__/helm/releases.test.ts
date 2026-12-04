// @vitest-environment node
// R-12 (#272): more than one release per cluster. Every name the runs plane puts outside the release namespace
// derives from the release namespace; the release in namespace stac-higher keeps today's names. Plan
// docs/superpowers/plans/2026-12-04-r12-multi-release.md (D1–D9, A1–A2).
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import { REPO_DIR, helmReady, renderChart } from "../../../../infra/helm/stac-higher/tests/render.mjs";
import { GPU_FAMILY, GPU_PROFILE, release } from "./runs-fixtures";

const FIXTURE = JSON.parse(readFileSync(join(REPO_DIR, "tests/contract-fixtures/process-k8s-cluster.json"), "utf8"));

type Doc = any;
type Opts = Parameters<typeof renderChart>[0];
type Mode = "kueue" | "postgres";
const MODES: Mode[] = ["kueue", "postgres"];

function renders(opts: Opts, what = ""): Doc[] {
  const r = renderChart(opts);
  expect(r.ok, `${what}: ${r.stderr}`).toBe(true);
  return r.docs;
}
function fails(opts: Opts, ...needles: string[]) {
  const r = renderChart(opts);
  expect(r.ok, `expected a failure naming ${needles.join(", ")}`).toBe(false);
  for (const n of needles) expect(r.stderr).toContain(n);
}
const withMode = (values: object, mode: Mode) =>
  mode === "postgres" ? { ...values, processRuns: { ...((values as any).processRuns ?? {}), admission: "postgres" } } : values;
const ofKind = (docs: Doc[], ...kinds: string[]) => docs.filter((d) => kinds.includes(d.kind));
const names = (docs: Doc[], ...kinds: string[]) => ofKind(docs, ...kinds).map((d) => d.metadata.name).sort();
const pipelineEnv = (docs: Doc[]) => docs.find((d) => d.kind === "ConfigMap" && d.metadata.name.endsWith("-env-pipeline")).data;

const gpuValues = () => ({
  config: {
    hardwareProfiles: {
      version: 1,
      profiles: [
        { id: "standard", label: "S", description: "d", tier: "cpu", accelerator: null, cpu: { min: 0.25, max: 4, default: 1 }, memory_mb: { min: 128, max: 16384, default: 512 }, gpu_count: null, max_queue_wait_seconds: 900, image: null, backend: {} },
        GPU_PROFILE,
      ],
    },
  },
  processRuns: { families: { "gpu-l4": GPU_FAMILY }, profileFamilies: { "gpu-l4": "gpu-l4" } },
});
/** The four admission policies (K-6's three and the placement policy) under a release's prefix. */
const policyNames = (prefix: string) =>
  [...FIXTURE.admissionPolicies.map((n: string) => n.replace(/^stac-higher-runs/, prefix)), `${prefix}-placement`].sort();
/** A runs-plane object that lives in a namespace (cluster-scoped kinds have none). */
const RUNS_NAMESPACED = ["ServiceAccount", "Role", "RoleBinding", "NetworkPolicy", "LocalQueue", "ResourceQuota"];

describe.skipIf(!helmReady())("R-12: names derived from the release namespace", () => {
  it("the legacy release keeps today's names", () => {
    for (const releaseName of ["stac-higher", "other"]) {
      for (const mode of MODES) {
        const docs = renders(release("stac-higher", withMode({}, mode), releaseName), `${releaseName} ${mode}`);
        expect(names(docs, "Namespace")).toEqual([FIXTURE.namespace]);
        expect(names(docs, "NodeClass")).toEqual(["stac-higher-runs"]);
        expect(names(docs, "NodePool")).toEqual(["stac-higher-runs-cpu-default"]);
        expect(names(docs, "ValidatingAdmissionPolicy")).toEqual(policyNames("stac-higher-runs"));
        expect(names(docs, "ValidatingAdmissionPolicyBinding")).toEqual(policyNames("stac-higher-runs"));
        expect(pipelineEnv(docs).PROCESS_K8S_NAMESPACE).toBe(FIXTURE.namespace);
      }
    }
  });

  it("a release elsewhere prefixes its namespace", () => {
    for (const mode of MODES) {
      for (const [what, values] of [["cpu", {}], ["gpu", gpuValues()]] as const) {
        const docs = renders(release("second", withMode(values, mode)), `${what} ${mode}`);
        expect(names(docs, "Namespace")).toEqual(["second-runs"]);
        const runs = ofKind(docs, ...RUNS_NAMESPACED).filter((d) => d.metadata.labels?.["app.kubernetes.io/component"] === "process-runs");
        expect(runs.length).toBeGreaterThan(0);
        for (const d of runs) expect(d.metadata.namespace, `${d.kind}/${d.metadata.name}`).toBe("second-runs");
        expect(pipelineEnv(docs).PROCESS_K8S_NAMESPACE).toBe("second-runs");
        expect(names(docs, "NodeClass")).toEqual(["second-runs"]);
        const pools = ofKind(docs, "NodePool");
        expect(pools.map((p) => p.metadata.name).sort()).toEqual(
          what === "gpu" ? ["second-runs-cpu-default", "second-runs-gpu-l4"] : ["second-runs-cpu-default"],
        );
        for (const p of pools) expect(p.spec.template.spec.nodeClassRef.name).toBe("second-runs");
        expect(names(docs, "ValidatingAdmissionPolicy")).toEqual(policyNames("second-runs"));
        const bindings = ofKind(docs, "ValidatingAdmissionPolicyBinding");
        expect(bindings.map((b) => b.metadata.name).sort()).toEqual(policyNames("second-runs"));
        for (const b of bindings) {
          expect(b.spec.policyName).toBe(b.metadata.name);
          expect(b.spec.matchResources.namespaceSelector).toEqual({ matchLabels: { "kubernetes.io/metadata.name": "second-runs" } });
        }
      }
    }
  });

  it("explicit names still win", () => {
    const docs = renders(release("second", { processRuns: { namespace: "elsewhere-runs", nodes: { nodeClass: { name: "shared-class" } } } }));
    expect(names(docs, "Namespace")).toEqual(["elsewhere-runs"]);
    expect(pipelineEnv(docs).PROCESS_K8S_NAMESPACE).toBe("elsewhere-runs");
    expect(names(docs, "NodeClass")).toEqual(["shared-class"]);
    for (const p of ofKind(docs, "NodePool")) expect(p.spec.template.spec.nodeClassRef.name).toBe("shared-class");
    expect(names(docs, "NodePool")).toEqual(["second-runs-cpu-default"]);
    expect(names(docs, "ValidatingAdmissionPolicy")).toEqual(policyNames("second-runs"));
    for (const b of ofKind(docs, "ValidatingAdmissionPolicyBinding")) {
      expect(b.spec.matchResources.namespaceSelector.matchLabels["kubernetes.io/metadata.name"]).toBe("elsewhere-runs");
    }
  });

  it("a release namespace that could collide is refused", () => {
    for (const ns of ["ci-runs", "a-runs-b"]) fails(release(ns), `release namespace "${ns}"`, "-runs", "I-190");
    for (const ns of ["runs-a", "second"]) renders(release(ns), ns);
  });

  it("a derived name past 63 characters is refused", () => {
    const long = "n".repeat(52);
    fails(release(long), "NodePool", `"${long}-runs-cpu-default" is 69 characters`);
    const family = "f".repeat(46);
    const docs = renders(
      release("second-envs", {
        processRuns: {
          defaultFamily: family,
          families: { "cpu-default": { enabled: false }, [family]: { quota: { cpu: 16, memoryGi: 64 }, nodePool: { requirements: [{ key: "kubernetes.io/arch", operator: "In", values: ["amd64"] }] } } },
        },
      }),
    );
    expect(names(docs, "NodePool")).toEqual([`second-envs-runs-${family}`]);
    expect(`second-envs-runs-${family}`).toHaveLength(63);
  });
});
