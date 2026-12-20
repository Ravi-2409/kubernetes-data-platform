![07-kubernetes-data-platform](docs/cover.png)

# Running a Data Platform on Kubernetes: Containerized Pipelines and Data APIs

> **Printable guide:** this README, every learning doc and the interview prep are also bundled as one PDF in [docs/GUIDE.pdf](docs/GUIDE.pdf).

## What this is

A complete, runnable, interview-ready project that teaches how data workloads run on
Kubernetes - from building a container image to running batch ETL, a data API and Spark
jobs on a cluster with production-grade manifests.

**Business scenario.** *Parcelwise Logistics* (fictional) moves parcels between eight
hubs (ATL, CHI, DAL, DEN, LAX, MIA, NYC, SEA) using its own fleet and two partner
carriers. Every night the operational system drops a CSV of the previous day's
shipments. The data team must (1) clean and publish the data by early morning - with
bad rows quarantined, not silently dropped - (2) serve per-hub KPIs (volume, on-time
rate against SLA, transit-time percentiles, cost) and shipment lookups to ops
dashboards through an API, and (3) compute lane-level analytics with Spark. Everything
runs on one Kubernetes platform: a **CronJob** for the nightly ETL, a **Deployment**
for the FastAPI data API, a **SparkApplication** for Spark, with Kustomize overlays for
dev (local kind cluster) and prod (managed cloud cluster), a Helm chart, policy checks
and CI.

## Architecture

```
                           Kubernetes cluster (namespace shipdata-<env>)
 +------------------------------------------------------------------------------+
 |  PSS "restricted" | ResourceQuota + LimitRange | default-deny NetworkPolicy  |
 |                                                                              |
 |  [Job seed-sample-data] (dev only)                                           |
 |        | writes raw/dt=YYYY-MM-DD/shipments.csv                              |
 |        v                                                                     |
 |  +-----------------------------+      +----------------------------------+   |
 |  | PVC shipdata-data           |      | CronJob shipments-etl 02:30 UTC  |   |
 |  |  /data/raw/...              |<---->|  -> Job -> Pod (ETL image)       |   |
 |  |  /data/warehouse/*.duckdb   |      |  validate, dedup, enrich, KPIs   |   |
 |  |  /data/exports/*/*.parquet  |      |  atomic publish; exit codes ->   |   |
 |  +-------------+---------------+      |  podFailurePolicy                |   |
 |       read-only|        |             +----------------------------------+   |
 |                v        v                                                    |
 |  +--------------------+  +-------------------------------------------+       |
 |  | Deployment data-api|  | SparkApplication daily-route-metrics      |       |
 |  | (HPA 2-6, PDB)     |  | driver (on-demand) -> executors (spot)    |       |
 |  | /healthz /readyz   |  +-------------------------------------------+       |
 |  | /metrics /v1/...   |                                                      |
 |  +---------^----------+     Airflow (optional): KubernetesPodOperator ETL    |
 |            | Service ClusterIP     -> SparkKubernetesOperator                |
 +------------|-----------------------------------------------------------------+
              | Ingress (nginx; TLS via cert-manager in prod)
        clients / dashboards           Prometheus (ServiceMonitor, alerts)
                                       logs: stdout JSON -> node log agent
```

## Tech stack

| Tool | Why it's used | Alternatives |
|---|---|---|
| Docker (multi-stage) | small, non-root, reproducible images | Buildpacks, Kaniko, ko |
| Kubernetes | one platform for batch, API, Spark | ECS, Nomad, managed batch |
| kind | full local cluster in Docker | minikube, k3d, Docker Desktop |
| Kustomize | dev/prod overlays on plain YAML | Helm only, Jsonnet, CDK8s |
| Helm | packaged, versioned API chart | Kustomize, Timoni |
| Python + pandas | validation and transforms | Polars, Spark, dbt |
| DuckDB | embedded warehouse, Parquet export | Postgres, Iceberg + Trino |
| FastAPI + uvicorn | typed data API, OpenAPI docs | Flask, Django, Go |
| Spark Operator | declarative Spark on K8s | spark-submit, EMR on EKS |
| Airflow KPO | orchestration of pods | Dagster, Argo Workflows |
| Prometheus Operator | ServiceMonitor + alerts | Datadog, Cloud Monitoring |
| GitHub Actions | lint, test, kubeconform, builds | GitLab CI, Jenkins |
| pytest + ruff | tests and lint | unittest, flake8 |

## How it works (data flow)

1. **Raw data lands.** `src/shipdata/datagen.py` generates deterministic daily CSVs
   with ~3% dirty rows (missing hubs, negative weights, unknown statuses, bad and
   inverted timestamps) and ~1.5% re-sent duplicates. In dev the **seed Job** writes
   them into the PVC.
2. **Nightly CronJob** (`k8s/base/etl-cronjob.yaml`) creates a Job at 02:30 UTC
   (`concurrencyPolicy: Forbid`). The ETL resolves its run date (explicit date >
   Indexed-Job backfill index > yesterday).
3. **Extract** reads the `dt=` partition as strings. Missing partition -> exit 3
   (retried with backoff).
4. **Transform** applies ordered validation rules; invalid rows go to `rejects` with
   the first failing reason. Duplicates are resolved by latest `updated_at`. Rows are
   enriched with lane, SLA hours, transit hours and an on-time flag, then aggregated
   into per-hub daily KPIs.
5. **Data-quality gate**: if the reject ratio exceeds `SHIPDATA_MAX_REJECT_RATIO`, exit
   4 - `podFailurePolicy` fails the Job immediately (no pointless retries).
6. **Load** deletes and re-inserts the `run_date` partition in one transaction on a
   temp copy of the warehouse, then swaps it in with an atomic rename (idempotent, no
   torn reads). Parquet exports are written per partition for Spark.
7. **Serve**: the API opens a read-only DuckDB connection per request. `/readyz` fails
   until the warehouse exists, so pods only receive traffic when they can answer.
   `/metrics` exposes RED metrics for Prometheus.
8. **Analyze**: the SparkApplication reads the Parquet exports and writes lane-level
   KPIs with dynamic partition overwrite.
9. **Operate**: alerts on 5xx ratio, no ready replicas, failed ETL, data staleness
   (> 26h since last success) and OOMKills.

## Quickstart

Prerequisites: Python 3.11+ (3.12 recommended). For containers: Docker. For
Kubernetes: kind and kubectl (Helm optional).

### A. Plain Python (no Docker)

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
make data            # 7 days of raw CSVs in data/raw
make etl             # runs the ETL for each day -> data/warehouse/shipdata.duckdb
make api             # http://localhost:8080/docs
make test            # 130+ tests: ETL, API, manifest policy, kustomize/helm wiring
make validate        # policy-check all Kubernetes manifests
```

Expected (abridged):

```
$ make etl
{"level": "INFO", "msg": "validation finished", "run_date": "2026-12-01",
 "rows_in": 2032, "rejected": 53, "duplicates_dropped": 32, "reject_ratio": 0.0261}
{"level": "INFO", "msg": "etl finished", "rows_loaded": 1947, ...}
$ curl -s localhost:8080/v1/hubs
["ATL","CHI","DAL","DEN","LAX","MIA","NYC","SEA"]
$ make validate
OK: 31 documents checked, 0 policy violations, 0 parse errors
```

### B. Docker Compose (same images, no Kubernetes)

```bash
make up                                   # init-volume -> seed -> etl -> api
curl -s -H 'X-API-Key: changeme' localhost:8080/v1/hubs/ATL/metrics
make down
```

### C. Kubernetes on kind (the main event)

```bash
make demo        # = scripts/demo.sh: cluster, ingress, images, apply -k, ETL, curl
```

or step by step:

```bash
make kind-up                     # kind create cluster --config k8s/kind-config.yaml
make ingress                     # ingress-nginx + metrics-server
make images kind-load            # docker build + kind load docker-image
make deploy-dev                  # kubectl apply -k k8s/overlays/dev
kubectl -n shipdata-dev wait --for=condition=complete job/seed-sample-data
kubectl -n shipdata-dev create job etl-now --from=cronjob/shipments-etl
curl -H 'X-API-Key: changeme' http://data-api.localtest.me/v1/runs/latest
make kind-down
```

Expected end of `make demo`:

```
==> Calling the API through the Ingress (http://data-api.localtest.me)
{"status":"ok"}
["ATL","CHI","DAL","DEN","LAX","MIA","NYC","SEA"]
{"run_id":"...","run_date":"<yesterday>","rows_in":20xx,"rows_loaded":19xx,...}
Unauthenticated request (expect 401):
401
```

Render prod or the Helm chart without a cluster: `make render-prod`,
`make helm-template`.

## Repository structure

```
.
|-- README.md                  this file
|-- Makefile                   setup, data, etl, api, test, lint, up/down, kind targets
|-- docker-compose.yml         seed -> etl -> api without Kubernetes
|-- pyproject.toml             package metadata, pytest and ruff config
|-- requirements*.txt          local deps; requirements/{base,etl,api}.txt per image
|-- .env.example               placeholder env vars for local runs
|-- docker/
|   |-- etl.Dockerfile         multi-stage, non-root batch image
|   |-- api.Dockerfile         multi-stage, non-root API image
|   `-- spark.Dockerfile       apache/spark + PySpark job
|-- src/shipdata/
|   |-- config.py              env-var settings, run-date resolution, ConfigError
|   |-- datagen.py             deterministic raw data generator (dirty rows, dups)
|   |-- logging_utils.py       JSON logs to stdout
|   |-- etl/                   extract, transform (rules, dedup, KPIs), load, job
|   `-- api/                   FastAPI app, read-only repository, Prometheus metrics
|-- k8s/
|   |-- base/                  Namespace, quota, SAs, RBAC, ConfigMap, Secret, PVC,
|   |                          NetworkPolicy, Deployment, Service, Ingress, HPA, PDB,
|   |                          CronJob + kustomization.yaml
|   |-- overlays/dev/          kind: 1 replica, seed Job, localtest.me host, DEBUG
|   |-- overlays/prod/         3+ replicas, zone spread, RWX, TLS, spot ETL, IRSA
|   |-- observability/         ServiceMonitor + PrometheusRule (prod)
|   |-- spark/                 SparkApplication + driver RBAC
|   |-- jobs/                  Indexed backfill Job (run on demand)
|   |-- examples/              ExternalSecret, Gateway API HTTPRoute
|   `-- kind-config.yaml       local 2-node cluster with ingress port mapping
|-- charts/data-api/           Helm chart (values, values-prod, templates, helm test)
|-- spark/jobs/                PySpark lane-metrics job
|-- airflow/dags/              KubernetesPodOperator + SparkKubernetesOperator DAG
|-- scripts/
|   |-- validate_manifests.py  policy checks: resources, probes, non-root, labels...
|   |-- demo.sh                end-to-end kind demo
|   |-- run_local_etl.py       ETL over a date range (local backfill)
|   `-- clean.py               remove generated data and caches
|-- tests/                     pytest: config, datagen, transform, ETL, API, manifests
|-- docs/                      learning docs 01-11 + INTERVIEW_PREP.md
`-- .github/workflows/ci.yml   ruff, pytest, kubeconform, helm lint, image builds
```

## What you'll learn (read in this order)

1. [Containers from scratch](docs/01-containers-from-scratch.md) - namespaces,
   cgroups, layers, registries, Dockerfile best practices.
2. [Kubernetes architecture](docs/02-kubernetes-architecture.md) - API server, etcd,
   scheduler, controllers, kubelet, kube-proxy, runtime; the reconciliation loop.
3. [Core objects](docs/03-core-objects.md) - Pod, ReplicaSet, Deployment,
   StatefulSet, DaemonSet, Job, CronJob, probes, Services, Ingress/Gateway.
4. [Config, secrets and storage](docs/04-config-secrets-storage.md) - ConfigMaps,
   Secrets, External Secrets / Sealed Secrets, PV/PVC/StorageClass, access modes.
5. [Scheduling and autoscaling](docs/05-scheduling-and-autoscaling.md) -
   requests/limits, QoS, taints, affinity, spot pools, HPA, VPA, CA, Karpenter, KEDA.
6. [Helm and Kustomize](docs/06-helm-and-kustomize.md) - overlays, patches, charts,
   GitOps.
7. [Operators and data workloads](docs/07-operators-and-data-workloads.md) - CRDs,
   Spark Operator, Strimzi, Flink, Airflow on K8s, K8s vs EMR/Dataproc.
8. [Security](docs/08-security.md) - RBAC, NetworkPolicy, Pod Security, supply chain.
9. [Observability and troubleshooting](docs/09-observability-and-troubleshooting.md)
   - Prometheus, logging, CrashLoopBackOff, OOMKilled, Pending, ImagePullBackOff.
10. [Local dev, CI and delivery](docs/10-local-dev-ci-and-delivery.md) - kind,
    Makefile, demo, CI with kubeconform.
11. [Glossary](docs/11-glossary.md)
12. [Interview prep](docs/INTERVIEW_PREP.md)

## Production considerations

- **Scale**: the DuckDB file on a shared volume is a teaching device with a single
  writer. At scale write partitioned Parquet/Iceberg to object storage, serve from a
  query engine or serving database, and run backfills as parallel Indexed Jobs.
- **Cost**: batch and Spark executors on tainted spot pools with eviction-aware
  retries; requests sized from measurements (VPA in recommendation mode); TTLs on
  finished Jobs; Karpenter consolidation; quotas per namespace.
- **Security**: restricted Pod Security, non-root images, read-only root FS, dropped
  capabilities, default-deny network policies, least-privilege RBAC, no
  ServiceAccount tokens where not needed, External Secrets + workload identity (no
  static keys), image scanning and signing in CI, TLS at the edge.
- **Reliability**: idempotent atomic loads, podFailurePolicy, concurrencyPolicy
  Forbid, readiness-gated traffic, preStop drain, PDBs, zone spreading.
- **Monitoring**: RED metrics on the API, kube-state-metrics for Jobs/CronJobs, data
  freshness SLO alert, OOMKill alert, structured JSON logs shipped by a node agent.
- **Ingress note**: ingress-nginx is used because it is the simplest on kind; the
  upstream project has been retired, so for new production clusters use a maintained
  controller or the Gateway API (`k8s/examples/httproute.yaml`).

## Next steps / extensions

- Replace the PVC warehouse with Iceberg on MinIO (local S3) and query it with Trino.
- KEDA-scaled Kafka consumer (Strimzi) for real-time shipment events.
- Kyverno policies mirroring `validate_manifests.py` at admission time.
- Argo CD Application for GitOps; Trivy + cosign in CI.
- OpenTelemetry tracing and `prometheus_client`; OIDC auth on the API.
- Kueue for multi-team batch queueing; VPA recommendations for the ETL.

## Talking about this in an interview

Lead with the problems, not the YAML: "batch jobs on Kubernetes get retried, evicted
and rescheduled - so I made the ETL idempotent with an atomic publish, gave it exit
codes that drive the Job's failure policy, and separated liveness from readiness in
the API." Then show one manifest and one test. Be upfront that the single-file
warehouse is a teaching choice and explain what you'd use at scale. Scripts, design
trade-offs, 30 hard questions with answers and a system-design exercise are in
[docs/INTERVIEW_PREP.md](docs/INTERVIEW_PREP.md).

## License

MIT - see [LICENSE](LICENSE).
