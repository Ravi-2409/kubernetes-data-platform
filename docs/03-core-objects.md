# 03 - Core Objects and When to Use Each

> Goal: know every workload and networking object a data platform uses, what problem
> each solves, and how to choose between them. Each section points at the manifest in
> this repo that uses it.

## 1. The object model in 60 seconds

Every Kubernetes object has the same shape:

```yaml
apiVersion: apps/v1          # API group + version
kind: Deployment             # type
metadata:                    # identity: name, namespace, labels, annotations
  name: data-api
  labels: {app.kubernetes.io/name: data-api}
spec: {...}                  # desired state (you write it)
status: {...}                # observed state (controllers write it)
```

**Labels** are key/value tags used for *selection* (Services find pods by labels,
Deployments own pods by labels). **Annotations** are non-identifying metadata for tools
(e.g. `prometheus.io/scrape`). This repo uses the recommended labels
`app.kubernetes.io/name`, `/component`, `/part-of`, `/managed-by`; the validator
requires `app.kubernetes.io/name` on everything.

```
 CronJob --creates--> Job --creates--> Pod(s)
 Deployment --creates--> ReplicaSet --creates--> Pod(s)
 StatefulSet --creates--> Pod-0, Pod-1, ... (+ one PVC each)
 DaemonSet --creates--> one Pod per node
 Service --selects--> ready Pods (via EndpointSlices)
 Ingress / HTTPRoute --routes to--> Service
```

## 2. Pod

The smallest deployable unit: **one or more containers** that share a network
namespace (same IP, talk over `localhost`), can share volumes, and are always
scheduled together on one node.

- Use multiple containers only for tightly coupled helpers: **sidecars** (log shipper,
  proxy), **init containers** (run to completion before the app starts, e.g. wait for
  a schema migration). Kubernetes 1.29+ has native sidecars (init containers with
  `restartPolicy: Always`) that start before and stop after the main container.
- Pods are **ephemeral and disposable**. Their IP changes on recreation. Never create
  bare pods for long-running apps - nothing recreates them if the node dies. Use a
  controller.

Pod phases: `Pending` (accepted, not yet running: scheduling or image pull),
`Running`, `Succeeded`, `Failed`, `Unknown`. Container states: `Waiting` (with a reason
like `ImagePullBackOff`, `CrashLoopBackOff`), `Running`, `Terminated` (with a reason like
`Completed`, `Error`, `OOMKilled` and an exit code).

## 3. ReplicaSet

Keeps N identical pods running. You almost never create one directly; a Deployment
creates one per pod-template version. Seeing several ReplicaSets for one Deployment is
normal - old ones are kept (scaled to 0) for rollbacks (`revisionHistoryLimit: 5`).

## 4. Deployment - stateless services

Use for anything stateless and long-running: APIs, web apps, workers reading a queue.
Our `k8s/base/api-deployment.yaml` is the reference.

**Rolling updates.** Changing the pod template (new image tag, env var) creates a new
ReplicaSet and shifts pods over gradually:

```
maxSurge: 1, maxUnavailable: 0, replicas: 2

 old RS: [A][A]        new RS: []          start
 old RS: [A][A]        new RS: [B]         surge one new pod
 old RS: [A]           new RS: [B]         B Ready -> remove one old
 old RS: [A]           new RS: [B][B]
 old RS: []            new RS: [B][B]      done
```

A new pod counts as available only after its **readiness probe** passes, so a broken
version stalls the rollout instead of taking the service down. Commands:

```bash
kubectl -n shipdata-dev rollout status deploy/data-api
kubectl -n shipdata-dev rollout history deploy/data-api
kubectl -n shipdata-dev rollout undo deploy/data-api          # back to previous RS
kubectl -n shipdata-dev rollout restart deploy/data-api       # e.g. after ConfigMap edit
```

`strategy: Recreate` kills all old pods first - only for apps that cannot run two
versions at once. Canary and blue/green need extra tooling (Argo Rollouts, Flagger, a
service mesh or Gateway API traffic splitting).

The `selector` is **immutable**. Keep it to stable labels (never include a version),
which is why the Kustomize `labels` transformer uses `includeSelectors: false`.

## 5. StatefulSet - stateful, identity-bearing apps

Use when each replica needs a **stable identity** and **its own storage**: databases,
Kafka brokers, ZooKeeper, Elasticsearch, Trino coordinators with local state.

- Stable names: `kafka-0`, `kafka-1`, ... (not random hashes)
- Stable DNS via a **headless Service**: `kafka-0.kafka.ns.svc.cluster.local`
- `volumeClaimTemplates`: one PVC per replica that **follows** the replica across
  reschedules and is *not* deleted on scale-down (data safety)
- Ordered, one-at-a-time startup, scaling and rolling updates (configurable)

For a data platform, the usual advice: run stateful systems through an **operator**
(Strimzi for Kafka, CloudNativePG for Postgres) which uses StatefulSets (or its own pod
management) underneath and adds failover, backups and upgrades - or use the managed
cloud service. We have no StatefulSet here: the warehouse is a file on a PVC written by
a batch Job, and the API is stateless.

## 6. DaemonSet - one pod per node

Use for node-level agents: log shippers (Fluent Bit, Vector), metrics agents
(node-exporter), CNI and CSI plugins, security agents. New nodes automatically get a
copy. Tolerations decide whether it also runs on tainted nodes (control plane, GPU,
spot pools).

## 7. Job - run to completion

A Job runs pods until a number of them **succeed**. It is the right object for batch
work: ETL runs, backfills, migrations, model training. Key fields (all used in
`k8s/base/etl-cronjob.yaml` and `k8s/jobs/etl-backfill-job.yaml`):

| Field | Meaning |
|---|---|
| `completions` / `parallelism` | how many successes needed / at once |
| `backoffLimit` | retries before the Job is Failed (default 6) |
| `activeDeadlineSeconds` | wall-clock timeout for the whole Job |
| `ttlSecondsAfterFinished` | auto-delete Job + pods after finishing |
| `podFailurePolicy` | act on exit codes / pod conditions |
| `completionMode: Indexed` | each pod gets `JOB_COMPLETION_INDEX` |
| `backoffLimitPerIndex` | retries counted per index (1.33 GA) |

`restartPolicy` must be `Never` or `OnFailure`:

- `OnFailure`: the kubelet restarts the *container* in the same pod (cheaper, keeps
  the pod's node and volumes, but logs of the failed attempt are harder to find).
- `Never`: each retry is a *new pod* (clean environment, failed pods remain for
  `kubectl logs`). Required for `podFailurePolicy`.

**podFailurePolicy** is the senior feature here. Our ETL exits with code 2 for bad
config and 4 for a failed data-quality gate (`src/shipdata/etl/job.py`). Retrying those
just burns 3 more attempts and delays the page to a human, so the policy fails the Job
immediately. Exit 3 (input not landed yet) and 1 (unexpected) are retried with
exponential backoff (10s, 20s, 40s... capped at 6 minutes). Evictions from a node drain
or spot reclaim (`DisruptionTarget` condition) are ignored, i.e. retried *without*
consuming `backoffLimit`. A unit test
(`tests/test_etl_job.py::test_exit_codes_match_cronjob_pod_failure_policy`) keeps the
manifest and the code in sync.

**Indexed Jobs** for backfills: `k8s/jobs/etl-backfill-job.yaml` runs 7 completions;
pod N reads `JOB_COMPLETION_INDEX=N` and processes `end_date - N days`
(`resolve_run_date` in `src/shipdata/config.py`). Parallelism is 1 because DuckDB
allows a single writer; with partitioned Parquet/Iceberg on object storage you would
run all 7 days in parallel.

**Idempotency is mandatory.** A Job pod may run more than once for the same work (retry
after a partial failure, node loss after the work finished but before success was
recorded). Our load step deletes and re-inserts the `run_date` partition in one
transaction and publishes atomically, so a rerun gives the same result.

## 8. CronJob - scheduled Jobs

Creates a Job from `jobTemplate` on a cron `schedule`. Our nightly ETL:

```yaml
schedule: "30 2 * * *"
timeZone: "Etc/UTC"            # without it, the controller's local zone is used
concurrencyPolicy: Forbid      # Allow (default) | Forbid | Replace
startingDeadlineSeconds: 3600
successfulJobsHistoryLimit: 3
failedJobsHistoryLimit: 5
```

- `concurrencyPolicy: Forbid` skips a tick if yesterday's run is still going.
  `Replace` kills the running one. `Allow` (default) can run two ETLs at once against
  the same table - a classic data-corruption bug.
- `startingDeadlineSeconds`: if the controller was down at 02:30 and comes back at
  03:00, it still starts the run (within 1h). Note: if more than 100 schedules are
  missed the CronJob stops scheduling, another reason to set this.
- History limits vs `ttlSecondsAfterFinished`: the TTL deletes finished Jobs after a
  day even if the history limit would keep them - choose consciously.
- Kubernetes CronJobs guarantee "approximately once"; the Job may be created twice or
  not at all in rare cases. Idempotency covers the first; the `ShipmentsEtlStale`
  alert (`k8s/observability/prometheusrule.yaml`) covers the second.

CronJob vs Airflow: a CronJob is perfect for one independent scheduled task. Once you
need dependencies between tasks, backfills by logical date, SLAs, retries per task and
a UI, use an orchestrator (Airflow, Dagster, Argo Workflows) - which can still run each
task as a pod (doc 07).

## 9. Probes - how Kubernetes knows a pod is healthy

| Probe | Question | On failure |
|---|---|---|
| startup | has the app finished starting? | kill + restart after threshold |
| liveness | is the process wedged? | restart the container |
| readiness | should it get traffic now? | remove from Service endpoints |

Rules used in `api-deployment.yaml` and `src/shipdata/api/main.py`:

- **Liveness must not check dependencies.** `/healthz` only proves the event loop
  answers. If it checked the warehouse, a missing file would restart every replica in
  a loop - restarting can't create the file.
- **Readiness may check dependencies.** `/readyz` queries DuckDB; failing it removes
  the pod from load balancing but keeps it running.
- **Startup probes protect slow starters** (JVMs, large model loads): liveness is
  disabled until startup succeeds, so you don't need a huge `initialDelaySeconds`.
- Keep probes cheap, with timeouts shorter than the period.

Graceful shutdown sequence when a pod is deleted:

```
1. Pod marked Terminating; removed from EndpointSlices (asynchronously!)
2. preStop hook runs (we `sleep 5` so load balancers catch up)
3. SIGTERM to PID 1 -> uvicorn stops accepting, finishes in-flight requests
4. after terminationGracePeriodSeconds (30s) -> SIGKILL
```

## 10. Services - stable networking for changing pods

A Service gives a set of pods (chosen by `selector`) a stable virtual IP and DNS name.

| Type | Reachable from | Typical use |
|---|---|---|
| ClusterIP | inside the cluster | default; our `data-api` |
| NodePort | `<nodeIP>:30000-32767` | rarely directly; LB building block |
| LoadBalancer | cloud LB, public/VPC | expose a TCP service directly |
| ExternalName | DNS CNAME | alias an external host |

Plus the **headless Service** (`clusterIP: None`): no virtual IP; DNS returns the pod
IPs directly - used by StatefulSets, Spark drivers and client-side load balancing.

Named ports: our Service's `targetPort: http` refers to the container port by *name*,
so the container port can change without touching the Service. Our quota sets
`services.loadbalancers: "0"` so nobody bypasses the shared Ingress with a public LB.

## 11. Ingress and Gateway API - HTTP from outside

An **Ingress** is an L7 routing rule (host + path -> Service), implemented by an
**Ingress controller** (ingress-nginx, Traefik, HAProxy, cloud controllers). One cloud
load balancer can serve many apps, with TLS termination in one place.
`k8s/base/api-ingress.yaml` routes `data-api.<host>` to `data-api:80`; the prod overlay
adds TLS with a cert-manager annotation.

Without a controller, an Ingress object does nothing. This repo uses ingress-nginx on
kind because it is the quickest local option; note that the upstream ingress-nginx
project announced its retirement (best-effort maintenance ended in March 2026), so for
new production clusters choose a maintained controller or, better, the **Gateway API**
(`Gateway` owned by the platform team + `HTTPRoute` owned by app teams), implemented by
Envoy Gateway, Cilium, Istio, NGINX Gateway Fabric, Traefik or the cloud providers.
See `k8s/examples/httproute.yaml`.

## 12. Choosing the right object - cheat table

| Workload | Object |
|---|---|
| REST/data API, dashboard, stateless worker | Deployment + Service + HPA |
| Nightly ETL / dbt run | CronJob (or orchestrator + Job/Pod) |
| One-off migration / backfill | Job (Indexed for partitions) |
| Kafka, Postgres, Elasticsearch | Operator (StatefulSets inside) |
| Log shipper / node exporter | DaemonSet |
| Spark batch | SparkApplication (operator) |
| Stream processor with state | Flink operator (FlinkDeployment) |

## Check yourself

1. Why should you never run a long-lived API as a bare Pod?
2. What is the difference between liveness and readiness failure in effect?
3. Why does our CronJob use `concurrencyPolicy: Forbid`?
4. Which exit codes make our ETL Job fail immediately, and why is exit 3 retried?
5. When would you pick a StatefulSet over a Deployment?
6. Our pod is Ready but the Ingress returns 503. Name two things to check.

**Answers**

1. Nothing recreates it if it crashes or its node dies; controllers (Deployment/
   ReplicaSet) provide self-healing, scaling and rolling updates.
2. Liveness failure restarts the container; readiness failure only removes the pod
   from Service endpoints (no restart).
3. The warehouse has a single writer; overlapping runs could race and corrupt or
   double-load data.
4. 2 (config) and 4 (data-quality gate) fail fast via `podFailurePolicy` because a
   retry cannot fix them; 3 means the input file has not landed, which may resolve by
   itself, so backoff-retry is useful.
5. When replicas need stable network identity and their own persistent volume that
   follows them (databases, brokers).
6. `kubectl get endpointslices -l kubernetes.io/service-name=data-api` (does the
   Service select the pod - label mismatch?), the Ingress host/class and controller
   logs, and the NetworkPolicy allowing the controller's namespace.
