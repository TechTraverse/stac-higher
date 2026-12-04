#!/usr/bin/env bash
# Lint and render the stac-higher chart under every values scenario.
# Usage: scripts/check-helm.sh <out-dir>   (run from the repo root)
set -euo pipefail

out=${1:?usage: scripts/check-helm.sh <out-dir>}
chart=infra/helm/stac-higher
vals=$chart/tests/values
kube=1.34.0
mkdir -p "$out"

# run_as <release> <namespace> <scenario> <values files...>
run_as() {
  local release=$1 namespace=$2 name=$3
  shift 3
  local args=()
  local f
  for f in "$@"; do args+=(-f "$f"); done
  echo "== $name"
  helm lint --strict --namespace "$namespace" --kube-version "$kube" "$chart" "${args[@]}" \
    || { echo "FAILED: helm lint, scenario $name" >&2; exit 1; }
  helm template "$release" "$chart" --namespace "$namespace" --kube-version "$kube" "${args[@]}" \
    > "$out/$name.yaml" \
    || { echo "FAILED: helm template, scenario $name" >&2; exit 1; }
}

# run <scenario> <values files...>: release stac-higher in namespace stac-higher (the legacy release, R-12).
run() {
  run_as stac-higher stac-higher "$@"
}

run base "$vals/base.yaml"
run existing-secrets "$vals/base.yaml" "$vals/existing-secrets.yaml"
run irsa "$vals/base.yaml" "$vals/irsa.yaml"
run digests-mirror "$vals/base.yaml" "$vals/digests-mirror.yaml"
run existing-irsa "$vals/base.yaml" "$vals/existing-secrets.yaml" "$vals/irsa.yaml"
run r5 "$vals/r5-helm-values.yaml" "$vals/r5-deployment.yaml"
run demo-seed "$vals/base.yaml" "$vals/demo-seed.yaml"
run example infra/examples/aws-eks/values.yaml
run kind-kueue "$vals/base.yaml" "$vals/kind-kueue.yaml"
run kind-postgres "$vals/base.yaml" "$vals/kind-postgres.yaml"
run cluster-owned "$vals/base.yaml" "$vals/cluster-owned.yaml"
run gpu-family "$vals/base.yaml" "$vals/gpu-family.yaml"
run nodes-external "$vals/base.yaml" "$vals/nodes-external.yaml"
run existing-pool "$vals/base.yaml" "$vals/existing-pool.yaml"
# R-12: a second release in namespace "second" (names derived from the namespace), in each admission mode.
run_as second second second-release "$vals/base.yaml" "$vals/gpu-family.yaml" "$vals/second-release.yaml"
run_as second second second-release-postgres "$vals/base.yaml" "$vals/existing-pool.yaml" "$vals/second-release.yaml"
