# 08 - Security: RBAC, Network Policies, Pod Security and Supply Chain

> Goal: apply defence in depth to a data platform on Kubernetes - who can do what
> (RBAC), who can talk to whom (NetworkPolicy), what a container may do on its node
> (Pod Security), and how to trust the images you run.

## 1. The layers

```
 +-------------------------------------------------------------------+
 | Cloud IAM / cluster access (who can reach the API server)          |
 |  +-------------------------------------------------------------+  |
 |  | RBAC: verbs on resources per namespace                       |  |
 |  |  +-------------------------------------------------------+  |  |
 |  |  | Admission: Pod Security, Kyverno/Gatekeeper, quotas    |  |  |
 |  |  |  +-------------------------------------------------+  |  |  |
 |  |  |  | Pod: non-root, no caps, read-only FS, seccomp  |  |  |  |
 |  |  |  |  NetworkPolicy: default deny, explicit allows   |  |  |  |
 |  |  |  |  Secrets: external manager, workload identity   |  |  |  |
 |  |  |  |  Image: minimal, scanned, signed, pinned        |  |  |  |
 |  |  |  +-------------------------------------------------+  |  |  |
 |  |  +-------------------------------------------------------+  |  |
 |  +-------------------------------------------------------------+  |
 +-------------------------------------------------------------------+
```

No single layer is enough; assume each one can fail.

## 2. Authentication and identities

Kubernetes has two kinds of identity:

- **Users** - humans and CI, authenticated externally (cloud IAM, OIDC, client
  certificates). Kubernetes has no User objects.
- **ServiceAccounts** - namespaced identities for pods. A pod's processes receive a
  short-lived, audience-bound token (projected volume) if
  `automountServiceAccountToken` is not disabled.

Our `data-api` and `etl` ServiceAccounts set `automountServiceAccountToken: false`:
neither talks to the Kubernetes API, so a compromised container has no token to steal.
One ServiceAccount per workload also makes cloud identity precise (IRSA/Workload
Identity maps one ServiceAccount to one cloud role, e.g. "ETL may write
`s3://lake/shipments/*`, API may only read").

## 3. RBAC

RBAC answers "may *subject* do *verb* on *resource* in *namespace*?".

| Object | Scope | Purpose |
|---|---|---|
| Role | namespace | set of rules (apiGroups, resources, verbs) |
| ClusterRole | cluster | same, cluster-wide or reusable |
| RoleBinding | namespace | grant a Role/ClusterRole in one namespace |
| ClusterRoleBinding | cluster | grant everywhere - use rarely |

Verbs: `get`, `list`, `watch`, `create`, `update`, `patch`, `delete`,
`deletecollection`, plus special ones (`impersonate`, `bind`, `escalate`).
Subresources are separate: `pods/log`, `pods/exec`, `pods/portforward`.

`k8s/base/rbac.yaml` - least privilege for an orchestrator (Airflow KPO / CI):

```yaml
rules:
  - apiGroups: ["batch"]
    resources: ["jobs"]
    verbs: ["create", "get", "list", "watch", "delete"]
  - apiGroups: ["batch"]
    resources: ["cronjobs"]
    verbs: ["get", "list"]
  - apiGroups: [""]
    resources: ["pods"]
    verbs: ["create", "get", "list", "watch", "delete"]
  - apiGroups: [""]
    resources: ["pods/log"]
    verbs: ["get"]
```

What it deliberately does **not** grant, and why each would be dangerous:

- `secrets` get/list - would expose every credential in the namespace.
- `pods/exec` - shell into any pod = run anything as those pods' identities.
- `roles`/`rolebindings` write or `escalate`/`bind` - could grant itself more rights.
- wildcards (`*`) - future resource types would be granted silently.

A subtle point: **`create pods` is powerful**. A subject that can create pods can mount
any Secret or use any ServiceAccount in the namespace *through* the pod. That's why
orchestrators get their own namespace (or Pod Security + admission policies restrict
what pods they can create). `tests/test_manifests.py::test_rbac_role_is_least_privilege`
asserts no wildcards, no secrets and no exec in this Role.

Testing RBAC:

```bash
kubectl auth can-i create jobs -n shipdata-dev \
  --as=system:serviceaccount:shipdata-dev:pipeline-runner        # yes
kubectl auth can-i get secrets -n shipdata-dev \
  --as=system:serviceaccount:shipdata-dev:pipeline-runner        # no
kubectl auth can-i --list --as=system:serviceaccount:shipdata-dev:pipeline-runner \
  -n shipdata-dev
```

## 4. Network policies

By default every pod can reach every other pod in the cluster, across namespaces. A
compromised pod can then scan the cluster. **NetworkPolicy** objects create
allow-lists - but only if the CNI enforces them (Calico, Cilium, cloud CNIs with policy
enabled). With a non-enforcing CNI, policies are silently ignored, so test them.

Semantics to remember:

- Pods not selected by any policy are non-isolated (allow all).
- Once a pod is selected by a policy for a direction (Ingress/Egress), only traffic
  allowed by *some* policy is permitted. Policies are additive (union); there are no
  deny rules in the core API.
- `from`/`to` entries: `podSelector`, `namespaceSelector`, both combined in one entry
  (AND), separate list entries (OR), or `ipBlock` CIDRs.

`k8s/base/networkpolicy.yaml` implements:

```
 1 default-deny-all     podSelector {} ; Ingress + Egress   -> nothing in or out
 2 allow-dns-egress     all pods -> kube-system/kube-dns :53 UDP+TCP
 3 data-api-ingress     ns ingress-nginx  -> data-api :8080
                        ns monitoring     -> data-api :8080 (Prometheus scrape)
```

Classic mistakes: default-deny egress without the DNS rule (everything breaks with
"name resolution" errors), forgetting the ingress controller's namespace, using a
namespace label that doesn't exist (`kubernetes.io/metadata.name` is set automatically
on every namespace since 1.22 - use it). Kubelet health probes come from the node and
are generally allowed by CNIs regardless of policy. In the cloud, add an egress rule
for the object store (or VPC endpoint CIDR) for the ETL. Cilium and Calico add richer
policies (L7 HTTP rules, FQDN-based egress such as "only `*.s3.amazonaws.com`").

## 5. Pod security

### securityContext - what each field buys you

```yaml
securityContext:                 # pod level
  runAsNonRoot: true             # kubelet refuses to start a UID-0 container
  runAsUser: 10001               # numeric UID (matches the image)
  fsGroup: 10001                 # volumes made group-writable for this GID
  seccompProfile: {type: RuntimeDefault}   # block dangerous syscalls
containers:
  - securityContext:             # container level
      allowPrivilegeEscalation: false      # no setuid/sudo to gain privileges
      readOnlyRootFilesystem: true         # attacker can't drop tools/binaries
      capabilities: {drop: ["ALL"]}        # no raw sockets, chown, net admin...
```

Also never: `privileged: true`, `hostNetwork`, `hostPID`, `hostPath` mounts of `/` or
the container runtime socket - each is a near-certain path to node takeover.

### Pod Security Standards and Pod Security Admission

Kubernetes defines three **Pod Security Standards**: `privileged` (anything),
`baseline` (blocks known privilege escalations), `restricted` (hardened best
practice). The built-in **Pod Security Admission** controller enforces them per
namespace via labels (our `k8s/base/namespace.yaml`):

```yaml
pod-security.kubernetes.io/enforce: restricted   # reject violating pods
pod-security.kubernetes.io/warn: restricted      # warn kubectl users
pod-security.kubernetes.io/audit: restricted     # record in audit log
```

`restricted` requires: non-root, no privilege escalation, drop ALL capabilities
(only `NET_BIND_SERVICE` may be added back), seccomp `RuntimeDefault`/`Localhost`,
restricted volume types, no host namespaces. Pod Security Admission checks the *pod*;
a Deployment that violates it is accepted, but its ReplicaSet cannot create pods -
look at `kubectl describe rs` events (`forbidden: violates PodSecurity`).

PodSecurityPolicy (PSP) was removed in 1.25; PSA replaced it. For custom rules
("images must come from our registry", "every pod needs `app.kubernetes.io/name`",
"no `:latest`") use **Kyverno** or **OPA Gatekeeper** admission policies - our
`scripts/validate_manifests.py` checks the same ideas at CI time ("shift left"), and
admission enforces them at runtime for anything that bypasses CI.

## 6. Secrets (recap from doc 04)

Encryption at rest in etcd, RBAC on `secrets`, an external source of truth (ESO with a
cloud secret manager or Vault), workload identity instead of static keys, never in
images or git. Rotate on leak; audit access.

## 7. Supply chain security

- **Minimal images** (`-slim`, distroless) - fewer packages, fewer CVEs.
- **Scan** in CI (Trivy, Grype) and continuously in the registry; fail builds on
  critical CVEs with a fix available.
- **Pin** base images by digest; update via Renovate/Dependabot PRs.
- **SBOM** (Syft, `docker buildx --sbom`) to know what's inside.
- **Sign** images (cosign / Sigstore) and **verify** signatures at admission (Kyverno
  `verifyImages`, Sigstore policy-controller): only images built by your CI run.
- **Least-privilege CI**: our workflow uses `permissions: contents: read` and grants
  `packages: write` only to the image job, pushing only on tags.

## 8. Other cluster-level controls

- **Audit logging** of the API server (who did what) - keep it on.
- **Private API endpoint** / authorised networks for the control plane.
- **Node hardening**: minimal OS (Bottlerocket, Container-Optimized OS), automatic
  patching, IMDSv2 / metadata concealment so pods can't steal the node's cloud role.
- **Runtime detection**: Falco or cloud equivalents (unexpected shell in container,
  writes to `/etc`).
- **Multi-tenancy**: namespaces + RBAC + quotas + network policies give *soft*
  isolation. For hostile tenants use separate clusters, or sandboxed runtimes
  (gVisor, Kata Containers).

## 9. Data-specific concerns

- PII in logs: our JSON logs include IDs and counts, never row contents.
- Rejected rows (`rejects` table) keep raw values - in real life, mask PII there too.
- API auth: we use an API key compared with `secrets.compare_digest` (constant-time)
  for simplicity; production APIs would use OAuth2/OIDC (JWTs validated at the gateway
  or in the app) and per-client authorisation, rate limits at the Ingress/Gateway.
- Encrypt in transit: TLS at the Ingress (cert-manager); mTLS between services via a
  service mesh (Istio, Linkerd, Cilium) when required.

## Check yourself

1. Why do our API and ETL pods set `automountServiceAccountToken: false`?
2. Why is granting `create pods` almost as powerful as granting `get secrets`?
3. You apply a default-deny NetworkPolicy and the ETL now fails with DNS errors.
   Why, and what is the fix?
4. What does Pod Security `restricted` require, and where do you see the error when a
   Deployment violates it?
5. What is the difference between Pod Security Admission and Kyverno/Gatekeeper?
6. Name three supply-chain controls for container images.

**Answers**

1. They never call the Kubernetes API; without a mounted token, a compromised
   container cannot act on the cluster.
2. A created pod can mount any Secret or run as any ServiceAccount in the namespace,
   so the creator indirectly gains those permissions.
3. Default-deny blocks egress to CoreDNS too; add an egress rule to `kube-system`
   pods labelled `k8s-app: kube-dns` on port 53 UDP+TCP (our `allow-dns-egress`).
4. Non-root, no privilege escalation, drop ALL capabilities, seccomp RuntimeDefault,
   no host namespaces/privileged, limited volume types. The ReplicaSet (or Job) events
   show `forbidden: violates PodSecurity "restricted:latest"`.
5. PSA is built in and enforces only the three fixed standards per namespace;
   Kyverno/Gatekeeper are admission webhooks for arbitrary custom policies (and can
   mutate or verify image signatures).
6. Minimal/pinned base images, vulnerability scanning, SBOMs, image signing with
   admission-time verification, registry allow-lists.
