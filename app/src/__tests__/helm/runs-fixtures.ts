// R-8 (#144): the gpu-family scenario's GPU family and profile, shared by the helm render suites
// (tests/values/gpu-family.yaml carries the same values for scripts/check-helm.sh).
import { scenario } from "../../../../infra/helm/stac-higher/tests/render.mjs";

/** The gpu-family scenario's GPU family and profile (inline here; tests/values/gpu-family.yaml carries the same). */
export const GPU_FAMILY = {
  gpuResource: "nvidia.com/gpu",
  extraTaints: [{ key: "nvidia.com/gpu", effect: "NoSchedule" }],
  quota: { cpu: 16, memoryGi: 64, gpus: 2 },
  nodePool: {
    requirements: [
      { key: "eks.amazonaws.com/instance-gpu-manufacturer", operator: "In", values: ["nvidia"] },
      { key: "eks.amazonaws.com/instance-gpu-name", operator: "In", values: ["l4"] },
      { key: "kubernetes.io/arch", operator: "In", values: ["amd64"] },
      { key: "karpenter.sh/capacity-type", operator: "In", values: ["on-demand"] },
    ],
    headroom: { cpu: 4, memoryGi: 16 },
  },
};
/** Spec §3.2's gpu-l4 profile (queue wait 900 s so it fits the default credential cap). */
export const GPU_PROFILE = {
  id: "gpu-l4",
  label: "GPU — NVIDIA L4 (24 GB)",
  description: "Single L4. Inference, cupy/numba kernels, medium models.",
  tier: "gpu",
  accelerator: { vendor: "nvidia", model: "l4", memory_gb: 24 },
  cpu: { min: 2, max: 16, default: 4 },
  memory_mb: { min: 4096, max: 65536, default: 16384 },
  gpu_count: { min: 1, max: 1, default: 1 },
  max_queue_wait_seconds: 900,
  image: null,
  backend: {},
};

// K-11 (#271): a family on a node pool the chart does not own, placed by `placement` (plan
// docs/superpowers/plans/2026-12-04-k11-existing-node-pools.md, D1). tests/values/existing-pool.yaml carries the same.
/** An existing pool's placement: its label, its own taint (Equal) and a Spot taint (Exists, NoExecute). */
export const POOL = {
  nodeSelector: { "example.com/pool": "shared" },
  tolerations: [
    { key: "example.com/pool", operator: "Equal", value: "shared", effect: "NoSchedule" },
    { key: "example.com/spot", operator: "Exists", effect: "NoExecute" },
  ],
};

/** Deep merge of plain objects (arrays and scalars replaced), as Helm merges values. */
export function mergeValues(a: any, b: any): any {
  if (!a || typeof a !== "object" || Array.isArray(a) || !b || typeof b !== "object" || Array.isArray(b)) return b;
  const out = { ...a };
  for (const [k, v] of Object.entries(b)) out[k] = k in a ? mergeValues(a[k], v) : v;
  return out;
}

/**
 * Values with family `shared` on POOL as the default family, `cpu-default` off and no NodePools (the first
 * deployment's shape). `family` is spread over `shared`; `processRuns` is deep-merged over the result (other
 * families, `profileFamilies`, `nodes`).
 */
export function shared(
  family: object = {},
  admission: "kueue" | "postgres" = "kueue",
  withCapacity = admission === "postgres",
  processRuns: object = {},
) {
  const runs = {
    ...(admission === "postgres" ? { admission: "postgres" } : {}),
    defaultFamily: "shared",
    nodes: { enabled: false },
    families: {
      "cpu-default": { enabled: false },
      shared: { placement: POOL, quota: { cpu: 8, memoryGi: 32, gpus: 0 }, ...(withCapacity ? { capacity: 2 } : {}), ...family },
    },
  };
  return { processRuns: mergeValues(runs, processRuns) };
}

// R-12 (#272): a release in another namespace (plan docs/superpowers/plans/2026-12-04-r12-multi-release.md).
/**
 * renderChart options for release `releaseName` in namespace `ns`: `identity.namespace: ns` is merged into `values`
 * (the chart requires the two to match).
 */
export function release(ns: string, values: object = {}, releaseName = "stac-higher", valuesFiles: string[] = scenario("base")) {
  return { valuesFiles, values: mergeValues(values, { identity: { namespace: ns } }), releaseName, namespace: ns };
}

/** The cluster-scoped kinds the chart renders (R-12: a new one must be listed here, releases.test.ts checks). */
export const CLUSTER_KINDS = [
  "Namespace",
  "ValidatingAdmissionPolicy",
  "ValidatingAdmissionPolicyBinding",
  "WorkloadPriorityClass",
  "ResourceFlavor",
  "ClusterQueue",
  "NodeClass",
  "NodePool",
];

/**
 * A deep copy of `value` (rendered objects of a release in namespace `ns`) with its names mapped back to the legacy
 * release's (namespace stac-higher): a string equal to `ns` becomes `stac-higher`; then, in this order,
 * `<ns>-runs-process-runs` -> `process-runs`, `<ns>-runs-interactive` -> `interactive`, `<ns>-runs-triggered` ->
 * `triggered`, `system:serviceaccount:<ns>:` -> `system:serviceaccount:stac-higher:`, `<ns>-runs` -> `stac-higher-runs`.
 */
export function asLegacy(value: unknown, ns: string): unknown {
  if (typeof value === "string") {
    if (value === ns) return "stac-higher";
    return value
      .split(`${ns}-runs-process-runs`).join("process-runs")
      .split(`${ns}-runs-interactive`).join("interactive")
      .split(`${ns}-runs-triggered`).join("triggered")
      .split(`system:serviceaccount:${ns}:`).join("system:serviceaccount:stac-higher:")
      .split(`${ns}-runs`).join("stac-higher-runs");
  }
  if (Array.isArray(value)) return value.map((v) => asLegacy(v, ns));
  if (value && typeof value === "object") {
    return Object.fromEntries(Object.entries(value).map(([k, v]) => [k, asLegacy(v, ns)]));
  }
  return value;
}
