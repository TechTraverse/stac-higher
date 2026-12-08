# stac-higher Helm chart

Tracking: epic #136. Spec:
[`../../../docs/superpowers/specs/2026-11-02-deployment-artifacts-design.md`](../../../docs/superpowers/specs/2026-11-02-deployment-artifacts-design.md)
§6; ADR [0024](../../../docs/decisions/0024-deployment-artifacts.md).

The Kubernetes side of a STAC Higher deployment: the app, the pipeline, the
catalog plane (stac-fastapi behind the auth-proxy, titiler, tipg), the
cube-server, the database hook Jobs, their configuration, Secrets wiring,
Ingresses and NetworkPolicies, and the process-runs plane (the runs namespace,
its RBAC and NetworkPolicies, its admission policies, Kueue's objects unless
Postgres admits runs, and the runs NodePools).
This repo publishes the chart only; it holds no cluster, account or values
for one. The AWS side is [`../../terraform/README.md`](../../terraform/README.md),
whose `helm_values` output this chart accepts as is. Chart `apiVersion: v2`;
it works on Helm 3 and 4 and needs Kubernetes 1.34 or later.

Tested range: Kubernetes 1.34 (the floor) and 1.37. `scripts/check-helm.sh`
lints and renders every scenario for both, and `.github/workflows/helm.yml`
validates each render against its version's schemas (kubeconform). The
kind workflow (`.github/workflows/kind.yml`) runs the process-runs plane on
both, in each admission mode: kind v0.33.0's node images v1.34.11 and
v1.37.0, pinned in `infra/kind/versions.env`. Kueue v0.20.8 runs its own
end-to-end suites on 1.34 to 1.37 (`E2E_K8S_VERSIONS` in its
[`hack/make/test.mk`](https://github.com/kubernetes-sigs/kueue/blob/v0.20.8/hack/make/test.mk)).
The minors between (1.35, 1.36) are not run here; what kind cannot show is
`docs/ISSUES.md` I-185.

## Cluster prerequisites

- EKS 1.34+ with Auto Mode (managed Karpenter, built-in load balancing, the
  Pod Identity agent).
- NetworkPolicy enforcement enabled, from a pod's first packet. The chart
  renders NetworkPolicies; without an enforcing CNI they are inert. EKS Auto
  Mode: ConfigMap `amazon-vpc-cni` in `kube-system` with
  `enable-network-policy-controller: "true"`, and the runs NodeClass's
  `networkPolicy: DefaultDeny` (the chart's default). VPC CNI on managed
  nodes: the add-on's `enableNetworkPolicy: "true"` and
  `NETWORK_POLICY_ENFORCING_MODE=strict` in the `aws-node` container. In the
  standard mode a new run pod has open egress until the CNI has learned it
  (measured ~0.5 s on kind; `docs/ISSUES.md` I-188, #207). Strict mode denies
  every pod no policy allows, CoreDNS included, so the platform's own allow
  policies must exist first.
- With `processRuns.admission: kueue` (the default) only: Kueue at the
  version pinned in `infra/kueue/kueue.env` (v0.20.8), installed
  as `infra/kueue/README.md` "Installing on a cluster" says: its
  `manifests.yaml` passed through `scripts/kueue-narrow-webhooks.py` (as
  released, Kueue's webhooks would make every pod, Deployment and StatefulSet
  write in the cluster depend on Kueue; `docs/ISSUES.md` I-186) and configured
  with `infra/kueue/config/production.yaml` (`waitForPodsReady`,
  `manageJobsWithoutQueueName: false`). The chart does not install Kueue; it
  renders Kueue's objects for the runs plane (see Process runs).
  **The narrowing lists the runs namespace of every kueue-mode release in the
  cluster**: `--namespace` once per release, each release's runs namespace
  (`processRuns.namespace`, by default `<release namespace>-runs`:
  `stac-higher-runs` for the release in namespace `stac-higher`). Kueue is one
  per cluster, so adding a release means re-running the narrowing and
  re-applying Kueue's manifests. A kueue-mode release left out has its run
  Jobs never seen by Kueue's webhooks: nothing suspends them, and its jobs
  policy's `[suspended]` rule refuses every run. The chart cannot detect
  this. With
  `processRuns.admission: postgres` Kueue is not a prerequisite (see Process
  runs, "Admission mode").
- The runs plane's cluster inputs, which Terraform's `helm_values` does not
  carry (the cluster repo knows them): the cluster's CoreDNS address for
  `processRuns.network.dns` (Auto Mode has no `kube-dns` Service: the `.10`
  of the service CIDR, `/32`); the runs nodes' IAM role, subnet and
  security-group selectors for `processRuns.nodes.nodeClass`.
- The runs nodes' IAM role (`processRuns.nodes.nodeClass.role`, with
  `nodeClass.create`). It needs:
  - a trust policy for `ec2.amazonaws.com`, and the managed policies
    `AmazonEKSWorkerNodeMinimalPolicy` and
    `AmazonEC2ContainerRegistryPullOnly` (EKS User Guide, "Amazon EKS Auto
    Mode node IAM role");
  - `ecr:BatchImportUpstreamImage` and `ecr:CreateRepository` on the
    pull-through cache's repositories, for the first, uncached pull of an
    image through the cache (`infra/terraform/modules/registry/README.md`,
    "Cluster prerequisite");
  - an EKS access entry of type `EC2` for the role, associated with the
    access policy `AmazonEKSAutoNodePolicy` at cluster scope. EKS creates one
    only for its built-in node class (EKS User Guide, "Create a Node Class
    for Amazon EKS", "Create node class access entry").
  The security-group selector must include the cluster security group
  (`aws eks describe-cluster --query cluster.resourcesVpcConfig.clusterSecurityGroupId`)
  so the nodes reach the control plane.
- Node egress to ECR (API, `dkr`, and S3 for layers) and to every registry a
  user image is pulled from. Pulls are the kubelet's, outside pod
  NetworkPolicy; user images skip the mirror (`docs/ISSUES.md` I-183).
- Install RBAC for the cluster-scoped kinds the chart renders with
  `processRuns.clusterObjects`: `ClusterQueue`, `ResourceFlavor`,
  `WorkloadPriorityClass` (`kueue.x-k8s.io`, kueue admission mode only),
  `ValidatingAdmissionPolicy` and `ValidatingAdmissionPolicyBinding`
  (`admissionregistration.k8s.io`), `NodePool` (`karpenter.sh`) and
  `NodeClass` (`eks.amazonaws.com`), plus the runs `Namespace`.
- IPv4. Runs are not supported on an IPv6 cluster (policies there do not
  filter a pod's IPv4 egress; the chart refuses IPv6 CIDRs in the runs
  values, `docs/ISSUES.md` I-191).
- One release per namespace; several per cluster (Process runs, "Several
  releases in one cluster"; `docs/ISSUES.md` I-190).
- External Secrets Operator with a `ClusterSecretStore` for Secrets Manager,
  or Secrets the deployment creates itself (see Secrets modes).
- An IngressClass and TLS: an ACM ARN in annotations on the ALB, or cert-manager
  with `ingress.tlsSecretName`.
- Optional: the Prometheus Operator, for the `ServiceMonitor` behind
  `pipeline.metrics.serviceMonitor.enabled`.
- A dedicated namespace, equal to `identity.namespace` (default `stac-higher`);
  the render fails otherwise. The chart's NetworkPolicies start from
  default-deny ingress, so do not share the namespace with other workloads.
- The RDS CA bundle: a ConfigMap named in `database.caBundle.existingConfigMap`,
  or the PEM passed in `database.caBundle.pem`. With `sslMode: verify-full`
  exactly one of the two is required.

## Values

Every key at depth 2 or less. `null` means required. Section rows list the
section's own keys; the schema (`values.schema.json`) rejects unknown keys in
the closed sections (`aws`, `registry`, `publicUrls`, `objectStore`,
`database`, `identity`, `secrets.arns`, `secrets.existing`, `demoDestination`,
`demoSeed`, `processRuns` and every block inside it).
Rendering fails with a message starting with the offending key path.

| Key | Default | Meaning |
|---|---|---|
| `nameOverride`, `fullnameOverride` | `""` | Standard overrides. The fullname is capped at 42 characters (the longest suffix appended is 21 and object names stop at 63); longer fails the render. |
| `global` | | Image selection. |
| `global.imageRepository` | `ghcr.io/techtraverse/stac-higher` | Upstream image is `<imageRepository>-<key>`. |
| `global.imageTag` | `""` | `""` means the chart's `appVersion`. |
| `global.imageDigests` | `{}` | The release manifest's `images.*.digest`, keys verbatim. When set, images pin by digest. |
| `global.imageRegistry` | `""` | The GHCR mirror prefix; replaces the leading `ghcr.io` of images the chart pulls. |
| `registry` | | ECR mirror information. |
| `registry.host` | `""` | The ECR registry host. Informational. |
| `registry.mirrorPrefixes` | `{}` | `ghcr.io`, `docker.io`, `quay.io` mapped to prefixes. The pull rewrite falls back to it when `global.imageRegistry` is blank. Also feeds the pipeline's `PROCESS_K8S_REGISTRY_MIRRORS` (K-5): the executor rewrites platform images at Job creation, never user images. |
| `aws` | | AWS facts from Terraform. |
| `aws.partition` | `aws` | Informational. |
| `aws.region` | `us-east-1` | Becomes `AWS_REGION`, `AWS_DEFAULT_REGION`, `S3_REGION`, `STAGING_S3_REGION`. |
| `aws.bucket` | `null` | The platform bucket (`S3_BUCKET`, `STAGING_BUCKET`). |
| `aws.kmsKeyArn` | `""` | Informational; the bucket's default SSE-KMS applies. |
| `aws.processRunRoleArn` | `null` | `PROCESS_STS_ROLE_ARN`; its partition is also the run session policy's. |
| `aws.processMaxCredentialSeconds` | `3600` | Integer >= 900; `PROCESS_MAX_CREDENTIAL_SECONDS`. An explicit `null` removes the cap. Hardware profiles whose queue wait plus grace cannot fit under it fail the render. |
| `aws.s3PrefixListCidrs` | `[]` | The object-store peers of the runs NetworkPolicies (IPv4, each /8 or narrower, never link-local). With `processRuns.network.objectStore`, at least one is required. |
| `publicUrls` | | Browser-facing URLs. |
| `publicUrls.app` | `null` | `http(s)://host` with no path. Derives the Ingress host and the OIDC redirect. |
| `publicUrls.objectStore` | `null` | `https://s3.<region>.<suffix>`; the app's `S3_ENDPOINT` only. |
| `publicUrls.catalog`, `publicUrls.titiler`, `publicUrls.tipg`, `publicUrls.cubeServer` | `null` | Public service URLs; deployment-supplied (R-5 does not emit them). |
| `objectStore` | | S3 client behaviour. |
| `objectStore.forcePathStyle` | `false` | Path-style addressing (MinIO). |
| `objectStore.internalEndpoint` | `""` | `STAGING_S3_ENDPOINT` and `PROCESS_RUN_S3_ENDPOINT`; also the cube-server's `CUBE_S3_ENDPOINT` and titiler's `AWS_S3_ENDPOINT`. Blank on AWS (the STS client derives its endpoint from it); set for MinIO only. |
| `database` | | The RDS instance. |
| `database.host`, `database.name` | `null` | Required. |
| `database.port` | `5432` | |
| `database.masterSecretArn` | `""` | The RDS-managed master secret (JSON `username`/`password`); required in `external-secrets` mode. |
| `database.caCertIdentifier` | `""` | Informational: names the CA bundle the deployment must supply. |
| `database.sslMode` | `verify-full` | `verify-full` or `disable` (dev only). |
| `database.caBundle` | | `existingConfigMap` (name), `key` (default `ca-bundle.pem`) and `pem` (inline text; the chart renders the ConfigMap). |
| `auth` | | Authentication. |
| `auth.mode` | `oidc` | `oidc` or `bypass`. |
| `auth.allowDevBypass` | `false` | `bypass` fails to render without it. |
| `auth.issuer`, `auth.clientId` | `null` | `clientId` is required with `oidc`. `issuer` is required in every mode: the catalog proxy's startup health-checks its discovery URL (upstream `WAIT_FOR_UPSTREAM`) and fails without it, even pass-through. |
| `auth.issuerInternal` | `""` | `OIDC_ISSUER_INTERNAL`. |
| `auth.audiences` | `[stac-higher]` | Comma-joined into `AUTH_BEARER_AUDIENCES`. |
| `auth.audienceClaim` | `aud` | `aud` or `client_id`. |
| `auth.claimsMapping` | `null` | Object, rendered as compact JSON `AUTH_CLAIMS_MAPPING`. |
| `auth.hostedDomain` | `""` | Informational. |
| `auth.devIdentity` | `null` | `DEV_AUTH_IDENTITY` (bypass only). |
| `identity` | | Workload identity. |
| `identity.mode` | `pod-identity` | `pod-identity` or `irsa`. |
| `identity.namespace` | `stac-higher` | The release namespace must equal it. |
| `identity.serviceAccounts` | `stac-higher-app`, `-pipeline`, `-titiler`, `-cube-server` | ServiceAccount names (keys `app`, `pipeline`, `titiler`, `cubeServer`). The chart names its ServiceAccounts from these only. |
| `identity.roleArns` | all `""` | Role ARNs; `app` and `pipeline` are required with `irsa` (`eks.amazonaws.com/role-arn`). |
| `secrets` | | Secrets wiring; see Secrets modes. |
| `secrets.mode` | `external-secrets` | `external-secrets` or `existing`. |
| `secrets.arns` | ten keys, each `""` | Terraform's secret ARNs, used as ESO remote keys. |
| `secrets.dockerHubArn` | `""` | Optional Docker Hub credential (JSON `username`/`token`). |
| `secrets.externalSecrets` | | `storeRef.name` (required), `storeRef.kind` (`ClusterSecretStore` or `SecretStore`), `refreshInterval` (`1h`). |
| `secrets.existing` | all `""` | Secret names for `existing` mode. |
| `demoDestination` | | The demo's destination bucket (R-5's `demo-destination` module); read only by the demo seed Job with `demoSeed.deliver`. |
| `demoDestination.bucket`, `demoDestination.region`, `demoDestination.credentialsSecretArn` | `""` | Bucket, its region (blank: `aws.region`), and the Secrets Manager entry holding the write-only user's key (JSON `access_key_id`/`secret_access_key`). |
| `processRuns` | | The process-runs plane (see Process runs). |
| `processRuns.namespace` | `""` | The runs namespace: the pipeline's `PROCESS_K8S_NAMESPACE`, where the Kubernetes executor creates every run Job and Secret. `""`: `<release namespace>-runs` (`stac-higher-runs` in namespace `stac-higher`). Must differ from the release namespace; a value ending in `-runs` must be `<release namespace>-runs` or `stac-higher-runs`. |
| `processRuns.createNamespace` | `true` | Render the Namespace with Pod Security `restricted`. `false`: the cluster team creates it with K-5's two labels (`pod-security.kubernetes.io/enforce: restricted`, `enforce-version: latest`). |
| `processRuns.networkMax` | `isolated` | `PROCESS_NETWORK_MAX` (app and pipeline). |
| `processRuns.credentialGraceSeconds` | `300` | `PROCESS_CREDENTIAL_GRACE_SECONDS` (app and pipeline). |
| `processRuns.extractMaxRunning` | `4` | Integer >= 1; `PROCESS_EXTRACT_MAX_RUNNING` (pipeline): how many extractor runs on the default profile, which are exempt from its capacity, may run at once (K-4). |
| `processRuns.admission` | `kueue` | Who admits process runs: `kueue` (Kueue's ClusterQueue quota) or `postgres` (the pipeline's claim, against each profile's `backend.kubernetes.capacity`; no Kueue object is rendered, and a ResourceQuota on the runs namespace is). The pipeline's `PROCESS_K8S_ADMISSION`; see Process runs, "Admission mode". |
| `processRuns.clusterObjects` | `true` | Render the cluster-scoped objects: WorkloadPriorityClasses, the four admission policies and bindings, ResourceFlavors, the ClusterQueue and (with `nodes.enabled`) the NodeClass and NodePools; in postgres admission mode no Kueue kind among them. `false`: a cluster team owns them. |
| `processRuns.defaultFamily` | `cpu-default` | The family of every CPU profile not in `profileFamilies`, and of image scans. Must be an enabled CPU family. |
| `processRuns.profileFamilies` | `{}` | Hardware-profile id to family name. Required for every GPU profile. |
| `processRuns.families` | `{cpu-default: …}` | The single source of ResourceFlavors, the ClusterQueue's quota, the NodePools and every profile's `backend.kubernetes`. Per family: `enabled`, `dedicatedNodes`, `extraTaints`, `gpuResource`, `runtimeClass`, `quota` (`cpu`, `memoryGi`, `gpus`), `nodePool` (`requirements`, `headroom`), and in postgres admission mode only `capacity` (integer >= 1; refused in kueue mode). A family on a node pool the chart does not own states `placement` (`nodeSelector`, `tolerations`) instead of `dedicatedNodes`, `extraTaints` and `nodePool` ("Two ways to place a family" below). |
| `processRuns.network` | | The runs NetworkPolicies' peers: `dns` (required; one IPv4 `/32`, or a namespace + pod selector), `objectStore` (extra peers; a private `ipBlock` must be `/24` or narrower), `objectStorePorts` (`[443]`), `scannerEgressExcept` (more IPv4 CIDRs carved out of the scanner's 443), `scannerPrivateCidrs` (private IPv4 CIDRs, `/24` or narrower, a scan may reach on 443; see Process runs). |
| `processRuns.nodes` | | The EKS Auto Mode NodeClass and NodePools for runs: `enabled`, `consolidateAfter` (`5m`), `expireAfterHours` (`336`), `terminationGracePeriodHours` (`25`), `nodeClass` (`create`, `name` (`""`: `<release namespace>-runs`), `role`, `subnetSelectorTerms`, `securityGroupSelectorTerms`, `networkPolicy`, `networkPolicyEventLogs`, `podPidsLimit`, `ephemeralStorage`, `tags`). |
| `config` | | Content for the config ConfigMap. |
| `config.hardwareProfiles` | `null` | `null` uses the chart's `files/hardware-profiles/eks-cpu.json`. |
| `config.imagePolicy` | `null` | `null` uses `files/image-policy/default.json`. |
| `ingress` | | One Ingress per public host: the app, the catalog (auth-proxy), titiler, tipg, the cube-server. |
| `ingress.enabled` | `true` | Renders all five. |
| `ingress.className` | `""` | `ingressClassName`. |
| `ingress.annotations` | `{}` | On every chart Ingress. On the ALB, `alb.ingress.kubernetes.io/group.name` puts the five hosts on one load balancer. |
| `ingress.tlsSecretName` | `""` | Set: `spec.tls` (cert-manager). The ALB uses annotations. The four catalog hosts fall back to it; a shared name suits a pre-made wildcard Secret, while cert-manager's ingress-shim wants one per host. |
| `ingress.app` | | `annotations`, merged over `ingress.annotations`. |
| `ingress.catalog`, `ingress.titiler`, `ingress.tipg`, `ingress.cubeServer` | | `annotations` (merged over `ingress.annotations`) and `tlsSecretName` (`""` uses `ingress.tlsSecretName`). Hosts come from `publicUrls.*`. |
| `networkPolicy` | | |
| `networkPolicy.enabled` | `true` | |
| `networkPolicy.appIngressFrom` | `null` | `null` opens the app port to any source; otherwise a list of NetworkPolicy peers. |
| `networkPolicy.publicIngressFrom` | `null` | Peers for the catalog proxy, titiler, tipg and cube-server ports; `null` or `[]` uses `appIngressFrom` (so an empty list never opens ports that `appIngressFrom` restricts); both empty: any source. The proxy also admits the app pods; stac-api admits only the proxy. |
| `networkPolicy.metricsFrom` | `[]` | Peers allowed to reach pipeline `:8083`. |
| `app` | | The app Deployment. |
| `app.replicas` | `2` | Omitted when the HPA is on. |
| `app.autoscaling` | off, 2 to 6, 70% CPU | `enabled`, `minReplicas`, `maxReplicas`, `targetCPUUtilizationPercentage`. |
| `app.resources` | 250m / 512Mi, memory limit 1Gi | |
| `app.readOnlyRootFilesystem` | `true` | Escape hatch (I-161). |
| `app.builtinCatalogInternalUrl` | `""` | `BUILTIN_CATALOG_URL`, where BFF writes go; `""` means the in-cluster proxy, `http://<fullname>-auth-proxy:8000`. Its host joins `SAFE_FETCH_ALLOW_HOSTS`. |
| `app.safeFetchAllowHosts` | `[]` | Extra allowed hosts. |
| `app.env` | `{}` | Extra non-secret env. |
| `app.podAnnotations`, `app.nodeSelector`, `app.tolerations`, `app.affinity` | empty | Standard scheduling and metadata. |
| `pipeline` | | The pipeline Deployment (one replica, `Recreate`). |
| `pipeline.resources` | 500m / 1Gi, memory limit 2Gi | |
| `pipeline.readOnlyRootFilesystem` | `true` | Escape hatch (I-161). |
| `pipeline.egressAllowHosts` | `[]` | `EGRESS_ALLOW_HOSTS`. |
| `pipeline.env`, `pipeline.podAnnotations`, `pipeline.nodeSelector`, `pipeline.tolerations`, `pipeline.affinity` | empty | As for `app`. |
| `pipeline.metrics` | | `serviceMonitor.enabled` (`false`), `.interval` (`30s`), `.labels`. |
| `catalog` | | The catalog plane (see Catalog plane). Each component takes `replicas`, `resources`, `env` (extra non-secret env, merged last; secret-looking keys fail the render), `podAnnotations`, `nodeSelector`, `tolerations`, `affinity`. |
| `catalog.stacApi` | 2 replicas, 250m / 512Mi, limit 1Gi | stac-fastapi-pgstac. `image` is the third-party ref, pinned by digest (the render refuses one without); keep it equal to `docker-compose.yml`'s `api` (ADR 0015 pair). |
| `catalog.authProxy` | 2 replicas, 100m / 256Mi, limit 512Mi | The derived auth-proxy. `rolesClaim` (`""`: `auth.claimsMapping.roles`, else `realm_access.roles`) and `writeRoles` (`[]`: derived from `auth.claimsMapping.roleMap`). |
| `catalog.titiler` | 2 replicas, 500m / 1Gi, limit 2Gi | The derived titiler. `nodeSelector` defaults to `kubernetes.io/arch: amd64` (the image is amd64 only). |
| `catalog.tipg` | 1 replica, 250m / 512Mi, limit 1Gi | tipg. `image` is the pinned third-party ref (= compose `tipg`). |
| `cubeServer` | | The cube-server. |
| `cubeServer.replicas` | `1` | |
| `cubeServer.resources` | 500m / 1Gi, limit 4Gi | |
| `cubeServer.env` | `{}` | Extra non-secret env, e.g. `CUBE_POLL_SECONDS`, `CUBE_CORS_ORIGINS`. |
| `cubeServer.podAnnotations`, `cubeServer.nodeSelector`, `cubeServer.tolerations`, `cubeServer.affinity` | empty | |
| `dbJobs` | | The database hook Jobs. |
| `dbJobs.backoffLimit`, `dbJobs.activeDeadlineSeconds` | `2`, `900` | |
| `dbJobs.resources` | 100m / 256Mi, memory limit 1Gi | |
| `dbJobs.nodeSelector`, `dbJobs.tolerations`, `dbJobs.affinity` | empty | |
| `demoSeed` | | The one-shot demo seed Job (see Demo seed). |
| `demoSeed.enabled` | `false` | Render the Job. |
| `demoSeed.seeds` | `[seed, goes-seed]` | Any of `seed`, `goes-seed`, `cube-seed`, `images-seed`; always run in that order. |
| `demoSeed.stacUrl` | `""` | stac-fastapi URL the seeds write collections to (the compose `:8082` equivalent). `""` means the chart's stac-api Service, `http://<fullname>-stac-api:8082`, the proxy's own upstream; an explicit `http(s)` URL overrides it. Never the auth-proxy: the seeds send no token. |
| `demoSeed.deliver` | `false` | `goes-seed --deliver` to `demoDestination`. Needs `goes-seed`, `demoDestination.bucket` and the key source for the secrets mode. |
| `demoSeed.existingDestinationSecret` | `""` | `existing` mode: Secret with `access_key_id`/`secret_access_key`. In `external-secrets` mode the chart renders `<fullname>-demo-destination` from `demoDestination.credentialsSecretArn`. |
| `demoSeed.appBearer` | | `secretName` (required with `images-seed`) and `key` (`token`): an operator bearer token for the app API. |
| `demoSeed.extraArgs` | `{}` | Extra CLI args per chosen seed, e.g. `{goes-seed: ["--window", "-2h"]}`. |
| `demoSeed.waitReadySeconds` | `600` | Each seed waits up to this long for the STAC API (and, for `images-seed`, the app) to answer with a 2xx-4xx status before it writes (`--wait-ready`; a 5xx or a broken connection is not ready). |
| `demoSeed.backoffLimit`, `demoSeed.activeDeadlineSeconds` | `0`, `3600` | No pod retries by default: a retry would redo every seed that already succeeded. The deadline covers `images-seed`'s scan wait. |
| `demoSeed.resources` | 100m / 512Mi, memory limit 1Gi | Per seed container. |

## Secrets modes

The chart never renders a `kind: Secret`, and no value file carries a secret.
There are two modes (`secrets.mode`).

**`external-secrets`** (default). The chart renders ExternalSecrets against
`secrets.externalSecrets.storeRef`, with the Terraform `secrets` module's
output as remote keys:

| Terraform key (`secrets.arns.*`) | Becomes |
|---|---|
| `db_stac_higher_owner` | `<fullname>-db-owner` (`username`, `password`) and a hook-scoped copy `<fullname>-hook-db-owner` |
| `db_stac_api`, `db_stac_reader`, `db_stac_proxy_policy`, `db_cube_server` | runtime `<fullname>-db-stac-api`, `-db-stac-reader`, `-db-proxy-policy`, `-db-cube-server` (`username`, `password`), read by the catalog plane and the cube-server; and hook-scoped copies `<fullname>-hook-db-stac-api`, `-hook-db-stac-reader`, `-hook-db-proxy-policy`, `-hook-db-cube-server` (with `-hook-db-owner` and `-hook-db-master`, the six hook Secrets), read only by the database Jobs |
| `session_secret`, `catalog_bff_shared_secret`, `internal_api_token`, `credentials_master_key` | `<fullname>-platform` (`SESSION_SECRET`, `CATALOG_BFF_SHARED_SECRET`, `INTERNAL_API_TOKEN`, `CREDENTIALS_MASTER_KEY`) |
| `proxy_auth_token` | accepted and ignored (I-159) |
| `database.masterSecretArn` (the RDS master) | hook-scoped `<fullname>-hook-db-master` |
| `secrets.dockerHubArn` (optional) | `<fullname>-dockerhub` (`username`, `token`) |

All ten `secrets.arns` keys but `proxy_auth_token`, `database.masterSecretArn`
and `secrets.externalSecrets.storeRef.name` are required in this mode.

**`existing`**. The deployment creates the Secrets and names them in
`secrets.existing.*`. All but `dockerHub` are required. Layouts:

- database Secrets (`dbMaster`, `dbOwner`, `dbStacApi`, `dbStacReader`,
  `dbProxyPolicy`, `dbCubeServer`): keys `username` and `password`. The role
  name is the Secret's `username`.
- `platform`: keys `SESSION_SECRET`, `CATALOG_BFF_SHARED_SECRET`,
  `INTERNAL_API_TOKEN`, `CREDENTIALS_MASTER_KEY`.
- `dockerHub`: keys `username` and `token`.

Dev recipe, which writes nothing into values (repeat the first command for
each of `db-master`, `db-owner`, `db-stac-api`, `db-stac-reader`,
`db-proxy-policy`, `db-cube-server`, choosing the role names yourself):

```sh
kubectl -n stac-higher create secret generic db-owner \
  --from-literal=username=<role-name> --from-literal=password=<password>
kubectl -n stac-higher create secret generic platform \
  --from-literal=SESSION_SECRET=<value> \
  --from-literal=CATALOG_BFF_SHARED_SECRET=<value> \
  --from-literal=INTERNAL_API_TOKEN=<value> \
  --from-literal=CREDENTIALS_MASTER_KEY=<value>
```

Then set `secrets.mode: existing` and the matching `secrets.existing.*` names.

## Database jobs

Three Jobs run as pre-install and pre-upgrade Helm hooks and as Argo CD
`PreSync` hooks (Flux uses Helm's hooks). They re-run on every upgrade or
sync, so their SQL is idempotent, and rotated passwords are applied.

| Weight | Object | Runs as | Does |
|---|---|---|---|
| -30 | hook ConfigMaps and hook ExternalSecrets | | The SQL files, the CA bundle if inline, and the credential copies. |
| -20 | `<fullname>-db-bootstrap` | the RDS master (`dbMaster`) | Creates or updates the five login roles, the extensions, `stac_higher_cube_reader`, and the owner's grants. |
| -15 | `<fullname>-pgstac-migrate` | the owner (`dbOwner`) | `pypgstac migrate`, then `GRANT pgstac_ingest TO` the API role and `pgstac_read TO` the reader. |
| -10 | `<fullname>-app-migrate` | the owner (`dbOwner`) | The app's migrations, then the proxy role's grants. |

The Jobs run the pipeline and app images; the SQL goes through the pipeline
image's Python, not `psql`. Notes:

- Role passwords are sent to Postgres as client-side SCRAM-SHA-256 verifiers,
  never as plaintext SQL. A verifier can still appear in the server log under
  `log_statement=all`.
- The RDS master's hook Secret is deleted once the hook phase succeeds. The
  five role Secrets' hook copies are recreated on every hook phase.
- Bootstrap refuses a role name equal to the connecting role, or shared by two
  roles.
- The chart's fullname is capped at 42 characters; longer fails the render.
- Hook objects carry the label `app.kubernetes.io/component=db-hook`.

## Catalog plane and cube-server

The chart runs the catalog plane from its own templates. eoapi-k8s was fit-checked
as a subchart and not adopted: its external database is one login for every
service, its stac-auth-proxy subchart cannot read env from a Secret, and its
images cannot follow `global.imageDigests` or the mirror rewrite (evidence:
[`docs/superpowers/plans/2026-11-24-r7-chart-catalog-plane.md`](../../../docs/superpowers/plans/2026-11-24-r7-chart-catalog-plane.md)).

| Workload | Image | Port | Runs as | Logs in as (runtime Secret) | Public host |
|---|---|---|---|---|---|
| `<fullname>-auth-proxy` | `auth-proxy` (derived, ADR 0015) | 8000 | 1001 | `dbProxyPolicy`, read-only; plus `CATALOG_BFF_SHARED_SECRET` from `platform` | `publicUrls.catalog` |
| `<fullname>-stac-api` | `catalog.stacApi.image` | 8082 | 1000 | `dbStacApi` (member of `pgstac_ingest`) | none: only the proxy reaches it |
| `<fullname>-titiler` | `titiler` (derived) | 8084 | 1001:999 | `dbStacReader` (member of `pgstac_read`) | `publicUrls.titiler` |
| `<fullname>-tipg` | `catalog.tipg.image` | 8085 | 65534 | `dbStacReader` | `publicUrls.tipg` |
| `<fullname>-cube-server` | `cube-server` | 8086 | 999 | `dbCubeServer` (member of `stac_higher_cube_reader`) | `publicUrls.cubeServer` |

- Every public URL is a bare origin on its own host; the render fails otherwise.
- Probes: a startup probe on the readiness path allows up to 5 minutes (the
  proxy waits for stac-api and the IdP and checks conformance; the others open
  database pools), then readiness on that path and liveness on the port. Not
  values-tunable, like the app's and pipeline's.
- Database URLs carry no credentials: logins arrive as `PGUSER`/`PGPASSWORD`
  (or `POSTGRES_USER`/`POSTGRES_PASS` for titiler and tipg) from the runtime
  Secrets, and TLS from `PGSSLMODE`/`PGSSLROOTCERT`. titiler, tipg and
  stac-fastapi build their own connection URL from those values, so in
  `existing` mode give these roles URL-safe passwords (the Terraform module
  generates alphanumeric ones).
- Only titiler and the cube-server have an AWS identity (their R-5
  ServiceAccounts); no catalog pod mounts an API token. No static AWS key is set.
- Object store: on AWS both use the regional S3 endpoint and the default
  credential chain. With `objectStore.internalEndpoint` set (an S3-compatible
  store), the cube-server gets it as `CUBE_S3_ENDPOINT` and titiler as GDAL's
  `AWS_S3_ENDPOINT`/`AWS_HTTPS` (plus `AWS_VIRTUAL_HOSTING=FALSE` with
  `objectStore.forcePathStyle`). The chart sets no static keys, so such a store
  must accept the pods' ambient credentials.
- With `auth.mode: bypass` the proxy runs pass-through, as `docker-compose.yml`'s
  base file runs it (`PRIVATE_ENDPOINTS={}`, no write policy): the app's BFF
  sends writes without a token in bypass, which an enforced proxy would refuse.
  It still needs `auth.issuer`, because upstream stac-auth-proxy requires
  `OIDC_DISCOVERY_URL` and health-checks it at startup. **A bypass deployment's
  catalog host accepts unauthenticated writes** (and they skip the app's audit
  log): keep it private, by restricting `networkPolicy.publicIngressFrom` or
  leaving `ingress.catalog` off.
- With `auth.mode: oidc` the proxy runs the auth-enforced write policy exactly as
  `infra/compose.auth-enforced.yml` configures it: reads public, transactions
  need a token with the `auth.audiences` audience, item writes need the BFF
  secret or an operator/admin role on an externally writable collection.
  `POLICY_ROLES_CLAIM` and `POLICY_WRITE_ROLES` are derived from
  `auth.claimsMapping` (the raw values the app maps to `operator`/`admin`) unless
  `catalog.authProxy.rolesClaim` / `writeRoles` are set. `auth.issuer` is
  therefore required in every auth mode.
- The proxy accepts tokens from one issuer only: `OIDC_ISSUER` is `auth.issuer`
  exactly as given (a trailing `/` is kept). With `auth.issuerInternal` the
  proxy fetches discovery and keys in-network but still requires the public
  issuer in `iss`, so a token minted at the internal URL is refused
  (`docs/auth.md`).
- The app's BFF writes go to the proxy inside the cluster
  (`BUILTIN_CATALOG_URL=http://<fullname>-auth-proxy:8000`).
- The two third-party images are pinned by digest and take the GHCR mirror
  prefix like the chart's own; bump stac-fastapi together with the auth-proxy
  base (ADR 0015).

## Demo seed

Off by default. With `demoSeed.enabled` the chart renders one Job that runs
`python -m pipeline.demo --in-cluster <seed>` for each chosen seed, one
container each (all but the last as init containers), in the fixed order
`seed`, `goes-seed`, `cube-seed`, `images-seed`. What each seed builds and
what in-cluster mode changes:
[`../../../services/pipeline/src/pipeline/demo/README.md`](../../../services/pipeline/src/pipeline/demo/README.md).

- **Not a hook.** It needs the migrated database and the running catalog
  plane. Each seed first waits up to `demoSeed.waitReadySeconds` for the
  STAC API (and, for `images-seed`, the app) to answer, so the Job can start
  beside a catalog plane that is still coming up.
- **No retries by default** (`demoSeed.backoffLimit: 0`). A pod retry starts
  from the first seed again, so it would redo every seed that already
  succeeded, and each one replaces its processes' revisions and run history.
  A failed Job stays failed with its logs; the seeds before the failing one
  have completed.
- **Runs once per pod spec.** The Job name ends in a hash of its pod
  template, and that hash input is the very template the Job carries, so the
  name and the (immutable) `spec.template` only ever change together. The pod
  carries selector labels only; the chart version and appVersion labels sit
  on the Job's own metadata, which may change. A chart-only release (new
  chart version or appVersion, same image digests) therefore leaves the
  completed Job and its template untouched, while a new image, new seeds, or
  new args, env or Secret references create a new Job (the old one is pruned)
  and re-seed. With tags
  instead of digests the image tag defaults to the appVersion, so a new
  appVersion is a new image and re-seeds. Re-seeding replaces the demo
  processes' revisions and their run history. To re-run by hand, delete the
  Job and upgrade or sync. The Job sets no `ttlSecondsAfterFinished`,
  because a GitOps controller would recreate a Job that vanished.
- **Identity and Secrets.** The pod runs the pipeline image as the pipeline
  ServiceAccount (its workload identity writes `seed`'s scene to the platform
  bucket), reads the pipeline's env ConfigMaps and the runtime `db-owner`
  Secret (never hook copies). `CREDENTIALS_MASTER_KEY` reaches only
  `goes-seed` and `cube-seed` (the two that seal connection credentials), the
  destination key only `goes-seed`, the bearer only `images-seed`.
- **Writes bypass the app.** Like the compose seeds, the Job writes catalog
  documents straight to stac-fastapi and platform rows straight to the
  database as the owner role, not through the BFF, so no `audit_log` rows are
  written. Accepted for an operator-run demo Job (I-169).
- **Network.** The pod only makes egress. It carries
  `app.kubernetes.io/component=demo-seed`. The stac-api ingress policy admits
  it whenever `demoSeed.enabled`, beside the auth-proxy. When `networkPolicy.appIngressFrom` restricts the app and
  `images-seed` is chosen, the chart adds the seed pod as a peer on the app's
  policy.
- **`images-seed` needs a working runs plane.** Process runs (the extractor,
  GeoColor, image scans) run on the Kubernetes executor (K-5) in the runs
  namespace the chart renders (see Process runs). Until the cluster meets the
  prerequisites above (Kueue installed and configured, NetworkPolicy
  enforced, the runs nodes' inputs), scans wait and `images-seed` fails the
  Job after `--scan-timeout`. See `docs/ISSUES.md` I-169.

## Install paths

Every release publishes the chart at `oci://ghcr.io/<owner>/charts/stac-higher`,
version = the release tag without `v`. Pinning a release (chart, image digests
and Terraform module ref) from a GitHub or GitLab pipeline:
[`docs/releases.md`](../../../docs/releases.md), "Consuming a release".

Helm, with the digests from a release manifest (`docs/releases.md`, "Feeding
the chart"):

```sh
jq '{global: {imageDigests: (.images | map_values(.digest))}}' release-manifest.json > digests.values.yaml

helm upgrade --install stac-higher oci://ghcr.io/<owner>/charts/stac-higher \
  --version <v> -n stac-higher --create-namespace \
  -f values.yaml -f digests.values.yaml --timeout 15m
```

With `demoSeed.enabled`, do not add `--wait-for-jobs` or `--atomic` (Helm 4:
`--rollback-on-failure`). The demo seed Job can legitimately run for tens of
minutes, or fail on a cluster that does not meet the runs-plane prerequisites (see Demo seed), and either flag would then hold
the release or roll it back over a demo. Whether Helm 4's `--wait` alone
waits for Jobs was not verified; treat it as a caution and check before
relying on it.

Argo CD (multi-source, so the value files come from your deployment repo
rather than from inside the chart archive; `repoURL` for the chart must be
registered as an OCI Helm repository). The chart's `helm.sh/hook` annotations are mapped to Argo hooks
(`pre-install`/`pre-upgrade` become `PreSync`), and the chart also carries
Argo's own annotations with the same weights as sync waves:

```yaml
apiVersion: argoproj.io/v1alpha1
kind: Application
metadata:
  name: stac-higher
  namespace: argocd
spec:
  project: default
  destination:
    server: https://kubernetes.default.svc
    namespace: stac-higher
  sources:
    - repoURL: ghcr.io/<owner>/charts   # an OCI-enabled Helm repository entry in Argo CD
      chart: stac-higher
      targetRevision: <v>
      helm:
        valueFiles:
          - $values/deploy/values.yaml
          - $values/deploy/digests.values.yaml
    - repoURL: https://github.com/<org>/<deployment-repo>.git
      targetRevision: main
      ref: values
  syncPolicy:
    syncOptions: [CreateNamespace=true]
```

Flux:

```yaml
apiVersion: source.toolkit.fluxcd.io/v1
kind: OCIRepository
metadata:
  name: stac-higher
  namespace: stac-higher
spec:
  interval: 10m
  url: oci://ghcr.io/<owner>/charts/stac-higher
  ref:
    tag: <v>
---
apiVersion: helm.toolkit.fluxcd.io/v2
kind: HelmRelease
metadata:
  name: stac-higher
  namespace: stac-higher
spec:
  interval: 10m
  timeout: 15m
  chartRef:
    kind: OCIRepository
    name: stac-higher
  valuesFrom:
    - kind: ConfigMap
      name: stac-higher-values
```

`infra/examples/aws-eks/values.yaml` shows a values file for the placeholder
AWS deployment.

### Upgrading

A release installed outside namespace `stac-higher` by an earlier chart gets
its runs namespace and its cluster-scoped objects renamed on upgrade. Drain
runs first; in kueue mode with the runs namespace kept
(`processRuns.namespace: stac-higher-runs`), also delete the LocalQueue
`process-runs` before the upgrade: see "A release installed outside `stac-higher` by an earlier chart" in
[Several releases in one cluster](#several-releases-in-one-cluster). The
release in namespace `stac-higher` keeps its names.

## Images

Each image is `<global.imageRepository>-<key>`, by tag (`global.imageTag`, or
the chart's `appVersion`) or, when `global.imageDigests` is set, by digest.
Digests are validated: known keys only (`app`, `pipeline`, `titiler`,
`cube-server`, `image-scanner`, `process-runtime`, `process-runtime-stactools`,
`auth-proxy`), each `sha256:` plus 64 hex characters, and a non-empty set must
cover all eight (every one is referenced). The two third-party images
(`catalog.stacApi.image`, `catalog.tipg.image`) are full refs that must carry
their own `@sha256:` digest.

The mirror rewrite applies to every image the chart pulls, the third-party
ones included: `ghcr.io` becomes
`global.imageRegistry` (or `registry.mirrorPrefixes["ghcr.io"]`), and other
hosts use their `registry.mirrorPrefixes` entry, with trailing slashes trimmed
and digests unchanged. The runtime image refs in the environment
(`PROCESS_RUNTIME_IMAGE`, `PROCESS_RUNTIME_IMAGE_STACTOOLS`,
`IMAGE_SCANNER_IMAGE`) keep the upstream form, because image rows store
upstream refs and the executor maps the pull: the same prefixes reach the
pipeline as `PROCESS_K8S_REGISTRY_MIRRORS`, applied to those platform images
only. A user's own image is pulled from its own registry, never through the
pull-through cache (which holds the deployment's upstream credentials).

## Process runs

The pipeline runs every process run and image scan as a Kubernetes Job in
`processRuns.namespace` (`PROCESS_EXECUTOR=kubernetes`, K-5): one Job and one
Secret per submission, admitted by Kueue or, with `processRuns.admission:
postgres`, by the pipeline itself (K-10). The chart renders everything the
executor needs there (R-8). Every name outside the release namespace derives
from the release namespace `N` (R-12, "Several releases in one cluster"
below); the release in namespace `stac-higher` has the names in parentheses,
which are the executor's defaults. Objects in the runs namespace have the same
names in every release.

| Rendered | When | Objects |
|---|---|---|
| Runs namespace | `processRuns.createNamespace` | Namespace `processRuns.namespace`, default `<N>-runs` (`stac-higher-runs`), with Pod Security `restricted` (`enforce`, `enforce-version: latest`) |
| Runs RBAC | always | ServiceAccount `stac-higher-run` (no token, never an annotation); Role and RoleBinding `stac-higher-pipeline` for the pipeline ServiceAccount |
| Runs NetworkPolicies | always (`networkPolicy.enabled` is the release namespace's toggle and does not apply) | `stac-higher-runs-default-deny`, `stac-higher-runs-process-isolated`, `stac-higher-runs-image-scan` |
| Kueue, namespaced | `admission: kueue` | LocalQueue `process-runs`, naming the release's ClusterQueue |
| Cluster objects | `processRuns.clusterObjects` | ValidatingAdmissionPolicies and bindings `<N>-runs-jobs`, `-pod-updates`, `-secrets` and `-placement` (`stac-higher-runs-jobs`, …); with `admission: kueue` also WorkloadPriorityClasses `<N>-runs-interactive` and `<N>-runs-triggered` (`interactive`, `triggered`), one ResourceFlavor per family `<N>-runs-<family>` (`<family>`) and ClusterQueue `<N>-runs-process-runs` (`process-runs`) |
| Runs nodes | `clusterObjects` and `processRuns.nodes.enabled` (never beside a family with `placement`) | NodeClass `nodes.nodeClass.name`, default `<N>-runs` (`stac-higher-runs`; `nodes.nodeClass.create`); NodePool `<N>-runs-<family>` (`stac-higher-runs-<family>`) per family, its nodes labelled `stac-higher.io/flavor: <N>-runs-<family>` (`<family>`) |

The namespace's objects, the LocalQueue, the priority classes and K-6's
three admission policies are reproductions of `infra/kubernetes/` and
`infra/kueue/common/`, which the chart cannot read: drift tests
(`app/src/__tests__/helm/runs.test.ts`, `kueue.test.ts`) fail when either
side changes alone. K-6's policy files are carried byte for byte in
`files/kueue/common/`; only the runs namespace and the pipeline's identity
are substituted, and for a release outside namespace `stac-higher` the
names above (the policies and bindings, the priority classes, the
LocalQueue's ClusterQueue, and the `[priority-class]` rule's two classes),
under drift tests that map them back. In postgres admission mode the admission policies come from
`infra/kubernetes/postgres-admission/admission-policy.yaml` (carried in
`files/kubernetes/postgres-admission/`) and the Role equals
`infra/kubernetes/postgres-admission/pipeline-role.yaml`, under the same
drift tests (`postgres-admission.test.ts`).

**Admission mode.** `processRuns.admission` says who admits a run, and the
chart sets the pipeline's `PROCESS_K8S_ADMISSION` from it (a
`pipeline.env.PROCESS_K8S_ADMISSION` that differs fails the render).

- `kueue` (the default): every run Job names the LocalQueue and a priority
  class and reaches the API server suspended; Kueue admits it against the
  ClusterQueue's quota, with `interactive` runs preempting `triggered` ones.
  The chart renders the Kueue objects above, K-6's admission policies and a
  Role that may list and watch Kueue Workloads.
- `postgres`: the pipeline's claim admits each run against its hardware
  profile's `backend.kubernetes.capacity`, and submits a plain Job that the
  scheduler places at once. Kueue is not a prerequisite and the chart
  renders no `kueue.x-k8s.io` object: no LocalQueue, priority classes,
  ResourceFlavors or ClusterQueue. The admission policies are K-10's variant
  (no `[queue-label]`, `[priority-class]`, `[kueue-keys]` or `[suspended]`;
  `[no-kueue-keys]` refuses any label or annotation in Kueue's domains and
  `[not-suspended]` any Job that arrives suspended, such as one a Kueue
  with `manageJobsWithoutQueueName: true` suspends), and the Role has no
  Kueue grant. Both modes' policies carry `[single-pod]` (one pod, run
  once). There are **no priorities and no
  preemption**: runs are admitted oldest first within each profile's
  capacity, so an interactive run waits behind older triggered ones. A pipeline in one mode
  against policies rendered for the other has its first run refused at
  create, naming the rule (`[queue-label]` or `[no-kueue-keys]`). A run
  whose pod has not started 300 s after its Job was created (no node for
  it, or no pod at all) is requeued without spending an attempt and its Job
  deleted (spec §7.5; `docs/ISSUES.md` I-175, I-197).

**Capacity (postgres mode).** The chart writes each profile's
`backend.kubernetes.capacity`, the number of runs of that profile the claim
admits at once. A family's explicit `capacity` (integer >= 1) wins;
otherwise it is derived from the family's quota as
`floor(min(quota.cpu / cpu.max, quota.memoryGi * 1024 / memory_mb.max,
quota.gpus / gpu_count.max))`, the GPU term only for a GPU profile: that
many runs at the profile's maximum size fit the quota. A family with
`placement` must state `capacity`: the chart cannot know what a node pool it
does not own holds. The default
`cpu-default` quota (16 CPU, 64 Gi) gives `standard` (4 CPU, 16 GiB) 4 and
`cpu-large` (8 CPU, 32 GiB) 2. Each profile of a family gets its own count,
so their sum can exceed the quota; the excess waits for a node. A
derivation of 0 fails the render naming the family, the profile and
`capacity`. An explicit `capacity` is the operator's statement of what the
family's node pool can hold: the chart does not fit it to the family's
`quota` (and on nodes it does not render, with `processRuns.nodes.enabled:
false` or `clusterObjects: false`, it does not even check that one run of
each profile fits that quota). In kueue
mode no `capacity` is written and an
explicit one is refused (Kueue's quota admits runs, so it would be
ignored). A profile document that carries `backend.kubernetes` must include
the derived `capacity`, and no `queue`, in postgres mode, as the equality
rule below says (the derived block has no `queue` in this mode: run Jobs
name no LocalQueue). The pipeline parses `backend.kubernetes.capacity` with
the rest of the profile file in either mode: a malformed value (0, a
fraction, a string) makes the whole file unusable, as a malformed
`backend.docker.capacity` does, and runs requeue as infrastructure until it
is fixed.

**ResourceQuota (postgres mode).** The chart renders a ResourceQuota
`stac-higher-runs` in `processRuns.namespace` (namespaced, so also with
`clusterObjects: false`), a backstop equal to the most the pipeline admits
at once, so it never refuses a run the claim admitted: `requests.cpu` =
`limits.cpu` and `requests.memory` = `limits.memory` = the sum over every
profile of its capacity × its `cpu.max` / `memory_mb.max`, plus the image
scans' headroom (`IMAGE_SCAN_CONCURRENCY` from `pipeline.env`, else the
pipeline's default 1, × 1 CPU and the image policy's
`scan_limits.memory_mb`), plus the exempt extractors' headroom
(`processRuns.extractMaxRunning` × the `standard` profile's `cpu.max` and
`memory_mb.max`); one `requests.<gpuResource>` per GPU resource, the sum
over its GPU profiles of capacity × `gpu_count.max`; and `pods`, the sum of
the capacities plus `extractMaxRunning` plus the scan concurrency. On the
defaults: 49 CPUs, 200 704 Mi and 11 pods (`standard` 4 × 4 CPUs,
`cpu-large` 2 × 8, one scan, four extractors × 4). The family `quota` does
not size it. It is the cluster-side bound on what the pipeline identity can
have running in the namespace (`docs/ISSUES.md` I-184, I-197); a run pod
past it is refused, and the run is requeued after the 300 s wait above.
None is rendered in kueue mode.

**Cluster-scoped objects in postgres mode.** Without Kueue, the runs
namespace still depends on cluster-scoped objects: the three admission
policies and their bindings (`<N>-runs-jobs`, `-pod-updates`, `-secrets`)
and the placement policy and its binding (`<N>-runs-placement`), plus the
NodeClass and NodePools when the
chart renders them. With `processRuns.clusterObjects: false` the chart
renders none of these, and they are left to whoever owns the cluster's
cluster-scoped objects; without them nothing bounds what the pipeline's
`jobs create` grant can create (`docs/ISSUES.md` I-184).

**Network.** Every run pod starts from the default-deny the executor checks.
An `isolated` process run may reach DNS (`processRuns.network.dns`, UDP and
TCP 53, one address) and the object store (`aws.s3PrefixListCidrs`, public
ranges only, plus `processRuns.network.objectStore` on
`objectStorePorts`). An image scan may reach the same, plus TCP 443 to any
address except `169.254.0.0/16` (IMDS, the Pod Identity agent),
`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16` and `100.64.0.0/10`. Those
five are fixed by the chart; `scannerEgressExcept` only adds to them. When a
scan must reach a private address, name it in
`processRuns.network.scannerPrivateCidrs` (IPv4, `/24` or narrower): for
example the subnets of ECR or S3 interface endpoints, which resolve to VPC
addresses, or an in-VPC registry mirror. Every entry widens what an
untrusted scan can reach. The render refuses any runs CIDR that could cover
link-local, loopback, or private space not named as such, and every IPv6
CIDR. A scan can still reach any public address on 443 (`docs/ISSUES.md`
I-193). Two public destinations a deployment should carve out with
`scannerEgressExcept`: the EKS API server's **public endpoint** addresses,
when the cluster's public endpoint is enabled (a scan has no token, but
should not reach it), and any VPC CIDR outside RFC 1918 and CGNAT space.
The `isolated` level has residuals of its own: the S3 prefix list is all of
S3 in the region, and the cluster resolver recurses to the internet
(`docs/ISSUES.md` I-196).

**Families: one source for profiles, Kueue and nodes.** A family in
`processRuns.families` is one ResourceFlavor, its ClusterQueue quota, one
NodePool (a derived placement only, below) and the `backend.kubernetes`
block of every hardware profile mapped to it. Profiles take `processRuns.defaultFamily` unless
`processRuns.profileFamilies` maps them; a GPU profile must be mapped to a
family with a `gpuResource`. The chart derives each profile's block, for
example for `cpu-default`:

```json
{
  "queue": "process-runs",
  "node_selector": { "stac-higher.io/flavor": "cpu-default" },
  "tolerations": [{ "key": "stac-higher.io/runs", "operator": "Equal", "value": "true", "effect": "NoSchedule" }],
  "runtime_class": null,
  "extended_resources": {}
}
```

A profile document that carries its own `backend.kubernetes` must equal the
derived block, or the render fails. Every profile's `cpu.max`,
`memory_mb.max` and `gpu_count.max` must fit its family's quota, and an
image scan (1 CPU, the image policy's `scan_limits.memory_mb`) must fit the
default family's. The `stac-higher-runs-placement` policy admits a run Job
only when its pods carry exactly one family's node selector, tolerations and
runtime class, or none (an image scan; kueue mode only). In postgres mode
there is no such branch: a scan carries the default family's placement,
which the chart passes to the pipeline as `PROCESS_K8S_SCAN_PLACEMENT` (the
family's `node_selector`, `tolerations` and `runtime_class` as JSON; never
set it in `pipeline.env`).

**Two ways to place a family.** A family's runs go to its nodes in one of
two ways, never both:

- **Derived** (`dedicatedNodes`, `extraTaints`, `nodePool`): the family's
  nodes carry the label `stac-higher.io/flavor=<family>` and the taint
  `stac-higher.io/runs=true:NoSchedule` (plus any `extraTaints`), and the
  chart renders their NodePools (`processRuns.nodes.enabled`, EKS Auto Mode)
  or you apply them yourself with that label and taint ("Self-managed
  Karpenter" below).
- **Explicit** (`placement`, K-11): for a node pool the chart does not own,
  with labels and taints of its own. `placement.nodeSelector` (at least one
  label: a label is what names the pool) and `placement.tolerations` are
  copied verbatim into the `node_selector` and `tolerations` of every
  profile mapped to the family; the rest of the block (`runtime_class`,
  `extended_resources`, `queue`, `capacity`) is derived as for any family,
  so the ResourceFlavor, the placement policy, the scan placement and the
  ResourceQuota all follow the same block. Keys and values follow
  Kubernetes' label syntax, in any domain. A toleration has a `key` (no
  wildcard), an `operator` (`Equal`, or `Exists` with no `value`), an
  optional `value` and an `effect` (`NoSchedule`, `PreferNoSchedule` or
  `NoExecute`); never `tolerationSeconds`, which the placement policy
  refuses and which would evict a run mid-flight on a `NoExecute` taint.
  A toleration with `operator: Exists` must not carry a `value`: the schema
  refuses one, and its error reads only `'not' failed` at that toleration.
  `tolerations` may be empty for an untainted pool. The selector must name
  the pool: a selector on a label every node carries (such as
  `kubernetes.io/os: linux`) with no tolerations places run code on any
  untainted node in the cluster.

The render refuses: a family with `placement` that also states
`dedicatedNodes`, `extraTaints` or `nodePool` (`enabled`, `gpuResource`,
`runtimeClass`, `quota` and `capacity` are allowed beside it); any enabled
family with `placement` while the chart renders NodePools
(`processRuns.nodes.enabled` with `clusterObjects`); in postgres mode, such a
family without `capacity`; in kueue mode, such a family other than the
default without a `NoSchedule` or `NoExecute` toleration (its flavor's taint),
and any layout where Kueue could admit a family's runs on another family's
flavor ("Image scans" below: in kueue mode an explicit family cannot sit
beside a derived CPU family); and two enabled families with the same placement
(node selector, tolerations in any order, runtime class), which would be two
flavors with the same labels. `dedicatedNodes: true` is required only when
more than one family has no `placement`. `values.yaml` states all three
derived keys on `cpu-default`, so `cpu-default` cannot take a `placement`:
add a family for the pool, point `processRuns.defaultFamily` at it and set
`processRuns.families.cpu-default.enabled: false`. `quota` stays required: in
kueue mode it is the family's ClusterQueue quota, which every profile must
fit; in postgres mode it is not read for such a family, so a switch of mode
edits only `capacity`. The chart cannot check that the pool's nodes carry
the labels and taints, or how many runs they hold (`docs/ISSUES.md` I-198).
For example, runs on a shared pool admitted by Postgres
(`tests/values/existing-pool.yaml`):

```yaml
processRuns:
  admission: postgres
  defaultFamily: shared
  nodes:
    enabled: false
  families:
    cpu-default:
      enabled: false
    shared:
      placement:
        nodeSelector: { example.com/pool: shared }
        tolerations:
          - { key: example.com/pool, operator: Equal, value: shared, effect: NoSchedule }
          - { key: example.com/spot, operator: Exists, effect: NoExecute }
      quota: { cpu: 8, memoryGi: 32, gpus: 0 }
      capacity: 2
```

`placement` places process runs and image scans only. The app, the pipeline
and the catalog components on the same pool are placed by their own
`nodeSelector` and `tolerations` values (`app.nodeSelector`,
`pipeline.tolerations`, `catalog.<component>.tolerations`, ...).

**Quota and node limits.** A NodePool's `limits` are the family's quota
plus `nodePool.headroom`: Karpenter counts the capacity of the nodes it
launches, system reservations included, while Kueue (or, in postgres mode,
the derived capacity) counts pod requests.
Too little headroom leaves admitted runs `Pending`; too much leaves capacity
idle.

**Image scans.** A scan carries no hardware profile. In postgres mode it
carries the default family's placement (above). In kueue mode its pod has no
node selector and no toleration. Each dedicated family's ResourceFlavor
therefore tolerates the runs taint (`stac-higher.io/runs=true:NoSchedule`)
and Kueue injects the flavor's label and toleration when it admits the
scan; the default family is the first flavor in the ClusterQueue that
admits a pod without tolerations. Only
`extraTaints` (a GPU taint) are flavor `nodeTaints`, so a scan or a CPU
profile is never assigned a GPU flavor (`docs/ISSUES.md` I-195). A family
with `placement` has its `nodeSelector` as its flavor's `nodeLabels`. The
default family's flavor carries its `tolerations`, which Kueue injects into
a scan, so the scan lands on that pool. Any other such family's flavor
carries its tolerations as `nodeTaints` (`key`, `effect`, and `value` for an
`Equal` toleration) and injects none. Kueue tries a ClusterQueue's flavors
in order, matches a pod's node selector only against the label keys of the
flavor it is trying, and, under its default `whenCanPreempt:
TryNextFlavor`, moves on to a later flavor whenever one has no room. So any
flavor whose resources, own node labels and `NoSchedule`/`NoExecute` taints
admit a pod can be the one Kueue picks, not only the first. In kueue mode
the chart therefore lists such families' flavors first in the ClusterQueue
(then the default family, then the other derived families), requires each
to have at least one `NoSchedule` or `NoExecute` toleration (Kueue ignores
`PreferNoSchedule` taints), and simulates Kueue's flavor assignment, quota
amounts aside: for a pod of every family (its selector, tolerations and
resources) no flavor but the family's own may admit it, and for a scan (no
selector, no tolerations) none but the default family's. Any other layout
is refused, naming both flavors. In practice an explicit family other than
the default works in kueue mode only when every other family's flavor
rejects its pods, by a node label key its selector names with another value
or by a taint it does not tolerate. The chart's derived CPU flavors never
do: they have no taint a run lacks, and their label key
(`stac-higher.io/flavor`) is one an explicit family's pods do not constrain.
(A derived GPU flavor does, by its GPU taint.) So in kueue mode, put every
CPU family on its own pool with `placement`, the pools told apart by one
label key with different values and each non-default pool tainted, or use
postgres admission. A ClusterQueue per explicit family would be the real
fix. In postgres mode the scan placement is the default family's block,
explicit or derived, and no taint is required.

**Runs nodes (EKS Auto Mode).** The NodeClass sets `podPidsLimit` (4096;
I-180) and `networkPolicy: DefaultDeny` (pods no policy selects are denied,
and the I-188 start-window setting on Auto Mode; `DefaultAllow` forfeits
both). Auto Mode fixes IMDSv2 with a hop limit of 1, so the chart sets no
metadata option. Under `DefaultDeny`, every pod on a runs node that no NetworkPolicy
selects has no network at all: a DaemonSet that tolerates the runs taint
(log or metrics agents with a blanket `operator: Exists` toleration) needs
allow policies in its own namespace, or it is cut off on runs nodes.
NodePools never consolidate a node under a run
(`WhenEmpty`, `consolidateAfter: 5m`, `terminationGracePeriod: 25h`;
run pods carry `karpenter.sh/do-not-disrupt`). With
`nodes.nodeClass.create: false` the NodePools use the NodeClass named in
`nodes.nodeClass.name`, which then owns `podPidsLimit` and `networkPolicy`.

**A cluster team that owns the cluster-scoped objects** sets
`processRuns.clusterObjects: false` (and, if it creates the namespace,
`createNamespace: false`); it can take
`helm template … --set processRuns.clusterObjects=true` output as its
reference.

**Self-managed Karpenter** (no Auto Mode): set `processRuns.nodes.enabled:
false` and apply a NodeClass and NodePool per family yourself, keeping the
chart's label, taint and limits rule. For example (the release in namespace
`stac-higher`; for any other release `N` the names are `<N>-runs` and
`<N>-runs-cpu-default`, and the label value is `<N>-runs-cpu-default`):

```yaml
apiVersion: karpenter.k8s.aws/v1
kind: EC2NodeClass
metadata:
  name: stac-higher-runs
spec:
  role: <runs node role>
  amiSelectorTerms: [{ alias: al2023@latest }]
  subnetSelectorTerms: [{ tags: { karpenter.sh/discovery: <cluster> } }]
  securityGroupSelectorTerms: [{ tags: { karpenter.sh/discovery: <cluster> } }]
  # metadataOptions left at Karpenter's defaults: httpTokens required, hop limit 1.
  kubelet:
    podPidsLimit: 4096   # AL2023 only
---
apiVersion: karpenter.sh/v1
kind: NodePool
metadata:
  name: stac-higher-runs-cpu-default
spec:
  template:
    metadata:
      labels: { stac-higher.io/flavor: cpu-default }
    spec:
      nodeClassRef: { group: karpenter.k8s.aws, kind: EC2NodeClass, name: stac-higher-runs }
      taints: [{ key: stac-higher.io/runs, value: "true", effect: NoSchedule }]
      requirements:
        - { key: karpenter.k8s.aws/instance-category, operator: In, values: [c, m, r] }
        - { key: kubernetes.io/arch, operator: In, values: [amd64] }
        - { key: karpenter.sh/capacity-type, operator: In, values: [on-demand] }
      expireAfter: 336h
      terminationGracePeriod: 25h
  disruption: { consolidationPolicy: WhenEmpty, consolidateAfter: 5m }
  limits: { cpu: "20", memory: 80Gi }   # quota + headroom
```

**Objects applied by hand before the chart.** If `infra/kubernetes/` or
`infra/kueue/common/` was applied to the cluster with `kubectl` (as K-6's
kind setup does), `helm install` refuses to take over the existing objects
("invalid ownership metadata"). Either delete them first (drain runs; the
namespace's deletion removes its Jobs and Secrets), or let the release adopt
them: on each object set the annotations
`meta.helm.sh/release-name: <release>` and
`meta.helm.sh/release-namespace: <release namespace>` and the label
`app.kubernetes.io/managed-by: Helm`, then install.

**Uninstall and executor switches.** `helm uninstall` deletes the runs
namespace with every run Job and run Secret in it, so runs in flight die:
drain first (stop triggers, wait until no run is `running`). Switching
`PROCESS_EXECUTOR` with runs in flight strands them for the same reason
(`docs/ISSUES.md` I-182).

### Several releases in one cluster

A release namespace holds one release: the ServiceAccounts' names are fixed
values (`identity.serviceAccounts`, so Pod Identity associations can name
them) and `identity.namespace` must equal the release namespace. The release
namespace `N` is therefore a release's key in the cluster, and every name
the runs plane puts outside it derives from `N`, never from the release
name: `helm install stac-higher -n staging` beside the release in namespace
`stac-higher` has the same fullname and still shares no object with it.

| Object (scope) | In namespace `stac-higher` | In any other namespace `N` |
|---|---|---|
| Runs namespace, `processRuns.namespace: ""` (cluster) | `stac-higher-runs` | `N-runs` |
| NodeClass, `nodes.nodeClass.name: ""` (cluster) | `stac-higher-runs` | `N-runs` |
| Admission policies and bindings `jobs`, `pod-updates`, `secrets`, `placement` (cluster) | `stac-higher-runs-<x>` | `N-runs-<x>` |
| NodePool per family (cluster) | `stac-higher-runs-<family>` | `N-runs-<family>` |
| ClusterQueue (cluster) | `process-runs` | `N-runs-process-runs` |
| WorkloadPriorityClasses (cluster) | `interactive`, `triggered` | `N-runs-interactive`, `N-runs-triggered` |
| ResourceFlavor per family, and a derived family's `stac-higher.io/flavor` value | `<family>` | `N-runs-<family>` |

The release in namespace `stac-higher` keeps the names the chart has always
rendered, so its upgrades and the kind leg's renders stay byte-identical; a
first install into any other namespace takes the derived names from the
start. The release namespace's own objects (`<fullname>-…`) and the runs
namespace's objects (LocalQueue `process-runs`, ServiceAccount
`stac-higher-run`, Role and RoleBinding `stac-higher-pipeline`, the three
NetworkPolicies, ResourceQuota `stac-higher-runs`) keep their names in every
release: they never meet another release's. An explicit
`processRuns.namespace` or `nodes.nodeClass.name` wins, and is the
operator's to keep unique: the chart cannot see other releases. The one
exception it can check: an explicit `processRuns.namespace` ending in
`-runs` must be the release's own `<N>-runs` or `stac-higher-runs` (Guards).
Because the
flavor label's value is the flavor's name, one release's runs never land on
another release's nodes, though both tolerate the shared runs taint.

The pipeline follows: the chart sets `PROCESS_K8S_NAMESPACE` to the runs
namespace and, for a kueue-mode release outside namespace `stac-higher`,
`PROCESS_K8S_PRIORITY_CLASSES` to the release's classes
(`{"interactive": "<N>-runs-interactive", "triggered": "<N>-runs-triggered"}`);
`pipeline.env` may not set it. A Job naming a class the release's
`[priority-class]` rule does not list is refused at create, naming the rule.

**Guards.** The render refuses a release namespace that contains `-runs-` or
ends in `-runs` (it could derive another release's names, or be another
release's runs namespace), a family name that contains `-runs-` (it could
equal another release's prefixed name), and an explicit
`processRuns.namespace` that ends in `-runs` but is neither `<N>-runs` nor
`stac-higher-runs` (it would be another release's derived runs namespace;
`stac-higher-runs` stays allowed so an upgrade can keep an earlier chart's
name). Every derived name that is a DNS
label or a label value (the runs namespace, the NodeClass, each NodePool and,
in kueue mode, the ClusterQueue, the priority classes and each ResourceFlavor)
must be at most 63 characters, or the render fails naming the object and what
to shorten: in kueue mode a release namespace of at most 45 characters
(`<N>-runs-process-runs`), and `N` plus a family name of at most 57
(`<N>-runs-<family>`).

**What stays one per cluster.** Kueue: one install, one version
(`infra/kueue/kueue.env`; releases of different chart versions in one cluster
must agree on it), one controller configuration, and one webhook narrowing
that lists the runs namespace of every kueue-mode release (Cluster
prerequisites). The node label key `stac-higher.io/flavor` and the runs
taint `stac-higher.io/runs`: the taint says "runs node", the label's value
says whose. Everything else is per release: each release's ResourceFlavors,
ClusterQueue, priority classes, the four admission policies and their
bindings (each binding selects only its release's runs namespace; the
pod-update policy names only its release's pipeline identity), and its
NodeClass and NodePools. A NodeClass can still be shared
(`nodes.nodeClass.create: false` with another release's name), and two
releases' explicit families (`placement`) may name one node pool
(`docs/ISSUES.md` I-198). Kueue-mode and postgres-mode releases can share a
cluster; only the kueue-mode ones go in the narrowing.

**A cluster team per release.** With `processRuns.clusterObjects: false` the
cluster team applies each release's cluster-scoped objects under that
release's names: `helm template <release> … --namespace <N> --set
processRuns.clusterObjects=true` is the reference.

**The smallest footprint.** A release without cluster-scoped rights, for
example in namespace `demo-dev`, with `processRuns.admission: postgres`,
`processRuns.clusterObjects: false` and `processRuns.createNamespace: false`
(the cluster team creates `demo-dev-runs` with K-5's Pod Security labels),
renders in its runs namespace exactly:

| Kind | Name | Namespace |
|---|---|---|
| ServiceAccount | `stac-higher-run` | `demo-dev-runs` |
| Role | `stac-higher-pipeline` | `demo-dev-runs` |
| RoleBinding | `stac-higher-pipeline` | `demo-dev-runs` |
| NetworkPolicy | `stac-higher-runs-default-deny` | `demo-dev-runs` |
| NetworkPolicy | `stac-higher-runs-process-isolated` | `demo-dev-runs` |
| NetworkPolicy | `stac-higher-runs-image-scan` | `demo-dev-runs` |
| ResourceQuota | `stac-higher-runs` | `demo-dev-runs` |

and no cluster-scoped object (with `createNamespace` left `true`, the
Namespace `demo-dev-runs` is the only one). The cluster team applies the
release's admission policies (`demo-dev-runs-jobs`, `-pod-updates`,
`-secrets`, `-placement`) and the runs nodes; without the policies nothing
bounds what the pipeline's `jobs create` grant can create
(`docs/ISSUES.md` I-184).

**A release installed outside `stac-higher` by an earlier chart.** Its
names were the fixed ones (`stac-higher-runs`, `process-runs`, …); an
upgrade renames its runs namespace and its cluster-scoped objects. Drain
first (stop triggers, wait until no run is `running`): Helm deletes the old
runs namespace with its Jobs and Secrets, and the old ClusterQueue,
priority classes, policies, NodeClass and NodePools. Setting
`processRuns.namespace: stac-higher-runs` and
`nodes.nodeClass.name: stac-higher-runs` keeps those two names. In kueue
mode with the runs namespace kept, the LocalQueue's `spec.clusterQueue`
changes, and Kueue v0.20.8's CRD makes that field immutable
(`self == oldSelf`): delete the LocalQueue `process-runs` in the runs
namespace (after draining) before the upgrade, or it fails.

## Uninstall

`helm uninstall` leaves the hook objects behind. Remove them with:

```sh
kubectl -n stac-higher delete configmap,externalsecret,job,secret -l app.kubernetes.io/component=db-hook
```
