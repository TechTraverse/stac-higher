{{/*
R-8 (#144): the process-runs plane. One values block, processRuns.families, is the single source of every
ResourceFlavor, the ClusterQueue's quota, every runs NodePool and the backend.kubernetes block of every hardware
profile (plan docs/superpowers/plans/2026-11-26-r8-chart-process-runs.md, R8-R5). K-10 (#270): with
processRuns.admission: postgres, Postgres (the pipeline's claim) admits runs instead of Kueue: no Kueue object is
rendered, the admission policies and the Role are K-10's variants, and every profile carries a capacity (plan
docs/superpowers/plans/2026-12-04-k10-postgres-admission.md, D1-D6). K-11 (#271): a family may name a node pool
the chart does not own (families.<name>.placement: a node selector and tolerations, used verbatim instead of the
derived label and taint); the same family block still drives its profiles, its ResourceFlavor, the placement
policy, the scan placement and the ResourceQuota (plan docs/superpowers/plans/2026-12-04-k11-existing-node-pools.md,
D1-D9). R-12 (#272): every name the runs plane puts outside the release namespace derives from the release
namespace (stac-higher.runsPrefix, <namespace>-runs); the release in namespace stac-higher keeps today's names, so
two releases in two namespaces of one cluster share no object (plan docs/superpowers/plans/2026-12-04-r12-multi-release.md,
D1-D9).
*/}}

{{/*
R-12 (plan D1, D2): names derived from the release namespace. The legacy release is the one in namespace
stac-higher (identity.namespace's default): it keeps every name it has today. Any other release prefixes
<namespace>-runs; the uniform rule <namespace>-runs[-<x>] reproduces today's stac-higher-runs names in namespace
stac-higher.
*/}}
{{- define "stac-higher.runsLegacy" -}}
{{- if eq .Release.Namespace "stac-higher" -}}true{{- end -}}
{{- end -}}
{{- define "stac-higher.runsPrefix" -}}
{{- printf "%s-runs" .Release.Namespace -}}
{{- end -}}

{{/* The runs namespace: processRuns.namespace, or <release namespace>-runs when it is "". */}}
{{- define "stac-higher.runsNamespace" -}}
{{- .Values.processRuns.namespace | default (include "stac-higher.runsPrefix" .) -}}
{{- end -}}

{{/* The runs NodeClass: processRuns.nodes.nodeClass.name, or <release namespace>-runs when it is "". */}}
{{- define "stac-higher.runsNodeClassName" -}}
{{- .Values.processRuns.nodes.nodeClass.name | default (include "stac-higher.runsPrefix" .) -}}
{{- end -}}

{{/*
A name the legacy release spells stac-higher-runs[-<x>], with its leading stac-higher-runs replaced by
stac-higher.runsPrefix. (dict "root" $ "name" <stac-higher-runs...>)
*/}}
{{- define "stac-higher.runsPrefixed" -}}
{{- if not (hasPrefix "stac-higher-runs" .name) -}}
{{- fail (printf "stac-higher.runsPrefixed: %q does not start with stac-higher-runs (a template bug)" .name) -}}
{{- end -}}
{{- printf "%s%s" (include "stac-higher.runsPrefix" .root) (trimPrefix "stac-higher-runs" .name) -}}
{{- end -}}

{{/*
R-12 (plan D2): a Kueue name (ClusterQueue, WorkloadPriorityClass, ResourceFlavor) and a derived dedicated family's
stac-higher.io/flavor label value: the legacy release keeps the bare name, any other release prefixes it with
stac-higher.runsPrefix. Every non-legacy one contains -runs-; the bare names never do (validateRunsNames refuses
family names containing -runs-). (dict "root" $ "name" <legacy name>)
*/}}
{{- define "stac-higher.runsClusterName" -}}
{{- if include "stac-higher.runsLegacy" .root -}}
{{- .name -}}
{{- else -}}
{{- printf "%s-%s" (include "stac-higher.runsPrefix" .root) .name -}}
{{- end -}}
{{- end -}}

{{/* R-12 (plan D4): the release's WorkloadPriorityClass per logical priority (JSON object). */}}
{{- define "stac-higher.runsPriorityClasses" -}}
{{- $out := dict -}}
{{- range $p := list "interactive" "triggered" -}}
{{- $_ := set $out $p (include "stac-higher.runsClusterName" (dict "root" $ "name" $p)) -}}
{{- end -}}
{{- toJson $out -}}
{{- end -}}

{{/*
R-12 (plan D3): the guards that keep two releases' derived names apart. A release namespace containing -runs- or
ending in -runs could derive another release's names (or be another release's runs namespace), so it is refused.
An explicit processRuns.namespace ending in -runs is refused unless it is this release's own <namespace>-runs or
stac-higher-runs (the name an earlier chart gave every release, kept on upgrade): any other would be another
release's derived runs namespace. A family name containing -runs- could equal another release's prefixed name, so it is refused. Every derived name
that is a DNS label or a label value is at most 63 characters, or the render fails naming it: the runs namespace, and
with processRuns.clusterObjects the NodeClass and NodePools (with processRuns.nodes.enabled) and, in kueue admission
mode, the ClusterQueue, the WorkloadPriorityClasses and the ResourceFlavors (a derived family's also its label value).
*/}}
{{- define "stac-higher.validateRunsNames" -}}
{{- $ns := .Release.Namespace -}}
{{- if or (contains "-runs-" $ns) (hasSuffix "-runs" $ns) -}}
{{- fail (printf "release namespace %q contains \"-runs-\" or ends in \"-runs\": the runs plane's cluster-scoped names are <namespace>-runs-..., so this namespace could derive another release's names (docs/ISSUES.md I-190); install into a namespace without -runs" $ns) -}}
{{- end -}}
{{- $explicitNs := .Values.processRuns.namespace -}}
{{- $ownRuns := include "stac-higher.runsPrefix" . -}}
{{- if and $explicitNs (hasSuffix "-runs" $explicitNs) (ne $explicitNs $ownRuns) (ne $explicitNs "stac-higher-runs") -}}
{{- fail (printf "processRuns.namespace %q ends in \"-runs\" but is neither %q (<release namespace>-runs, this release's derived runs namespace) nor \"stac-higher-runs\" (the name an earlier chart gave every release): it would be another release's derived runs namespace (<namespace>-runs, docs/ISSUES.md I-190); use one of those two, or a name that does not end in -runs" $explicitNs $ownRuns) -}}
{{- end -}}
{{- range $name := keys (include "stac-higher.runsFamilies" . | fromJson) | sortAlpha -}}
{{- if contains "-runs-" $name -}}
{{- fail (printf "processRuns.families.%s: a family name may not contain \"-runs-\" (another release's names are <namespace>-runs-<name>, docs/ISSUES.md I-190); rename the family" $name) -}}
{{- end -}}
{{- end -}}
{{- $names := list (list "runs Namespace" (include "stac-higher.runsNamespace" .) "the release namespace (or set processRuns.namespace)") -}}
{{- if and .Values.processRuns.clusterObjects (ne .Values.processRuns.admission "postgres") -}}
{{- $names = append $names (list "ClusterQueue" (include "stac-higher.runsClusterName" (dict "root" $ "name" "process-runs")) "the release namespace") -}}
{{- range $p := list "interactive" "triggered" -}}
{{- $names = append $names (list "WorkloadPriorityClass" (include "stac-higher.runsClusterName" (dict "root" $ "name" $p)) "the release namespace") -}}
{{- end -}}
{{- range $name := include "stac-higher.runsFamiliesOrdered" . | fromJsonArray -}}
{{- $names = append $names (list "ResourceFlavor" (include "stac-higher.runsClusterName" (dict "root" $ "name" $name)) (printf "the release namespace or the family name processRuns.families.%s" $name)) -}}
{{- end -}}
{{- end -}}
{{- if and .Values.processRuns.clusterObjects .Values.processRuns.nodes.enabled -}}
{{- $names = append $names (list "NodeClass" (include "stac-higher.runsNodeClassName" .) "the release namespace (or set processRuns.nodes.nodeClass.name)") -}}
{{- range $name := include "stac-higher.runsFamiliesOrdered" . | fromJsonArray -}}
{{- $names = append $names (list "NodePool" (include "stac-higher.runsPrefixed" (dict "root" $ "name" (printf "stac-higher-runs-%s" $name))) (printf "the release namespace or the family name processRuns.families.%s" $name)) -}}
{{- end -}}
{{- end -}}
{{- range $n := $names -}}
{{- if gt (len (index $n 1)) 63 -}}
{{- fail (printf "%s %q is %d characters; the maximum is 63 (it is a DNS label or a label value): shorten %s" (index $n 0) (index $n 1) (len (index $n 1)) (index $n 2)) -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/* The runs taint and node label (fixed names, R-8 plan Global Constraints). */}}
{{- define "stac-higher.runsTaintKey" -}}stac-higher.io/runs{{- end -}}
{{- define "stac-higher.runsFlavorLabel" -}}stac-higher.io/flavor{{- end -}}

{{/*
Every family, keys defaulted to the cpu-default shape (absent keys only: a false stays false). JSON object
name -> family. quota and nodePool.requirements are never defaulted (validateRuns refuses them missing). K-11: a
family with placement (a pool the chart does not own) gets none of the derived keys dedicatedNodes, extraTaints
and nodePool (validateRuns refuses them stated beside it, plan D2).
*/}}
{{- define "stac-higher.runsAllFamilies" -}}
{{- $out := dict -}}
{{- range $name, $raw := .Values.processRuns.families -}}
{{- $f := deepCopy ($raw | default dict) -}}
{{- $explicit := hasKey $f "placement" -}}
{{- $defaults := dict "enabled" true "gpuResource" "" "runtimeClass" "" -}}
{{- if not $explicit -}}
{{- $_ := set $defaults "dedicatedNodes" true -}}
{{- $_ := set $defaults "extraTaints" list -}}
{{- end -}}
{{- range $k, $d := $defaults -}}
{{- if not (hasKey $f $k) -}}
{{- $_ := set $f $k $d -}}
{{- end -}}
{{- end -}}
{{- if and (hasKey $f "quota") (not (hasKey $f.quota "gpus")) -}}
{{- $_ := set $f.quota "gpus" 0 -}}
{{- end -}}
{{- if not $explicit -}}
{{- $np := $f.nodePool | default dict -}}
{{- $head := $np.headroom | default dict -}}
{{- range $k := list "cpu" "memoryGi" -}}
{{- if not (hasKey $head $k) -}}
{{- $_ := set $head $k 0 -}}
{{- end -}}
{{- end -}}
{{- $_ := set $np "headroom" $head -}}
{{- $_ := set $f "nodePool" $np -}}
{{- end -}}
{{- $_ := set $out $name $f -}}
{{- end -}}
{{- toJson $out -}}
{{- end -}}

{{/* Enabled families only (JSON object name -> family). */}}
{{- define "stac-higher.runsFamilies" -}}
{{- $out := dict -}}
{{- range $name, $f := include "stac-higher.runsAllFamilies" . | fromJson -}}
{{- if $f.enabled -}}
{{- $_ := set $out $name $f -}}
{{- end -}}
{{- end -}}
{{- toJson $out -}}
{{- end -}}

{{/* Enabled family names, the default family first, then the rest sorted (JSON array). */}}
{{- define "stac-higher.runsFamiliesOrdered" -}}
{{- $fams := include "stac-higher.runsFamilies" . | fromJson -}}
{{- $def := .Values.processRuns.defaultFamily -}}
{{- $out := list -}}
{{- if hasKey $fams $def -}}
{{- $out = append $out $def -}}
{{- end -}}
{{- range $n := keys $fams | sortAlpha -}}
{{- if ne $n $def -}}
{{- $out = append $out $n -}}
{{- end -}}
{{- end -}}
{{- toJson $out -}}
{{- end -}}

{{/*
One family's ResourceFlavor spec (R8-R6; JSON object, {} for none): a dedicated family's flavor carries its node
label (value stac-higher.runsClusterName of the family, R-12) and TOLERATES the runs taint (Kueue injects both on admission); only extraTaints (GPU) are nodeTaints, which a
workload must tolerate itself. K-11 (plan D5): a family with placement carries its nodeSelector as nodeLabels; the
default family's flavor tolerates (injects) its tolerations, any other's has them as nodeTaints.
(dict "root" $ "name" <family> "family" <normalised family>)
*/}}
{{- define "stac-higher.runsFlavorSpec" -}}
{{- $r := .root -}}
{{- $f := .family -}}
{{- $spec := dict -}}
{{- if hasKey $f "placement" -}}
{{- $_ := set $spec "nodeLabels" $f.placement.nodeSelector -}}
{{- with $f.placement.tolerations -}}
{{- if eq $.name $r.Values.processRuns.defaultFamily -}}
{{- $_ := set $spec "tolerations" . -}}
{{- else -}}
{{- $_ := set $spec "nodeTaints" (include "stac-higher.runsTolerationTaints" . | fromJsonArray) -}}
{{- end -}}
{{- end -}}
{{- else -}}
{{- if $f.dedicatedNodes -}}
{{- $_ := set $spec "nodeLabels" (dict (include "stac-higher.runsFlavorLabel" $r) (include "stac-higher.runsClusterName" (dict "root" $r "name" .name))) -}}
{{- $_ := set $spec "tolerations" (list (include "stac-higher.runsToleration" $r | fromJson)) -}}
{{- end -}}
{{- with include "stac-higher.runsExtraTaints" $f | fromJsonArray -}}
{{- $_ := set $spec "nodeTaints" . -}}
{{- end -}}
{{- end -}}
{{- toJson $spec -}}
{{- end -}}

{{/*
K-11: every flavor of the ClusterQueue (in runsQueueOrder) Kueue could assign a pod, quota amounts aside (JSON array
of family names). Kueue v0.20 tries the flavors in order and, under the default flavorFungibility
(whenCanPreempt: TryNextFlavor), moves on to the next one whenever one has no room, so any candidate may be chosen.
A flavor is a candidate when (a) it covers every resource the pod requests (cpu and memory always, the minimum quota
being 1; a GPU pod's resource only on a flavor whose family has that gpuResource and quota.gpus > 0, as a zero
nominal quota admits nothing), and its own node labels and taints admit the pod (runsFlavorAdmits: (b) labels, (c)
taints against the pod's tolerations plus the flavor's own).
(dict "root" $ "selector" <map> "tolerations" <list> "gpu" <resource or "">)
*/}}
{{- define "stac-higher.runsKueueCandidates" -}}
{{- $r := .root -}}
{{- $fams := include "stac-higher.runsFamilies" $r | fromJson -}}
{{- $out := list -}}
{{- range $g := include "stac-higher.runsQueueOrder" $r | fromJsonArray -}}
{{- $gf := get $fams $g -}}
{{- $spec := include "stac-higher.runsFlavorSpec" (dict "root" $r "name" $g "family" $gf) | fromJson -}}
{{- $ok := true -}}
{{- if $.gpu -}}
{{- if not (and (eq $gf.gpuResource $.gpu) (gt (int $gf.quota.gpus) 0)) -}}
{{- $ok = false -}}
{{- end -}}
{{- end -}}
{{- if not (include "stac-higher.runsFlavorAdmits" (dict "spec" $spec "selector" $.selector "tolerations" $.tolerations)) -}}
{{- $ok = false -}}
{{- end -}}
{{- if $ok -}}
{{- $out = append $out $g -}}
{{- end -}}
{{- end -}}
{{- toJson $out -}}
{{- end -}}

{{/*
K-11: whether a ResourceFlavor's own node labels and taints admit a pod (Kueue's rule, resources aside): "true" or
"". (b) each nodeLabel the pod's nodeSelector also names has the same value there (Kueue reads no other key); (c)
every NoSchedule or NoExecute nodeTaint is tolerated by the pod's tolerations plus the flavor's own tolerations, as
Kueue reads them together (Kubernetes' rule: Exists matches any value, an empty-key Exists every taint; an empty
effect every effect). (dict "spec" <flavor spec> "selector" <map> "tolerations" <list>)
*/}}
{{- define "stac-higher.runsFlavorAdmits" -}}
{{- $ok := true -}}
{{- range $k, $v := (.spec.nodeLabels | default dict) -}}
{{- if and (hasKey $.selector $k) (ne (toString (get $.selector $k)) (toString $v)) -}}
{{- $ok = false -}}
{{- end -}}
{{- end -}}
{{- $tols := concat (.tolerations | default list) (.spec.tolerations | default list) -}}
{{- range $t := (.spec.nodeTaints | default list) -}}
{{- if has $t.effect (list "NoSchedule" "NoExecute") -}}
{{- $tolerated := false -}}
{{- range $x := $tols -}}
{{- $op := $x.operator | default "Equal" -}}
{{- $key := $x.key | default "" -}}
{{- $keyOk := or (eq $key $t.key) (and (eq $key "") (eq $op "Exists")) -}}
{{- $effectOk := or (eq ($x.effect | default "") "") (eq ($x.effect | default "") $t.effect) -}}
{{- $valueOk := or (eq $op "Exists") (eq (toString ($x.value | default "")) (toString ($t.value | default ""))) -}}
{{- if and $keyOk $effectOk $valueOk -}}
{{- $tolerated = true -}}
{{- end -}}
{{- end -}}
{{- if not $tolerated -}}
{{- $ok = false -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- if $ok -}}true{{- end -}}
{{- end -}}

{{/*
K-11: kueue admission mode only. Simulates Kueue's flavor assignment (runsKueueCandidates) for a pod of every enabled
family (its backend block's selector and tolerations, its gpuResource) and for an image scan (no selector, no
tolerations, cpu and memory). Kueue checks only a flavor's own node labels and taints and falls through to later
flavors when one is full, so no flavor but the family's own may be a candidate for its pods, and none but the
default family's for a scan: any other would place runs on another family's nodes, or nowhere (the injected labels
of two pools). Every violation is named in one failure. In practice an explicit family beside any other family
passes only when every other flavor rejects its pods by a label key its selector names with another value or by a
taint it does not tolerate; the chart's derived flavors never do (README "Image scans", docs/ISSUES.md I-198).
*/}}
{{- define "stac-higher.runsCheckKueueAssignment" -}}
{{- $fams := include "stac-higher.runsFamilies" . | fromJson -}}
{{- $def := .Values.processRuns.defaultFamily -}}
{{- $problems := list -}}
{{- range $name := include "stac-higher.runsFamiliesOrdered" . | fromJsonArray -}}
{{- $f := get $fams $name -}}
{{- $b := include "stac-higher.runsBackendBlock" (dict "root" $ "name" $name "family" $f) | fromJson -}}
{{- range $g := include "stac-higher.runsKueueCandidates" (dict "root" $ "selector" ($b.node_selector | default dict) "tolerations" ($b.tolerations | default list) "gpu" $f.gpuResource) | fromJsonArray -}}
{{- if ne $g $name -}}
{{- $labels := keys ((include "stac-higher.runsFlavorSpec" (dict "root" $ "name" $g "family" (get $fams $g)) | fromJson).nodeLabels | default dict) | sortAlpha | join ", " | default "none" -}}
{{- $problems = append $problems (printf "processRuns.families: Kueue would admit %s's runs on flavor %s when %s's own flavor is full or not first (it checks only its own node labels [%s] and taints): every other family's flavor must reject %s's pods by a node label key %s's selector names with another value, or by a NoSchedule or NoExecute taint %s's runs do not tolerate; otherwise use processRuns.admission: postgres" $name (include "stac-higher.runsClusterName" (dict "root" $ "name" $g)) $name $labels $name $name $name) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- $scan := include "stac-higher.runsKueueCandidates" (dict "root" . "selector" dict "tolerations" list "gpu" "") | fromJsonArray -}}
{{- if not $scan -}}
{{- $problems = append $problems (printf "processRuns.families: Kueue would admit image scans on no flavor: every flavor has a NoSchedule or NoExecute taint a scan (no tolerations) does not tolerate; the default family %s must have none (extraTaints)" $def) -}}
{{- end -}}
{{- range $g := $scan -}}
{{- if ne $g $def -}}
{{- $labels := keys ((include "stac-higher.runsFlavorSpec" (dict "root" $ "name" $g "family" (get $fams $g)) | fromJson).nodeLabels | default dict) | sortAlpha | join ", " | default "none" -}}
{{- $problems = append $problems (printf "processRuns.families: Kueue would admit image scans on flavor %s when the default family %s's flavor is full or not first (it checks only its own node labels [%s] and taints; a scan has no selector and no tolerations): every other family's flavor must have a NoSchedule or NoExecute taint a scan does not tolerate; otherwise use processRuns.admission: postgres" (include "stac-higher.runsClusterName" (dict "root" $ "name" $g)) $def $labels) -}}
{{- end -}}
{{- end -}}
{{- if $problems -}}
{{- fail (join "\n" $problems) -}}
{{- end -}}
{{- end -}}

{{/*
K-11: the ClusterQueue's flavor order (JSON array). Kueue tries a ClusterQueue's flavors in order and matches a
pod's node selector only against the label keys of the flavor it is trying, so a flavor that labels nothing the
pod constrains fits it unless its nodeTaints are untolerated. The explicit families other than the default come
first (validateRuns requires each to have a NoSchedule or NoExecute toleration, its flavor's nodeTaint): their own
runs fit them first, while scans and other families' runs do not tolerate them and fall through. Then the default
family and the other derived families, as runsFamiliesOrdered orders them; with no such explicit family the order
is runsFamiliesOrdered's.
*/}}
{{- define "stac-higher.runsQueueOrder" -}}
{{- $fams := include "stac-higher.runsFamilies" . | fromJson -}}
{{- $def := .Values.processRuns.defaultFamily -}}
{{- $first := list -}}
{{- $rest := list -}}
{{- range $name := include "stac-higher.runsFamiliesOrdered" . | fromJsonArray -}}
{{- if and (hasKey (get $fams $name) "placement") (ne $name $def) -}}
{{- $first = append $first $name -}}
{{- else -}}
{{- $rest = append $rest $name -}}
{{- end -}}
{{- end -}}
{{- concat $first $rest | toJson -}}
{{- end -}}

{{/* The ClusterQueue's covered resources: cpu, memory, then each distinct gpuResource, sorted (JSON array). */}}
{{- define "stac-higher.runsCoveredResources" -}}
{{- $gpus := list -}}
{{- range $n, $f := include "stac-higher.runsFamilies" . | fromJson -}}
{{- if $f.gpuResource -}}
{{- $gpus = append $gpus $f.gpuResource -}}
{{- end -}}
{{- end -}}
{{- concat (list "cpu" "memory") ($gpus | uniq | sortAlpha) | toJson -}}
{{- end -}}

{{/* The runs toleration every dedicated family's pods carry (JSON object). */}}
{{- define "stac-higher.runsToleration" -}}
{{- dict "key" (include "stac-higher.runsTaintKey" .) "operator" "Equal" "value" "true" "effect" "NoSchedule" | toJson -}}
{{- end -}}

{{/* A family's taints as NodePool / ResourceFlavor taints: {key, value?, effect}. (family) -> JSON array */}}
{{- define "stac-higher.runsExtraTaints" -}}
{{- $out := list -}}
{{- range $t := .extraTaints -}}
{{- $e := dict "key" $t.key "effect" $t.effect -}}
{{- if $t.value -}}
{{- $_ := set $e "value" $t.value -}}
{{- end -}}
{{- $out = append $out $e -}}
{{- end -}}
{{- toJson $out -}}
{{- end -}}

{{/*
K-11 (plan D5): an explicit family's tolerations as ResourceFlavor nodeTaints: {key, effect}, plus value when the
toleration is Equal with a non-empty value. (list of tolerations) -> JSON array
*/}}
{{- define "stac-higher.runsTolerationTaints" -}}
{{- $out := list -}}
{{- range $t := . -}}
{{- $e := dict "key" $t.key "effect" $t.effect -}}
{{- if and (eq ($t.operator | default "Equal") "Equal") $t.value -}}
{{- $_ := set $e "value" $t.value -}}
{{- end -}}
{{- $out = append $out $e -}}
{{- end -}}
{{- toJson $out -}}
{{- end -}}

{{/*
The backend.kubernetes block every profile of a family carries (JSON object; K-5's five keys). K-10 review: in
postgres admission mode without queue (run Jobs name no LocalQueue; the pipeline reads a missing queue as null).
K-11 (plan D1): a family with placement carries its nodeSelector and tolerations verbatim instead of the derived
label and taint; every other key is derived as for any family. R-12: the derived label's value is
stac-higher.runsClusterName of the family; queue is the LocalQueue, namespaced, so its name never changes.
(dict "root" $ "name" <family> "family" <normalised family>)
*/}}
{{- define "stac-higher.runsBackendBlock" -}}
{{- $f := .family -}}
{{- $sel := dict -}}
{{- $tols := list -}}
{{- if hasKey $f "placement" -}}
{{- $sel = $f.placement.nodeSelector -}}
{{- $tols = $f.placement.tolerations | default list -}}
{{- else if $f.dedicatedNodes -}}
{{- $_ := set $sel (include "stac-higher.runsFlavorLabel" .root) (include "stac-higher.runsClusterName" (dict "root" .root "name" .name)) -}}
{{- $tols = append $tols (include "stac-higher.runsToleration" .root | fromJson) -}}
{{- end -}}
{{- range $t := $f.extraTaints -}}
{{- if $t.value -}}
{{- $tols = append $tols (dict "key" $t.key "operator" "Equal" "value" $t.value "effect" $t.effect) -}}
{{- else -}}
{{- $tols = append $tols (dict "key" $t.key "operator" "Exists" "effect" $t.effect) -}}
{{- end -}}
{{- end -}}
{{- $ext := dict -}}
{{- if $f.gpuResource -}}
{{- $_ := set $ext $f.gpuResource "gpu_count" -}}
{{- end -}}
{{- $rc := $f.runtimeClass | default nil -}}
{{- $block := dict "node_selector" $sel "tolerations" $tols "runtime_class" $rc "extended_resources" $ext -}}
{{- if ne .root.Values.processRuns.admission "postgres" -}}
{{- $_ := set $block "queue" "process-runs" -}}
{{- end -}}
{{- $block | toJson -}}
{{- end -}}

{{/*
Parse one CIDR. (string) -> JSON {ok, v6, octets: [a,b,c,d], bits, int}: int is the address as an integer. IPv6
is recognised by a ':' and only its prefix length is read (IPv6 is refused for runs, I-191).
*/}}
{{- define "stac-higher.runsCidr" -}}
{{- $s := toString . -}}
{{- if contains ":" $s -}}
{{- $m := regexFind "/[0-9]{1,3}$" $s -}}
{{- dict "ok" (not (empty $m)) "v6" true "bits" (trimPrefix "/" $m | default "-1" | atoi) | toJson -}}
{{- else if regexMatch "^[0-9]{1,3}\\.[0-9]{1,3}\\.[0-9]{1,3}\\.[0-9]{1,3}/[0-9]{1,2}$" $s -}}
{{- $parts := splitList "/" $s -}}
{{- $oct := list -}}
{{- $ok := true -}}
{{- $int := 0 -}}
{{- range $o := splitList "." (index $parts 0) -}}
{{- if gt (atoi $o) 255 -}}
{{- $ok = false -}}
{{- end -}}
{{- $oct = append $oct (atoi $o) -}}
{{- $int = add (mul $int 256) (atoi $o) -}}
{{- end -}}
{{- $bits := atoi (index $parts 1) -}}
{{- dict "ok" (and $ok (le $bits 32)) "v6" false "octets" $oct "bits" $bits "int" $int | toJson -}}
{{- else -}}
{{- dict "ok" false "v6" false | toJson -}}
{{- end -}}
{{- end -}}

{{/* True ("true") when two parsed IPv4 CIDRs share any address, else "". (dict "a" <parsed> "b" <parsed>) */}}
{{- define "stac-higher.runsCidrOverlap" -}}
{{- $p := min (int .a.bits) (int .b.bits) -}}
{{- $size := 1 -}}
{{- range until (int (sub 32 $p)) -}}
{{- $size = mul $size 2 -}}
{{- end -}}
{{- if eq (div (int64 .a.int) $size) (div (int64 .b.int) $size) -}}true{{- end -}}
{{- end -}}

{{/* IPv4 space no runs policy may reach unless named explicitly: [cidr, what] pairs (JSON). */}}
{{- define "stac-higher.runsNeverCidrs" -}}
{{- list (list "0.0.0.0/8" "this-network") (list "127.0.0.0/8" "loopback") (list "169.254.0.0/16" "link-local: IMDS and the Pod Identity agent") | toJson -}}
{{- end -}}
{{- define "stac-higher.runsPrivateCidrs" -}}
{{- list (list "10.0.0.0/8" "RFC 1918") (list "172.16.0.0/12" "RFC 1918") (list "192.168.0.0/16" "RFC 1918") (list "100.64.0.0/10" "CGNAT") | toJson -}}
{{- end -}}

{{/*
The scanner's 443 rule always carves these out of 0.0.0.0/0 (lead ruling on R-8): link-local, RFC 1918 and
CGNAT. Constants, not values: processRuns.network.scannerEgressExcept only adds to them, and a private
destination a scan needs is named in processRuns.network.scannerPrivateCidrs. (JSON array)
*/}}
{{- define "stac-higher.runsScannerExcept" -}}
{{- list "169.254.0.0/16" "10.0.0.0/8" "172.16.0.0/12" "192.168.0.0/16" "100.64.0.0/10" | toJson -}}
{{- end -}}

{{/*
One CIDR a runs allow policy will admit. IPv4 only (IPv6 fails closed, I-191); never this-network, loopback or
link-local; a public range needs a prefix of at least .publicMin; a range overlapping RFC 1918 or CGNAT space is
refused unless .privateMin is set, and then needs a prefix of at least .privateMin.
(dict "key" <path> "cidr" <string> "publicMin" N "privateMin" N|0)
*/}}
{{- define "stac-higher.runsCheckCidr" -}}
{{- $c := include "stac-higher.runsCidr" .cidr | fromJson -}}
{{- if $c.v6 -}}
{{- fail (printf "%s: %q is IPv6; IPv6 clusters are not supported for runs (docs/ISSUES.md I-191)" .key (toString .cidr)) -}}
{{- end -}}
{{- if not $c.ok -}}
{{- fail (printf "%s: %q is not an IPv4 CIDR (a.b.c.d/n)" .key (toString .cidr)) -}}
{{- end -}}
{{- range $r := include "stac-higher.runsNeverCidrs" . | fromJsonArray -}}
{{- if include "stac-higher.runsCidrOverlap" (dict "a" $c "b" (include "stac-higher.runsCidr" (index $r 0) | fromJson)) -}}
{{- fail (printf "%s: %q overlaps %s (%s); no runs policy may allow it" $.key (toString $.cidr) (index $r 0) (index $r 1)) -}}
{{- end -}}
{{- end -}}
{{- $private := "" -}}
{{- range $r := include "stac-higher.runsPrivateCidrs" . | fromJsonArray -}}
{{- if include "stac-higher.runsCidrOverlap" (dict "a" $c "b" (include "stac-higher.runsCidr" (index $r 0) | fromJson)) -}}
{{- $private = printf "%s (%s)" (index $r 0) (index $r 1) -}}
{{- end -}}
{{- end -}}
{{- if $private -}}
{{- if not .privateMin -}}
{{- fail (printf "%s: %q overlaps %s; this list holds public ranges only" .key (toString .cidr) $private) -}}
{{- end -}}
{{- if lt (int $c.bits) (int .privateMin) -}}
{{- fail (printf "%s: %q overlaps %s and is wider than /%d; name the private destinations themselves" .key (toString .cidr) $private (int .privateMin)) -}}
{{- end -}}
{{- else if lt (int $c.bits) (int .publicMin) -}}
{{- fail (printf "%s: %q is wider than /%d; name the destination's own ranges" .key (toString .cidr) (int .publicMin)) -}}
{{- end -}}
{{- end -}}

{{/* processRuns.defaultFamily names an enabled CPU family (checked before anything resolves a profile to it). */}}
{{- define "stac-higher.runsCheckDefaultFamily" -}}
{{- $fams := include "stac-higher.runsFamilies" . | fromJson -}}
{{- $def := .Values.processRuns.defaultFamily -}}
{{- if not (hasKey $fams $def) -}}
{{- fail (printf "processRuns.defaultFamily %q must name an enabled entry of processRuns.families (enabled: %s)" $def (keys $fams | sortAlpha | join ", ")) -}}
{{- end -}}
{{- if (get $fams $def).gpuResource -}}
{{- fail (printf "processRuns.defaultFamily %q is a GPU family (gpuResource %q); the default family takes CPU profiles and image scans" $def (get $fams $def).gpuResource) -}}
{{- end -}}
{{- end -}}

{{/* R-8 cross-field rules for processRuns. Every message starts with the offending key path. */}}
{{- define "stac-higher.validateRuns" -}}
{{- $v := .Values -}}
{{- $pr := $v.processRuns -}}
{{- $runsNs := include "stac-higher.runsNamespace" . -}}
{{- if or (eq $runsNs .Release.Namespace) (eq $runsNs $v.identity.namespace) -}}
{{- fail (printf "processRuns.namespace %q must differ from the release namespace %q: the runs namespace holds nothing but runs (docs/ISSUES.md I-184)" $runsNs .Release.Namespace) -}}
{{- end -}}
{{- if or (hasPrefix "kube-" $runsNs) (has $runsNs (list "default" "kueue-system")) -}}
{{- fail (printf "processRuns.namespace %q is a system namespace; the runs namespace gets a default-deny NetworkPolicy for every pod in it and holds nothing but runs" $runsNs) -}}
{{- end -}}
{{- include "stac-higher.validateRunsNames" . -}}
{{- /* K-10: the chart owns the pipeline's admission settings; a pipeline in one mode against policies rendered for
the other has every run refused at create. */ -}}
{{- $penv := $v.pipeline.env | default dict -}}
{{- if and (hasKey $penv "PROCESS_K8S_ADMISSION") (ne (toString (get $penv "PROCESS_K8S_ADMISSION")) $pr.admission) -}}
{{- fail (printf "pipeline.env.PROCESS_K8S_ADMISSION %q differs from processRuns.admission %q: the chart sets it from processRuns.admission and renders the cluster's admission policies for that mode, so a pipeline in the other mode has every run refused; remove it" (toString (get $penv "PROCESS_K8S_ADMISSION")) $pr.admission) -}}
{{- end -}}
{{- if hasKey $penv "PROCESS_K8S_SCAN_PLACEMENT" -}}
{{- fail "pipeline.env.PROCESS_K8S_SCAN_PLACEMENT is set by the chart (processRuns.admission: postgres, from processRuns.defaultFamily's placement); remove it" -}}
{{- end -}}
{{- /* R-12 (plan D4): the release's priority classes are the chart's; names the cluster does not have are refused by
[priority-class] at create. */ -}}
{{- if hasKey $penv "PROCESS_K8S_PRIORITY_CLASSES" -}}
{{- fail "pipeline.env.PROCESS_K8S_PRIORITY_CLASSES is set by the chart (the release's WorkloadPriorityClasses, stac-higher.runsPriorityClasses); remove it" -}}
{{- end -}}
{{- $all := include "stac-higher.runsAllFamilies" . | fromJson -}}
{{- if ne $pr.admission "postgres" -}}
{{- range $name := keys $all | sortAlpha -}}
{{- if hasKey (get $all $name) "capacity" -}}
{{- fail (printf "processRuns.families.%s.capacity applies only with processRuns.admission: postgres (it is %q): with Kueue the ClusterQueue's quota admits runs, so it would be ignored; remove it" $name $pr.admission) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- $fams := include "stac-higher.runsFamilies" . | fromJson -}}
{{- include "stac-higher.runsCheckDefaultFamily" . -}}
{{- $nodes := and $pr.clusterObjects $pr.nodes.enabled -}}
{{- /* K-11 (plan D7): only families without placement are told apart by the flavor label; an explicit family is
told apart by its own placement (checked after the loop). */ -}}
{{- $derived := 0 -}}
{{- range $name, $f := $fams -}}
{{- if not (hasKey $f "placement") -}}
{{- $derived = add1 $derived -}}
{{- end -}}
{{- end -}}
{{- $many := gt (int $derived) 1 -}}
{{- range $name := keys $fams | sortAlpha -}}
{{- $f := get $fams $name -}}
{{- $key := printf "processRuns.families.%s" $name -}}
{{- if not (and (hasKey $f "quota") (hasKey $f.quota "cpu") (hasKey $f.quota "memoryGi")) -}}
{{- fail (printf "%s.quota is required: {cpu, memoryGi, gpus} (integers), the family's Kueue nominal quota" $key) -}}
{{- end -}}
{{- if and (gt (int $f.quota.gpus) 0) (not $f.gpuResource) -}}
{{- fail (printf "%s.quota.gpus is %d but the family has no gpuResource; set gpuResource (e.g. nvidia.com/gpu) or gpus: 0" $key (int $f.quota.gpus)) -}}
{{- end -}}
{{- if hasKey $f "placement" -}}
{{- /* K-11 (plan D2-D4): a node pool the chart does not own. The derived keys are checked on the family as given
(runsAllFamilies adds none of them to it); values.yaml states all three on cpu-default. */ -}}
{{- $raw := get $pr.families $name | default dict -}}
{{- $mixed := list -}}
{{- range $k := list "dedicatedNodes" "extraTaints" "nodePool" -}}
{{- if hasKey $raw $k -}}
{{- $mixed = append $mixed $k -}}
{{- end -}}
{{- end -}}
{{- if $mixed -}}
{{- $fix := "" -}}
{{- if eq $name "cpu-default" -}}
{{- $fix = "; values.yaml sets them on cpu-default: add a family for the pool, set processRuns.defaultFamily to it and processRuns.families.cpu-default.enabled: false" -}}
{{- end -}}
{{- fail (printf "%s.placement cannot be combined with %s: a family is placed either by the chart's label and taint (dedicatedNodes, extraTaints, nodePool) or by placement, never both%s" $key (join ", " $mixed) $fix) -}}
{{- end -}}
{{- if $nodes -}}
{{- fail (printf "%s.placement names a node pool the chart does not own, but processRuns.nodes.enabled renders NodePools: set processRuns.nodes.enabled: false (or processRuns.clusterObjects: false)" $key) -}}
{{- end -}}
{{- if and (eq $pr.admission "postgres") (not (hasKey $f "capacity")) -}}
{{- fail (printf "%s.capacity is required with placement in postgres admission mode: how many runs of each of its profiles the pool holds" $key) -}}
{{- end -}}
{{- if and (ne $pr.admission "postgres") (ne $name $pr.defaultFamily) -}}
{{- $tainted := false -}}
{{- range $t := $f.placement.tolerations | default list -}}
{{- if has $t.effect (list "NoSchedule" "NoExecute") -}}
{{- $tainted = true -}}
{{- end -}}
{{- end -}}
{{- if not $tainted -}}
{{- fail (printf "%s.placement.tolerations needs a NoSchedule or NoExecute toleration in kueue admission mode (a family other than processRuns.defaultFamily): it becomes the family's ResourceFlavor nodeTaint, and without one Kueue would assign the family's flavor, first in the ClusterQueue, to image scans and other families' runs (Kueue matches a pod only against a flavor's own node labels)" $key) -}}
{{- end -}}
{{- end -}}
{{- else -}}
{{- if and (not $f.dedicatedNodes) (or $many $nodes) -}}
{{- fail (printf "%s.dedicatedNodes must be true %s: the flavor label is what tells families' nodes apart" $key (ternary "with more than one enabled family" "while processRuns.nodes.enabled renders NodePools" $many)) -}}
{{- end -}}
{{- range $t := $f.extraTaints -}}
{{- if eq $t.key (include "stac-higher.runsTaintKey" $) -}}
{{- fail (printf "%s.extraTaints: %q is the runs taint, which dedicatedNodes already adds" $key $t.key) -}}
{{- end -}}
{{- end -}}
{{- $reqs := $f.nodePool.requirements | default list -}}
{{- range $r := $reqs -}}
{{- if has $r.key (list (include "stac-higher.runsFlavorLabel" $) "karpenter.sh/nodepool") -}}
{{- fail (printf "%s.nodePool.requirements: %q is set by the chart (the NodePool's template label), never a requirement" $key $r.key) -}}
{{- end -}}
{{- end -}}
{{- if and $nodes (not $reqs) -}}
{{- fail (printf "%s.nodePool.requirements is required while processRuns.nodes.enabled: the NodePool's Karpenter requirements (EKS Auto Mode labels)" $key) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- /* K-11 (plan D7): the enabled families' placements are pairwise distinct (two families with one placement would
be two flavors with the same labels and one entry of the placement policy). Compared as the placement policy reads
them, tolerations in any order; the explicit family of a pair is named (the later one when both are). */ -}}
{{- $seenPlacement := dict -}}
{{- range $name := keys $fams | sortAlpha -}}
{{- $f := get $fams $name -}}
{{- $e := include "stac-higher.runsPlacementOf" (dict "root" $ "name" $name "family" $f) | fromJson -}}
{{- $tolKeys := list -}}
{{- range $t := $e.tolerations -}}
{{- $tolKeys = append $tolKeys (toJson $t) -}}
{{- end -}}
{{- $_ := set $e "tolerations" (sortAlpha $tolKeys) -}}
{{- $k := toJson $e -}}
{{- if hasKey $seenPlacement $k -}}
{{- $other := get $seenPlacement $k -}}
{{- $named := ternary $name $other (hasKey $f "placement") -}}
{{- $peer := ternary $other $name (hasKey $f "placement") -}}
{{- fail (printf "processRuns.families.%s.placement is the placement of processRuns.families.%s too: families are told apart by their placement (node selector, tolerations, runtime class); give each its own node label" $named $peer) -}}
{{- end -}}
{{- $_ := set $seenPlacement $k $name -}}
{{- end -}}
{{- $n := $pr.nodes -}}
{{- if lt (int $n.terminationGracePeriodHours) 25 -}}
{{- fail (printf "processRuns.nodes.terminationGracePeriodHours is %d; it must be >= 25 (a run lasts up to 24 h plus the Job's 10 min slack)" (int $n.terminationGracePeriodHours)) -}}
{{- end -}}
{{- if gt (add $n.expireAfterHours $n.terminationGracePeriodHours) 504 -}}
{{- fail (printf "processRuns.nodes.expireAfterHours (%d) + terminationGracePeriodHours (%d) exceeds 504 h, EKS Auto Mode's 21-day maximum" (int $n.expireAfterHours) (int $n.terminationGracePeriodHours)) -}}
{{- end -}}
{{- if and $nodes $n.nodeClass.create -}}
{{- if not $n.nodeClass.role -}}
{{- fail "processRuns.nodes.nodeClass.role is required with processRuns.nodes.nodeClass.create: the IAM role name of the runs nodes (it needs an EKS access entry; the cluster repo knows it)" -}}
{{- end -}}
{{- range $k := list "subnetSelectorTerms" "securityGroupSelectorTerms" -}}
{{- if not (get $n.nodeClass $k) -}}
{{- fail (printf "processRuns.nodes.nodeClass.%s is required with processRuns.nodes.nodeClass.create (the cluster repo knows the runs nodes' subnets and security groups)" $k) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- $net := $pr.network -}}
{{- if not $net.dns -}}
{{- fail "processRuns.network.dns is required: the NetworkPolicy peers of the cluster's DNS. EKS Auto Mode has no kube-dns Service: use [{ipBlock: {cidr: <service CIDR .10>/32}}]" -}}
{{- end -}}
{{- range $p := $net.dns -}}
{{- if hasKey $p "ipBlock" -}}
{{- $c := include "stac-higher.runsCidr" $p.ipBlock.cidr | fromJson -}}
{{- if or (not $c.ok) $c.v6 (ne (int $c.bits) 32) (hasKey $p.ipBlock "except") -}}
{{- fail (printf "processRuns.network.dns: ipBlock %q must be one IPv4 address (/32): port 53 to a range is an exfiltration channel to any resolver in it (IPv6 is not supported for runs, docs/ISSUES.md I-191)" (toString $p.ipBlock.cidr)) -}}
{{- end -}}
{{- include "stac-higher.runsCheckCidr" (dict "key" "processRuns.network.dns" "cidr" $p.ipBlock.cidr "publicMin" 32 "privateMin" 32) -}}
{{- end -}}
{{- end -}}
{{- if and (not $v.aws.s3PrefixListCidrs) (not $net.objectStore) -}}
{{- fail "aws.s3PrefixListCidrs and processRuns.network.objectStore are both empty: runs need at least one object-store peer (Terraform's helm_values carries the S3 prefix list; an in-cluster store goes in processRuns.network.objectStore)" -}}
{{- end -}}
{{- /* The S3 managed prefix list is public ranges (/15 to /22 today): /12 or narrower, never private space. */ -}}
{{- range $cidr := $v.aws.s3PrefixListCidrs -}}
{{- include "stac-higher.runsCheckCidr" (dict "key" "aws.s3PrefixListCidrs" "cidr" $cidr "publicMin" 12 "privateMin" 0) -}}
{{- end -}}
{{- /* An explicit object-store ipBlock may be private (an interface endpoint, an in-VPC store), but /24 or narrower. */ -}}
{{- range $p := $net.objectStore -}}
{{- if hasKey $p "ipBlock" -}}
{{- include "stac-higher.runsCheckCidr" (dict "key" "processRuns.network.objectStore" "cidr" $p.ipBlock.cidr "publicMin" 12 "privateMin" 24) -}}
{{- end -}}
{{- end -}}
{{- /* A private destination a scan needs on 443 (ECR or S3 interface endpoints, an in-VPC mirror): /24 or narrower. */ -}}
{{- range $cidr := $net.scannerPrivateCidrs -}}
{{- include "stac-higher.runsCheckCidr" (dict "key" "processRuns.network.scannerPrivateCidrs" "cidr" $cidr "publicMin" 24 "privateMin" 24) -}}
{{- end -}}
{{- include "stac-higher.validateRunsProfiles" . -}}
{{- if ne $pr.admission "postgres" -}}
{{- include "stac-higher.runsCheckKueueAssignment" . -}}
{{- end -}}
{{- $fixed := list -}}
{{- range $f := include "stac-higher.runsScannerExcept" . | fromJsonArray -}}
{{- $p := include "stac-higher.runsCidr" $f | fromJson -}}
{{- $fixed = append $fixed (printf "%d/%d" (int64 $p.int) (int $p.bits)) -}}
{{- end -}}
{{- $seenExcept := dict -}}
{{- range $cidr := $net.scannerEgressExcept -}}
{{- $c := include "stac-higher.runsCidr" $cidr | fromJson -}}
{{- if or (not $c.ok) $c.v6 -}}
{{- fail (printf "processRuns.network.scannerEgressExcept: %q is not an IPv4 CIDR (a.b.c.d/n)" (toString $cidr)) -}}
{{- end -}}
{{- if lt (int $c.bits) 1 -}}
{{- fail (printf "processRuns.network.scannerEgressExcept: %q must be a strict subset of 0.0.0.0/0 (prefix /1 or longer)" (toString $cidr)) -}}
{{- end -}}
{{- $k := printf "%d/%d" (int64 $c.int) (int $c.bits) -}}
{{- if has $k $fixed -}}
{{- fail (printf "processRuns.network.scannerEgressExcept: %q is already one of the chart's fixed exceptions (%s)" (toString $cidr) (include "stac-higher.runsScannerExcept" $ | fromJsonArray | join ", ")) -}}
{{- end -}}
{{- if hasKey $seenExcept $k -}}
{{- fail (printf "processRuns.network.scannerEgressExcept: %q is listed twice" (toString $cidr)) -}}
{{- end -}}
{{- $_ := set $seenExcept $k true -}}
{{- end -}}
{{- end -}}

{{/* The hardware-profile document as supplied: config.hardwareProfiles, else the chart's eks-cpu set (a dict). */}}
{{- define "stac-higher.runsProfileSource" -}}
{{- if .Values.config.hardwareProfiles -}}
{{- .Values.config.hardwareProfiles | toJson -}}
{{- else -}}
{{- .Files.Get "files/hardware-profiles/eks-cpu.json" -}}
{{- end -}}
{{- end -}}

{{/*
The family of each profile (JSON object profile id -> family name): processRuns.profileFamilies, else
defaultFamily for a CPU profile (gpu_count null). Fails naming processRuns.profileFamilies for an unmapped GPU
profile, a mapping to a missing or disabled family, a GPU profile on a CPU family or the reverse, and a mapping
whose profile is not in the document.
*/}}
{{- define "stac-higher.runsProfileFamilies" -}}
{{- $pr := .Values.processRuns -}}
{{- include "stac-higher.runsCheckDefaultFamily" . -}}
{{- $fams := include "stac-higher.runsFamilies" . | fromJson -}}
{{- $doc := include "stac-higher.runsProfileSource" . | fromJson -}}
{{- $map := $pr.profileFamilies | default dict -}}
{{- $out := dict -}}
{{- range $p := $doc.profiles -}}
{{- $gpu := not (kindIs "invalid" $p.gpu_count) -}}
{{- $name := "" -}}
{{- if hasKey $map $p.id -}}
{{- $name = get $map $p.id -}}
{{- if not (hasKey $fams $name) -}}
{{- fail (printf "processRuns.profileFamilies.%s: %q is not an enabled entry of processRuns.families" $p.id $name) -}}
{{- end -}}
{{- else if $gpu -}}
{{- fail (printf "processRuns.profileFamilies: GPU profile %q (config.hardwareProfiles) needs a family with a gpuResource; map it in processRuns.profileFamilies" $p.id) -}}
{{- else -}}
{{- $name = $pr.defaultFamily -}}
{{- end -}}
{{- $isGpuFamily := not (empty (get $fams $name).gpuResource) -}}
{{- if and $gpu (not $isGpuFamily) -}}
{{- fail (printf "processRuns.profileFamilies.%s: GPU profile %q is mapped to %q, which has no gpuResource" $p.id $p.id $name) -}}
{{- end -}}
{{- if and (not $gpu) $isGpuFamily -}}
{{- fail (printf "processRuns.profileFamilies.%s: CPU profile %q (gpu_count null) is mapped to GPU family %q" $p.id $p.id $name) -}}
{{- end -}}
{{- $_ := set $out $p.id $name -}}
{{- end -}}
{{- range $id := keys $map | sortAlpha -}}
{{- if not (hasKey $out $id) -}}
{{- fail (printf "processRuns.profileFamilies.%s: no hardware profile %q in config.hardwareProfiles" $id $id) -}}
{{- end -}}
{{- end -}}
{{- toJson $out -}}
{{- end -}}

{{/*
K-10 (plan D1): how many runs of one profile the pipeline's claim admits at once in postgres admission mode. The
family's explicit capacity, else floor(min(quota.cpu / cpu.max, quota.memoryGi * 1024 / memory_mb.max, and for a
GPU profile quota.gpus / gpu_count.max)): that many runs of the profile at their maximum size fit the family's
quota. Each profile of a family gets its own count, so their sum can exceed the quota (the excess waits for a
node, bounded by the NodePool limits). A derivation of 0 fails, never a capacity of 0.
(dict "name" <family> "family" <normalised family> "profile" <profile>) -> an integer as text
*/}}
{{- define "stac-higher.runsProfileCapacity" -}}
{{- $f := .family -}}
{{- $p := .profile -}}
{{- $key := printf "processRuns.families.%s" .name -}}
{{- if hasKey $f "capacity" -}}
{{- int $f.capacity -}}
{{- else -}}
{{- if not (and (hasKey $f "quota") (hasKey $f.quota "cpu") (hasKey $f.quota "memoryGi")) -}}
{{- fail (printf "%s.quota is required: {cpu, memoryGi, gpus} (integers), the family's quota" $key) -}}
{{- end -}}
{{- $q := $f.quota -}}
{{- $ratios := list (divf (float64 $q.cpu) (float64 $p.cpu.max)) (divf (mulf (float64 $q.memoryGi) 1024) (float64 $p.memory_mb.max)) -}}
{{- $what := printf "quota.cpu %v / cpu.max %v, quota.memoryGi %v Gi / memory_mb.max %v MiB" $q.cpu $p.cpu.max $q.memoryGi $p.memory_mb.max -}}
{{- if not (kindIs "invalid" $p.gpu_count) -}}
{{- $ratios = append $ratios (divf (float64 $q.gpus) (float64 $p.gpu_count.max)) -}}
{{- $what = printf "%s, quota.gpus %v / gpu_count.max %v" $what $q.gpus $p.gpu_count.max -}}
{{- end -}}
{{- $n := index $ratios 0 -}}
{{- range $r := $ratios -}}
{{- $n = minf $n $r -}}
{{- end -}}
{{- $c := int (floor $n) -}}
{{- if lt $c 1 -}}
{{- fail (printf "%s.capacity: profile %q derives 0 runs from the family's quota (%s): not one run of it at its maximum size fits; raise %s.quota" $key $p.id $what $key) -}}
{{- end -}}
{{- $c -}}
{{- end -}}
{{- end -}}

{{/*
The profile document with every profile's backend.kubernetes derived from its family (JSON). A document that
already carries backend.kubernetes must equal the derived block (compared as JSON), so nothing is overwritten
silently; other backend keys are kept. In postgres admission mode the block also carries capacity (K-10, D1).
*/}}
{{- define "stac-higher.runsProfileDoc" -}}
{{- $doc := include "stac-higher.runsProfileSource" . | fromJson -}}
{{- $fams := include "stac-higher.runsFamilies" . | fromJson -}}
{{- $of := include "stac-higher.runsProfileFamilies" . | fromJson -}}
{{- $profiles := list -}}
{{- range $p := $doc.profiles -}}
{{- $name := get $of $p.id -}}
{{- $block := include "stac-higher.runsBackendBlock" (dict "root" $ "name" $name "family" (get $fams $name)) | fromJson -}}
{{- if eq $.Values.processRuns.admission "postgres" -}}
{{- $_ := set $block "capacity" (include "stac-higher.runsProfileCapacity" (dict "name" $name "family" (get $fams $name) "profile" $p) | atoi) -}}
{{- end -}}
{{- $backend := $p.backend | default dict -}}
{{- if and (hasKey $backend "kubernetes") (ne (toJson $backend.kubernetes) (toJson $block)) -}}
{{- fail (printf "config.hardwareProfiles: profile %q has backend.kubernetes %s, but processRuns.families.%s derives %s; remove the block (the chart derives it) or make them equal" $p.id (toJson $backend.kubernetes) $name (toJson $block)) -}}
{{- end -}}
{{- $_ := set $backend "kubernetes" $block -}}
{{- $_ := set $p "backend" $backend -}}
{{- $profiles = append $profiles $p -}}
{{- end -}}
{{- $_ := set $doc "profiles" $profiles -}}
{{- toJson $doc -}}
{{- end -}}

{{/*
K-10 review: the hard limits of the runs namespace's ResourceQuota in postgres admission mode, a backstop equal to
the most the pipeline admits at once (docs/ISSUES.md I-184, I-197), never a second, tighter scheduler. Every
profile of the rendered document (each is mapped to an enabled family) contributes its capacity times its maxima;
image scans add IMAGE_SCAN_CONCURRENCY (pipeline.env's, else the pipeline's default 1) times 1 CPU and the image
policy's scan_limits.memory_mb; exempt extractors add processRuns.extractMaxRunning times the "standard" profile's
cpu.max and memory_mb.max (extractor runs sit outside its capacity, K-4).
  requests/limits.cpu, requests/limits.memory: those sums (cpu in whole CPUs or millicores, memory in Mi)
  requests.<gpuResource>: per GPU resource, its GPU profiles' capacity times gpu_count.max
  pods: every profile's capacity, plus extractMaxRunning, plus the scan concurrency
The family quota is not read here: it is what a capacity is derived from and the NodePool limits.
(root) -> JSON object of quantity strings
*/}}
{{- define "stac-higher.runsQuotaHard" -}}
{{- $v := .Values -}}
{{- $fams := include "stac-higher.runsFamilies" . | fromJson -}}
{{- $of := include "stac-higher.runsProfileFamilies" . | fromJson -}}
{{- $penv := $v.pipeline.env | default dict -}}
{{- /* services/pipeline/src/pipeline/config.py DEFAULT_IMAGE_SCAN_CONCURRENCY (postgres-admission.test.ts pins it). */ -}}
{{- $scans := 1 -}}
{{- if hasKey $penv "IMAGE_SCAN_CONCURRENCY" -}}
{{- $scans = int (toString (get $penv "IMAGE_SCAN_CONCURRENCY")) -}}
{{- end -}}
{{- if lt $scans 1 -}}
{{- fail (printf "pipeline.env.IMAGE_SCAN_CONCURRENCY must be a whole number >= 1 (the runs namespace's ResourceQuota holds that many image scans), got %q" (toString (get $penv "IMAGE_SCAN_CONCURRENCY"))) -}}
{{- end -}}
{{- $policy := include "stac-higher.imagePolicyJson" . | fromJson -}}
{{- $scanMb := ($policy.scan_limits | default dict).memory_mb | default 0 -}}
{{- $doc := include "stac-higher.runsProfileDoc" . | fromJson -}}
{{- $std := dict -}}
{{- range $p := $doc.profiles -}}
{{- if eq $p.id "standard" -}}
{{- $std = $p -}}
{{- end -}}
{{- end -}}
{{- if not $std -}}
{{- fail "config.hardwareProfiles has no profile \"standard\": the pipeline's default profile, which extractor runs use (the runs namespace's ResourceQuota holds processRuns.extractMaxRunning of them)" -}}
{{- end -}}
{{- $extract := int $v.processRuns.extractMaxRunning -}}
{{- $milli := 0 -}}
{{- $mi := 0 -}}
{{- $pods := 0 -}}
{{- $gpus := dict -}}
{{- range $p := $doc.profiles -}}
{{- $cap := int $p.backend.kubernetes.capacity -}}
{{- $milli = add $milli (mul $cap (int (round (mulf (float64 $p.cpu.max) 1000) 0))) -}}
{{- $mi = add $mi (mul $cap (int (round (float64 $p.memory_mb.max) 0))) -}}
{{- $pods = add $pods $cap -}}
{{- if not (kindIs "invalid" $p.gpu_count) -}}
{{- $res := (get $fams (get $of $p.id)).gpuResource -}}
{{- $_ := set $gpus $res (add (get $gpus $res | default 0) (mul $cap (int (round (float64 $p.gpu_count.max) 0)))) -}}
{{- end -}}
{{- end -}}
{{- $milli = add $milli (mul $scans 1000) (mul $extract (int (round (mulf (float64 $std.cpu.max) 1000) 0))) -}}
{{- $mi = add $mi (mul $scans (int (round (float64 $scanMb) 0))) (mul $extract (int (round (float64 $std.memory_mb.max) 0))) -}}
{{- $pods = add $pods $scans $extract -}}
{{- $cpu := ternary (printf "%d" (div $milli 1000)) (printf "%dm" $milli) (eq (mod $milli 1000) 0) -}}
{{- $mem := printf "%dMi" $mi -}}
{{- $hard := dict "requests.cpu" $cpu "limits.cpu" $cpu "requests.memory" $mem "limits.memory" $mem "pods" (printf "%d" $pods) -}}
{{- range $res := keys $gpus | sortAlpha -}}
{{- $_ := set $hard (printf "requests.%s" $res) (printf "%d" (int (get $gpus $res))) -}}
{{- end -}}
{{- $hard | toJson -}}
{{- end -}}

{{/*
R8-R5 / K6-R11: every profile's maxima fit its family's quota (a run whose maximum exceeds the quota pends
forever), and an image scan (1 CPU, the image policy's scan_limits.memory_mb) fits the default family.
K-10 review: in postgres admission mode the quota is Kueue's no longer; it is what a derived capacity comes from
(runsProfileCapacity fails first when a maximum does not fit it) and the NodePool limits. So for a family with an
explicit capacity, whose nodes the chart does not render (processRuns.clusterObjects and processRuns.nodes.enabled
not both true), these checks would guard nothing but the explicit capacity and are skipped: that capacity is the
operator's statement of what their node pool holds.
*/}}
{{- define "stac-higher.validateRunsProfiles" -}}
{{- $fams := include "stac-higher.runsFamilies" . | fromJson -}}
{{- $of := include "stac-higher.runsProfileFamilies" . | fromJson -}}
{{- $doc := include "stac-higher.runsProfileSource" . | fromJson -}}
{{- $pg := eq .Values.processRuns.admission "postgres" -}}
{{- $nodes := and .Values.processRuns.clusterObjects .Values.processRuns.nodes.enabled -}}
{{- range $p := $doc.profiles -}}
{{- $name := get $of $p.id -}}
{{- $q := (get $fams $name).quota -}}
{{- $key := printf "processRuns.families.%s.quota" $name -}}
{{- if $pg -}}
{{- $_ := include "stac-higher.runsProfileCapacity" (dict "name" $name "family" (get $fams $name) "profile" $p) -}}
{{- end -}}
{{- if or (not $pg) $nodes (not (hasKey (get $fams $name) "capacity")) -}}
{{- if gt (float64 $p.cpu.max) (float64 $q.cpu) -}}
{{- fail (printf "%s.cpu (%d) is below profile %q's cpu.max (%v): its largest run could never be admitted" $key (int $q.cpu) $p.id $p.cpu.max) -}}
{{- end -}}
{{- if gt (float64 $p.memory_mb.max) (float64 (mul (int $q.memoryGi) 1024)) -}}
{{- fail (printf "%s.memoryGi (%d Gi) is below profile %q's memory_mb.max (%v MiB): its largest run could never be admitted" $key (int $q.memoryGi) $p.id $p.memory_mb.max) -}}
{{- end -}}
{{- if and (not (kindIs "invalid" $p.gpu_count)) (gt (float64 $p.gpu_count.max) (float64 $q.gpus)) -}}
{{- fail (printf "%s.gpus (%d) is below profile %q's gpu_count.max (%v): its largest run could never be admitted" $key (int $q.gpus) $p.id $p.gpu_count.max) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- $def := .Values.processRuns.defaultFamily -}}
{{- $policy := include "stac-higher.imagePolicyJson" . | fromJson -}}
{{- $scanMb := (($policy.scan_limits | default dict).memory_mb | default 0) -}}
{{- if and (or (not $pg) $nodes (not (hasKey (get $fams $def) "capacity"))) (gt (float64 $scanMb) (float64 (mul (int (get $fams $def).quota.memoryGi) 1024))) -}}
{{- fail (printf "processRuns.families.%s.quota.memoryGi (%d Gi) is below config.imagePolicy scan_limits.memory_mb (%v MiB): image scans run on the default family and could never be admitted" $def (int (get $fams $def).quota.memoryGi) $scanMb) -}}
{{- end -}}
{{- end -}}

{{/*
One of K-6's infra/kueue/common files, or (dir "kubernetes/postgres-admission") K-10's postgres-mode admission
policy, from the chart's byte-identical copy under files/<dir>/ (addendum A-R2; kueue.test.ts and
postgres-admission.test.ts pin the bytes and the rendered objects), never retyped: the CEL text never passes
through the template parser. Each document gets the chart's labels and its parameters: the runs namespace
(LocalQueue metadata.namespace, every binding's namespaceSelector) and the pipeline identity (the one literal in
the pod-update policy's match condition, replaced exactly once or the render fails). R-12: each policy's and
binding's name, and a binding's policyName, take the release's prefix (stac-higher.runsPrefixed), a
WorkloadPriorityClass's name and the LocalQueue's clusterQueue the release's Kueue names (stac-higher.runsClusterName),
set on the parsed document; the [priority-class] rule's list and message are substituted in the text, each exactly
as often as expected or the render fails.
(dict "root" $ "file" <name> ["dir" <dir under files/ and infra/, default kueue/common>])
*/}}
{{- define "stac-higher.runsCommonFile" -}}
{{- $r := .root -}}
{{- $v := $r.Values -}}
{{- $dir := .dir | default "kueue/common" -}}
{{- $path := printf "files/%s/%s" $dir .file -}}
{{- $text := $r.Files.Get $path -}}
{{- if not $text -}}
{{- fail (printf "%s is missing from the chart (a copy of infra/%s/%s)" $path $dir .file) -}}
{{- end -}}
{{- $literal := "system:serviceaccount:stac-higher:stac-higher-pipeline" -}}
{{- if eq .file "admission-policy.yaml" -}}
{{- $n := sub (len (splitList $literal $text)) 1 -}}
{{- if ne (int $n) 1 -}}
{{- fail (printf "%s: the pipeline identity %q occurs %d times, expected once (the policy changed; update templates/_runs.tpl)" $path $literal (int $n)) -}}
{{- end -}}
{{- $text = replace $literal (printf "system:serviceaccount:%s:%s" $v.identity.namespace $v.identity.serviceAccounts.pipeline) $text -}}
{{- /* R-12 (plan D5): the [priority-class] rule's list and message name the release's classes: once each in the
kueue policy, never in the postgres variant (which has no such rule). */ -}}
{{- $classes := include "stac-higher.runsPriorityClasses" $r | fromJson -}}
{{- $want := ternary 0 1 (eq $dir "kubernetes/postgres-admission") -}}
{{- range $pair := list (list "['interactive', 'triggered']" (printf "['%s', '%s']" $classes.interactive $classes.triggered)) (list "'interactive' or 'triggered'" (printf "'%s' or '%s'" $classes.interactive $classes.triggered)) -}}
{{- $n := sub (len (splitList (index $pair 0) $text)) 1 -}}
{{- if ne (int $n) (int $want) -}}
{{- fail (printf "%s: the priority-class literal %q occurs %d times, expected %d (the policy changed; update templates/_runs.tpl)" $path (index $pair 0) (int $n) (int $want)) -}}
{{- end -}}
{{- $text = replace (index $pair 0) (index $pair 1) $text -}}
{{- end -}}
{{- end -}}
{{- $labels := include "stac-higher.labels" (dict "root" $r "component" "process-runs") | fromYaml -}}
{{- range $raw := regexSplit "(?m)^---[ \\t]*$" $text -1 -}}
{{- $doc := fromYaml $raw -}}
{{- if hasKey $doc "Error" -}}
{{- fail (printf "%s: %s" $path $doc.Error) -}}
{{- end -}}
{{- if $doc }}
---
{{- $_ := set $doc.metadata "labels" (merge (deepCopy ($doc.metadata.labels | default dict)) $labels) -}}
{{- if eq $doc.kind "LocalQueue" -}}
{{- $_ := set $doc.metadata "namespace" (include "stac-higher.runsNamespace" $r) -}}
{{- $_ := set $doc.spec "clusterQueue" (include "stac-higher.runsClusterName" (dict "root" $r "name" $doc.spec.clusterQueue)) -}}
{{- end -}}
{{- if eq $doc.kind "WorkloadPriorityClass" -}}
{{- $_ := set $doc.metadata "name" (include "stac-higher.runsClusterName" (dict "root" $r "name" $doc.metadata.name)) -}}
{{- end -}}
{{- if has $doc.kind (list "ValidatingAdmissionPolicy" "ValidatingAdmissionPolicyBinding") -}}
{{- $_ := set $doc.metadata "name" (include "stac-higher.runsPrefixed" (dict "root" $r "name" $doc.metadata.name)) -}}
{{- end -}}
{{- if eq $doc.kind "ValidatingAdmissionPolicyBinding" -}}
{{- $_ := set $doc.spec "policyName" (include "stac-higher.runsPrefixed" (dict "root" $r "name" $doc.spec.policyName)) -}}
{{- $_ := set $doc.spec.matchResources.namespaceSelector "matchLabels" (dict "kubernetes.io/metadata.name" (include "stac-higher.runsNamespace" $r)) -}}
{{- end }}
{{ toYaml $doc }}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
One family's placement as the placement policy reads a pod (addendum A-R3): its block's nodeSelector, tolerations
spelt in full with absent fields as the API reads them (operator Equal, value and effect ""), runtimeClassName ""
for none. (dict "root" $ "name" <family> "family" <normalised family>) -> JSON object
*/}}
{{- define "stac-higher.runsPlacementOf" -}}
{{- $b := include "stac-higher.runsBackendBlock" . | fromJson -}}
{{- $tols := list -}}
{{- range $t := $b.tolerations -}}
{{- $tols = append $tols (dict "key" ($t.key | default "") "operator" ($t.operator | default "Equal") "value" ($t.value | default "") "effect" ($t.effect | default "")) -}}
{{- end -}}
{{- dict "nodeSelector" $b.node_selector "tolerations" $tols "runtimeClassName" ($b.runtime_class | default "") | toJson -}}
{{- end -}}

{{/*
The placements a process run's pod template may carry (addendum A-R3): exactly one enabled family's derived
nodeSelector + tolerations + runtimeClassName. Tolerations spelt in full, absent fields as the API reads them
(operator Equal, value and effect ""). A list of objects, deduplicated, the default family first (JSON array).
In kueue admission mode an image scan may also carry no placement at all (stac-higher.runsPlacementCel).
*/}}
{{- define "stac-higher.runsPlacements" -}}
{{- $fams := include "stac-higher.runsFamilies" . | fromJson -}}
{{- $out := list -}}
{{- $seen := dict -}}
{{- range $name := include "stac-higher.runsFamiliesOrdered" . | fromJsonArray -}}
{{- $e := include "stac-higher.runsPlacementOf" (dict "root" $ "name" $name "family" (get $fams $name)) | fromJson -}}
{{- if not (hasKey $seen (toJson $e)) -}}
{{- $_ := set $seen (toJson $e) true -}}
{{- $out = append $out $e -}}
{{- end -}}
{{- end -}}
{{- toJson $out -}}
{{- end -}}

{{/*
The same list as a CEL literal. Kubernetes' CEL environment enables HomogeneousAggregateLiterals (and validates
them when the policy is created), so a map literal's values must share one type: each value is wrapped in
dyn(...), making every entry map(string, dyn). Plain toJson would mix a map, a list and a string and the API
server would refuse the policy. JSON is valid CEL literal syntax inside dyn().
*/}}
{{- define "stac-higher.runsPlacementsCel" -}}
{{- $entries := list -}}
{{- range $e := include "stac-higher.runsPlacements" . | fromJsonArray -}}
{{- $entries = append $entries (printf "{\"nodeSelector\": dyn(%s), \"runtimeClassName\": dyn(%s), \"tolerations\": dyn(%s)}" (toJson $e.nodeSelector) (toJson $e.runtimeClassName) (toJson $e.tolerations)) -}}
{{- end -}}
{{- printf "[%s]" (join ", " $entries) -}}
{{- end -}}

{{/* Whether the Job's pod template says it is an image scan (the jobs policy ties that to a stac-scan- name). */}}
{{- define "stac-higher.runsIsScanCel" -}}
has(object.spec.template.metadata) && has(object.spec.template.metadata.labels) &&
'stac-higher.run-kind' in object.spec.template.metadata.labels &&
object.spec.template.metadata.labels['stac-higher.run-kind'] == 'image_scan'
{{- end -}}

{{/*
The placement rule's CEL (one validation): any run Job may carry exactly one family's placement; in kueue
admission mode an image scan may also carry none (Kueue's flavor injects it). In postgres mode (K-10, plan D5)
the scan carries the default family's placement itself (PROCESS_K8S_SCAN_PLACEMENT), so that branch is absent.
`a` is one allowed placement; `t`/`e` a pod / allowed toleration.
*/}}
{{- define "stac-higher.runsPlacementCel" -}}
{{- if ne .Values.processRuns.admission "postgres" -}}
(variables.isScan &&
  (!has(variables.pod.nodeSelector) || size(variables.pod.nodeSelector) == 0) &&
  (!has(variables.pod.tolerations) || size(variables.pod.tolerations) == 0) &&
  (!has(variables.pod.runtimeClassName) || variables.pod.runtimeClassName == '')) ||
{{ end -}}
variables.allowed.exists(a,
  (has(variables.pod.nodeSelector) ? size(variables.pod.nodeSelector) : 0) == size(a.nodeSelector) &&
  a.nodeSelector.all(k, has(variables.pod.nodeSelector) && k in variables.pod.nodeSelector &&
    variables.pod.nodeSelector[k] == a.nodeSelector[k]) &&
  (has(variables.pod.tolerations) ? size(variables.pod.tolerations) : 0) == size(a.tolerations) &&
  (!has(variables.pod.tolerations) || variables.pod.tolerations.all(t, a.tolerations.exists(e,
    (has(t.key) ? t.key : '') == e.key && (has(t.operator) ? t.operator : 'Equal') == e.operator &&
    (has(t.value) ? t.value : '') == e.value && (has(t.effect) ? t.effect : '') == e.effect &&
    !has(t.tolerationSeconds)))) &&
  a.tolerations.all(e, has(variables.pod.tolerations) && variables.pod.tolerations.exists(t,
    (has(t.key) ? t.key : '') == e.key && (has(t.operator) ? t.operator : 'Equal') == e.operator &&
    (has(t.value) ? t.value : '') == e.value && (has(t.effect) ? t.effect : '') == e.effect &&
    !has(t.tolerationSeconds))) &&
  (has(variables.pod.runtimeClassName) ? variables.pod.runtimeClassName : '') == a.runtimeClassName)
{{- end -}}
