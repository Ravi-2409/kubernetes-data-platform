# 11 - Glossary

> Short, precise definitions of every term used in this repo. Where useful, the file
> that demonstrates the concept is named in brackets.

## A - C

- **Admission controller** - API server plug-in that mutates or validates objects
  after authorization, before storage (LimitRanger, ResourceQuota, PodSecurity,
  webhooks such as Kyverno/Gatekeeper).
- **Affinity (node / pod)** - scheduling rules that attract pods to nodes with certain
  labels, or towards/away from other pods. *Required* rules filter, *preferred* rules
  score. [`overlays/prod/patches/etl-cronjob-spot.yaml`]
- **Annotation** - non-identifying key/value metadata for tools (not used for
  selection). [`prometheus.io/scrape` in `api-deployment.yaml`]
- **API server (kube-apiserver)** - the cluster's front door and only client of etcd.
- **Argo CD / Flux** - GitOps controllers that sync cluster state from git.
- **Atomic publish** - make new data visible in one indivisible step (here
  `os.replace` of a fully written file). [`src/shipdata/etl/load.py`]
- **Backoff (exponential)** - increasing delay between retries: CrashLoopBackOff for
  containers, Job pod retries (10s, 20s, 40s ... up to 6 min).
- **backoffLimit / backoffLimitPerIndex** - number of retries before a Job (or one
  index of an Indexed Job) is marked failed.
- **BestEffort / Burstable / Guaranteed** - the three QoS classes derived from
  requests and limits; decide eviction order.
- **Capabilities (Linux)** - root's privileges split into units (`NET_ADMIN`,
  `CHOWN`...); we drop ALL.
- **cert-manager** - controller that obtains and renews TLS certificates (e.g. Let's
  Encrypt) for Ingresses/Gateways.
- **cgroups** - kernel feature that limits and accounts CPU, memory, PIDs, I/O for a
  group of processes; enforces Kubernetes limits.
- **Cluster Autoscaler** - adds/removes nodes in predefined node groups based on
  pending pods and utilisation.
- **ClusterIP** - default Service type: a virtual IP reachable inside the cluster.
- **CNI (Container Network Interface)** - plugin standard for pod networking (Calico,
  Cilium, Flannel, VPC CNI); enforces NetworkPolicy if it supports it.
- **ConfigMap** - object holding non-secret configuration. [`k8s/base/configmap.yaml`]
- **Container** - an isolated process (namespaces + cgroups) running from an image.
- **containerd / CRI-O** - container runtimes implementing the CRI.
- **Control plane** - API server, etcd, scheduler, controller manager (+ cloud
  controller manager).
- **Controller** - a reconciliation loop that drives actual state toward desired
  state for one resource type.
- **CoreDNS** - cluster DNS; resolves `<svc>.<ns>.svc.cluster.local`.
- **CRD (CustomResourceDefinition)** - registers a new API type (e.g.
  `SparkApplication`, `ServiceMonitor`).
- **CRI (Container Runtime Interface)** - the API kubelet uses to talk to runtimes.
- **CronJob** - creates Jobs on a cron schedule. [`k8s/base/etl-cronjob.yaml`]
- **CSI (Container Storage Interface)** - plugin standard for storage drivers.

## D - H

- **DaemonSet** - runs one pod per (matching) node; log/metrics agents.
- **Data-quality gate** - a rule that fails a pipeline run when data is too bad
  (here: reject ratio above `SHIPDATA_MAX_REJECT_RATIO`, exit 4).
- **Deployment** - manages ReplicaSets for stateless apps; rolling updates and
  rollbacks. [`k8s/base/api-deployment.yaml`]
- **Digest** - immutable content hash identifying an image (`@sha256:...`).
- **DisruptionTarget** - pod condition set when a pod is being evicted/preempted;
  used by `podFailurePolicy` to not count such failures.
- **Distroless** - images with only the app and its runtime, no shell or package
  manager.
- **Dynamic allocation (Spark)** - Spark adds/removes executors based on pending
  tasks; on Kubernetes needs shuffle tracking.
- **emptyDir** - pod-lifetime scratch volume. [`/tmp` mounts]
- **EndpointSlice** - list of ready pod IPs/ports backing a Service.
- **etcd** - consistent key-value store holding all cluster state.
- **Eviction** - kubelet- or API-initiated removal of a pod (node pressure, drain,
  preemption). Voluntary evictions respect PDBs.
- **External Secrets Operator (ESO)** - syncs secrets from external managers into
  Kubernetes Secrets. [`k8s/examples/externalsecret.yaml`]
- **Finalizer** - a marker that blocks deletion until a controller finishes cleanup.
- **fsGroup** - pod security setting that makes mounted volumes group-owned by a GID.
- **Gang scheduling** - schedule all pods of a job together or none (Volcano,
  YuniKorn, Kueue); prevents partial-allocation deadlocks.
- **Gateway API** - successor to Ingress: `GatewayClass`, `Gateway`, `HTTPRoute`.
  [`k8s/examples/httproute.yaml`]
- **GitOps** - git is the source of truth; an in-cluster agent applies it.
- **Headless Service** - `clusterIP: None`; DNS returns pod IPs directly.
- **Helm / chart / release** - package manager; a chart is a templated package; a
  release is one installed instance with revision history. [`charts/data-api`]
- **HPA (HorizontalPodAutoscaler)** - scales replicas from metrics.
  [`k8s/base/api-hpa.yaml`]

## I - N

- **Idempotent** - running the same operation twice yields the same result; mandatory
  for retried batch jobs.
- **Image / layer** - read-only template made of content-addressed filesystem layers
  plus config.
- **imagePullPolicy** - `IfNotPresent`, `Always` or `Never`; controls registry pulls.
- **Indexed Job** - Job where each pod gets `JOB_COMPLETION_INDEX`; good for
  partitioned work and backfills. [`k8s/jobs/etl-backfill-job.yaml`]
- **Ingress / Ingress controller** - L7 HTTP routing object and the proxy that
  implements it. [`k8s/base/api-ingress.yaml`]
- **Init container** - runs to completion before app containers start.
- **IRSA / Workload Identity** - map a ServiceAccount to a cloud IAM role so pods get
  short-lived cloud credentials without keys.
- **Job** - runs pods until a number of them succeed.
- **Karpenter** - node autoscaler that provisions right-sized instances directly from
  pending pods' needs and consolidates nodes.
- **KEDA** - event-driven autoscaler (queues, lag, Prometheus), supports scale to
  zero; `ScaledObject`, `ScaledJob`.
- **kind** - Kubernetes in Docker; local clusters. [`k8s/kind-config.yaml`]
- **kube-proxy** - node component programming Service routing (iptables/IPVS/
  nftables).
- **kube-scheduler** - assigns pods to nodes (filter, then score) using requests.
- **kube-state-metrics** - exports object state (Jobs, CronJobs, Deployments) as
  Prometheus metrics.
- **kubeconform** - validates manifests against Kubernetes/CRD JSON schemas.
- **kubelet** - node agent that runs pods, probes and reports status.
- **KubernetesExecutor** - Airflow executor running each task in its own pod.
- **KubernetesPodOperator (KPO)** - Airflow operator launching a pod from any image
  for one task. [`airflow/dags/shipdata_k8s_pipeline.py`]
- **Kustomize / base / overlay / patch** - template-free customisation of YAML;
  overlays patch a shared base. [`k8s/overlays/*`]
- **Label / selector** - identifying key/values and the queries that match them.
- **LimitRange** - per-container defaults and bounds in a namespace.
- **Liveness / readiness / startup probe** - restart if wedged / route traffic only
  when ready / protect slow starts.
- **memoryOverhead (Spark)** - non-heap memory added to the executor/driver pod limit.
- **Namespace** - scope for names, RBAC, quotas and policies.
- **NetworkPolicy** - pod-level traffic allow-lists enforced by the CNI.
  [`k8s/base/networkpolicy.yaml`]
- **Node / node pool** - a worker machine / a group of identically configured nodes.

## O - R

- **OCI** - Open Container Initiative: image, runtime and distribution specs.
- **OOMKilled** - container killed for exceeding its memory limit (exit 137).
- **Operator** - controller + CRD encoding operational knowledge (Spark Operator,
  Strimzi, Flink operator, CloudNativePG).
- **PersistentVolume (PV) / PersistentVolumeClaim (PVC)** - a piece of storage / a
  namespaced request for it. [`k8s/base/pvc.yaml`]
- **Pod** - smallest deployable unit: one or more containers sharing network and
  volumes.
- **PodDisruptionBudget (PDB)** - limits voluntary disruptions of a set of pods.
  [`k8s/base/api-pdb.yaml`]
- **podFailurePolicy** - Job rules acting on exit codes or pod conditions (FailJob,
  FailIndex, Ignore, Count).
- **Pod Security Standards / Admission** - privileged/baseline/restricted profiles,
  enforced per namespace by labels.
- **preStop hook** - command run before SIGTERM; used to drain traffic.
- **PriorityClass** - pod priority; higher-priority pods can preempt lower ones.
- **Prometheus / ServiceMonitor / PrometheusRule** - metrics system and its Operator's
  scrape and alerting CRDs. [`k8s/observability/`]
- **QoS class** - see BestEffort / Burstable / Guaranteed.
- **RBAC** - Role/ClusterRole + RoleBinding/ClusterRoleBinding authorization.
  [`k8s/base/rbac.yaml`]
- **Reconciliation loop** - observe, diff, act; the pattern behind every controller.
- **Registry** - server storing images (GHCR, ECR, Artifact Registry, Harbor).
- **ReplicaSet** - keeps N identical pods running; owned by a Deployment.
- **Requests / limits** - reserved resources for scheduling / hard caps enforced by
  cgroups.
- **ResourceQuota** - total resource caps per namespace.
  [`k8s/base/resourcequota.yaml`]
- **Rolling update** - gradual replacement of pods governed by `maxSurge` and
  `maxUnavailable`.

## S - Z

- **Sealed Secrets** - encrypt Secrets with a cluster public key so they can be
  committed.
- **seccomp** - kernel syscall filter; `RuntimeDefault` is the runtime's safe profile.
- **Secret** - object for sensitive values; base64-encoded, not encrypted by default.
- **securityContext** - pod/container security settings (user, capabilities,
  read-only root filesystem, seccomp).
- **Service** - stable virtual IP/DNS for a set of pods (ClusterIP, NodePort,
  LoadBalancer, ExternalName, headless).
- **ServiceAccount** - in-cluster identity for pods.
- **Sidecar** - helper container in the same pod (proxy, log shipper).
- **SparkApplication** - Spark Operator CRD describing a Spark job.
  [`k8s/spark/sparkapplication.yaml`]
- **Spot / preemptible nodes** - discounted, reclaimable capacity; good for idempotent
  batch.
- **StatefulSet** - pods with stable identity and per-replica storage.
- **StorageClass** - template for dynamic volume provisioning (driver, parameters,
  reclaim policy, binding mode).
- **Strimzi** - Kafka operator (`Kafka`, `KafkaTopic`, `KafkaUser`, `KafkaConnect`).
- **Taint / toleration** - node-side repellent and pod-side permission to ignore it.
- **Topology spread constraints** - spread replicas across zones/nodes within a
  `maxSkew`.
- **ttlSecondsAfterFinished** - auto-delete finished Jobs after N seconds.
- **VPA (VerticalPodAutoscaler)** - recommends or applies right-sized requests.
- **Volcano / YuniKorn / Kueue** - batch scheduling and queueing systems for
  Kubernetes.
- **Workload identity** - see IRSA.

## Numbers worth remembering

| Item | Value |
|---|---|
| Default `terminationGracePeriodSeconds` | 30 s |
| CrashLoopBackOff max delay | 5 min |
| Job default `backoffLimit` | 6 |
| Job pod retry backoff cap | 6 min |
| CronJob missed-schedule cutoff | 100 missed starts |
| ConfigMap / Secret size limit | ~1 MiB |
| NodePort range | 30000-32767 |
| Exit 137 / 143 | SIGKILL (OOM) / SIGTERM |
| Spark default memoryOverhead | 10%, min 384 MiB |
| `100m` CPU | 0.1 core |
