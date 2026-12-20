# 05 - Scheduling, Resources and Autoscaling

> Goal: size containers correctly, control *where* pods run (node pools, spot nodes,
> zones), and understand the four autoscalers a data platform combines: HPA, VPA,
> Cluster Autoscaler / Karpenter and KEDA.

## 1. Requests and limits

```yaml
resources:
  requests: {cpu: 100m, memory: 128Mi}   # reserved; used by the SCHEDULER
  limits:   {cpu: 500m, memory: 256Mi}   # ceiling; enforced by the KERNEL (cgroups)
```

Units: CPU in cores (`1` = one vCPU, `100m` = 0.1 core); memory in bytes with binary
suffixes (`Mi`, `Gi`). `1G` (10^9) is not `1Gi` (2^30) - a classic typo.

| | CPU | Memory |
|---|---|---|
| Request | guaranteed share; scheduling | scheduling; eviction ranking |
| Limit exceeded | **throttled** (slowed down) | **OOMKilled** (exit 137) |
| Compressible? | yes | no |

- CPU is *compressible*: over the limit, the container is throttled per 100ms CFS
  period. Symptom: high latency, `container_cpu_cfs_throttled_periods_total` rising,
  but no restarts.
- Memory is *incompressible*: over the limit, the kernel kills the process. Symptom:
  `OOMKilled`, restarts, exit code 137 (128 + SIGKILL 9).

### The CPU-limit debate (good interview topic)

Many platform teams set **memory request = memory limit** and **no CPU limit** (CPU
request only). Reasoning: CPU limits cause throttling even when the node has idle
CPU, hurting latency, while CPU requests already guarantee each pod its fair share
under contention. Counter-arguments: predictable performance (benchmarks), noisy
neighbour containment, quota enforcement (`limits.cpu` in a ResourceQuota forces
every pod to have one). This repo sets CPU limits because the namespace quota uses
`limits.cpu` and the policy validator requires them - but you should be able to argue
both sides.

### Sizing a data workload

1. Start from measurements, not guesses: run the job, watch `kubectl top pod` or
   Prometheus (`container_memory_working_set_bytes`, CPU usage).
2. Memory request = p95-p99 observed working set + headroom; limit = request (or
   modestly above) for batch jobs whose peak is predictable.
3. For pandas: the in-memory frame is often 2-5x the CSV size; joins and `groupby`
   create copies. Our ETL requests 512Mi / limits 1Gi for ~2k rows/day - generous
   on purpose; prod raises it to 2Gi.
4. For the JVM (Spark): pod memory = heap (`spark.executor.memory`) + overhead
   (`memoryOverhead`: off-heap, Python workers, native buffers). Forgetting overhead
   is the #1 cause of executor OOMKills on Kubernetes.

## 2. QoS classes

Kubernetes derives a **Quality of Service** class from requests/limits; it decides who
is evicted first when a node runs out of memory.

| QoS class | Rule | Eviction order |
|---|---|---|
| Guaranteed | every container: requests == limits (cpu+mem) | last |
| Burstable | at least one request/limit set, not Guaranteed | middle |
| BestEffort | nothing set | first |

Our API and ETL are **Burstable** (limits > requests). Making the ETL Guaranteed
(request = limit) is reasonable for critical batch: it cannot be squeezed and is
evicted last. BestEffort pods are impossible in our namespace anyway: the
`LimitRange` injects defaults and the quota demands requests.

**Node-pressure eviction** is different from OOMKill: when a *node* runs low on memory
or disk, the kubelet evicts pods (BestEffort first, then Burstable pods using most
above their request). Evicted pods show `Status: Failed, Reason: Evicted`.

## 3. Namespace guardrails: ResourceQuota and LimitRange

`k8s/base/resourcequota.yaml`:

- **ResourceQuota** caps the namespace total (`requests.cpu: 4`, `pods: 30`,
  `count/jobs.batch: 50`, `services.loadbalancers: 0`). A pod that would exceed it is
  rejected at admission - you see the error on the *ReplicaSet/Job* events, not as a
  Pending pod.
- **LimitRange** sets per-container defaults and min/max. With a CPU/memory quota,
  pods without requests are rejected, so defaults prevent surprises.

Note how the HPA interacts: if `maxReplicas x request` exceeds the quota, the HPA will
want pods the quota refuses. The prod overlay raises the quota for exactly this reason
(`k8s/overlays/prod/patches/quota.yaml`).

## 4. Controlling placement

### nodeSelector

The simplest: run only on nodes with these labels.

```yaml
nodeSelector: {workload-class: spot}
```

### Node affinity

More expressive: `In`, `NotIn`, `Exists`, and **required** vs **preferred** rules.

```yaml
affinity:
  nodeAffinity:
    preferredDuringSchedulingIgnoredDuringExecution:   # soft
      - weight: 100
        preference:
          matchExpressions:
            - {key: workload-class, operator: In, values: [spot]}
```

"IgnoredDuringExecution" means a running pod is not evicted if the node labels change
later.

### Taints and tolerations

Affinity *attracts* pods to nodes; **taints repel** pods from nodes. A node tainted
`workload-class=spot:NoSchedule` accepts only pods that **tolerate** that taint.

```
 Node pool "spot" (tainted)          Node pool "general"
 +---------------------------+       +------------------------+
 | taint workload-class=spot |       | no taint               |
 |  [etl pod: tolerates]     |       |  [api pod] [api pod]   |
 |  [spark executor]         |       |  [ingress controller]  |
 +---------------------------+       +------------------------+
```

A toleration only *allows* a pod on the tainted node; it does not force it there. To
*steer* batch onto spot, combine a toleration with node affinity - exactly what
`k8s/overlays/prod/patches/etl-cronjob-spot.yaml` does (preferred affinity, so the ETL
still runs on general nodes if no spot capacity exists). Effects: `NoSchedule`,
`PreferNoSchedule`, `NoExecute` (also evicts running pods that don't tolerate it).
Control-plane nodes are tainted so ordinary pods stay off them; GPU pools are tainted
so only GPU jobs land there.

### Pod affinity / anti-affinity and topology spread

- **Pod anti-affinity**: "don't put two API replicas on the same node" - but it scales
  poorly and is all-or-nothing.
- **topologySpreadConstraints** (preferred today): keep the replica count difference
  between topology domains (nodes, zones) within `maxSkew`. Our base spreads across
  hostnames softly (`ScheduleAnyway`); prod adds a hard zone spread (`DoNotSchedule`)
  so losing one availability zone takes out at most a third of the API.
- **Pod affinity**: co-locate (e.g. a cache next to its consumer) - rarely needed.

### Node pools and spot / preemptible nodes

Production clusters have several **node pools** (node groups) with different machine
types, prices and taints:

| Pool | Machines | Runs |
|---|---|---|
| system | small on-demand | CoreDNS, ingress, operators |
| general | on-demand | APIs, Airflow scheduler/webserver |
| batch-spot | large spot, tainted | ETL, Spark executors |
| gpu | GPU, tainted | training / inference |

**Spot** (AWS), **Spot VMs / preemptible** (GCP) and **Spot** (Azure) nodes are 60-90%
cheaper but can be reclaimed with ~30s-2min notice. Batch is ideal for them *if*:

- jobs are **idempotent and retryable** (ours are),
- retries caused by reclaims don't exhaust `backoffLimit` (our `podFailurePolicy`
  ignores `DisruptionTarget`),
- checkpoints or small units of work limit lost progress (per-day partitions),
- Spark drivers stay on on-demand nodes (losing the driver kills the whole app) while
  executors go to spot, and decommissioning migrates shuffle data
  (`k8s/spark/sparkapplication.yaml`),
- you diversify instance types so one market's shortage doesn't stop everything.

Also: **PriorityClasses** let critical pods preempt less important ones when the
cluster is full (e.g. production API > ad-hoc notebook).

## 5. Autoscaling: four layers

```
  pod level                                    node level
  +--------------------------+                 +-----------------------------+
  | HPA: more/fewer replicas |  needs room -->  | Cluster Autoscaler/Karpenter|
  | VPA: bigger/smaller pods |                 | add/remove nodes            |
  | KEDA: scale on events,   |  unschedulable  |                             |
  |       incl. to zero      |  pods trigger   |                             |
  +--------------------------+  node scale-up  +-----------------------------+
```

### Horizontal Pod Autoscaler (HPA)

Adjusts a Deployment's/StatefulSet's `replicas` from metrics.
`k8s/base/api-hpa.yaml`: target 70% average CPU **utilization of requests**, 2-6 pods.

```
desiredReplicas = ceil( currentReplicas * currentMetric / targetMetric )
e.g. 3 pods at 140% of request, target 70%  ->  ceil(3 * 140 / 70) = 6
```

- Needs **metrics-server** (CPU/memory) or a custom/external metrics adapter
  (Prometheus Adapter, KEDA) for metrics such as requests per second or queue depth.
- Utilization is relative to *requests*: no requests, no CPU-based HPA.
- `behavior`: scale up fast, scale down slowly (`stabilizationWindowSeconds: 300`) to
  avoid flapping.
- Don't set `replicas` in git *and* use an HPA with GitOps auto-sync: the two fight.
  Either omit `replicas` (our Helm chart does when autoscaling is enabled) or let the
  HPA own it.
- HPA reacts within a minute or so, but new pods still need image pull + startup, and
  possibly a new node. Keep headroom (`minReplicas`) for spiky traffic.

### Vertical Pod Autoscaler (VPA)

Recommends or sets **requests/limits** from observed usage. Modes: `Off` (recommend
only - the safe, most common use), `Initial` (set at pod creation), `Recreate`/`Auto`
(evict pods to apply new sizes; newer Kubernetes supports in-place pod resize, which
VPA can use via `InPlaceOrRecreate`). Do not combine VPA and HPA on the *same* CPU or
memory metric - they fight. A common pattern: HPA on CPU/RPS for replicas, VPA in
`Off` mode to right-size requests periodically. VPA is great for batch jobs whose
memory needs drift as data grows.

### Cluster Autoscaler (CA)

Adds nodes when pods are **Pending because no node fits**, and removes under-used
nodes whose pods can move elsewhere. It works with predefined node groups (ASGs,
managed instance groups): it simulates "would a new node from group X fit this pod?".
Scale-down respects PDBs, so a PDB with `minAvailable: 1` on a 1-replica Deployment
blocks it forever (our dev overlay switches to `maxUnavailable: 1` for this reason).

### Karpenter

A newer node autoscaler (AWS-native, also on Azure) that skips node groups: it reads
pending pods' requirements (CPU, memory, arch, zone, spot/on-demand, taints) and
launches **right-sized instances directly**, choosing from many instance types.
`NodePool` resources define constraints (e.g. "spot or on-demand, c/m/r families,
amd64/arm64"). It also **consolidates**: replaces several half-empty nodes with fewer
cheaper ones, and handles spot interruption notices. Faster and usually cheaper than CA
for bursty batch; consolidation means more voluntary disruptions, so PDBs and
idempotent jobs matter even more (a `karpenter.sh/do-not-disrupt` annotation protects
long jobs).

### KEDA - event-driven autoscaling

KEDA (Kubernetes Event-Driven Autoscaling) scales on **external event sources**: Kafka
consumer lag, SQS/RabbitMQ queue length, Prometheus queries, cron windows, database
row counts - 60+ scalers. It creates and drives an HPA for you and adds
**scale-to-zero**: no messages, no pods.

```yaml
apiVersion: keda.sh/v1alpha1
kind: ScaledObject
metadata: {name: shipment-events-consumer}
spec:
  scaleTargetRef: {name: shipment-events-consumer}   # a Deployment
  minReplicaCount: 0
  maxReplicaCount: 20
  triggers:
    - type: kafka
      metadata:
        bootstrapServers: kafka:9092
        consumerGroup: shipment-events
        topic: shipment-events
        lagThreshold: "1000"      # ~1 replica per 1000 messages of lag
```

`ScaledJob` instead launches one Job per N messages - ideal for queue-driven batch
(e.g. one Job per uploaded file). For Kafka, more consumer replicas than partitions is
useless: partitions cap the parallelism.

### Putting it together for this platform

| Component | Scaler | Signal |
|---|---|---|
| data-api | HPA (2-12) | CPU (later: RPS via Prometheus) |
| nightly ETL | none (CronJob) | fixed schedule, right-size via VPA Off |
| Spark executors | Spark dynamic allocation | pending tasks |
| future event consumer | KEDA | Kafka lag, to zero |
| nodes | Karpenter / CA | pending pods |

## 6. Pitfalls

- No requests -> no HPA, bad bin-packing, BestEffort eviction.
- Requests far above usage -> wasted money (you pay for requested, not used,
  capacity on a full node). Requests far below -> noisy neighbours, evictions.
- Memory limit lower than the JVM/pandas peak -> OOMKilled loop.
- Hard anti-affinity with more replicas than nodes -> Pending pods.
- Spot for stateful or driver pods -> frequent full restarts.
- Scaling consumers beyond Kafka partition count.

## Check yourself

1. A container uses 2 CPU with a 1 CPU limit. What happens? What if it uses 2Gi with
   a 1Gi limit?
2. What QoS class do our API pods have, and how would you make them Guaranteed?
3. Why does the ETL CronJob need both a toleration and node affinity to land on spot?
4. HPA: 4 replicas at 105% average CPU utilization, target 70%. Desired replicas?
5. Why shouldn't VPA (Auto) and HPA both act on CPU for the same Deployment?
6. When is KEDA a better fit than HPA?

**Answers**

1. CPU: throttled to 1 core (slower, no restart). Memory: OOMKilled, exit 137,
   restarted per restartPolicy.
2. Burstable (limits > requests). Set requests equal to limits for both CPU and memory
   in every container.
3. The toleration only permits scheduling on tainted spot nodes; affinity expresses
   the preference to go there. Without affinity it may land on general nodes; without
   the toleration it can never use spot.
4. ceil(4 x 105 / 70) = ceil(6.0) = 6 (within maxReplicas).
5. They create a feedback loop: VPA raises requests, which lowers utilization, so HPA
   scales in, raising per-pod usage, and so on.
6. When load is driven by an external backlog (queue/lag/rows) rather than CPU, or
   when you want scale-to-zero for idle consumers or per-message Jobs.
