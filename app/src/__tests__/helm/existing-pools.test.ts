// @vitest-environment node
// K-11 (#271): a processRuns family on a node pool the chart does not own, placed by `placement` (a node selector
// and tolerations, used verbatim) instead of the derived stac-higher.io/flavor label and stac-higher.io/runs taint.
// Plan docs/superpowers/plans/2026-12-04-k11-existing-node-pools.md (D1–D8).
import { describe, expect, it } from "vitest";
import { helmReady, renderChart, scenario } from "../../../../infra/helm/stac-higher/tests/render.mjs";
import { POOL, shared } from "./runs-fixtures";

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
    // The kind shape: a default family without dedicated nodes beside an explicit family (D7: only families
    // without placement must be dedicated to be told apart).
    renders(
      shared({}, "kueue", false, { defaultFamily: "cpu-default", families: { "cpu-default": { enabled: true, dedicatedNodes: false } } }),
      "kind shape",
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
