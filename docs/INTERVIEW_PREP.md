# Interview Prep - Running a Data Platform on Kubernetes

> How to present this project, defend its design, and answer the hard Kubernetes and
> data-platform questions. Read the docs 01-11 first; this file is the "exam".
> Placeholders like `[your pipeline]` are for *your* real experience - never invent
> facts about your past work.

---

## 1. Two-minute walkthrough (say it out loud)

"This project is a small but production-shaped data platform on Kubernetes for a
fictional logistics company, Parcelwise, that moves parcels between eight hubs.

Every night raw shipment files land in a daily partition. A **CronJob** runs a
containerised Python ETL that validates every row - bad rows go to a rejects table
with a reason - deduplicates re-sent updates, computes transit time and on-time
delivery against the SLA, and publishes cleaned shipments and per-hub KPIs to a DuckDB
warehouse plus Parquet exports. A **FastAPI** service, running as a **Deployment**
behind a Service, Ingress, HPA and PodDisruptionBudget, serves that data. A **Spark
Operator** job computes lane-level metrics from the Parquet, and I included an
**Airflow DAG** with KubernetesPodOperator to show the orchestrated version.

The things I focused on are the ones that break in real life: the ETL is idempotent
and publishes atomically, so retries and readers are safe; its exit codes drive the
Job's **podFailurePolicy** so config or data-quality errors fail fast while transient
ones retry and spot evictions don't count; the API separates liveness from readiness;
everything runs non-root under the **restricted** Pod Security Standard with default-
deny network policies, least-privilege RBAC, quotas and limit ranges.

It deploys with **Kustomize** overlays for dev and prod - prod adds zone spreading,
RWX storage, TLS, spot tolerations for batch and Prometheus Operator alerts - and
there's also a **Helm chart** for the API. Locally it runs on **kind** with one
command, and CI lints, runs 130-plus tests including my own manifest policy checker,
validates everything with **kubeconform**, and builds the images."

(~280 words, about two minutes at a calm pace.)

---

## 2. Ten-minute deep dive (with whiteboard cues)

**[0:00 - 1:00] Context.** "Logistics company, nightly batch of shipment events, two
consumers: an internal API for ops dashboards and analytics on lanes. Goals: daily
freshness SLO (data for day D available by 06:00 UTC on D+1), safe reruns, cheap batch,
a secure multi-tenant-ready namespace."

**[1:00 - 3:00] DRAW the architecture.** Draw left to right:

```
 raw files (dt=YYYY-MM-DD)                     Ingress (TLS)
        |                                          |
  [CronJob 02:30 UTC] --> Job --> ETL pod      Service data-api
        |   validate/dedup/enrich                  |
        v                                   [Deployment + HPA + PDB]
  PVC: warehouse.duckdb (atomic swap) ----->  API pods (read-only mount)
        + Parquet exports ------------------> [SparkApplication] lane KPIs
                                              driver -> executors (spot)
 Airflow (KPO) can orchestrate ETL -> Spark instead of the CronJob
 Prometheus <- /metrics, kube-state-metrics; logs -> stdout -> node agent
```

Explain the two workload types: run-to-completion batch (Job/CronJob) vs long-running
service (Deployment), and why they get different scaling and failure handling.

**[3:00 - 5:00] Data flow.** "Extract reads one partition as strings so parsing errors
become rejected rows, not crashes. Transform applies ordered validation rules and
records the first failing reason, dedups by shipment_id keeping the latest updated_at,
enriches with lane, SLA hours, transit hours and on_time, and aggregates per hub:
volume, on-time rate, average and p95 transit, cost. A data-quality gate fails the run
if the reject ratio exceeds a configurable threshold. Load deletes and re-inserts the
run_date partition in one transaction on a temporary copy, checkpoints, and swaps it in
with an atomic rename. The API opens a read-only connection per request, so it sees new
data immediately with no restart."

**[5:00 - 7:00] Key decisions.** Pick three and go deep (see section 3): exit codes +
podFailurePolicy; liveness vs readiness; Kustomize overlays (and Helm for the
distributable API); spot for batch with eviction-aware retries; non-root + restricted
PSS + default-deny network policies.

**[7:00 - 8:30] Failures handled.** "Input not landed: exit 3, backoff retry. Bad
config: exit 2, fail immediately. Bad data: exit 4, fail immediately and alert - a
human must look. Spot reclaim mid-run: DisruptionTarget is ignored by the failure
policy, the pod reruns, and idempotency makes the rerun safe. Overlapping runs:
concurrencyPolicy Forbid. Missed schedule: startingDeadlineSeconds, plus a freshness
alert on last successful time, because a CronJob that never runs produces no failure.
API: readiness keeps pods out of rotation until the warehouse exists; preStop sleep
avoids 502s on rollout; PDB protects capacity during node drains."

**[8:30 - 10:00] At scale.** "The single DuckDB file and RWX volume are the first
things I'd replace: write partitioned Iceberg tables to object storage so backfills can
run in parallel as an Indexed Job, serve the API from a query engine or a serving
database, move orchestration to Airflow with KPO, use Karpenter with a spot pool and
Kueue for fair-share batch queueing, KEDA if we go event-driven with Kafka, and GitOps
with Argo CD. Observability-wise: SLOs on freshness and API latency, cost allocation by
namespace labels."

---

## 3. Design decisions and trade-offs

### D1. Kubernetes at all (vs managed batch/serverless)

- **Choice**: one Kubernetes platform for the API, batch and Spark.
- **Alternatives**: AWS Batch / Cloud Run jobs + a managed API service; EMR/Dataproc
  for Spark; Databricks.
- **Why**: one deployment, security and observability model for heterogeneous
  workloads; bin-packing on shared spot nodes; portability.
- **When the alternative wins**: small team without Kubernetes skills, or Spark-heavy
  workloads that benefit from vendor runtimes and catalogs. Kubernetes has a real
  operational cost.

### D2. CronJob for the nightly ETL (vs Airflow)

- **Choice**: CronJob in the base, Airflow DAG as the orchestrated variant.
- **Alternatives**: Airflow/Dagster/Argo Workflows only.
- **Why**: one independent job doesn't need an orchestrator; CronJob is built in, has
  concurrency control, retries and history.
- **When Airflow wins**: dependencies between tasks, backfills by logical date, SLAs,
  sensors, lineage, a UI for operators - i.e. as soon as there's more than one job.

### D3. Exit codes + podFailurePolicy

- **Choice**: exit 2/4 fail the Job immediately; 1/3 retry with backoff; evictions
  ignored.
- **Alternative**: plain `backoffLimit` retries for everything.
- **Why**: retrying deterministic failures wastes time and delays alerts; counting spot
  reclaims as failures exhausts retries for no reason.
- **When the alternative is fine**: clusters older than the feature, or jobs whose
  failures are all transient.

### D4. Idempotent DELETE+INSERT and atomic file swap

- **Choice**: partition overwrite in one transaction on a temp copy, then `os.replace`.
- **Alternatives**: append-only with dedup on read; MERGE/upsert; table formats with
  snapshot isolation (Iceberg/Delta).
- **Why**: simplest correct semantics for daily partitions; readers never see partial
  data.
- **When the alternative wins**: large tables (copying the whole file doesn't scale),
  concurrent writers, late-arriving updates across partitions - use Iceberg/Delta.

### D5. Shared PVC + DuckDB (vs object storage + query engine)

- **Choice**: DuckDB file on a PVC (RWO dev, RWX prod).
- **Alternatives**: S3/GCS + Parquet/Iceberg + Trino/Athena/BigQuery; Postgres for
  serving.
- **Why**: zero external dependencies, runs on a laptop, teaches volumes, fsGroup and
  atomic publish.
- **When the alternative wins**: almost always in production beyond small data -
  single writer, RWX cost/latency and coupling are real limits. I say this upfront.

### D5b. Liveness without dependencies, readiness with

- **Choice**: `/healthz` trivial, `/readyz` queries the warehouse, plus a startup probe.
- **Alternative**: a single health endpoint checking everything.
- **Why**: dependency failures should drain traffic, not restart every replica
  (restart storms make outages worse).
- **When different**: if the process can deadlock internally, liveness should check
  that internal state (still not external dependencies).

### D6. Kustomize for environments, Helm for the distributable chart

- **Choice**: base + dev/prod overlays; a Helm chart for the API.
- **Alternatives**: Helm only; raw YAML per environment; CDK8s/Jsonnet.
- **Why**: overlays keep plain, reviewable YAML for our own apps; Helm suits packaging
  for other teams and has release history/rollback.
- **When the alternative wins**: many teams consuming the app with many knobs -> Helm;
  heavy logic -> a real language (CDK8s, Pulumi).

### D7. Spot nodes for batch, on-demand for API and Spark drivers

- **Choice**: taint the spot pool; ETL and Spark executors tolerate + prefer it.
- **Alternative**: everything on on-demand; everything on spot.
- **Why**: 60-90% savings for retryable, idempotent work; serving and drivers need
  stability.
- **When the alternative wins**: tight batch deadlines with no slack for reclaims; or
  very small clusters where pool fragmentation costs more than it saves.

### D8. Security defaults: restricted PSS, default-deny, no SA tokens, least RBAC

- **Choice**: enforce at namespace level and validate in CI.
- **Alternative**: baseline PSS; no network policies; shared ServiceAccounts.
- **Why**: cheap to do at the start, painful to retrofit; limits blast radius.
- **When to relax**: specific system workloads (CNI, CSI, node agents) that genuinely
  need privileges - give them a separate namespace with a separate policy.

### D9. CPU limits set (debatable)

- **Choice**: CPU limits on all containers (validator + quota require them).
- **Alternative**: CPU requests only, memory request = limit.
- **Why**: predictable behaviour and enforceable quotas in a shared namespace.
- **When the alternative wins**: latency-sensitive services where CFS throttling hurts
  p99; I'd measure throttling and remove CPU limits for the API if it shows up.

### D10. Hand-written Prometheus exposition and API-key auth

- **Choice**: minimal dependencies for teaching.
- **Alternatives**: `prometheus_client` / OpenTelemetry; OIDC/JWT at the gateway.
- **When the alternative wins**: always in production; I'd swap both in.

---

## 4. Tough questions with model answers

### 4.1 Fundamentals

**Q1. Walk me through what happens when you `kubectl apply` a Deployment.**
kubectl sends the object to the API server; it authenticates, authorizes (RBAC), runs
mutating then validating admission (LimitRanger, quota, PodSecurity, webhooks),
validates the schema and persists to etcd. The Deployment controller creates a
ReplicaSet; the ReplicaSet controller creates Pods; the scheduler filters nodes by
requests, taints, affinity and volumes, scores the rest and binds each pod; the kubelet
on the node pulls the image via the CRI, sets up networking via CNI and volumes via
CSI, starts containers and runs probes; once readiness passes the EndpointSlice
controller adds the pod IP and kube-proxy/ingress route to it.
- *Follow-up*: "What if the scheduler is down?" - Existing pods keep running; new pods
  stay Pending until it's back. Nothing else is affected.

**Q2. Requests vs limits - what does each do, and what happens when exceeded?**
Requests are reservations used by the scheduler and for QoS and CPU share under
contention; limits are hard cgroup caps. Over the CPU limit you're throttled; over the
memory limit you're OOMKilled (exit 137). Scheduling never looks at limits or actual
usage.
- *Follow-up*: "Would you set CPU limits?" - Depends: they cause throttling even with
  idle CPU, so for latency-sensitive services many teams use requests only and set
  memory request = limit. In a shared namespace with `limits.cpu` quotas you need them.
  I'd decide from throttling metrics.

**Q3. Liveness vs readiness vs startup probes. Give a mistake you'd avoid.**
Startup gates the others for slow starters; liveness restarts a wedged container;
readiness controls traffic. The classic mistake is checking a database in liveness: a
DB blip restarts every replica simultaneously and turns a partial outage into a full
one. In this project `/healthz` is trivial and `/readyz` checks the warehouse.

**Q4. Deployment vs StatefulSet vs DaemonSet vs Job.**
Deployment: interchangeable stateless replicas. StatefulSet: stable names, ordered
rollout, a PVC per replica (Kafka, databases - preferably via operators). DaemonSet: one
per node for agents. Job/CronJob: run to completion with retries, for batch.

**Q5. How does a Service find pods, and why might it have no endpoints?**
Its label selector matches pod labels; the EndpointSlice controller lists only *ready*
matching pods. No endpoints = selector/label mismatch, pods not ready (failing
readiness), wrong namespace, or `targetPort` name not existing on the container.

**Q6. What is an operator? Give data examples.**
A controller plus CRDs that encodes operational knowledge: reconcile a declared
`SparkApplication`, `Kafka` or `FlinkDeployment` into pods, services and config, and
handle upgrades, failover and cleanup. Spark Operator, Strimzi, Flink Kubernetes
Operator, CloudNativePG.

**Q7. Are Secrets secure?**
Base64 only. Real protection: etcd encryption at rest with KMS, tight RBAC (no broad
`get/list secrets`, and remember `create pods` can read secrets indirectly), an
external source of truth via External Secrets Operator, workload identity instead of
static keys, and never in git or images. My validator fails CI if a Secret holds a
non-placeholder value.

**Q8. Explain QoS classes and eviction.**
Guaranteed (requests = limits for every container), Burstable, BestEffort. Under node
memory pressure the kubelet evicts BestEffort first, then Burstable pods exceeding
their requests most; Guaranteed last. OOMKill at the container limit is separate from
node-pressure eviction.

### 4.2 This project's design

**Q9. Why does your ETL use specific exit codes?**
They're the contract with Kubernetes. `podFailurePolicy` reads them: 2 (config) and 4
(data-quality) can't be fixed by retrying, so `FailJob` immediately and alert; 3 (input
missing) and 1 (unexpected) retry with backoff; `DisruptionTarget` (eviction, spot
reclaim) is ignored so it doesn't eat the `backoffLimit`. A test asserts the manifest
and the code agree.
- *Follow-up*: "What requires `restartPolicy: Never`?" - podFailurePolicy does; with
  `OnFailure` the kubelet restarts the container in place and the Job controller
  doesn't see per-attempt pod failures the same way.

**Q10. How do you make reruns safe?**
Partition-level idempotency: DELETE the run_date then INSERT in one transaction, done
on a temp copy that atomically replaces the live file. Re-running the same day gives
the same state; readers never see partial results; the `etl_runs` audit table keeps one
row per attempt. The generator is deterministic per day, so reruns on the same input
are byte-identical.

**Q11. Why `concurrencyPolicy: Forbid` and what about missed runs?**
DuckDB is single-writer and two runs of the same partition would race. Forbid skips a
tick while one is running. For missed ticks, `startingDeadlineSeconds: 3600` lets a
late controller still start it; beyond that, the freshness alert on
`kube_cronjob_status_last_successful_time` catches "nothing ran".

**Q12. Why is the API Running but not Ready on first deploy?**
By design: readiness checks the warehouse, which doesn't exist until the first ETL run.
The pod stays out of the Service rather than returning errors, and isn't restarted
because liveness doesn't check dependencies.

**Q13. Why both Kustomize and Helm?**
Kustomize for our environment variants - patches on plain YAML, `kubectl apply -k`,
easy diffs in review. Helm for the API as a distributable package with values, release
history and rollback, e.g. if another team wants to run their own instance. In
practice I'd pick one for our own apps and use Helm for third-party software.

**Q14. Walk me through your security posture.**
Namespace enforces the `restricted` Pod Security Standard. Pods run as UID 10001,
`allowPrivilegeEscalation: false`, all capabilities dropped, read-only root filesystem
with an emptyDir for /tmp, RuntimeDefault seccomp, no ServiceAccount token mounted.
Default-deny network policies with explicit DNS egress and API ingress only from the
ingress controller and Prometheus. RBAC: one Role for an orchestrator to manage
Jobs/Pods/logs, no secrets, no exec, no wildcards. Secrets are placeholders in git; prod
uses ESO and IRSA. CI enforces all of it with my policy script.

**Q15. How do the API pods and the ETL share data, and what's wrong with that at
scale?**
Shared PVC: ETL writes, API mounts read-only, `fsGroup` sets permissions; RWO on kind,
RWX in prod. At scale: single writer, the whole-file copy on publish grows with data,
RWX filesystems are slow/expensive and cross-AZ, and compute is coupled to storage. I'd
move to Iceberg on object storage and a query/serving layer.

### 4.3 Debugging and failure scenarios

**Q16. "The nightly job is 3x slower today. What do you do?"**
First quantify: duration from Job timestamps and `etl_runs`; compare rows_in with
previous runs - is it simply 3x data, or skew (one hub/partition much bigger)? Then
resources: CPU throttling ratio (limit too low for the new volume), memory near the
limit (GC pressure, swapping into spill), was it retried (check pod count for the Job
and backoff - exit 3 waits look like slowness)? Placement: which node and instance
type, spot vs on-demand, noisy neighbours (`kubectl top node`), storage throughput
(network volume burst credits exhausted). Upstream: did the source deliver late? Then
fix the cause - right-size, partition the work, or move heavy logic into SQL - and add
a duration alert.
- *Follow-up*: "It's CPU throttling." - Raise the CPU limit or remove it and size the
  request from p95 usage; verify throttling drops and duration recovers.

**Q17. A pod is in CrashLoopBackOff. Steps?**
`kubectl describe pod` for last state, exit code and events; `kubectl logs --previous`
for the crashed run. Exit 1/2: app/config error (missing env, Secret key, bad
command). 137: OOM or liveness kill. 127: wrong entrypoint. Check recent changes
(`rollout history`), ConfigMap/Secret contents, probe settings (liveness too aggressive
on slow start -> startup probe), filesystem permissions with read-only root or volumes.
If the image has no shell, `kubectl debug` with an ephemeral container.

**Q18. Executors keep getting OOMKilled in your Spark job.**
Pod limit = executor memory + memoryOverhead; PySpark's Python workers and Arrow
buffers live off-heap, so raise `memoryOverhead` first. Then reduce cores per executor
(fewer concurrent tasks sharing the heap), increase shuffle partitions to shrink
per-task data, look for skewed keys (salting / AQE skew join), avoid `collect()` and
large broadcasts. Confirm with the Spark UI's executor memory and the pod's
`container_memory_working_set_bytes`.

**Q19. New pods are stuck Pending after a deploy.**
`kubectl describe pod` -> FailedScheduling reason. Insufficient CPU/memory (requests
too big or cluster full; is the autoscaler at max or unable to find an instance type?),
untolerated taints, affinity/topology spread with `DoNotSchedule` and too few zones,
PVC unbound or zone conflict. If there are no pods at all, check the ReplicaSet events
for quota or PodSecurity rejections.

**Q20. A rollout is stuck halfway. What's happening and how do you recover?**
With `maxUnavailable: 0`, new pods must become Ready before old ones are removed. If
they never pass readiness (bad config, image pull error, new dependency), the rollout
stalls - which protects users. Inspect the new pods; `kubectl rollout undo` to go back,
fix forward in git. `progressDeadlineSeconds` marks the rollout as failed for alerting.

**Q21. Users see occasional 502s during every deployment.**
Endpoint removal is asynchronous: the pod gets SIGTERM while the load balancer still
sends it traffic. Add a `preStop` sleep (we use 5s) longer than endpoint propagation,
make the app drain in-flight requests on SIGTERM (uvicorn graceful timeout), keep
`terminationGracePeriodSeconds` above both, and ensure readiness fails fast during
shutdown.

**Q22. The CronJob didn't run last night and nobody noticed. How do you prevent that?**
Root causes: `suspend: true`, controller downtime beyond `startingDeadlineSeconds`, a
previous run stuck with `Forbid`, or more than 100 missed schedules. Prevention: alert
on data freshness (last successful time > 26h), not only on failed Jobs; set
`activeDeadlineSeconds` so stuck runs end; dashboards of `lastScheduleTime`.

### 4.4 Scale scenarios

**Q23. Data grows 10x. What changes?**
Right-size the ETL from measurements (memory especially), push transforms into DuckDB
SQL or Polars instead of pandas copies, and split work per hub or hour. The per-run
whole-file copy becomes costly - start writing partitioned Parquet/Iceberg directly.
The API needs indexes or pre-aggregated tables. Spark with dynamic allocation handles
lane metrics. Backfills as Indexed Jobs in parallel once storage allows multiple
writers.

**Q24. 100x data and 50 teams on the platform?**
Object storage + Iceberg as the system of record; Spark/Trino for compute; Airflow (or
Dagster) with KPO for orchestration; batch queueing with **Kueue** (quotas, fair share,
gang admission) or Volcano/YuniKorn; Karpenter for diverse spot capacity with
consolidation; namespace-per-team with quotas, network policies, RBAC templates and
Kyverno policies; GitOps with Argo CD ApplicationSets; cost allocation by labels
(OpenCost/Kubecost); SLOs per data product. Possibly multiple clusters for blast-radius
and upgrade isolation.

**Q25. API traffic grows 50x. What do you do?**
Separate serving from the batch artifact: a proper serving store (Postgres/ClickHouse
or a cache) fed by the ETL; HPA on RPS/latency via Prometheus Adapter or KEDA rather
than CPU only; higher `minReplicas` and zone spread; caching at the gateway (immutable
daily data is ideal for caching with ETags); connection pooling; load tests with a
target p99. Rate limiting per client at the Ingress/Gateway.

**Q26. How would you go real-time (events instead of nightly files)?**
Kafka via Strimzi or a managed service; a consumer Deployment autoscaled by **KEDA** on
consumer lag (replicas <= partitions); or Flink via the Flink operator for stateful
aggregations with savepoint-based upgrades; sink to Iceberg; the nightly job becomes a
compaction/reconciliation job. Exactly-once needs idempotent sinks or transactional
writes.

### 4.5 Follow-up probes interviewers like

**Q27. "What would you change if you had another week?"**
Replace DuckDB-on-PVC with Iceberg on MinIO (local S3) to show the scalable pattern;
add OpenTelemetry tracing; Kyverno policies mirroring my validator at admission;
cosign signing + Trivy in CI; an Argo CD Application manifest; load tests and a VPA in
recommendation mode for right-sizing.

**Q28. "Why not just run this on a VM with cron?"**
For one job, honestly, a VM or a managed scheduler could be fine. Kubernetes pays off
with many heterogeneous workloads: standardised deploys, self-healing, autoscaling,
bin-packing, isolation and a common security/observability model. I'd justify it by
the platform, not by a single job.

**Q29. "How do you upgrade a cluster without downtime for this platform?"**
Control plane first (managed), then node pools by surge/blue-green: cordon and drain
nodes, which respects PDBs (the API keeps `minAvailable`), Jobs get evicted with
`DisruptionTarget` and rerun idempotently (or schedule upgrades outside the batch
window), check deprecated APIs beforehand with kubeconform against the target version
(`-kubernetes-version`) or tools like Pluto.
- *Follow-up*: "And a 1-replica Deployment with minAvailable: 1?" - The drain blocks
  forever; that's why dev uses `maxUnavailable: 1`, and prod runs at least 3 replicas.

**Q30. "How do you control cost?"**
Requests close to real usage (VPA recommendations), spot for batch, Karpenter
consolidation, scale-to-zero for idle consumers (KEDA), TTLs on finished Jobs and
SparkApplications, quotas per namespace, labels for chargeback, object storage instead
of RWX volumes, and turning off dev clusters at night.

---

## 5. Mini system design: multi-tenant batch platform on Kubernetes

**Prompt**: "Design a platform where 20 data teams run ~2,000 batch jobs per day (Python,
dbt, Spark) on Kubernetes, with fair resource sharing, cost visibility and a 07:00
freshness SLO for critical datasets."

**1. Requirements**
- Functional: submit/schedule jobs with dependencies; Spark and container jobs;
  backfills; logs and status for teams; per-team secrets and data access.
- Non-functional: fairness and quotas between teams; isolation (security + noisy
  neighbours); critical pipelines meet 07:00; cost per team; self-service via git.

**2. Estimates (state assumptions)**
- 2,000 jobs/day, 70% between 00:00 and 06:00 -> ~230 jobs/hour at peak.
- Average job 2 vCPU x 20 min; Spark jobs 20 executors x 4 vCPU x 30 min, ~100/day.
- Peak concurrent demand ~ (230 x 2 x 20/60) + Spark (~15 concurrent x 80 vCPU)
  -> roughly 150 + 1,200 = ~1,350 vCPU at peak, near zero midday: autoscaling and
  spot are essential.

**3. Architecture**

```
 git (DAGs, job specs) --> Argo CD --> per-team namespaces (quota, RBAC, netpol)
                                  |
 Airflow (KPO / SparkKubernetesOperator) --> Kueue (ClusterQueue per tier,
                                             LocalQueue per team, fair share,
                                             gang admission for Spark)
                                  |
          Karpenter NodePools: on-demand (drivers, critical), spot (executors, batch)
                                  |
 Object storage + Iceberg catalog (system of record)   ESO + workload identity
 Prometheus/kube-state-metrics, log agent -> Loki, OpenCost for chargeback
```

**4. Data model / platform objects**
- Namespace per team with labels `team`, `cost-center`; ResourceQuota + LimitRange.
- Kueue `ClusterQueue`s: `critical` (guaranteed quota, can borrow), `standard`
  (fair-share), `adhoc` (preemptible); `LocalQueue` per team namespace.
- PriorityClasses aligned with queues; Iceberg tables per data product with owners.

**5. Failure handling**
- Idempotent jobs by contract (partition overwrite); retries with podFailurePolicy;
  spot interruption -> reschedule without consuming retries; Spark decommissioning.
- Critical SLO: freshness alerts per dataset; critical queue reserved capacity and
  on-demand fallback; backfill tooling via Indexed Jobs.
- Platform: PDBs for platform components, multi-AZ node pools, etcd backups/managed
  control plane, GitOps restores.

**6. Trade-offs to mention**
- Kueue vs Volcano/YuniKorn (Kueue is Kubernetes-native job queueing; Volcano/YuniKorn
  replace parts of scheduling with richer batch policies).
- One big cluster (efficiency) vs several (blast radius, upgrade independence).
- Self-managed Spark on K8s vs EMR on EKS / Databricks for heavy Spark teams.
- Strict quotas (predictable) vs borrowing (utilisation).

---

## 6. Tie it to your experience (STAR prompts)

Fill these with *your* facts. Keep each answer to ~90 seconds.

1. **Idempotency** - "In [your pipeline], a retry after a partial failure caused
   [duplicates / missing data]. I changed the load to [partition overwrite / MERGE /
   staging + swap], which made reruns safe. Result: [incidents avoided, backfill time].
   This project's `publish()` is the same idea."
2. **Data quality gate** - "We had [bad upstream data incident] in [system]. I added
   [validation rules / thresholds / quarantine table]. Result: [caught N issues before
   consumers saw them]. Here I implemented rejects-with-reason and a reject-ratio gate."
3. **Containerising a job** - "I moved [job] from [VM cron / shared Airflow worker] to
   [container / KPO / Kubernetes Job] because [dependency conflicts / scaling].
   Challenges: [image size, permissions, secrets]. Result: [deploy time, reliability]."
4. **Resource tuning** - "[Job] was [OOMKilled / slow] because [cause]. I measured
   [metric] and changed [memory, partitions, executor sizing]. Result: [runtime or
   cost change]."
5. **Cost** - "Our [compute] cost [amount/trend]. I introduced [spot / autoscaling /
   right-sizing / TTLs]. Result: [X% saving] while keeping [SLA]."
6. **Incident / debugging** - "At [time], [pipeline] failed with [symptom]. I
   [diagnosis steps]. Root cause was [cause]. I fixed [fix] and added [alert/test] so
   it can't recur silently."
7. **Security** - "[Credential handling issue] in [system]. I moved to [secret manager
   / IAM role / workload identity] and [rotated / restricted]. Result: [no static
   keys]."

If you have not used Kubernetes at work, say so honestly and bridge: "At work I ran
[orchestrator/cloud service]; I built this project to learn how the same problems -
retries, idempotency, resource sizing, secrets - are solved on Kubernetes."

---

## 7. Red flags to avoid / phrases that signal seniority

**Red flags**
- "Kubernetes is always better" or treating it as free - ignoring ops cost.
- Confusing requests and limits, or saying limits affect scheduling.
- Checking dependencies in liveness probes.
- "Secrets are encrypted" / committing base64 secrets.
- `latest` tags, running as root "because it was easier".
- Ignoring idempotency for retried batch jobs.
- Not knowing how you'd *find out* what's wrong (no commands, no metrics).
- Calling the DuckDB-on-PVC design production-grade at scale.

**Phrases that signal seniority**
- "Exit codes are part of the contract with the platform."
- "Liveness should only fail when a restart would fix it."
- "I alert on data freshness, because a job that never runs never fails."
- "Retries are only safe because the write is idempotent and atomic."
- "Requests drive scheduling and cost; limits drive throttling and OOMs."
- "I'd measure before sizing - p95 working set plus headroom."
- "Spot is for work that's idempotent, checkpointed and eviction-aware."
- "This is the teaching version; at scale I'd move state to object storage with a table
  format."
- "Policy is enforced twice: shift-left in CI and at admission."

---

## 8. One-page cheat sheet

**Objects**: Pod (unit) | Deployment (stateless) | StatefulSet (identity+PVC) |
DaemonSet (per node) | Job (to completion) | CronJob (scheduled Jobs) | Service
(ClusterIP/NodePort/LB/headless) | Ingress / Gateway API (L7) | ConfigMap / Secret |
PV/PVC/StorageClass | HPA/VPA | PDB | NetworkPolicy | Role/RoleBinding |
ResourceQuota/LimitRange | CRD + operator.

**Architecture**: API server (only etcd client; authn -> authz -> admission) | etcd
(state, Raft) | scheduler (filter + score on requests) | controller manager
(reconcile loops) | kubelet (runs pods, probes) | kube-proxy (Service rules) | CNI
(pod network, netpol) | CSI (volumes) | CRI (containerd).

**Key numbers**: grace period 30s | CrashLoop backoff max 5m | Job backoffLimit
default 6 | exit 137 = SIGKILL/OOM, 143 = SIGTERM | `100m` = 0.1 CPU | `Mi` != `M` |
NodePort 30000-32767 | ConfigMap ~1MiB | Spark overhead 10% min 384MiB.

**Commands**

```bash
kubectl get pods -o wide -n NS                  # status, node, restarts
kubectl describe pod P -n NS                    # events, last state, exit code
kubectl logs P -n NS --previous                 # crashed container logs
kubectl get events -n NS --sort-by=.lastTimestamp
kubectl top pods -n NS --containers             # needs metrics-server
kubectl rollout status|history|undo deploy/D -n NS
kubectl create job J --from=cronjob/C -n NS     # run a CronJob now
kubectl auth can-i VERB RES --as=system:serviceaccount:NS:SA -n NS
kubectl debug -it P --image=busybox:1.36 --target=C -n NS
kubectl kustomize k8s/overlays/prod | kubeconform -strict -summary
helm template R charts/data-api -f values-prod.yaml
kind load docker-image IMG --name CLUSTER
```

**This project in one breath**: CronJob ETL (exit codes -> podFailurePolicy,
idempotent atomic publish, DQ gate) -> DuckDB/Parquet on PVC -> FastAPI Deployment
(startup/liveness/readiness, HPA, PDB, Ingress) -> SparkApplication on spot executors;
restricted PSS, default-deny netpol, least RBAC, quota; Kustomize dev/prod + Helm;
kind + Makefile + demo.sh; CI: ruff, pytest, policy validator, kubeconform, image
builds.
