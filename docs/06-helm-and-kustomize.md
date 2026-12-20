# 06 - Packaging and Environments: Kustomize and Helm

> Goal: manage the *same* application across dev and prod without copy-pasting YAML,
> understand when to use Kustomize vs Helm (this repo uses both), and how they fit
> into CI/CD and GitOps.

## 1. The problem

Raw manifests are explicit but repetitive. Dev wants 1 replica, debug logs, a local
hostname and a 2Gi RWO volume; prod wants 3+ replicas, zone spreading, TLS, RWX
storage, spot tolerations and a registry image. Copying the folder per environment
drifts within weeks. Two mainstream answers:

| | Kustomize | Helm |
|---|---|---|
| Model | overlays + patches on plain YAML | Go templates + values |
| Built into kubectl | yes (`-k`) | no (separate CLI) |
| Packaging/versioning | no | charts with versions, repos (OCI) |
| Release tracking | no (stateless) | yes (release history, rollback) |
| Best for | your own apps, env variants | distributing apps, 3rd-party installs |

## 2. Kustomize

Kustomize is template-free: every file is valid Kubernetes YAML; overlays declare
*changes*.

```
k8s/
  base/                         common to all envs
    kustomization.yaml          lists resources, common labels, namespace
    api-deployment.yaml ...
  overlays/
    dev/
      kustomization.yaml        resources: [../../base, seed-job.yaml]
      patches/*.yaml            replicas: 1, LOG_LEVEL: DEBUG, host, quota...
    prod/
      kustomization.yaml        resources: [../../base, ../../observability]
      patches/*.yaml            replicas: 3, zone spread, RWX PVC, TLS, spot...
  observability/                ServiceMonitor + PrometheusRule (prod only)
  spark/                        SparkApplication + RBAC
```

Render and apply:

```bash
kubectl kustomize k8s/overlays/prod      # print the final YAML
kubectl apply -k k8s/overlays/dev        # render + apply
kubectl diff -k k8s/overlays/dev         # what would change on the cluster
```

### Features used in this repo

- **`namespace:`** - sets the namespace on every object (`shipdata-dev`,
  `shipdata-prod`), and also renames our `Namespace` object. It does *not* reliably
  rewrite `RoleBinding` subjects (that depends on its `setRoleBindingSubjects` mode),
  so each overlay patches the subject explicitly (`patches/rbac-subject.yaml`) - a
  binding to a ServiceAccount in the wrong namespace silently grants nothing.
- **`labels:` with `includeSelectors: false`** - adds `app.kubernetes.io/part-of`,
  `environment` etc. to metadata but *not* to selectors. The older `commonLabels`
  also changes selectors, which are immutable on Deployments: adding a label later
  would force you to delete and recreate the Deployment.
- **`images:`** - rewrites image names/tags without touching manifests. CI typically
  runs `kustomize edit set image shipdata-api=ghcr.io/org/shipdata-api:<git-sha>`.
- **Strategic merge patches** (`patches: - path: ...`) - a partial object matched by
  kind + name; fields you list are merged. Lists of containers merge by `name`, so
  `prod/patches/api-deployment.yaml` only lists `name: api` plus the new resources.
  Setting a field to `null` deletes it (`dev/patches/pdb.yaml` removes `minAvailable`).
- **Resources from other directories** - prod includes `../../observability` (a
  directory with its own `kustomization.yaml`; plain files outside the root are blocked
  by the load restrictor).

### Other features worth knowing

- **JSON 6902 patches** for precise list edits:
  `- op: replace, path: /spec/rules/0/host, value: ...`.
- **`configMapGenerator` / `secretGenerator`** - generate ConfigMaps with a content
  hash suffix so config changes roll pods automatically.
- **`components`** - reusable optional feature bundles (e.g. "enable-tls") that
  several overlays can include.
- **`replicas:`** transformer, **`helmCharts:`** (inflate a Helm chart inside
  Kustomize).

Strategic merge limits: lists without a merge key (Ingress `rules`, `tls`) are
*replaced* wholesale - that's why our Ingress patches restate the full rule.

## 3. Helm

Helm packages manifests as a **chart**: templates + default values + metadata.

```
charts/data-api/
  Chart.yaml            name, chart version (0.1.0), appVersion (image tag)
  values.yaml           defaults: replicaCount, image, resources, probes, ingress...
  values-prod.yaml      overrides merged on top
  templates/
    _helpers.tpl        named templates: fullname, labels, selectorLabels
    deployment.yaml     {{ .Values.resources | toYaml }} ...
    service.yaml, ingress.yaml, hpa.yaml, pdb.yaml, configmap.yaml,
    secret.yaml, serviceaccount.yaml, servicemonitor.yaml
    NOTES.txt           printed after install
    tests/test-connection.yaml   `helm test`
```

Core commands:

```bash
helm lint charts/data-api
helm template data-api charts/data-api -f charts/data-api/values-prod.yaml
helm upgrade --install data-api charts/data-api -n shipdata-helm --create-namespace \
  -f charts/data-api/values-prod.yaml --set image.tag=3f2c1ab
helm history data-api -n shipdata-helm
helm rollback data-api 3 -n shipdata-helm
helm test data-api -n shipdata-helm
```

### How rendering works

Values precedence (lowest to highest): chart `values.yaml` < `-f file` (in order) <
`--set`. Templates use Go `text/template` plus Sprig functions:

```yaml
{{- if .Values.autoscaling.enabled }}            # conditional objects
replicas: {{ .Values.replicaCount }}             # scalar values
{{- toYaml .Values.resources | nindent 12 }}     # whole YAML blocks, re-indented
{{ include "data-api.labels" . | nindent 4 }}    # reuse named templates
```

Helm stores each **release** revision as a Secret in the namespace; that's what
enables `helm rollback` and `helm history`. Hooks (`pre-install`, `post-upgrade`,
`test`) run Jobs at lifecycle points - e.g. DB migrations before an upgrade.

### Patterns in our chart

- `replicas` is omitted when the HPA is enabled, so `helm upgrade` doesn't reset the
  autoscaled count.
- `checksum/config` annotation: hash of the rendered ConfigMap; a config change changes
  the pod template and triggers a rolling update.
- `apiKey.existingSecret`: in prod, point to a Secret created by External Secrets
  instead of putting the value in values files.
- Selector labels (`name`, `instance`) are separate from common labels (which include
  the changing `version` and chart version) - selectors must never change.
- `serviceMonitor.enabled` guards CRD-dependent objects.

Our test suite cannot run `helm template` (no Helm binary in the test environment), so
`tests/test_manifests.py` checks that every `.Values.x.y` referenced in a template
exists in `values.yaml`, and that `values-prod.yaml` only overrides known keys - typos
in values are a common silent bug (a misspelled key is simply ignored). CI runs
`helm lint` and `helm template | kubeconform` for real.

## 4. Kustomize vs Helm - how to choose

- **Your own services, a few environments, GitOps**: Kustomize. Plain YAML, easy
  reviews, `kubectl diff`, nothing to learn beyond patching.
- **Distributing software to others / many configurable knobs**: Helm. Versioned,
  parameterised, has a dependency system and repositories (OCI registries).
- **Third-party software** (ingress controller, Prometheus, Spark Operator, Strimzi,
  Airflow): install their official Helm charts.
- **Mixed**: many teams use Helm for third-party, Kustomize for their own apps, or
  Kustomize to patch a rendered Helm chart (`helmCharts:`) for last-mile changes.

Helm downsides: templates are hard to read and review ("YAML with string templating"),
whitespace bugs, and logic creeping into charts. Kustomize downsides: no packaging or
release history, awkward for large parameter matrices.

## 5. Delivering changes: CI/CD and GitOps

```
 developer PR --> CI: lint, tests, validate_manifests, kustomize build | kubeconform,
                      helm lint/template, docker build, scan
   merge --> CI: build+push image ghcr.io/...:<git-sha>
             --> commit new tag into k8s/overlays/prod (kustomize edit set image)
                   |
                   v
   Argo CD / Flux (in cluster) watches git --> renders overlay --> applies --> syncs
                   (drift detection, self-heal, rollback = git revert)
```

- **Push-based** CD (`kubectl apply` from CI) needs cluster credentials in CI.
- **Pull-based GitOps** (Argo CD, Flux) runs inside the cluster and pulls from git:
  no cluster credentials leave the cluster, git is the audit log, drift is corrected.
- Render-time validation (kubeconform with `-strict`, policy checks like our
  `scripts/validate_manifests.py`, or Conftest/Kyverno CLI) catches errors before they
  reach a cluster. Admission policies (Kyverno/Gatekeeper) enforce the same rules at the
  API server for anything that bypasses CI.

See `.github/workflows/ci.yml` for the CI half of this picture (doc 10).

## 6. Pitfalls

- `commonLabels` changing selectors -> "field is immutable" errors on apply.
- Using `latest` image tags with GitOps: git doesn't change, so nothing redeploys.
- Secrets in `values.yaml` committed to git.
- Helm `--set` drift: the deployed config exists only in someone's shell history. Keep
  values in files under version control.
- Over-templating: a chart where every field is a value is harder to use than YAML.
- Forgetting to bump `version` in `Chart.yaml` when templates change.

## Check yourself

1. Why does our base use `labels` with `includeSelectors: false` instead of
   `commonLabels`?
2. How does the dev overlay remove `minAvailable` from the PDB?
3. How do pods pick up a ConfigMap change in the Helm chart?
4. When would you choose Helm over Kustomize for your own service?
5. What does Argo CD do that `kubectl apply` in CI does not?
6. Why does our Ingress patch restate the whole `rules` list?

**Answers**

1. Selectors are immutable; adding labels to them would break future applies (and
   could make a Deployment adopt the wrong pods).
2. A strategic merge patch setting `minAvailable: null` (deletes the field) and adding
   `maxUnavailable: 1`.
3. The `checksum/config` annotation changes when the rendered ConfigMap changes,
   which changes the pod template and triggers a rolling update.
4. When it is installed by other teams/customers with many options, needs versioned
   releases with rollback history, or hooks for lifecycle tasks.
5. Continuously reconciles the cluster to git (drift detection and self-heal), keeps
   credentials inside the cluster, and provides history/rollback via git.
6. `rules` has no merge key in strategic merge, so a patch replaces the entire list.
