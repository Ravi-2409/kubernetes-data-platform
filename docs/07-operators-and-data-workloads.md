# 07 - Operators, CRDs and Running Data Workloads on Kubernetes

> Goal: understand how Kubernetes is extended with Custom Resources and operators, how
> Spark, Kafka, Flink and Airflow run on Kubernetes, and when Kubernetes is (and is
> not) the right home for data workloads compared with EMR, Dataproc or Databricks.

## 1. Custom Resource Definitions (CRDs)

Kubernetes' API is extensible. A **CRD** registers a new resource type with the API
server, including an OpenAPI schema for validation:

```
apiVersion: sparkoperator.k8s.io/v1beta2
kind: SparkApplication          <- a type that did not exist before the CRD
```

After installing the CRD, `kubectl get sparkapplications` works, RBAC applies to it,
objects are stored in etcd and can be watched - exactly like built-in types. But a CRD
alone does nothing; it is just data. Something must act on it.

## 2. Operators = CRD + controller + domain knowledge

An **operator** is a controller (doc 02's reconciliation loop) for a custom resource,
encoding what a human operator would do: create the right pods, handle failover,
upgrades, backups, scaling.

```
 you: kubectl apply SparkApplication "daily-route-metrics"
                 |
                 v
 spark-operator (watch) --> spark-submit --master k8s://... --> driver pod
                                                                   |
                         driver (a K8s client, ServiceAccount "spark") requests
                         executor pods, a headless Service, ConfigMaps
                 operator watches pods --> updates SparkApplication.status
                 (SUBMITTED -> RUNNING -> COMPLETED / FAILED, retries per policy)
```

Operators are typically built with Kubebuilder / controller-runtime (Go), the
Operator SDK, or Kopf (Python). Writing one is a big commitment; most teams *use*
operators rather than write them. Evaluate an operator on: maturity, upgrade story,
how it handles failure, who maintains it, and whether a managed service is simpler.

Operator capability levels (OperatorHub's model): basic install -> seamless upgrades
-> full lifecycle (backup/restore) -> deep insights (metrics, alerts) -> auto pilot
(auto-scaling, auto-tuning).

## 3. Spark on Kubernetes

Since Spark 2.3 (GA in 3.1), Kubernetes is a native Spark cluster manager, alongside
YARN and standalone.

```
spark-submit --master k8s://https://<api-server> --deploy-mode cluster ...
   |
   v
 driver pod  ---- creates ----> executor pod 1 .. N   (same image)
   ^   headless Service lets executors connect back to the driver
```

Key points:

- **Driver as a Kubernetes client**: it needs a ServiceAccount with RBAC to create and
  delete pods, Services and ConfigMaps in its namespace -
  `k8s/spark/spark-rbac.yaml`.
- **Images**: driver and executors run the same image containing Spark, Python and
  your job (`docker/spark.Dockerfile`, based on `apache/spark`, running as UID 185).
- **Memory**: pod memory limit = `spark.executor.memory` + `memoryOverhead` (default
  10% / min 384MiB; 40% for PySpark-heavy work is not unusual because Python workers
  live outside the JVM heap). Under-sized overhead -> OOMKilled executors.
- **Dynamic allocation**: Kubernetes has no external shuffle service, so enable
  `spark.dynamicAllocation.shuffleTracking.enabled` (executors holding shuffle data
  are kept alive). Spark 3.x also supports **decommissioning**: on eviction (spot
  reclaim, node drain) executors migrate shuffle and cached blocks before dying.
- **Shuffle storage**: executors write shuffle files to local disk. Mount fast local
  NVMe (`spark.kubernetes.executor.volumes...` or `spark-local-dir-*` volumes) for big
  shuffles; consider a remote shuffle service (Apache Celeborn, Apache Uniffle) at
  large scale for resilience and better spot usage.
- **Data access**: read/write object storage with `s3a://` / `gs://` using workload
  identity (IRSA etc.), never access keys in `sparkConf`.
- **Scheduling**: batch jobs need **gang scheduling** (all-or-nothing): with the
  default scheduler, two big jobs can each get half their executors and deadlock.
  Batch schedulers such as **Volcano**, **YuniKorn** or **Kueue** (job queueing,
  quotas, fair share between teams) fix this. Spark supports Volcano/YuniKorn
  natively.

### Spark Operator vs plain spark-submit

| | spark-submit | Spark Operator |
|---|---|---|
| Interface | CLI per run | declarative YAML (GitOps) |
| Retries | yours to script | `restartPolicy` in spec |
| Status | parse logs | `kubectl get sparkapp` |
| Scheduling | manual | `ScheduledSparkApplication` (cron) |

Our `k8s/spark/sparkapplication.yaml` shows: driver/executor sizing with `coreLimit`
and `memoryOverhead`, dynamic allocation with shuffle tracking, decommissioning,
retry policy, `timeToLiveSeconds` cleanup, non-root security contexts and executors
tolerating spot nodes. The job itself (`spark/jobs/daily_route_metrics.py`) reads the
Parquet exports the ETL writes (`SHIPDATA_EXPORT_DIR`) and writes lane-level KPIs with
dynamic partition overwrite (idempotent reruns).

## 4. Kafka on Kubernetes: Strimzi

**Strimzi** (CNCF) is the most common Kafka operator. You declare:

```yaml
apiVersion: kafka.strimzi.io/v1beta2
kind: Kafka               # brokers (KRaft mode in modern versions, no ZooKeeper)
---
kind: KafkaNodePool       # broker/controller pools with their own storage & resources
---
kind: KafkaTopic          # topics as YAML (partitions, retention)
---
kind: KafkaUser           # users + ACLs, credentials delivered as Secrets
---
kind: KafkaConnect        # Kafka Connect clusters (+ KafkaConnector for connectors)
```

The operator manages broker pods with persistent volumes, rolling restarts that
respect partition availability, TLS certificates, rebalancing (Cruise Control), and
upgrades. Running Kafka yourself on Kubernetes is a reasonable choice with Strimzi -
but it is still a stateful distributed system: disks, rack/zone awareness and
capacity planning are your job. Managed alternatives: Amazon MSK, Confluent Cloud,
Aiven, Redpanda Cloud.

## 5. Flink on Kubernetes: the Flink Kubernetes Operator

Apache's **Flink Kubernetes Operator** manages `FlinkDeployment` (a Flink cluster in
application or session mode) and `FlinkSessionJob` resources. It handles job
submission, **savepoint-based upgrades** (stop with savepoint -> deploy new version ->
restore state), periodic savepoints/checkpoints to object storage, and autoscaling
(the operator's autoscaler adjusts per-operator parallelism from backpressure and
lag). Streaming jobs are long-running and stateful, so the operator's upgrade logic is
the main value: a naive Deployment update would lose state.

## 6. Airflow on Kubernetes

Three separate ideas often get confused:

```
 (1) Airflow RUNS ON Kubernetes      (official Helm chart: scheduler, webserver/API
                                      server, triggerer, workers as pods)
 (2) KubernetesExecutor              every TASK runs in its own new pod
                                      (pod built from the Airflow image + task)
 (3) KubernetesPodOperator (KPO)     a TASK that launches ANY image as a pod
                                      (works with any executor: Celery, K8s, Local)
```

**KubernetesExecutor**: no idle Celery workers; each task gets isolated resources
(`executor_config` / `pod_override` per task) and scales to zero; cost: pod startup
latency (seconds to a minute) per task, so it suits fewer, longer tasks rather than
thousands of tiny ones. `CeleryKubernetesExecutor`-style hybrids (or Airflow 2.10+
multiple executors) route quick tasks to Celery and heavy ones to Kubernetes.

**KubernetesPodOperator**: the pattern in `airflow/dags/shipdata_k8s_pipeline.py`.
Airflow only orchestrates; the work runs in *our* ETL image with its own resources and
security context. Benefits: no dependency conflicts in Airflow workers, language
agnostic, same image as the CronJob (consistent behaviour), per-task sizing. Important
settings in the DAG:

- `arguments=["--run-date", "{{ ds }}"]` - the logical date makes reruns and
  backfills deterministic; the ETL's `SHIPDATA_RUN_DATE` precedence was designed for
  this.
- `container_resources`, `security_context`, `container_security_context` - same
  hardening as raw manifests (PSS `restricted` would reject the pod otherwise).
- `on_finish_action="delete_succeeded_pod"` - clean up, keep failures for debugging.
- `get_logs=True` - stream pod logs into the Airflow UI.
- `max_active_runs=1` - same intent as CronJob `concurrencyPolicy: Forbid`.

The Airflow worker's ServiceAccount needs RBAC to create/watch/delete pods and read
logs in the target namespace - that is the `pipeline-runner` Role in
`k8s/base/rbac.yaml` (no Secrets access, no exec, namespace-scoped).

`SparkKubernetesOperator` submits a SparkApplication and waits for it, chaining Spark
after the ETL.

CronJob vs Airflow + KPO: if you only have independent nightly jobs, a CronJob is
simpler and has no extra infrastructure. Once you need dependencies, backfills by
logical date, SLAs, sensors, lineage and a UI, use the orchestrator - the tasks can
still be the same containers.

## 7. Kubernetes vs managed data services (EMR, Dataproc, Databricks...)

| Factor | Kubernetes | Managed (EMR/Dataproc/Databricks) |
|---|---|---|
| Ops burden | high: you run the platform | low: provider runs it |
| Cost control | bin-packing, spot, shared nodes | per-cluster, DBU premiums |
| Flexibility | any image, any engine | engine-specific |
| Time to value | slower | faster |

Kubernetes wins when:

- you already operate Kubernetes well and want **one platform** for APIs, batch,
  streaming and ML (shared tooling: GitOps, RBAC, observability, cost allocation),
- you need **multi-cloud / on-prem portability** or strict network isolation,
- workloads are **heterogeneous** (Python, Spark, dbt, Java, ML) and containerised,
- utilisation matters: many small/medium jobs bin-packed onto shared spot nodes beat
  per-job clusters' startup and idle cost.

Managed services win when:

- the team is small and data-focused; nobody wants to own upgrades, autoscalers,
  networking and security of a cluster,
- you need tight integration (EMR with Glue/Lake Formation, Dataproc with BigQuery,
  Databricks' Unity Catalog, Photon engine, notebooks, Delta tooling),
- workloads are huge, bursty Spark jobs where per-job ephemeral clusters are simple,
- compliance prefers a vendor-supported stack.

Middle grounds exist: **EMR on EKS** (EMR's Spark runtime submitted to your EKS
cluster), **Dataproc on GKE**, serverless options (EMR Serverless, Dataproc
Serverless, Glue). A senior answer is never "Kubernetes always" - it's "who will
operate it, what does it cost end-to-end, and what's our team good at?".

## 8. What else runs on Kubernetes in data platforms

- **Orchestrators**: Airflow, Dagster, Argo Workflows (DAGs of containers, popular for
  ML and CI-like pipelines), Prefect workers.
- **Query engines**: Trino (Helm chart; coordinator + autoscaled workers), Apache
  Superset / dashboards.
- **Databases via operators**: CloudNativePG (Postgres), ClickHouse operator.
- **ML**: Kubeflow (pipelines, training operators), KServe / Seldon (model serving),
  Ray (KubeRay) for distributed Python and training, JupyterHub for notebooks, GPUs
  via the NVIDIA device plugin/operator.
- **Batch queueing**: Kueue, Volcano, YuniKorn.

## 9. Pitfalls

- Treating an operator as magic: you still need to understand the system it manages.
- Spark driver on spot nodes - one reclaim kills the whole application.
- Forgetting `memoryOverhead` for PySpark.
- No gang scheduling with multiple concurrent Spark jobs -> partial allocation
  deadlocks.
- KubernetesExecutor with thousands of 5-second tasks -> scheduler and API server load,
  and pod startup dominates runtime.
- Installing CRDs with Helm and then upgrading: Helm does not upgrade CRDs in `crds/`
  automatically - follow each operator's CRD upgrade instructions.

## Check yourself

1. What is the difference between a CRD and an operator?
2. Why does the Spark driver need a ServiceAccount with RBAC?
3. Why is `memoryOverhead` especially important for PySpark?
4. KubernetesExecutor vs KubernetesPodOperator - what does each one put in a pod?
5. Name two situations where you'd recommend EMR/Dataproc/Databricks over Spark on
   Kubernetes.
6. What does the Flink operator do during an application upgrade that a plain
   Deployment update would not?

**Answers**

1. A CRD only defines a new API type (schema, storage). An operator is a controller
   that watches those objects and reconciles real resources to match them.
2. In cluster mode, the driver itself calls the Kubernetes API to create and delete
   executor pods, a headless Service and ConfigMaps.
3. Python worker processes and Arrow buffers live outside the JVM heap; the pod limit
   (heap + overhead) must cover them or the container is OOMKilled.
4. KubernetesExecutor: every Airflow task (any operator) runs in its own pod built
   from the Airflow image. KPO: a specific task launches a pod from any image you
   choose, with any executor.
5. Small team without Kubernetes expertise; need for deep vendor integrations
   (catalog, Photon, BigQuery); huge bursty jobs where ephemeral per-job clusters are
   simplest; compliance needing vendor support.
6. Takes a savepoint, stops the job, deploys the new version and restores from the
   savepoint so stream state and exactly-once guarantees survive the upgrade.
