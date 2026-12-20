# 10 - Local Development, CI and Delivery

> Goal: run the whole platform on a laptop with kind, understand every Makefile target
> and the demo script, and know what the CI pipeline validates and why - including the
> code that ties it all together (`src/shipdata`).

## 1. Three ways to run this repo

```
 Level 1: plain Python       make data && make etl && make api        (seconds)
 Level 2: Docker Compose     make up                                  (a minute)
 Level 3: Kubernetes (kind)  make demo                                (a few minutes)
```

Each level adds realism. Level 1 is for code changes and tests, level 2 checks the
images, level 3 checks manifests, probes, RBAC, network policy wiring and Jobs.

## 2. The application code in five minutes

```
src/shipdata/
  config.py          env-var settings; run-date resolution (explicit > backfill index
                     > yesterday); ConfigError -> exit 2
  datagen.py         deterministic generator; injects dirty rows and duplicates
  logging_utils.py   JSON logs to stdout
  etl/extract.py     read one dt= partition as strings; missing -> InputMissingError
  etl/transform.py   validation rules with reject reasons, dedup (latest updated_at
                     wins), enrichment (transit_hours, on_time), hub KPIs
  etl/load.py        DuckDB: DELETE+INSERT the partition in one transaction on a temp
                     copy, CHECKPOINT, atomic os.replace; optional Parquet export
  etl/job.py         entrypoint; data-quality gate (reject ratio); exit-code contract
  api/main.py        FastAPI factory: /healthz, /readyz, /metrics, /v1/... ; API key
  api/repository.py  read-only DuckDB connection per request
  api/metrics.py     Prometheus text format (counter + histogram)
```

Design choices worth defending in an interview:

- **Rejects, not crashes**: every invalid row is kept with the first failing rule
  (`missing_shipment_id`, `delivered_before_pickup`, ...). The run fails only if the
  reject *ratio* exceeds `SHIPDATA_MAX_REJECT_RATIO` - a data-quality gate.
- **Exit codes as an API** for the platform (doc 03, `podFailurePolicy`).
- **Idempotent, atomic publish** so retries and concurrent readers are safe.
- **App factory** (`uvicorn --factory`) so tests build apps with injected settings.

## 3. Level 1 - plain Python

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
make data          # data/raw/dt=2026-11-25 ... dt=2026-12-01
make etl           # 7 runs -> data/warehouse/shipdata.duckdb + data/exports/
make api           # http://localhost:8080/docs  (auth off unless SHIPDATA_API_KEY set)
make test          # pytest: ETL, API, manifest policy, kustomize/helm wiring
make lint          # ruff
make validate      # scripts/validate_manifests.py k8s
```

## 4. Level 2 - Docker Compose

`docker-compose.yml` runs `init-volume` (chown the named volume to UID 10001) ->
`seed` -> `etl` -> `api`, using `depends_on: condition: service_completed_successfully`
to sequence one-shot containers - the Compose equivalent of "Job completes, then the
API becomes ready".

```bash
make up
curl -s -H 'X-API-Key: changeme' localhost:8080/v1/hubs/ATL/metrics | head
make down
```

## 5. Level 3 - kind

**kind** (Kubernetes IN Docker) runs each node as a Docker container. Our
`k8s/kind-config.yaml` creates a control-plane node (labelled `ingress-ready=true`,
with host ports 80/443 mapped so the ingress controller is reachable on localhost) and
one worker.

```bash
make kind-up        # kind create cluster --config k8s/kind-config.yaml
make ingress        # ingress-nginx (kind manifest) + metrics-server (for HPA, top)
make images         # docker build etl, api, spark
make kind-load      # kind load docker-image ... (no registry needed)
make deploy-dev     # kubectl apply -k k8s/overlays/dev
make status         # get all,pvc,cronjob,ingress,hpa,pdb,networkpolicy
make kind-down
```

Or everything at once: `make demo` (`scripts/demo.sh`). The script:

1. creates the cluster if missing and installs ingress-nginx + metrics-server,
2. builds both images and loads them into the nodes,
3. applies the dev overlay,
4. waits for the **seed Job** to generate 7 days of raw files into the PVC,
5. shows the API pods **Running but not Ready** (no warehouse yet - readiness at work),
6. triggers the nightly CronJob immediately with
   `kubectl create job --from=cronjob/shipments-etl` and waits for completion,
7. waits for the API rollout, then calls it through the Ingress at
   `http://data-api.localtest.me` (`*.localtest.me` resolves to 127.0.0.1), including
   an unauthenticated request that must return 401.

Expected tail of the output:

```
==> Calling the API through the Ingress (http://data-api.localtest.me)
{"status":"ok"}
["ATL","CHI","DAL","DEN","LAX","MIA","NYC","SEA"]
{"run_id":"...","run_date":"<yesterday>","rows_in":2035,"rows_loaded":1950,...}
Unauthenticated request (expect 401):
401
```

Things to try afterwards (good practice for the troubleshooting doc):

```bash
kubectl -n shipdata-dev set image deploy/data-api api=shipdata-api:nope
#   -> ErrImagePull/ImagePullBackOff, rollout stalls, old pods keep serving
kubectl -n shipdata-dev rollout undo deploy/data-api
kubectl -n shipdata-dev create -f k8s/jobs/etl-backfill-job.yaml
#   -> Indexed Job, pods shipments-backfill-xxxxx-0..6, one day each
kubectl -n shipdata-dev patch configmap shipdata-config \
  -p '{"data":{"SHIPDATA_MAX_REJECT_RATIO":"0.001"}}'
kubectl -n shipdata-dev create job dq-test --from=cronjob/shipments-etl
#   -> exits 4, podFailurePolicy fails the Job at once (no retries)
```

Limitations of kind to keep in mind: local-path storage is node-local RWO, no cloud
load balancers (Ingress via host port instead), the default CNI's NetworkPolicy
enforcement depends on the kind version (install Calico/Cilium to be certain), and all
"nodes" share your laptop's CPU and memory. Alternatives: minikube, k3d, Docker
Desktop's Kubernetes; for cloud parity, a small managed cluster.

## 6. CI - `.github/workflows/ci.yml`

```
 push / PR
   |
   +-- python      ruff check + format check, pytest (unit + manifest policy tests),
   |               scripts/validate_manifests.py
   +-- manifests   kustomize build dev | prod | spark  -> kubeconform -strict
   |               helm lint (default + prod values), helm template -> kubeconform
   +-- images      matrix etl/api/spark: buildx with GHA cache; verify USER != root;
   |   (needs python)          push to GHCR only on v* tags
   +-- e2e-kind    manual (workflow_dispatch): kind cluster + scripts/demo.sh
```

### kubeconform

kubeconform validates manifests against the **OpenAPI schemas** of a given Kubernetes
version: wrong field names, wrong types, missing required fields, removed API versions
(e.g. `policy/v1beta1` PDBs). `-strict` rejects unknown and duplicate fields, which
catches the nastiest class of bug: a typo like `livenessProbes:`. Depending on the
client and its field-validation mode, a cluster may only *warn* about (or silently
drop) such a field - and you would ship a pod with no liveness probe at all. CRDs (ServiceMonitor, SparkApplication) are checked
against the community CRD schema catalog; `-ignore-missing-schemas` skips anything not
found instead of failing.

kubeconform answers "is this valid Kubernetes?". Our `validate_manifests.py` answers
"does this follow *our* rules?" (resources, probes, non-root, labels, no `latest`, no
real secrets). You need both; in a cluster, admission policies (Kyverno/Gatekeeper)
enforce the second set again at runtime.

### Image job details

- **BuildKit + GitHub Actions cache** (`cache-from/to: type=gha`) reuses layers
  between runs - the dependency layer is rebuilt only when requirements change.
- The verification step reads the image config and fails if the user is empty/root.
- In a production pipeline you would add: Trivy scan (fail on fixable criticals),
  SBOM generation, cosign signing (keyless with GitHub OIDC), then a commit that bumps
  the image tag in `k8s/overlays/prod` for Argo CD/Flux to deploy (doc 06).

### Least privilege in CI

`permissions: contents: read` at the top; only the image job gets `packages: write`,
and only uses it on tags. `concurrency` cancels superseded runs on the same branch.
No cloud credentials are needed because nothing is deployed from CI.

## 7. Delivery to a real cluster (outline)

1. Provision the cluster and node pools with Terraform (general on-demand pool,
   tainted spot pool for batch), plus IAM roles for IRSA/Workload Identity.
2. Install platform add-ons via Helm/Argo CD: ingress or Gateway controller,
   cert-manager, external-secrets, kube-prometheus-stack, Spark Operator, Karpenter or
   Cluster Autoscaler, a log agent.
3. Point Argo CD at `k8s/overlays/prod` (+ `k8s/spark`).
4. CI builds, tests, pushes images and updates the tag in git; Argo CD syncs.
5. Rollback = `git revert` (or `kubectl rollout undo` in an emergency, then fix git).

## Check yourself

1. Why does the demo show the API as not Ready before the ETL runs, and why is that
   good?
2. What is the difference between what kubeconform and `validate_manifests.py` check?
3. Why are images only pushed on tags in CI?
4. How does the demo run the nightly ETL without waiting until 02:30?
5. Why does `make kind-load` replace a registry locally, and what manifest setting
   makes it work?

**Answers**

1. `/readyz` fails until the warehouse exists; Kubernetes keeps the pod out of the
   Service so clients get no half-baked answers, without restarting it.
2. kubeconform: schema validity for a Kubernetes version (and CRD schemas).
   The validator: organisational policy (resources, probes, security, labels, tags,
   placeholder secrets).
3. To keep PR builds side-effect free and limit write permissions; tags represent
   releases.
4. `kubectl create job <name> --from=cronjob/shipments-etl` creates a Job from the
   CronJob's `jobTemplate` immediately.
5. It copies the image into each node's containerd; `imagePullPolicy: IfNotPresent`
   lets the kubelet use it instead of pulling from a registry.
