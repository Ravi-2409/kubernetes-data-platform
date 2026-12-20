# 04 - Configuration, Secrets and Storage

> Goal: inject configuration safely, handle secrets like a professional, and pick the
> right storage for each kind of data on Kubernetes (including when *not* to use
> Kubernetes storage at all).

## 1. Configuration: the 12-factor way

Our code reads every setting from environment variables (`src/shipdata/config.py`):

```python
EtlSettings.from_env()  # SHIPDATA_RAW_DIR, SHIPDATA_WAREHOUSE_PATH, ...
ApiSettings.from_env()  # SHIPDATA_API_KEY, LOG_LEVEL, ...
```

The same image therefore runs in Compose, dev and prod - only the environment differs.
Invalid config raises `ConfigError`, which the ETL maps to exit code 2 so Kubernetes
fails the Job immediately instead of retrying (doc 03).

## 2. ConfigMap

A ConfigMap stores non-secret key/value data (or whole files). Our
`k8s/base/configmap.yaml` holds paths, the reject-ratio threshold and the log level.

Three ways to consume it:

```yaml
envFrom:                         # 1) every key becomes an env var (what we use)
  - configMapRef: {name: shipdata-config}
env:                             # 2) one key -> one env var
  - name: LOG_LEVEL
    valueFrom: {configMapKeyRef: {name: shipdata-config, key: LOG_LEVEL}}
volumes:                         # 3) mounted as files (e.g. a YAML config)
  - name: cfg
    configMap: {name: shipdata-config}
```

Behaviour you must know:

- **Env vars are read once at container start.** Editing the ConfigMap changes
  nothing until pods restart. Mounted files *are* updated in place (after a delay of
  up to a minute or so), but only if your app re-reads them - and `subPath` mounts are
  never updated.
- To roll pods automatically on config change: Helm's
  `checksum/config` annotation (see `charts/data-api/templates/deployment.yaml`) or
  Kustomize's `configMapGenerator`, which appends a content hash to the name
  (`shipdata-config-7g2k9`) and rewrites references - a new name means a new pod
  template means a rolling update. It also makes rollbacks consistent: the old
  ReplicaSet still points at the old ConfigMap.
- Size limit ~1 MiB per object (etcd). Config, not data.
- `immutable: true` protects against accidental edits and reduces API server load in
  big clusters.

Overlays change config per environment: `k8s/overlays/dev/patches/configmap.yaml` sets
`LOG_LEVEL: DEBUG` and a looser reject threshold.

## 3. Secrets - what they are and are not

A Secret looks like a ConfigMap with `type` and base64-encoded `data`. Important facts:

- **base64 is encoding, not encryption.** `echo Y2hhbmdlbWU= | base64 -d` prints
  `changeme`. Anyone with `get secrets` RBAC in the namespace can read all of them.
- Stored in etcd in plain form unless **encryption at rest** is enabled (managed
  clusters: KMS envelope encryption - turn it on).
- Secrets are only sent to nodes that run a pod using them, and mounted as tmpfs
  (memory) when used as volumes.
- `stringData` lets you write plain text in YAML; the API server encodes it.

Our `k8s/base/secret.yaml` contains only the placeholder `changeme`, and
`scripts/validate_manifests.py` **fails the build** if a Secret in git contains a
non-placeholder value or uses base64 `data` - a cheap guard against the most common
leak.

Consuming secrets:

```yaml
env:
  - name: SHIPDATA_API_KEY
    valueFrom:
      secretKeyRef: {name: shipdata-api-secret, key: api-key}
```

Env vars are convenient but can leak via crash dumps, `/proc`, or debug endpoints that
print the environment. Mounting as a file is slightly safer and supports rotation
without restart if the app re-reads it.

### Production secret management

```
 Option A: External Secrets Operator (ESO)
   AWS Secrets Manager / GCP Secret Manager / Vault / Azure Key Vault
          |  (ESO controller authenticates with workload identity)
          v
   ExternalSecret (in git, no secret value)  --->  Secret (created in cluster)

 Option B: Sealed Secrets
   kubeseal (public key) encrypts locally -> SealedSecret (safe to commit)
   in-cluster controller (private key) decrypts -> Secret

 Option C: Secrets Store CSI Driver
   secret mounted as a file straight from the cloud manager (optionally synced)
```

- **ESO** (`k8s/examples/externalsecret.yaml`) is the common choice with a cloud
  secret manager: the source of truth, auditing and rotation live in the secret
  manager; git only holds a *reference*. `refreshInterval` re-syncs rotated values.
- **Sealed Secrets** suits GitOps without a cloud secret manager. Downsides: the
  encrypted blob is cluster-specific, and rotating the sealing key needs care.
- **SOPS** (with age/KMS) encrypts values inside YAML files; Flux and Argo CD plugins
  decrypt at deploy time.
- Best of all is **no secret**: cloud workload identity (EKS IRSA / Pod Identity, GKE
  and AKS Workload Identity) gives pods short-lived cloud credentials for S3/GCS based
  on their ServiceAccount (`k8s/overlays/prod/patches/serviceaccount-irsa.yaml`). No
  access keys to store or rotate.

Never: bake secrets into images, pass them as `ARG`s, print them in logs, or commit
`.env` (our `.gitignore` excludes it; `.env.example` holds placeholders).

## 4. Storage fundamentals

Container filesystems are ephemeral. Kubernetes offers several volume types:

| Volume | Lifetime | Use |
|---|---|---|
| `emptyDir` | the pod | scratch space, `/tmp`, shared between containers |
| `configMap` / `secret` | the pod | config files |
| `persistentVolumeClaim` | independent | data that must survive pods |
| `hostPath` | the node | node agents only - avoid for apps |
| ephemeral (generic) | the pod | per-pod scratch PVC (big spill space) |

We mount an `emptyDir` with `sizeLimit` at `/tmp` because the root filesystem is
read-only; DuckDB and pandas may need temp space. `emptyDir.medium: Memory` gives a
tmpfs (fast, but counts against the memory limit).

### PV, PVC and StorageClass

```
 Developer                     Platform                     Infrastructure
 PersistentVolumeClaim  --->   StorageClass  --(CSI driver provisions)-->  disk/share
 "I need 2Gi, RWO"             "gp3, ebs.csi.aws.com,        EBS vol / PD / NFS
                                 WaitForFirstConsumer"
        \______________ bound 1:1 _____________ PersistentVolume
```

- **PersistentVolume (PV)**: a piece of storage in the cluster (cluster-scoped).
- **PersistentVolumeClaim (PVC)**: a namespaced *request* for storage
  (`k8s/base/pvc.yaml`). Pods reference PVCs, never PVs directly.
- **StorageClass**: a template for **dynamic provisioning**: which CSI driver,
  parameters (disk type, IOPS), `reclaimPolicy` (`Delete` or `Retain`),
  `volumeBindingMode` and `allowVolumeExpansion`.
- **CSI (Container Storage Interface)**: the plugin standard storage vendors implement.

`volumeBindingMode: WaitForFirstConsumer` delays provisioning until a pod is scheduled,
so a zonal disk is created in the *same zone* as the pod. `Immediate` can create a disk
in zone A for a pod that only fits in zone B - the pod is then stuck `Pending` forever.

### Access modes

| Mode | Meaning | Backed by |
|---|---|---|
| ReadWriteOnce (RWO) | read-write by pods on ONE node | block disks (EBS, PD) |
| ReadOnlyMany (ROX) | read-only on many nodes | snapshots, NFS |
| ReadWriteMany (RWX) | read-write on many nodes | NFS, EFS, Filestore, CephFS |
| ReadWriteOncePod | exactly one pod | block disks (1.29 GA) |

RWO is per **node**, not per pod: on single-node kind, the ETL and both API replicas can
mount it together. On a real multi-node cluster they could not, which is why
`k8s/overlays/prod/patches/pvc.yaml` switches to RWX on an EFS-style class.

Reclaim policy: `Delete` removes the cloud disk when the PVC is deleted (default for
dynamic provisioning - dangerous for important data); `Retain` keeps it for manual
recovery. Use `Retain` (or snapshots via `VolumeSnapshot`) for anything you can't
regenerate.

## 5. How this repo shares data between the ETL and the API

```
 CronJob pod (ETL, rw)                Deployment pods (API, read-only)
   /data/raw/dt=.../shipments.csv            |
   /data/warehouse/.shipdata.duckdb.<id>.tmp |  (write here first)
          | os.replace (atomic rename)        |
          v                                   v
   /data/warehouse/shipdata.duckdb  <---- read_only connection per request
   /data/exports/<table>/run_date=.../part-0.parquet  (for Spark)
```

- `fsGroup: 10001` makes the volume group-writable for our non-root UID.
- The API mounts the PVC `readOnly: true` - defence in depth.
- Atomic publish: readers see the old file or the new file, never a half-written one.
  This needs the temp file on the *same filesystem* as the target; rename across
  filesystems is a copy, not atomic.

### Why a shared volume is a teaching tool, not the end state

Shared file storage is simple but has limits: RWX filesystems are slower and pricier
than object storage, file locking over NFS is unreliable, a single DuckDB file has one
writer, and the API is coupled to the ETL's storage. The scalable pattern:

```
 ETL pods  --> s3://lake/shipments/run_date=YYYY-MM-DD/*.parquet  (Iceberg/Delta table)
 API pods  --> query engine (Trino/Athena/BigQuery) or a serving DB (Postgres/ClickHouse)
```

Object storage is effectively infinite, cheap, accessible from any node or zone, and
decouples compute from storage - the reason most data platforms on Kubernetes keep
**no important state on PVCs at all**. PVCs remain right for operators' own state
(Kafka logs via Strimzi, Postgres via CloudNativePG) and for scratch/spill space
(Spark shuffle on local NVMe).

## 6. Pitfalls

- Committing real secrets (base64 is not protection). Rotate immediately if it happens
  - git history keeps them.
- Forgetting that env-var config needs a restart.
- PVC stuck `Pending`: no default StorageClass, wrong class name, quota exceeded
  (`requests.storage`), or zone mismatch with `Immediate` binding.
- Pod stuck `ContainerCreating` with `Multi-Attach error`: RWO volume still attached to
  another node (old pod terminating). Use `strategy: Recreate` for single-writer RWO
  workloads, or RWX.
- `Delete` reclaim policy on precious data.
- Volume permission errors with non-root images: set `fsGroup` (and for large volumes
  `fsGroupChangePolicy: OnRootMismatch` to avoid a slow recursive chown on every mount).

## Check yourself

1. You change `LOG_LEVEL` in the ConfigMap. Why don't the API pods log at DEBUG?
2. Is a Kubernetes Secret encrypted? What two things make it safer?
3. What does `WaitForFirstConsumer` prevent?
4. RWO vs RWX: why does our dev setup work with RWO while prod needs RWX?
5. Why does `publish()` write to a temp file in the same directory before renaming?
6. Name two ways to give a pod S3 access without storing access keys.

**Answers**

1. Env vars are resolved at container start; restart the pods (`kubectl rollout
   restart`) or use a hash-suffixed ConfigMap / checksum annotation to trigger a roll.
2. No, only base64-encoded. Enable etcd encryption at rest (KMS) and restrict RBAC;
   keep the source of truth in a secret manager via ESO (or use Sealed Secrets/SOPS).
3. Provisioning a zonal volume in a zone where the pod cannot be scheduled.
4. RWO is per node; kind has the pods on one node. In prod, API and ETL pods land on
   different nodes/zones, so the volume must be mountable from many nodes.
5. `os.replace` is atomic only within one filesystem; readers then see either the old
   or the new complete file.
6. IRSA / EKS Pod Identity on AWS, Workload Identity on GKE/AKS (ServiceAccount mapped
   to a cloud IAM role); alternatively ESO-synced short-lived credentials.
