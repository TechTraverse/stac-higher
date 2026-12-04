#!/usr/bin/env bash
# Lint and render the stac-higher chart under every values scenario, for the
# chart's floor Kubernetes version and a current one (K-12).
# Usage: scripts/check-helm.sh <out-dir>   (run from the repo root)
# Writes <out-dir>/<scenario>.yaml (the floor) and
# <out-dir>/kube-<kube_current>/<scenario>.yaml (the current version);
# helm.yml's kubeconform validates each against its own version's schemas.
set -euo pipefail

out=${1:?usage: scripts/check-helm.sh <out-dir>}
chart=infra/helm/stac-higher
vals=$chart/tests/values
# The floor: Chart.yaml's kubeVersion, the kind leg's KIND_NODE_IMAGE.
kube=1.34.0
# K-12: the kind leg's KIND_NODE_IMAGE_CURRENT (infra/kind/versions.env).
kube_current=1.37.0
mkdir -p "$out" "$out/kube-$kube_current"

run() {
  local name=$1
  shift
  local args=()
  local f version dest
  for f in "$@"; do args+=(-f "$f"); done
  echo "== $name"
  for version in "$kube" "$kube_current"; do
    dest=$out/$name.yaml
    [ "$version" = "$kube" ] || dest=$out/kube-$version/$name.yaml
    helm lint --strict --namespace stac-higher --kube-version "$version" "$chart" "${args[@]}" \
      || { echo "FAILED: helm lint, scenario $name, Kubernetes $version" >&2; exit 1; }
    helm template stac-higher "$chart" --namespace stac-higher --kube-version "$version" "${args[@]}" \
      > "$dest" \
      || { echo "FAILED: helm template, scenario $name, Kubernetes $version" >&2; exit 1; }
  done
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
