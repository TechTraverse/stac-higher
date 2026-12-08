// @vitest-environment node
// R-12 (#272): more than one release per cluster. Every name the runs plane puts outside the release namespace
// derives from the release namespace; the release in namespace stac-higher keeps today's names. Plan
// docs/superpowers/plans/2026-12-04-r12-multi-release.md (D1–D9, A1–A2).
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import { REPO_DIR, helmReady, renderChart, scenario } from "../../../../infra/helm/stac-higher/tests/render.mjs";
import { CLUSTER_KINDS, GPU_FAMILY, GPU_PROFILE, POOL, asLegacy, release, shared } from "./runs-fixtures";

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
    const docs = renders(release("second", { processRuns: { namespace: "jobs-elsewhere", nodes: { nodeClass: { name: "shared-class" } } } }));
    expect(names(docs, "Namespace")).toEqual(["jobs-elsewhere"]);
    expect(pipelineEnv(docs).PROCESS_K8S_NAMESPACE).toBe("jobs-elsewhere");
    expect(names(docs, "NodeClass")).toEqual(["shared-class"]);
    for (const p of ofKind(docs, "NodePool")) expect(p.spec.template.spec.nodeClassRef.name).toBe("shared-class");
    expect(names(docs, "NodePool")).toEqual(["second-runs-cpu-default"]);
    expect(names(docs, "ValidatingAdmissionPolicy")).toEqual(policyNames("second-runs"));
    for (const b of ofKind(docs, "ValidatingAdmissionPolicyBinding")) {
      expect(b.spec.matchResources.namespaceSelector.matchLabels["kubernetes.io/metadata.name"]).toBe("jobs-elsewhere");
    }
  });

  it("an explicit runs namespace that is another release's is refused", () => {
    for (const mode of MODES) {
      fails(
        release("alpha", withMode({ processRuns: { namespace: "beta-runs" } }, mode)),
        `processRuns.namespace "beta-runs"`,
        `"alpha-runs"`,
        `"stac-higher-runs"`,
        "another release's derived runs namespace",
      );
      for (const ns of ["alpha-runs", "stac-higher-runs", "jobs-alpha"]) {
        const docs = renders(release("alpha", withMode({ processRuns: { namespace: ns } }, mode)), `${ns} ${mode}`);
        expect(names(docs, "Namespace")).toEqual([ns]);
        expect(pipelineEnv(docs).PROCESS_K8S_NAMESPACE).toBe(ns);
      }
    }
    // The legacy release: its own derived runs namespace is stac-higher-runs; another release's is refused.
    fails(release("stac-higher", { processRuns: { namespace: "second-runs" } }), `processRuns.namespace "second-runs"`);
  });

  it("a release namespace that could collide is refused", () => {
    for (const ns of ["ci-runs", "a-runs-b"]) fails(release(ns), `release namespace "${ns}"`, "-runs", "I-190");
    for (const ns of ["runs-a", "second"]) renders(release(ns), ns);
  });

  it("a derived name past 63 characters is refused", () => {
    const long = "n".repeat(52);
    // Postgres mode: no Kueue name, which would be longer still (Task 3's test).
    fails(release(long, { processRuns: { admission: "postgres" } }), "NodePool", `"${long}-runs-cpu-default" is 69 characters`);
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

const FLAVOR_LABEL = "stac-higher.io/flavor";
const profilesOf = (docs: Doc[]) =>
  JSON.parse(docs.find((d) => d.kind === "ConfigMap" && d.metadata.name.endsWith("-config-files")).data["hardware-profiles.json"]);
const jobsPolicy = (docs: Doc[]) => docs.find((d) => d.kind === "ValidatingAdmissionPolicy" && d.metadata.name.endsWith("-runs-jobs"));
const priorityRule = (docs: Doc[]) => jobsPolicy(docs).spec.validations.find((v: any) => v.message.startsWith("[priority-class]"));

/** The three releases of the side-by-side tests: [release name, namespace]. */
const RELEASES: [string, string][] = [
  ["stac-higher", "stac-higher"],
  ["second", "second"],
  ["stac-higher", "third"],
];
/** Per mode: the family layouts the side-by-side tests render (values, values files). */
const LAYOUTS: Record<Mode, [string, object, string[]][]> = {
  kueue: [
    ["gpu", gpuValues(), scenario("base")],
    ["kind-kueue", {}, scenario("kind-kueue")],
    ["shared", shared(), scenario("base")],
  ],
  postgres: [
    ["gpu", withMode(gpuValues(), "postgres"), scenario("base")],
    ["kind-postgres (explicit non-default family)", {}, scenario("kind-postgres")],
    ["shared", shared({}, "postgres"), scenario("base")],
  ],
};
/** kind/namespace/name: cluster-scoped kinds have namespace "", namespaced objects their own or the release's. */
const keyOf = (d: Doc, ns: string) =>
  `${d.kind}/${CLUSTER_KINDS.includes(d.kind) ? "" : (d.metadata.namespace ?? ns)}/${d.metadata.name}`;

describe.skipIf(!helmReady())("R-12: Kueue names and two releases side by side", () => {
  it("Kueue names: the legacy release's are bare, another release's are prefixed", () => {
    const legacy = renders(release("stac-higher", gpuValues()));
    expect(names(legacy, "ClusterQueue")).toEqual([FIXTURE.clusterQueue]);
    expect(names(legacy, "WorkloadPriorityClass")).toEqual(Object.keys(FIXTURE.priorityClasses).sort());
    expect(names(legacy, "ResourceFlavor")).toEqual(["cpu-default", "gpu-l4"]);
    for (const f of ofKind(legacy, "ResourceFlavor")) expect(f.spec.nodeLabels[FLAVOR_LABEL]).toBe(f.metadata.name);

    const docs = renders(release("second", gpuValues()));
    const cq = ofKind(docs, "ClusterQueue");
    expect(cq.map((c) => c.metadata.name)).toEqual(["second-runs-process-runs"]);
    const lq = ofKind(docs, "LocalQueue");
    expect(lq.map((q) => [q.metadata.name, q.metadata.namespace, q.spec.clusterQueue])).toEqual([
      [FIXTURE.localQueue, "second-runs", "second-runs-process-runs"],
    ]);
    expect(Object.fromEntries(ofKind(docs, "WorkloadPriorityClass").map((w) => [w.metadata.name, w.value]))).toEqual({
      "second-runs-interactive": FIXTURE.priorityClasses.interactive,
      "second-runs-triggered": FIXTURE.priorityClasses.triggered,
    });
    const flavors = ofKind(docs, "ResourceFlavor");
    expect(flavors.map((f) => f.metadata.name).sort()).toEqual(["second-runs-cpu-default", "second-runs-gpu-l4"]);
    expect(cq[0].spec.resourceGroups[0].flavors.map((f: any) => f.name).sort()).toEqual(flavors.map((f) => f.metadata.name).sort());
    const pools = Object.fromEntries(ofKind(docs, "NodePool").map((p) => [p.metadata.name, p.spec.template.metadata.labels[FLAVOR_LABEL]]));
    const selectors = profilesOf(docs).profiles.map((p: any) => p.backend.kubernetes.node_selector[FLAVOR_LABEL]);
    for (const f of flavors) {
      const value = f.spec.nodeLabels[FLAVOR_LABEL];
      expect(value, f.metadata.name).toBe(f.metadata.name);
      expect(pools[f.metadata.name], f.metadata.name).toBe(value);
    }
    expect(new Set(selectors)).toEqual(new Set(flavors.map((f) => f.metadata.name)));

    // An explicit family's flavor is renamed; its nodeLabels stay its placement's nodeSelector.
    const explicit = renders(release("second", shared()));
    expect(ofKind(explicit, "ResourceFlavor").map((f) => [f.metadata.name, f.spec.nodeLabels])).toEqual([["second-runs-shared", POOL.nodeSelector]]);
    expect(profilesOf(explicit).profiles[0].backend.kubernetes.node_selector).toEqual(POOL.nodeSelector);
  });

  it("the jobs policy names the release's priority classes", () => {
    const legacy = priorityRule(renders(release("stac-higher")));
    expect(legacy.expression).toContain("in ['interactive', 'triggered']");
    expect(legacy.message).toContain("'interactive' or 'triggered'");
    const second = priorityRule(renders(release("second")));
    expect(second.expression).toContain("in ['second-runs-interactive', 'second-runs-triggered']");
    expect(second.expression).not.toMatch(/'interactive'|'triggered'/);
    expect(second.message).toContain("'second-runs-interactive' or 'second-runs-triggered'");
    const pg = renders(release("second", { processRuns: { admission: "postgres" } }));
    expect(jobsPolicy(pg).spec.validations.some((v: any) => v.message.startsWith("[priority-class]"))).toBe(false);
  });

  it("the pipeline gets the priority classes only where they differ", () => {
    expect(JSON.parse(pipelineEnv(renders(release("second"))).PROCESS_K8S_PRIORITY_CLASSES)).toEqual({
      interactive: "second-runs-interactive",
      triggered: "second-runs-triggered",
    });
    expect(pipelineEnv(renders(release("stac-higher")))).not.toHaveProperty("PROCESS_K8S_PRIORITY_CLASSES");
    expect(pipelineEnv(renders(release("second", { processRuns: { admission: "postgres" } })))).not.toHaveProperty("PROCESS_K8S_PRIORITY_CLASSES");
    for (const ns of ["stac-higher", "second"]) {
      fails(release(ns, { pipeline: { env: { PROCESS_K8S_PRIORITY_CLASSES: "{}" } } }), "pipeline.env.PROCESS_K8S_PRIORITY_CLASSES");
    }
  });

  it("a family name containing -runs- is refused; the 63-character limit covers the Kueue names", () => {
    const fam = { "gpu-runs-a": { ...GPU_FAMILY } };
    for (const ns of ["stac-higher", "second"]) {
      fails(release(ns, { processRuns: { families: fam } }), "processRuns.families.gpu-runs-a", "-runs-");
    }
    const ns = "n".repeat(46);
    fails(release(ns), "ClusterQueue", `"${ns}-runs-process-runs" is 64 characters`);
    const pg = renders(release(ns, { processRuns: { admission: "postgres" } }));
    expect(names(pg, "NodePool")).toEqual([`${ns}-runs-cpu-default`]);
    expect(`${ns}-runs-cpu-default`).toHaveLength(63);
  });

  it("two releases share no object", () => {
    for (const mode of MODES) {
      for (const [what, values, files] of LAYOUTS[mode]) {
        const sets = RELEASES.map(([name, ns]) => {
          const docs = renders(release(ns, values, name, files), `${mode} ${what} ${name}/${ns}`);
          for (const d of docs) {
            expect(CLUSTER_KINDS.includes(d.kind) || typeof d.metadata.namespace === "string", `${d.kind}/${d.metadata.name} is cluster-scoped or namespaced`).toBe(true);
          }
          const keys = docs.map((d) => keyOf(d, ns));
          expect(new Set(keys).size, `${mode} ${what} ${ns}: unique keys`).toBe(keys.length);
          return new Set(keys);
        });
        for (let i = 0; i < sets.length; i++) {
          for (let j = i + 1; j < sets.length; j++) {
            const shared = [...sets[i]].filter((k) => sets[j].has(k));
            expect(shared, `${mode} ${what}: ${RELEASES[i].join("/")} and ${RELEASES[j].join("/")}`).toEqual([]);
          }
        }
      }
    }
  });

  it("each release's objects point only at its own", () => {
    for (const mode of MODES) {
      const labelValues = RELEASES.map(([name, ns]) => {
        const docs = renders(release(ns, withMode(gpuValues(), mode), name), `${mode} ${ns}`);
        const runsNs = ns === "stac-higher" ? FIXTURE.namespace : `${ns}-runs`;
        const only = { matchLabels: { "kubernetes.io/metadata.name": runsNs } };
        for (const b of ofKind(docs, "ValidatingAdmissionPolicyBinding")) expect(b.spec.matchResources.namespaceSelector, b.metadata.name).toEqual(only);
        for (const c of ofKind(docs, "ClusterQueue")) expect(c.spec.namespaceSelector).toEqual(only);
        const upd = ofKind(docs, "ValidatingAdmissionPolicy").find((d) => d.metadata.name.endsWith("-runs-pod-updates"));
        expect(upd.spec.matchConditions[0].expression).toBe(`request.userInfo.username == 'system:serviceaccount:${ns}:stac-higher-pipeline'`);
        return new Set(ofKind(docs, "NodePool").map((p) => p.spec.template.metadata.labels[FLAVOR_LABEL]));
      });
      for (let i = 0; i < labelValues.length; i++) {
        for (let j = i + 1; j < labelValues.length; j++) {
          expect([...labelValues[i]].filter((v) => labelValues[j].has(v)), `${mode}: label values`).toEqual([]);
        }
      }
    }
  });

  it("the smallest footprint of a non-legacy release renders exactly these objects", () => {
    // README "Several releases in one cluster": postgres mode, clusterObjects: false, the runs namespace created by
    // the cluster team (createNamespace: false), so a deployer without cluster-scoped rights can install it.
    const smallest = { processRuns: { admission: "postgres", clusterObjects: false, createNamespace: false } };
    const docs = renders(release("demo-dev", smallest));
    expect(docs.filter((d) => CLUSTER_KINDS.includes(d.kind))).toEqual([]);
    const runsPlane = docs.filter((d) => d.metadata.namespace === "demo-dev-runs");
    expect(runsPlane.map((d) => `${d.kind}/${d.metadata.name}`).sort()).toEqual(
      [
        "ServiceAccount/stac-higher-run",
        "Role/stac-higher-pipeline",
        "RoleBinding/stac-higher-pipeline",
        "NetworkPolicy/stac-higher-runs-default-deny",
        "NetworkPolicy/stac-higher-runs-process-isolated",
        "NetworkPolicy/stac-higher-runs-image-scan",
        "ResourceQuota/stac-higher-runs",
      ].sort(),
    );
    expect(runsPlane.every((d) => d.metadata.labels["app.kubernetes.io/component"] === "process-runs")).toBe(true);
    expect(pipelineEnv(docs).PROCESS_K8S_NAMESPACE).toBe("demo-dev-runs");
    // With the chart creating the runs namespace, that Namespace is the only cluster-scoped object.
    const withNs = renders(release("demo-dev", { processRuns: { admission: "postgres", clusterObjects: false } }));
    expect(withNs.filter((d) => CLUSTER_KINDS.includes(d.kind)).map((d) => `${d.kind}/${d.metadata.name}`)).toEqual(["Namespace/demo-dev-runs"]);
  });

  it("asLegacy maps a release's names back to the legacy release's", () => {
    expect(
      asLegacy(
        ["second", "second-runs", "second-runs-jobs", "second-runs-process-runs", "second-runs-interactive", "system:serviceaccount:second:p", "x-second"],
        "second",
      ),
    ).toEqual(["stac-higher", "stac-higher-runs", "stac-higher-runs-jobs", "process-runs", "interactive", "system:serviceaccount:stac-higher:p", "x-second"]);
  });
});
