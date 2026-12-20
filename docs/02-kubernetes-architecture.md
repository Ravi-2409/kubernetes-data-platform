# 02 - Kubernetes Architecture: Control Plane, Nodes and the Reconciliation Loop

> Goal: be able to draw the Kubernetes architecture on a whiteboard and explain, step
> by step, what happens between `kubectl apply -k k8s/overlays/dev` and an API pod
> serving traffic.

## 1. What Kubernetes is (and isn't)

Kubernetes (K8s) is a **container orchestrator**: you declare the *desired state*
("3 replicas of `shipdata-api:0.1.0`, each with 100m CPU, reachable at
`data-api.localtest.me`") and Kubernetes continuously works to make the *actual state*
match it - scheduling containers onto machines, restarting failed ones, replacing lost
machines' workloads, and rolling out new versions.

It is **not** a PaaS: it does not build your code, provide a database, or ship logs by
itself. It is a platform for building platforms, extended through APIs (CRDs,
operators, CSI/CNI plugins). This repo builds a small data platform on top of it.

## 2. The big picture

```
                         +---------------- CONTROL PLANE ----------------+
 kubectl / CI / Argo CD  |                                               |
 -------- HTTPS -------->|  kube-apiserver  <------->  etcd (state)      |
                         |     ^    ^    ^                              |
                         |     |    |    +---- kube-scheduler           |
                         |     |    +--------- kube-controller-manager  |
                         |     +-------------- cloud-controller-manager |
                         +-----|-----------------------------------------+
                               | watch / update (HTTPS)
          +--------------------+----------------------+
          |                                           |
 +--------v--------- NODE 1 ------+     +-------------v---- NODE 2 -------+
 | kubelet  <-> containerd (CRI)  |     | kubelet  <-> containerd         |
 | kube-proxy (iptables/IPVS)     |     | kube-proxy                      |
 | CNI plugin (pod networking)    |     | CNI plugin                      |
 |  [pod data-api] [pod etl]      |     |  [pod data-api] [pod ingress]   |
 +--------------------------------+     +---------------------------------+
```

## 3. Control plane components

### kube-apiserver

The **only** component that talks to etcd, and the front door for everything else -
`kubectl`, the scheduler, controllers and kubelets all talk to it over HTTPS. Every
request goes through a pipeline:

```
request -> authentication -> authorization (RBAC) -> mutating admission
        -> schema validation -> validating admission -> persist to etcd
```

- **Authentication**: who are you? (client certs, OIDC tokens, ServiceAccount tokens)
- **Authorization**: may you do this verb on this resource? (RBAC, doc 08)
- **Admission controllers**: plug-ins that can *mutate* (inject defaults, sidecars) or
  *validate* (reject) objects. Built-ins include `LimitRanger` (applies our
  `LimitRange` defaults), `ResourceQuota` (enforces `shipdata-quota`) and
  `PodSecurity` (enforces the `restricted` label on our Namespace). Policy engines like
  Kyverno and OPA Gatekeeper plug in as admission webhooks.

The API server is stateless and horizontally scalable; managed offerings (EKS, GKE,
AKS) run several replicas behind a load balancer.

It also offers **watch**: clients subscribe to changes on a resource type and receive a
stream of events. This is how every other component learns about work - nobody polls
or calls anybody else directly.

### etcd

A distributed, strongly consistent key-value store (Raft consensus) holding **all**
cluster state: every Deployment, Pod, Secret, ConfigMap. Typically 3 or 5 members to
survive 1 or 2 failures (quorum = majority). Properties worth knowing:

- Default object size limit ~1.5 MB - one reason big config does not belong in
  ConfigMaps and data never belongs in etcd.
- Secrets are stored base64-encoded, **not encrypted**, unless you enable encryption at
  rest (KMS on managed clusters).
- Backing up etcd = backing up the cluster's desired state (not your PV data).

### kube-scheduler

Watches for Pods with no `nodeName` and picks a node for each in two phases:

1. **Filtering** - drop nodes that cannot run the pod: not enough *allocatable* CPU or
   memory for the pod's **requests**, taints the pod doesn't tolerate, node selectors
   or required affinity that don't match, volume zone constraints, port conflicts.
2. **Scoring** - rank remaining nodes: spread replicas (topology spread), preferred
   affinity, balanced resource usage, image already present locally.

It then writes a **binding** (pod -> node) to the API server. It never starts
containers itself. If no node passes filtering the pod stays `Pending` with an event
like `0/3 nodes are available: 3 Insufficient memory` (doc 09).

Important: the scheduler uses **requests**, not actual usage and not limits.

### kube-controller-manager

One binary running dozens of **controllers**, each a reconciliation loop for one
resource type:

| Controller | Watches | Does |
|---|---|---|
| Deployment | Deployments | creates/updates ReplicaSets |
| ReplicaSet | ReplicaSets, Pods | creates/deletes Pods to match replicas |
| Job | Jobs | creates Pods until completions reached |
| CronJob | CronJobs | creates a Job at each schedule tick |
| Node lifecycle | Nodes | marks nodes NotReady, evicts pods |
| EndpointSlice | Services, Pods | lists ready pod IPs per Service |
| HPA | HPAs, metrics | updates the target's replicas |
| Garbage collector | ownerReferences | deletes orphans (TTL, cascades) |

### cloud-controller-manager

Cloud-specific loops: creating cloud load balancers for `type: LoadBalancer` Services,
labelling nodes with zone/region, deleting Node objects when VMs disappear.

## 4. Node components

### kubelet

The agent on every node. It watches the API server for Pods bound to its node and
makes them real:

- asks the container runtime to pull images and start containers (via **CRI**)
- mounts volumes (via **CSI** drivers), sets up the pod network (via **CNI**)
- runs **probes** (startup/liveness/readiness) and restarts containers per
  `restartPolicy`
- enforces resource limits through cgroups and evicts pods under node pressure
- reports pod and node status back to the API server

### Container runtime

Implements the **Container Runtime Interface (CRI)**: containerd or CRI-O. Docker
Engine was removed as a direct runtime in Kubernetes 1.24 ("dockershim removal"), but
images built with Docker are standard OCI images and run unchanged on containerd.

### kube-proxy

Implements **Services** on each node by programming iptables, IPVS or nftables rules
so traffic to a Service's virtual ClusterIP is load-balanced to one of its ready pod
IPs. Some CNIs (Cilium with eBPF) replace kube-proxy entirely.

### CNI plugin

Gives every pod its own IP and makes all pods reachable from each other across nodes
(the Kubernetes network model: flat, NAT-free pod-to-pod networking). Examples:
Calico, Cilium, Flannel, AWS VPC CNI, kindnet (kind's default). **NetworkPolicy is
enforced by the CNI** - a CNI without policy support silently ignores our
`k8s/base/networkpolicy.yaml`.

### Cluster add-ons

CoreDNS (Service DNS names such as `data-api.shipdata-dev.svc.cluster.local`),
metrics-server (CPU/memory for `kubectl top` and the HPA), an Ingress or Gateway
controller, CSI storage drivers.

## 5. The reconciliation loop - Kubernetes' core idea

Every controller runs the same pattern:

```
         +------------------------------------------------+
         v                                                |
   observe actual state  --->  diff with desired  --->  act
   (watch API server)          (spec vs status)      (create/delete/update)
```

Properties that follow from this design:

- **Declarative**: you store *what*, not *how*. `kubectl apply` of the same file twice
  is a no-op.
- **Level-triggered, self-healing**: if a pod is deleted by hand, the ReplicaSet
  controller notices "2 desired, 1 actual" and creates another one. Controllers react
  to *state*, not to individual events, so a missed event is harmless.
- **Eventually consistent**: `kubectl apply` returns when the object is stored, not
  when pods are running. That is why `scripts/demo.sh` uses `kubectl rollout status`
  and `kubectl wait`.
- **Composable**: Deployment -> ReplicaSet -> Pod; CronJob -> Job -> Pod. Each layer
  is a different controller with a narrow job. **Operators** (doc 07) extend the same
  pattern to your own resource types.

Every object has `spec` (desired, written by you) and `status` (observed, written by
controllers). `metadata.generation` increments on spec changes;
`status.observedGeneration` tells you whether the controller has caught up.

## 6. Walkthrough: what happens on `kubectl apply -k k8s/overlays/dev`

1. **kubectl / kustomize** renders base + dev patches into ~20 YAML objects and sends
   them to the API server (server-side or client-side apply).
2. **API server** authenticates you, checks RBAC, runs admission (namespace exists?
   quota allows it? PodSecurity `restricted` satisfied?), validates and stores each
   object in **etcd**.
3. **Deployment controller** sees the new `data-api` Deployment and creates a
   ReplicaSet `data-api-<hash>` with `replicas: 1`.
4. **ReplicaSet controller** creates 1 Pod object (no node assigned yet). **LimitRanger**
   and **ResourceQuota** admission check it again.
5. **Scheduler** sees an unscheduled pod, filters nodes on requests (100m/128Mi),
   scores them, and binds the pod to e.g. `shipdata-worker`.
6. **kubelet** on that node sees the binding: asks **CSI** to mount the PVC (the
   local-path provisioner creates a hostPath PV on first use), **CNI** to assign an IP,
   **containerd** to start `shipdata-api:0.1.0` (already loaded by `kind load`).
7. kubelet runs the **startupProbe** on `/healthz`; once it passes, liveness and
   readiness start. `/readyz` returns 503 until the ETL has written the warehouse, so
   the pod is `Running` but `0/1 Ready`.
8. **EndpointSlice controller** only lists *ready* pods, so the Service has no
   endpoints yet and the Ingress returns 503. After the ETL Job completes, `/readyz`
   returns 200, the pod becomes Ready, its IP is added to the EndpointSlice,
   **kube-proxy** updates rules on every node, and the **ingress controller** updates
   its upstreams. Traffic flows.
9. Meanwhile the **CronJob controller** checks `shipments-etl` every ~10s and will
   create a Job at 02:30 UTC; the demo shortcuts this with
   `kubectl create job --from=cronjob/shipments-etl`.

## 7. Managed vs self-managed

On EKS/GKE/AKS the provider runs the control plane (API server, etcd, scheduler,
controllers) and you manage nodes - or not even nodes with GKE Autopilot / EKS Auto
Mode / Fargate. You still own everything *inside* the cluster: manifests, RBAC,
network policies, upgrades of add-ons, capacity and cost. kind (this repo's dev
environment) runs each "node" as a Docker container with the full control plane inside
the control-plane container - perfect for learning, not for production.

## 8. High availability in one paragraph

Control plane HA = multiple API server replicas + etcd quorum (3/5 members across
zones). Workload HA = multiple replicas + topology spread across zones
(`k8s/overlays/prod/patches/api-deployment.yaml`) + PodDisruptionBudgets for voluntary
disruptions + readiness probes so traffic only hits healthy pods. A running pod keeps
running even if the control plane is down - you just cannot change anything or
self-heal until it returns.

## 9. Common misconceptions

- "The scheduler starts containers." No - it only writes a node name; kubelet starts
  containers.
- "Limits affect scheduling." No - only requests do.
- "kubectl talks to nodes." Almost never; it talks to the API server (exceptions such
  as `logs`/`exec`/`port-forward` are proxied by the API server to the kubelet).
- "Deleting a pod kills the app." Only if no controller owns it; otherwise it is
  recreated within seconds.
- "Secrets are encrypted." Only if encryption at rest is configured.

## Check yourself

1. Which component is the only one that reads and writes etcd?
2. A pod is stuck in `Pending`. Which component failed to do its job, and why might it?
3. What does "level-triggered" mean and why does it make Kubernetes self-healing?
4. Which component makes `data-api.shipdata-dev.svc` resolve, and which makes its
   ClusterIP route to a pod?
5. Why is the API pod `Running` but not `Ready` right after the first deploy?
6. What changed in Kubernetes 1.24 regarding Docker, and does it affect our images?

**Answers**

1. The kube-apiserver; every other component goes through it.
2. The scheduler found no feasible node: insufficient allocatable CPU/memory for the
   requests, untolerated taints, unmatched affinity/nodeSelector, or an unbound PVC.
   (Or the namespace quota rejected it earlier - then no pod exists at all.)
3. Controllers compare current state with desired state on every loop instead of
   reacting to one-off events, so any drift (deleted pod, lost node) is corrected.
4. CoreDNS resolves the name; kube-proxy (or an eBPF CNI) routes the ClusterIP to a
   ready pod IP from the EndpointSlice.
5. Its readiness probe `/readyz` fails (503) until the ETL has created the warehouse
   file; failing readiness keeps it out of Service endpoints without restarting it.
6. dockershim was removed, so Docker Engine is no longer a node runtime. Images are
   OCI-standard and run unchanged on containerd/CRI-O.
