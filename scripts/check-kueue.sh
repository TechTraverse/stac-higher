#!/usr/bin/env bash
# Validate infra/kueue and infra/kubernetes against Kueue's OWN CRD schemas
# (K-6, plan K6-R15). Usage: scripts/check-kueue.sh [--schemas-only] [work-dir]
# (run from the repo root)
#
# Downloads the pinned Kueue manifests.yaml (sha256-checked against
# infra/kueue/kueue.env), turns its CRDs into JSON schemas with kubeconform's
# openapi2jsonschema.py (pinned, sha256-checked), deletes the v1beta1 schemas
# (Kueue v0.20 no longer serves v1beta1, so a v1beta1 manifest must fail), and
# runs kubeconform -strict. Built-in kinds (NetworkPolicy, the admission
# policy, RBAC) validate against Kubernetes' own schemas, for the chart's
# floor (1.34) and the kind leg's current version (K-12). kubeconform
# walks a directory recursively, so infra/kubernetes includes K-10's
# postgres-admission/ variants (admission policy and Role). CEL inside the
# admission policy cannot be checked statically: the kind leg is its test.
#
# --schemas-only: stop after writing the schemas to <work-dir>/schemas
# ({kind}_{version}.json, v1beta2 only), for another kubeconform run to use
# (R-8: the chart's rendered Kueue objects) as
#   -schema-location '<work-dir>/schemas/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json'
# That mode needs no kubeconform.
#
# Needs: curl, uv, and kubeconform v0.8.0 on PATH (CI installs it as
# .github/workflows/helm.yml does; locally download kubeconform-<os>-<arch>
# v0.8.0 from github.com/yannh/kubeconform/releases, check its sha256 --
# darwin-arm64: f84f4dfbebf4a6b0b230385fa065a39ea35e02608c2b50d025dcf64775a69d67
# -- and put the binary on PATH).
set -euo pipefail

schemas_only=false
if [ "${1:-}" = "--schemas-only" ]; then
  schemas_only=true
  shift
fi
work=${1:-$(mktemp -d)}
O2J_URL=https://raw.githubusercontent.com/yannh/kubeconform/v0.8.0/scripts/openapi2jsonschema.py
O2J_SHA256=d145babfbb765004030764e1b4e518bfb7a4bd7f111691a08fa57983b81881f3
# The floor and the current version (infra/kind/versions.env; K-12).
KUBE_VERSION=1.34.0
KUBE_VERSION_CURRENT=1.37.0

if ! $schemas_only && ! command -v kubeconform >/dev/null 2>&1; then
  echo "check-kueue: kubeconform v0.8.0 is not on PATH (see this script's header)" >&2
  exit 2
fi

sha256_check() { # <sha256> <file>
  if command -v sha256sum >/dev/null 2>&1; then
    echo "$1  $2" | sha256sum -c -
  else
    echo "$1  $2" | shasum -a 256 -c -
  fi
}

# shellcheck source=../infra/kueue/kueue.env
source infra/kueue/kueue.env
mkdir -p "$work"
curl -sSfL -o "$work/manifests.yaml" \
  "https://github.com/kubernetes-sigs/kueue/releases/download/${KUEUE_VERSION}/manifests.yaml"
sha256_check "$KUEUE_MANIFESTS_SHA256" "$work/manifests.yaml"
# K-6 review R3: every webhook the release registers is one the platform has
# reviewed and narrows (infra/kueue/webhooks.txt).
if ! $schemas_only; then
  uv run --no-project --with pyyaml python -I scripts/kueue-narrow-webhooks.py \
    "$work/manifests.yaml" "$work/manifests-narrowed.yaml" --expect infra/kueue/webhooks.txt
fi
curl -sSfL -o "$work/openapi2jsonschema.py" "$O2J_URL"
sha256_check "$O2J_SHA256" "$work/openapi2jsonschema.py"

rm -rf "$work/schemas"
mkdir "$work/schemas"
(cd "$work/schemas" && uv run --no-project --with pyyaml python -I ../openapi2jsonschema.py ../manifests.yaml >/dev/null)
rm -f "$work"/schemas/*_v1beta1.json
if ! ls "$work"/schemas/clusterqueue_v1beta2.json >/dev/null 2>&1; then
  echo "check-kueue: no ClusterQueue v1beta2 schema was generated" >&2
  exit 1
fi
if $schemas_only; then
  echo "check-kueue: Kueue ${KUEUE_VERSION} v1beta2 schemas in $work/schemas"
  exit 0
fi

for version in "$KUBE_VERSION" "$KUBE_VERSION_CURRENT"; do
  echo "== Kubernetes $version"
  kubeconform -strict -summary -kubernetes-version "$version" \
    -schema-location default \
    -schema-location "$work/schemas/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json" \
    infra/kueue/common infra/kueue/kind infra/kubernetes
done
