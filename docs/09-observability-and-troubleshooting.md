# 09 - Observability and Troubleshooting

> Goal: know what to measure and log for APIs and batch jobs on Kubernetes, and have a
> systematic, command-by-command playbook for the failures you will meet:
> CrashLoopBackOff, OOMKilled, Pending, ImagePullBackOff, failing Jobs and more.

## 1. The three signals

| Signal | Question | In this repo |
|---|---|---|
| Metrics | how much / how fast / how often? | `/metrics`, kube-state-metrics |
| Logs | what exactly happened? | JSON lines to stdout |
| Traces | where did the time go across services? | (extension: OpenTelemetry) |

Plus **Kubernetes events** (`kubectl get events`) - the cluster's own log of
scheduling, pulling, killing and probe failures. Events are kept only ~1 hour by
default; ship them (event exporter) if you need history.

## 2. Metrics with Prometheus

Prometheus **pulls** (scrapes) metrics over HTTP from targets it discovers through the
Kubernetes API. Two discovery styles, both in this repo:

1. **Annotations** on the pod template (`k8s/base/api-deployment.yaml`):
   `prometheus.io/scrape: "true"`, `prometheus.io/port: "8080"`,
   `prometheus.io/path: /metrics`. A convention, honoured by scrape configs that use
   `kubernetes_sd_configs` + relabelling (common in plain Prometheus/agent setups).
2. **ServiceMonitor** (`k8s/observability/servicemonitor.yaml`) - a Prometheus
   Operator CRD: "scrape Services with these labels on the port named `http`". The
   `release: kube-prometheus-stack` label must match the Prometheus object's
   `serviceMonitorSelector`, a very common "why isn't it scraped?" cause. `PodMonitor`
   is the pod-level equivalent (useful for Jobs, which have no Service).

What the API exposes (`src/shipdata/api/metrics.py`):

```
shipdata_http_requests_total{method="GET",route="/v1/hubs",status="200"} 42
shipdata_http_request_duration_seconds_bucket{route="/v1/hubs",le="0.1"} 40
shipdata_http_request_duration_seconds_sum{route="/v1/hubs"} 1.92
shipdata_http_request_duration_seconds_count{route="/v1/hubs"} 42
```

That's the **RED** method for services: **R**ate, **E**rrors, **D**uration. Note the
`route` label uses the *template* (`/v1/shipments/{shipment_id}`), not the raw path:
raw IDs would create one time series per shipment - a **cardinality explosion** that
can take Prometheus down. A test guards this
(`tests/test_api.py::test_metrics_use_route_templates_not_raw_paths`).

Useful PromQL:

```
# p95 latency per route
histogram_quantile(0.95,
  sum by (route, le) (rate(shipdata_http_request_duration_seconds_bucket[5m])))
# error ratio
sum(rate(shipdata_http_requests_total{status=~"5.."}[5m]))
  / sum(rate(shipdata_http_requests_total[5m]))
# CPU throttling of the API containers
rate(container_cpu_cfs_throttled_periods_total{container="api"}[5m])
  / rate(container_cpu_cfs_periods_total{container="api"}[5m])
```

For resources use **USE**: **U**tilisation, **S**aturation, **E**rrors -
`container_memory_working_set_bytes` vs limit (what the OOM killer looks at), CPU usage
vs request, throttling, restarts.

### Monitoring batch jobs

Batch jobs are short-lived; scraping them is unreliable. Monitor them from the
**outside**:

- **kube-state-metrics** turns object state into metrics:
  `kube_job_status_failed`, `kube_job_status_succeeded`,
  `kube_cronjob_status_last_successful_time`, `kube_pod_container_status_restarts_total`,
  `kube_pod_container_status_last_terminated_reason`.
- **Data freshness SLO**: alert when the last successful ETL is older than 26 hours
  (`ShipmentsEtlStale` in `k8s/observability/prometheusrule.yaml`). This also catches a
  CronJob that silently *never ran* - which "job failed" alerts can't.
- **Business/data metrics**: our `etl_runs` table records rows in, loaded, rejected and
  duplicates per run; `/v1/runs/latest` exposes the last run. A sudden jump in the
  reject ratio is a data-quality signal. For push-style metrics from jobs, use the
  Pushgateway sparingly or OpenTelemetry.

Alerts in the repo: high 5xx ratio, no available API replicas, ETL Job failed, ETL
stale, container OOMKilled. Alert on **symptoms users feel** (errors, latency,
staleness) and page only for those; ticket for the rest.

## 3. Logging

Containers log to **stdout/stderr**. The container runtime writes those streams to
files on the node (`/var/log/containers/...`), the kubelet rotates them, and a node
agent **DaemonSet** (Fluent Bit, Vector, the OpenTelemetry Collector, or the cloud's
agent) tails them, adds Kubernetes metadata (namespace, pod, labels) and ships them to
a backend (Loki, Elasticsearch/OpenSearch, CloudWatch, Cloud Logging).

```
 app -> stdout -> /var/log/containers/*.log -> Fluent Bit (DaemonSet) -> Loki/ES/...
```

Our logs are structured JSON (`src/shipdata/logging_utils.py`):

```json
{"ts": "...", "level": "INFO", "logger": "shipdata.etl", "msg": "validation finished",
 "run_id": "1091f14eb57a", "run_date": "2026-11-29", "rows_in": 2035,
 "rejected": 51, "duplicates_dropped": 34, "reject_ratio": 0.0251}
```

Practices: one event per line, a `run_id`/request ID to correlate, consistent field
names, levels used meaningfully, no secrets or PII, no probe spam (our middleware skips
`/healthz`, `/readyz`, `/metrics`). Logs of a deleted pod are gone from the node -
that's why central shipping matters, and why failed Job pods are kept
(`restartPolicy: Never`, history limits) for `kubectl logs`.

## 4. Troubleshooting method

```
 1. What is the symptom?       kubectl get pods -o wide   (STATUS, RESTARTS, NODE)
 2. What does K8s say?         kubectl describe pod <p>   (Events at the bottom!)
 3. What does the app say?     kubectl logs <p> [-c container] [--previous]
 4. What does the node say?    kubectl describe node <n>; kubectl top node
 5. What changed?              kubectl rollout history; git log; recent deploys
```

Handy commands:

```bash
kubectl -n shipdata-dev get pods -o wide
kubectl -n shipdata-dev get events --sort-by=.lastTimestamp
kubectl -n shipdata-dev describe pod <pod>
kubectl -n shipdata-dev logs <pod> --previous            # the crashed instance
kubectl -n shipdata-dev logs job/<job-name>
kubectl -n shipdata-dev get pod <pod> -o yaml | less       # full spec + status
kubectl -n shipdata-dev top pods --containers
kubectl -n shipdata-dev exec -it <pod> -- sh               # if the image has a shell
kubectl -n shipdata-dev debug -it <pod> --image=busybox:1.36 --target=api
kubectl -n shipdata-dev port-forward svc/data-api 8080:80
kubectl -n shipdata-dev get endpointslices -l kubernetes.io/service-name=data-api
```

`kubectl debug` adds an **ephemeral container** to a running pod (sharing its process
namespace with `--target`) - essential for slim/distroless images without a shell.

## 5. Failure playbook

### CrashLoopBackOff

The container starts, exits, and the kubelet restarts it with exponential backoff
(10s, 20s, 40s... up to 5 minutes). It is a *symptom*, not a cause.

```bash
kubectl logs <pod> --previous          # why did the LAST run exit?
kubectl describe pod <pod>             # Last State: Terminated, Reason, Exit Code
```

| Exit code | Usually means |
|---|---|
| 1 / 2 | application error / bad CLI or config |
| 126 / 127 | command not executable / not found (wrong entrypoint) |
| 137 | SIGKILL: OOMKilled or killed after grace period / liveness |
| 139 | segfault (native library, architecture mismatch) |
| 143 | SIGTERM: graceful stop (normal on shutdown) |

Common causes: missing env var/Secret key (app exits at startup), wrong command,
can't write to a read-only filesystem (add an `emptyDir`), permission denied on a volume
(`fsGroup`), a **liveness probe that is too aggressive** (app is killed before it
finishes starting - use a startup probe), or a dependency checked in liveness.

### OOMKilled

`Last State: Terminated, Reason: OOMKilled, Exit Code: 137`. The container exceeded
its **memory limit** (or the node ran out and the kernel picked it).

```bash
kubectl describe pod <pod> | grep -A5 "Last State"
kubectl top pod <pod> --containers
# Prometheus: container_memory_working_set_bytes vs the limit, over time
```

Fixes, in order of preference: understand the growth (bigger input partition? a join
exploding? pandas copies?), process in chunks / stream / push work into DuckDB SQL
instead of pandas, then raise the limit (and request) based on measured peak. For
Spark: raise `memoryOverhead`, reduce `spark.executor.cores` per executor, increase
partitions. For JVMs: make heap (`-XX:MaxRAMPercentage`) leave room for non-heap.
Note: a pod *evicted* for node memory pressure shows `Evicted`, not OOMKilled.

### Pending

The pod is not scheduled (or its volume isn't ready).

```bash
kubectl describe pod <pod>     # Events: FailedScheduling ... reason
```

| Event message | Cause / fix |
|---|---|
| `Insufficient cpu` / `memory` | requests too big, or cluster full -> scale nodes |
| `didn't tolerate taint` | add toleration or use another pool |
| `didn't match node affinity/selector` | fix labels/affinity |
| `unbound immediate PersistentVolumeClaims` | PVC Pending: StorageClass? |
| `volume node affinity conflict` | zonal disk in another zone |
| `Too many pods` | node pod limit (IP/CNI capacity) |

With Cluster Autoscaler/Karpenter, a Pending pod should trigger scale-up - if not,
check the autoscaler's logs (max nodes reached? no instance type fits the request?).
If **no pod exists at all**, check the controller: `kubectl describe rs` or
`kubectl describe job` - quota exceeded or PodSecurity violations are reported there.

### ImagePullBackOff / ErrImagePull

```bash
kubectl describe pod <pod>     # Failed to pull image "...": <reason>
```

- `not found` / `manifest unknown` - typo in name or tag, or the tag was never pushed.
- `unauthorized` / `denied` - missing `imagePullSecrets` or node registry permissions.
- On **kind**: the image was not loaded (`kind load docker-image ...`) or
  `imagePullPolicy: Always` forces a registry pull.
- `no match for platform` - built for arm64, node is amd64 (use `buildx` multi-arch).
- Rate limits (Docker Hub anonymous pulls) - use a mirror / authenticated pulls.

### Running but not Ready / Service returns 503

```bash
kubectl describe pod <pod>     # Readiness probe failed: HTTP probe failed ... 503
kubectl get endpointslices -l kubernetes.io/service-name=data-api
```

In this project the first deploy *intentionally* shows this: `/readyz` returns 503 until
the ETL writes the warehouse. Generally: dependency down, wrong probe path/port,
Service selector not matching pod labels (empty endpoints), `targetPort` name typo,
NetworkPolicy blocking the ingress controller.

### Jobs that fail or never finish

```bash
kubectl get jobs; kubectl describe job <job>   # BackoffLimitExceeded? DeadlineExceeded?
kubectl get pods -l job-name=<job>     # one pod per attempt (restartPolicy: Never)
kubectl logs <failed-pod>
```

- `BackoffLimitExceeded`: all retries failed - read the first failure's logs.
- `DeadlineExceeded`: `activeDeadlineSeconds` hit - job slow or stuck.
- `PodFailurePolicy` reason: our policy failed fast on exit 2/4 - fix config or data.
- CronJob didn't create a Job: `suspend: true`? `concurrencyPolicy: Forbid` with a
  stuck previous run? Missed `startingDeadlineSeconds`? Check
  `kubectl describe cronjob` events and `lastScheduleTime`.

### "The job is 3x slower today"

Work from data to infrastructure: input volume (rows in `etl_runs`), skew (one hub much
bigger?), CPU throttling (limit too low vs more data), memory near limit (GC/swapping
pressure in JVMs), node placement (landed on a smaller/spot instance type, noisy
neighbour), storage throughput (network volume IOPS/burst credits exhausted), retries
hidden inside the run (exit 3 backoff), upstream source slower. Compare against the
last good run, change one thing at a time.

### Other frequent ones

- `CreateContainerConfigError`: referenced ConfigMap/Secret or key doesn't exist.
- `ContainerCreating` for long: volume attach (`Multi-Attach error` for RWO), CNI IP
  exhaustion, slow image pull.
- `Terminating` forever: finalizers, or the node is gone (`--force --grace-period=0`
  only as a last resort for stateless pods).
- `Evicted`: node pressure (disk or memory); check node conditions.
- DNS failures: NetworkPolicy missing DNS egress, CoreDNS overloaded.

## Check yourself

1. Why is "CrashLoopBackOff" not a root cause, and which two commands find the cause?
2. Exit code 137 - what are the two most likely reasons?
3. A pod is Pending with `0/3 nodes are available: 3 Insufficient memory`. Options?
4. Why monitor `kube_cronjob_status_last_successful_time` instead of only Job failures?
5. Why must the `route` metric label be the route template?
6. A Deployment shows 0 pods and no Pending pods. Where do you look?

**Answers**

1. It only says "the container keeps exiting". `kubectl logs --previous` (app's last
   words) and `kubectl describe pod` (exit code, reason, events).
2. OOMKilled (memory limit) or SIGKILL after the grace period/failed liveness probe.
3. Lower the memory request if it's oversized, free capacity, add nodes (or let the
   autoscaler, checking its max), or use a pool with larger instances.
4. A CronJob that never runs (suspended, controller issue, missed deadline) produces
   no failed Job; freshness catches "nothing happened".
5. Raw paths with IDs create unbounded label values -> one time series per ID ->
   memory blow-up in Prometheus (cardinality explosion).
6. `kubectl describe rs` / `kubectl get events`: admission errors such as exceeded
   ResourceQuota or a PodSecurity violation are reported on the ReplicaSet.
