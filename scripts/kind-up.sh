#!/usr/bin/env bash
# Bring up the Kubernetes executor's kind cluster (K-6, plan K6-R2..R6, R19,
# R25; K-10; K-12). Usage: scripts/kind-up.sh <out-dir> [kueue|postgres]
# (run from the repo root; the admission mode defaults to kueue).
# KIND_KUBERNETES=floor|current picks the node image from
# infra/kind/versions.env (default floor: KIND_NODE_IMAGE; current:
# KIND_NODE_IMAGE_CURRENT, K-12); kubectl should be the matching
# KUBECTL_VERSION[_CURRENT] (a different one is reported, not refused).
#
# Creates kind cluster `stac-higher` (pinned node image) and applies K-5's
# infra/kubernetes/ (namespace, run ServiceAccount, the pipeline's Role and
# binding, the default-deny NetworkPolicy). Then, by admission mode
# (PROCESS_K8S_ADMISSION):
#   kueue     installs the pinned Kueue release by server-side apply with
#             infra/kueue/config/kind.yaml swapped in, and applies
#             infra/kueue/{common,kind} (queues, priorities, the admission
#             policies);
#   postgres  installs NO Kueue and applies infra/kubernetes/postgres-admission/
#             (the admission policies without Kueue's rules, and the Role
#             without its Kueue grant, which replaces the one above), and the
#             chart's ResourceQuota on the runs namespace (rendered with
#             kind-postgres.yaml, K-10 review).
# In both, the Helm chart's own placement policy (R-8: rendered with the
# mode's kind-equivalent values, so the kind leg runs the chart's CEL on a
# real API server); then it waits until the admission policies enforce (and
# in kueue mode the queues are Active) and mints a 2 h token for the
# pipeline's ServiceAccount. Writes into <out-dir>:
#   admin.kubeconfig   kind's admin credentials (the test HARNESS only)
#   pipeline.token     the pipeline ServiceAccount's bound token (the EXECUTOR)
#   ca.crt             the cluster CA
#   kind.env           what the kind test modules read (`set -a; . kind.env`):
#                      the mode, the node image, and in postgres mode the chart's
#                      PROCESS_K8S_SCAN_PLACEMENT and the caller's DATABASE_URL
#                      (export it first: the postgres module's capacity test
#                      needs a database with the app's migrations)
# It does not build or load the run image (the workflow overlaps that with
# cluster creation); it prints the commands a local user runs for it.
# Needs: docker, kind, kubectl, helm, curl, uv, sha256sum or shasum. Never prints
# the token.
set -euo pipefail

out=${1:?usage: scripts/kind-up.sh <out-dir> [kueue|postgres]}
admission=${2:-kueue}
case "$admission" in
  kueue | postgres) ;;
  *) echo "kind-up: the admission mode must be kueue or postgres, not '$admission'" >&2; exit 2 ;;
esac
kubernetes=${KIND_KUBERNETES:-floor}
case "$kubernetes" in
  floor | current) ;;
  *) echo "kind-up: KIND_KUBERNETES must be floor or current, not '$kubernetes'" >&2; exit 2 ;;
esac
mkdir -p "$out"
out=$(cd "$out" && pwd)
kc="$out/admin.kubeconfig"
RUNS_NS=stac-higher-runs
PIPELINE_NS=stac-higher
PIPELINE_SA=stac-higher-pipeline
CLUSTER=stac-higher
RUNTIME_IMAGE=stac-higher-process-runtime:kind
# The chart's kind-equivalent values for the mode (R-8; K-10).
CHART_VALUES=infra/helm/stac-higher/tests/values/kind-$admission.yaml

# shellcheck source=../infra/kind/versions.env
source infra/kind/versions.env
# shellcheck source=../infra/kueue/kueue.env
source infra/kueue/kueue.env
# K-12: the leg's Kubernetes version; the chart is rendered for the same one.
if [ "$kubernetes" = current ]; then
  node_image=$KIND_NODE_IMAGE_CURRENT
  kubectl_version=$KUBECTL_VERSION_CURRENT
else
  node_image=$KIND_NODE_IMAGE
  kubectl_version=$KUBECTL_VERSION
fi
kube_version=${node_image#kindest/node:v}
kube_version=${kube_version%%@*}

k() { kubectl --kubeconfig "$kc" "$@"; }
step() { echo "== kind-up: $*"; }
die() { echo "kind-up: FAILED: $*" >&2; exit 1; }
sha256_check() { # <sha256> <file>
  if command -v sha256sum >/dev/null 2>&1; then
    echo "$1  $2" | sha256sum -c -
  else
    echo "$1  $2" | shasum -a 256 -c -
  fi
}

client=$(kubectl version --client -o json 2>/dev/null \
  | sed -n 's/.*"gitVersion": *"\([^"]*\)".*/\1/p' | head -n 1) || true
[ "$client" = "$kubectl_version" ] \
  || echo "kind-up: note: kubectl is ${client:-unknown}; the $kubernetes pin is $kubectl_version" >&2

step "kind cluster $CLUSTER ($node_image)"
kind create cluster --config infra/kind/cluster.yaml --image "$node_image" \
  --kubeconfig "$kc" --wait 180s

if [ "$admission" = kueue ]; then
  step "Kueue $KUEUE_VERSION (K6-R6)"
  curl -sSfL -o "$out/kueue-manifests.yaml" \
    "https://github.com/kubernetes-sigs/kueue/releases/download/${KUEUE_VERSION}/manifests.yaml"
  sha256_check "$KUEUE_MANIFESTS_SHA256" "$out/kueue-manifests.yaml" \
    || die "Kueue manifests.yaml does not match KUEUE_MANIFESTS_SHA256 (infra/kueue/kueue.env)"
  # K-6 review R3 (docs/ISSUES.md I-186): Kueue's webhooks match only the runs
  # namespace, so nothing elsewhere depends on Kueue being up.
  uv run --no-project --with pyyaml python -I scripts/kueue-narrow-webhooks.py \
    "$out/kueue-manifests.yaml" "$out/kueue-manifests-narrowed.yaml" \
    --namespace "$RUNS_NS" --expect infra/kueue/webhooks.txt
  k apply --server-side -f "$out/kueue-manifests-narrowed.yaml" >/dev/null
  k -n kueue-system create configmap kueue-manager-config \
    --from-file=controller_manager_config.yaml=infra/kueue/config/kind.yaml \
    --dry-run=client -o yaml \
    | k apply --server-side --force-conflicts --field-manager=stac-higher -f -
  k -n kueue-system rollout restart deploy/kueue-controller-manager
  k -n kueue-system rollout status deploy/kueue-controller-manager --timeout=300s
else
  step "no Kueue: Postgres admits process runs (K-10)"
fi

step "the pipeline's identity and K-5's runs namespace objects (infra/kubernetes)"
k create namespace "$PIPELINE_NS"
k -n "$PIPELINE_NS" create serviceaccount "$PIPELINE_SA"
# The namespace first: kubectl applies a directory file by file.
k apply --server-side -f infra/kubernetes/namespace.yaml
k apply --server-side -f infra/kubernetes/

if [ "$admission" = kueue ]; then
  step "Kueue objects and the admission policies (infra/kueue/common, infra/kueue/kind)"
  # Kueue's webhooks answer a little after its Deployment reports available.
  applied=false
  for _ in $(seq 1 12); do
    if k apply --server-side -f infra/kueue/common/ -f infra/kueue/kind/; then
      applied=true
      break
    fi
    sleep 5
  done
  $applied || die "the Kueue objects were not accepted after 12 tries (is Kueue's webhook up?)"
else
  # The variant Role is the same object as infra/kubernetes/pipeline-role.yaml;
  # applied by the same field manager, its rules list replaces the Kueue-mode one.
  step "the admission policies and Role without Kueue (infra/kubernetes/postgres-admission)"
  k apply --server-side -f infra/kubernetes/postgres-admission/
fi
# R-8 (#144, plan addendum A-R3): the chart's chart-only admission policy, rendered
# with the kind-equivalent values its drift test uses (one family, not dedicated)
# and applied as the chart would. A server-side dry run first, so a policy the
# API server refuses at create (a CEL compile error) fails here with its message.
# K-10: in postgres mode from kind-postgres.yaml (no scan-without-placement branch).
helm template stac-higher infra/helm/stac-higher --namespace "$PIPELINE_NS" \
  --kube-version "$kube_version" \
  -f infra/helm/stac-higher/tests/values/base.yaml \
  -f "$CHART_VALUES" \
  --show-only templates/runs-placement-policy.yaml >"$out/placement-policy.yaml" \
  || die "helm could not render the chart's placement policy"
k apply --server-side --dry-run=server -f "$out/placement-policy.yaml" \
  || die "the API server refused the chart's placement policy (above)"
k apply --server-side -f "$out/placement-policy.yaml"
if [ "$admission" = kueue ]; then
  k wait --for=condition=Active clusterqueue/process-runs --timeout=120s
  k -n "$RUNS_NS" wait --for=condition=Active localqueue/process-runs --timeout=120s
else
  # K-10 (plan D3): the image-scan placement the chart gives the pipeline in
  # this mode (the default family's), so the tests' executor runs as the
  # chart configures it and the placement policy above judges it.
  helm template stac-higher infra/helm/stac-higher --namespace "$PIPELINE_NS" \
    --kube-version "$kube_version" \
    -f infra/helm/stac-higher/tests/values/base.yaml \
    -f "$CHART_VALUES" \
    --show-only templates/config-env.yaml >"$out/config-env.yaml" \
    || die "helm could not render the chart's pipeline environment"
  scan_placement=$(uv run --no-project --with pyyaml python -I -c '
import sys, yaml
for doc in yaml.safe_load_all(open(sys.argv[1])):
    if doc and doc["metadata"]["name"].endswith("-env-pipeline"):
        print(doc["data"]["PROCESS_K8S_SCAN_PLACEMENT"])
' "$out/config-env.yaml") || die "could not read PROCESS_K8S_SCAN_PLACEMENT from the chart's render"
  [ -n "$scan_placement" ] || die "the chart rendered no PROCESS_K8S_SCAN_PLACEMENT in postgres mode"
  # K-10 review: the chart's ResourceQuota on the runs namespace, the cluster-side
  # bound on what the pipeline can run at once in this mode (the postgres kind
  # module reads it back and runs a pod past it).
  helm template stac-higher infra/helm/stac-higher --namespace "$PIPELINE_NS" \
    --kube-version "$kube_version" \
    -f infra/helm/stac-higher/tests/values/base.yaml \
    -f "$CHART_VALUES" \
    --show-only templates/runs-quota.yaml >"$out/runs-quota.yaml" \
    || die "helm could not render the chart's runs ResourceQuota"
  k apply --server-side -f "$out/runs-quota.yaml"
  # The API server refuses every pod in the namespace ("status unknown for
  # quota") until the quota controller has computed the quota's usage.
  counted=false
  for _ in $(seq 1 30); do
    if [ -n "$(k -n "$RUNS_NS" get resourcequota stac-higher-runs \
      -o jsonpath='{.status.used.requests\.cpu}')" ]; then counted=true; break; fi
    sleep 2
  done
  $counted || die "the runs ResourceQuota's usage was never computed (status.used)"
fi

step "admission policies: type-checked and enforcing (K6-R25)"
# Both modes apply all three (the postgres variant keeps the policy names).
for policy in stac-higher-runs-jobs stac-higher-runs-pod-updates stac-higher-runs-placement; do
  checked=false
  for _ in $(seq 1 30); do
    gen=$(k get validatingadmissionpolicy "$policy" -o jsonpath='{.metadata.generation}')
    seen=$(k get validatingadmissionpolicy "$policy" -o jsonpath='{.status.observedGeneration}')
    if [ -n "$seen" ] && [ "$seen" = "$gen" ]; then checked=true; break; fi
    sleep 2
  done
  $checked || die "ValidatingAdmissionPolicy $policy was never type-checked (status.observedGeneration)"
  warnings=$(k get validatingadmissionpolicy "$policy" \
    -o jsonpath='{.status.typeChecking.expressionWarnings}')
  if [ -n "$warnings" ]; then
    echo "$warnings" >&2
    die "ValidatingAdmissionPolicy $policy has CEL type-checking warnings (above)"
  fi
done
# The probe breaks rules both modes' Job policy carries (no serviceAccountName,
# so [service-account]; no run labels, so [run-labels]), so a refusal by
# stac-higher-runs-jobs proves enforcement whichever file was applied.
probe_job() {
  cat <<EOF
apiVersion: batch/v1
kind: Job
metadata:
  name: k6-policy-probe
  namespace: $RUNS_NS
spec:
  template:
    spec:
      restartPolicy: Never
      containers:
        - name: probe
          image: $RUNTIME_IMAGE
EOF
}
enforcing=false
for _ in $(seq 1 30); do
  if result=$(probe_job | k create --dry-run=server -f - 2>&1); then
    : # admitted: the policy is not active yet
  elif grep -q 'stac-higher-runs-jobs' <<<"$result"; then
    enforcing=true
    break
  else
    echo "$result" >&2
  fi
  sleep 2
done
$enforcing || die "the runs namespace still admits a Job the jobs policy refuses after 60 s"

step "credentials for the tests (the executor runs as $PIPELINE_SA)"
umask 077
k -n "$PIPELINE_NS" create token "$PIPELINE_SA" --duration=2h >"$out/pipeline.token"
if [ -n "${GITHUB_ACTIONS:-}" ]; then
  echo "::add-mask::$(cat "$out/pipeline.token")"
fi
k config view --raw -o jsonpath='{.clusters[0].cluster.certificate-authority-data}' \
  | base64 -d >"$out/ca.crt"
url=$(k config view -o jsonpath='{.clusters[0].cluster.server}')
[ "$url" = "https://127.0.0.1:6443" ] || echo "kind-up: note: the API server is at $url" >&2

cat >"$out/kind.env" <<EOF
KIND_INTEGRATION=1
PROCESS_EXECUTOR=kubernetes
PROCESS_K8S_ADMISSION=$admission
KIND_NODE_IMAGE=$node_image
PROCESS_K8S_API_URL=$url
PROCESS_K8S_TOKEN_FILE=$out/pipeline.token
PROCESS_K8S_CA_FILE=$out/ca.crt
KIND_ADMIN_KUBECONFIG=$kc
KIND_RUNTIME_IMAGE=$RUNTIME_IMAGE
KIND_OUT=$out
EOF
if [ "$admission" = postgres ]; then
  # Shell-quoted: the file is sourced, and the placement is JSON.
  printf 'PROCESS_K8S_SCAN_PLACEMENT=%q\n' "$scan_placement" >>"$out/kind.env"
  if [ -n "${DATABASE_URL:-}" ]; then
    printf 'DATABASE_URL=%q\n' "$DATABASE_URL" >>"$out/kind.env"
  else
    echo "kind-up: note: DATABASE_URL is not exported; test_integration_kind_postgres.py needs it" >&2
  fi
fi

if [ "$admission" = kueue ]; then
  echo "kind-up: kind $KIND_VERSION, node $node_image, Kueue $KUEUE_VERSION, API $url"
else
  echo "kind-up: kind $KIND_VERSION, node $node_image, no Kueue (postgres admission), API $url"
fi
echo "kind-up: the run image is not loaded by this script. Locally:"
echo "  docker buildx bake -f services/process-runtime/docker-bake.hcl runtime --set runtime.tags=$RUNTIME_IMAGE --load"
echo "  kind load docker-image $RUNTIME_IMAGE --name $CLUSTER"
