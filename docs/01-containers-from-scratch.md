# 01 - Containers from Scratch: Images, Layers, Registries, Dockerfiles

> Goal: understand what a container really is, how an image is built and stored, and
> why the two Dockerfiles in `docker/` look the way they do. Everything in Kubernetes
> starts from a container image, so this is the foundation for every later doc.

## 1. The problem containers solve

A data engineer ships code that depends on a precise Python version, C libraries
(DuckDB, Arrow), OS packages and environment variables. "It works on my laptop" fails
in production because the production machine is different.

Before containers, teams used either:

- **Virtual machines (VMs)** - a full guest operating system per app. Strong isolation,
  but each VM boots a kernel, uses gigabytes, and takes minutes to start.
- **Configuration management** (Ansible, Chef) on shared servers - cheap, but two apps
  needing different library versions fight each other ("dependency hell").

A **container** packages the application *and its user-space dependencies* into one
artifact (an **image**) and runs it as an ordinary, isolated process on a shared host
kernel. It starts in milliseconds, weighs megabytes, and runs the same everywhere.

```
   Virtual machines                    Containers
 +-------+ +-------+               +-------+ +-------+ +-------+
 | App A | | App B |               | App A | | App B | | App C |
 | libs  | | libs  |               | libs  | | libs  | | libs  |
 |GuestOS| |GuestOS|               +-------+ +-------+ +-------+
 +-------+ +-------+               |   container runtime        |
 |   Hypervisor    |               |   host OS (ONE kernel)     |
 |   host hardware |               |   host hardware            |
 +-----------------+               +----------------------------+
```

## 2. What a container actually is (Linux internals)

There is no "container" object in the Linux kernel. A container is a normal process
that the runtime starts with three kernel features applied:

1. **Namespaces** - give the process its own *view* of the system:
   - `pid`: it sees itself as PID 1 and cannot see host processes
   - `net`: its own network interfaces, IP and ports
   - `mnt`: its own filesystem tree (the image)
   - `uts`: its own hostname; `ipc`: its own shared memory; `user`: UID mapping
2. **cgroups (control groups)** - *limit and account* resources: CPU time, memory,
   PIDs, I/O. This is exactly what Kubernetes `resources.limits` turns into. When a
   process exceeds its memory cgroup limit, the kernel's OOM killer terminates it -
   that is the `OOMKilled` status you will meet in doc 09.
3. **Union / overlay filesystem** - stacks read-only image layers plus one thin
   writable layer on top, so 50 containers from the same image share one copy on disk.

Plus security filters: **capabilities** (root's powers split into ~40 pieces that can
be dropped), **seccomp** (a syscall allow-list), and **AppArmor/SELinux** profiles.
Our manifests drop *all* capabilities and use the `RuntimeDefault` seccomp profile.

Key consequence: containers share the host kernel. A kernel exploit inside a container
can reach the host. That is why we run as non-root and drop privileges (doc 08).

## 3. Images and layers

An **image** is a read-only template: an ordered list of filesystem **layers** plus a
JSON **config** (default command, env vars, user, exposed ports). It is described by a
**manifest** following the OCI (Open Container Initiative) image spec.

Each Dockerfile instruction that changes the filesystem (`RUN`, `COPY`, `ADD`) creates
a new layer: a tarball of the files added, changed or deleted by that step. Layers are
**content-addressed**: their ID is the SHA-256 of their contents. Identical layers are
stored and downloaded once.

```
 image shipdata-api:0.1.0
 +---------------------------------------------+
 | layer 5  COPY --from=builder /opt/venv      |  ~70 MB  (our deps + code)
 | layer 4  RUN useradd app                    |  tiny
 | layer 3  python:3.12-slim (python runtime)  |  ~45 MB  shared with ETL image
 | layer 2  python:3.12-slim (debian libs)     |
 | layer 1  debian bookworm-slim base          |  ~75 MB  shared with ETL image
 +---------------------------------------------+
 + config: USER 10001, ENTRYPOINT [uvicorn ...], ENV ...
```

When a container runs, the runtime adds a **writable layer** on top. Writes use
**copy-on-write**: a file is copied up from a lower layer the first time it is modified.
When the container is deleted, the writable layer disappears. That is why containers
must be treated as **ephemeral** and state goes to volumes or object storage.

### Tags vs digests

- A **tag** (`shipdata-api:0.1.0`) is a *mutable pointer*. Someone can push a different
  image under the same tag. `:latest` is just a tag name, not "the newest".
- A **digest** (`shipdata-api@sha256:4f1c...`) is the hash of the manifest and is
  *immutable*. Production deployments should pin digests (or at least immutable,
  unique tags such as the git SHA). `scripts/validate_manifests.py` rejects `:latest`.

## 4. Registries

A **registry** stores and serves images over an HTTP API (the OCI Distribution spec).
Examples: Docker Hub, GitHub Container Registry (GHCR), Amazon ECR, Google Artifact
Registry, Azure ACR, Harbor (self-hosted).

`docker push` uploads only layers the registry does not already have, then the
manifest. `docker pull` (or the kubelet on a node) does the reverse. Private registries
need credentials; in Kubernetes those come from an `imagePullSecret` or, on managed
clouds, from the node's cloud identity.

On kind there is no registry: `kind load docker-image` copies the image straight into
each node's container runtime. That is why our manifests use
`imagePullPolicy: IfNotPresent` - with `Always` the kubelet would try to pull from a
registry that doesn't exist and fail with `ErrImagePull`.

## 5. Dockerfile best practices - walked through on `docker/api.Dockerfile`

### 5.1 Multi-stage builds

```dockerfile
FROM python:3.12-slim AS builder      # stage 1: has pip, build caches
RUN python -m venv /opt/venv
COPY requirements/... requirements/
RUN pip install -r requirements/api.txt
COPY src ./src
RUN pip install --no-deps .

FROM python:3.12-slim AS runtime      # stage 2: starts clean
COPY --from=builder /opt/venv /opt/venv
```

The builder stage can contain compilers, headers and pip caches. The runtime stage
copies only the finished virtualenv. Result: smaller images (faster pulls = faster pod
start and faster autoscaling) and a smaller attack surface. Installing into a
**virtualenv** makes the copy a single, self-contained directory.

### 5.2 Order instructions for the build cache

Docker reuses a cached layer if the instruction *and all layers before it* are
unchanged. We copy `requirements/*.txt` and run `pip install` **before** copying the
source. Editing Python code then invalidates only the last two layers; the slow
dependency install is reused. Copying the whole repo first would reinstall every
dependency on every code change.

### 5.3 Slim base images

| Base | Size | Notes |
|---|---|---|
| `python:3.12` | ~1 GB | full Debian + build tools |
| `python:3.12-slim` | ~130 MB | what we use: glibc, no compilers |
| `python:3.12-alpine` | ~50 MB | musl libc: many wheels must compile |
| distroless / chainguard | ~50 MB | no shell at all: hardest to debug |

Alpine looks attractive but many data libraries ship `manylinux` (glibc) wheels, so on
musl pip compiles from source - slow builds and sometimes subtle bugs. `-slim` is the
pragmatic default for data workloads; distroless is a good hardening step later.

### 5.4 Run as a non-root user with a numeric UID

```dockerfile
RUN groupadd --system --gid 10001 app \
 && useradd --system --uid 10001 --gid app --no-create-home app
USER 10001:10001
```

Containers run as root by default. Root inside a container is the same UID 0 as root
on the host (unless user namespaces are enabled), so an escape is far worse. We set a
**numeric** user because Kubernetes' `runAsNonRoot: true` check can only verify numeric
UIDs; with `USER app` the kubelet cannot prove it isn't root and refuses to start.

### 5.5 Exec-form ENTRYPOINT and signals

```dockerfile
ENTRYPOINT ["uvicorn", "--factory", "shipdata.api.main:create_app", ...]
```

The JSON (exec) form runs uvicorn directly as **PID 1**. The shell form
(`ENTRYPOINT uvicorn ...`) wraps it in `/bin/sh -c`, which does not forward `SIGTERM`.
When Kubernetes stops a pod it sends SIGTERM, waits `terminationGracePeriodSeconds`,
then SIGKILL. With the shell form, your app never hears SIGTERM, cannot drain requests
and is killed hard after 30 seconds.

### 5.6 Other habits used here

- `PYTHONUNBUFFERED=1` - logs reach stdout immediately (no lost lines on crash).
- `PYTHONDONTWRITEBYTECODE=1` - no `.pyc` writes, compatible with
  `readOnlyRootFilesystem: true`.
- `.dockerignore` - keeps `data/`, `.git`, tests and docs out of the build context.
- **One process per container**, configuration via **env vars** (12-factor), logs to
  **stdout**, no secrets baked into layers (a deleted file still exists in the lower
  layer - `docker history` reveals it).
- `HEALTHCHECK` in the API image is used by Docker Compose only; Kubernetes ignores it
  and uses probes instead.
- `LABEL org.opencontainers.image.*` - standard metadata (source, license).

### 5.7 Pin and scan

Pin the base image by digest in production
(`FROM python:3.12-slim@sha256:...`) and let Renovate/Dependabot bump it. Scan images
in CI (Trivy, Grype) and sign them (cosign/Sigstore) so the cluster can verify where an
image came from (doc 08).

## 6. The two images in this repo

| Image | Entrypoint | Contents |
|---|---|---|
| `shipdata-etl` | `python -m shipdata.etl.job` | pandas, duckdb, our package |
| `shipdata-api` | `uvicorn --factory ...` | fastapi, uvicorn, duckdb (no pandas) |
| `shipdata-spark` | Spark entrypoint | apache/spark + our PySpark job |

Why separate images instead of one? Smaller images, independent release cadence, and
least privilege: the API image does not even contain the ETL's dependencies. The ETL
image doubles as the data generator for the dev seed Job
(`k8s/overlays/dev/seed-job.yaml` overrides `command`), which shows a useful pattern:
`command`/`args` in a pod spec override the image's `ENTRYPOINT`/`CMD`.

| Dockerfile | Kubernetes field |
|---|---|
| `ENTRYPOINT` | `command` |
| `CMD` | `args` |

## 7. Running it locally

```bash
docker build -f docker/etl.Dockerfile -t shipdata-etl:0.1.0 .
docker build -f docker/api.Dockerfile -t shipdata-api:0.1.0 .
docker image inspect shipdata-api:0.1.0 --format '{{.Config.User}}'   # 10001:10001
docker history shipdata-api:0.1.0          # see each layer and its size
docker compose up --build                  # seed -> etl -> api, then:
curl -H 'X-API-Key: changeme' localhost:8080/v1/hubs
```

`docker-compose.yml` mirrors the Kubernetes setup: a named volume stands in for the
PVC, `read_only: true` mirrors `readOnlyRootFilesystem`, and `depends_on` with
`service_completed_successfully` mimics "Job must finish before the API is useful".

## 8. Common pitfalls

- **Huge images** from `COPY . .` before `pip install`, or from not using `-slim`.
- **Secrets in layers** (`COPY .env`, `ARG TOKEN` visible in `docker history`). Use
  BuildKit secret mounts (`RUN --mount=type=secret,...`) for build-time secrets.
- **`latest` tags** in production: you cannot tell what is running, and rollbacks lie.
- **Running as root** "because the volume isn't writable" - fix ownership with
  `fsGroup` (Kubernetes) or an init step instead.
- **Writing to the container filesystem** for data that must survive: it vanishes
  with the container. Use volumes or object storage.
- **Shell-form ENTRYPOINT**: no graceful shutdown.
- **Architecture mismatch**: an image built on an ARM laptop (`arm64`) fails on
  `amd64` nodes with `exec format error`. Build multi-arch with `docker buildx`.

## Check yourself

1. Which two kernel features make a process a "container", and what does each do?
2. Why do we copy `requirements/*.txt` before `src/` in the Dockerfile?
3. Why does `USER app` (a name) break `runAsNonRoot: true` but `USER 10001` works?
4. What is the difference between `shipdata-api:0.1.0` and `shipdata-api@sha256:...`?
5. Why does a shell-form `ENTRYPOINT` hurt graceful shutdown?
6. Why does `kind load` require `imagePullPolicy: IfNotPresent`?

**Answers**

1. Namespaces (isolate what the process *sees*: PIDs, network, mounts, hostname) and
   cgroups (limit what it can *use*: CPU, memory, PIDs). An overlay filesystem
   provides the image's files.
2. Layer caching: the expensive dependency install is reused when only source code
   changes, because its layer and all layers before it are unchanged.
3. The kubelet checks the UID in the image config; a name cannot be resolved without
   reading `/etc/passwd` inside the image, so it cannot prove the user isn't root.
4. A tag is a mutable pointer that can be re-pushed; a digest is the immutable content
   hash of the image manifest.
5. `/bin/sh -c` becomes PID 1 and does not forward SIGTERM to the app, so the app is
   SIGKILLed after the grace period without draining.
6. The image exists only inside the node's runtime; `Always` forces a registry pull,
   which fails because the image was never pushed anywhere.
