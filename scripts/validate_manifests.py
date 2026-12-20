#!/usr/bin/env python3
"""Policy checks for the raw Kubernetes manifests in this repo (a tiny "policy as code").

kubeconform (in CI) checks that manifests match the Kubernetes *schema*. This script
checks *our own rules*, the kind of thing Kyverno / OPA Gatekeeper / Conftest enforce
in a real platform:

  * every object has metadata.name and an `app.kubernetes.io/name` label
  * every container sets cpu+memory requests AND limits
  * no `:latest` / untagged images
  * pods run as non-root, with RuntimeDefault seccomp, no privilege escalation and all
    Linux capabilities dropped (the "restricted" Pod Security Standard)
  * Deployments/StatefulSets/DaemonSets have liveness AND readiness probes
  * Jobs/CronJobs set backoffLimit (or backoffLimitPerIndex) and ttlSecondsAfterFinished,
    use restartPolicy Never/OnFailure; CronJobs set concurrencyPolicy
  * SparkApplications size driver/executor (cores, coreLimit, memory) and run non-root
  * Secrets contain only placeholder values (guards against committing real secrets)

Usage:
    python scripts/validate_manifests.py               # checks k8s/ (default)
    python scripts/validate_manifests.py k8s other/dir
Exit code 0 = clean, 1 = policy violations, 2 = YAML parse errors.

Skipped on purpose: kustomization.yaml files and overlay `patches/` (partial objects),
Helm templates (Go templates are not YAML until rendered) and kind's cluster config.
"""

from __future__ import annotations

import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

REQUIRED_LABEL = "app.kubernetes.io/name"
POD_TEMPLATE_KINDS = {"Deployment", "StatefulSet", "DaemonSet", "ReplicaSet", "Job"}
PROBED_KINDS = {"Deployment", "StatefulSet", "DaemonSet"}
NON_K8S_KINDS = {"Kustomization", "Component", "Cluster"}  # kustomize / kind configs
PLACEHOLDER_SECRET_VALUES = {"changeme", "change-me", "placeholder", "", "<redacted>"}


@dataclass(frozen=True)
class Finding:
    path: str
    kind: str
    name: str
    message: str

    def __str__(self) -> str:
        return f"{self.path}: {self.kind}/{self.name}: {self.message}"


# ----------------------------------------------------------------------------- loading


def iter_manifest_files(roots: list[Path]) -> Iterator[Path]:
    for root in roots:
        files = [root] if root.is_file() else sorted(root.rglob("*.y*ml"))
        for f in files:
            if f.name in {"kustomization.yaml", "kustomization.yml"}:
                continue
            if "patches" in f.parts or "templates" in f.parts:
                continue
            yield f


def load_documents(path: Path) -> list[dict[str, Any]]:
    """Parse a multi-document YAML file; empty documents (`---` at the end) are dropped."""
    with path.open(encoding="utf-8") as fh:
        docs = list(yaml.safe_load_all(fh))
    return [d for d in docs if d is not None]


# ----------------------------------------------------------------------------- helpers


def pod_spec_of(doc: dict[str, Any]) -> dict[str, Any] | None:
    kind = doc.get("kind")
    spec = doc.get("spec") or {}
    if kind == "Pod":
        return spec
    if kind in POD_TEMPLATE_KINDS:
        return (spec.get("template") or {}).get("spec")
    if kind == "CronJob":
        return (((spec.get("jobTemplate") or {}).get("spec") or {}).get("template") or {}).get("spec")
    return None


def pod_template_metadata(doc: dict[str, Any]) -> dict[str, Any] | None:
    kind = doc.get("kind")
    spec = doc.get("spec") or {}
    if kind in POD_TEMPLATE_KINDS:
        return (spec.get("template") or {}).get("metadata")
    if kind == "CronJob":
        return (((spec.get("jobTemplate") or {}).get("spec") or {}).get("template") or {}).get("metadata")
    return None


def _image_ok(image: str) -> bool:
    if "@sha256:" in image:
        return True  # pinned by digest: best practice
    last = image.rsplit("/", 1)[-1]
    return ":" in last and not last.endswith(":latest")


def check_containers(pod: dict[str, Any], add: Any) -> None:
    pod_sc = pod.get("securityContext") or {}
    containers = list(pod.get("containers") or []) + list(pod.get("initContainers") or [])
    if not containers:
        add("pod spec has no containers")
    for c in containers:
        cname = c.get("name", "<unnamed>")
        sc = c.get("securityContext") or {}
        image = c.get("image")
        if not image:
            add(f"container {cname}: no image")
        elif not _image_ok(image):
            add(f"container {cname}: image {image!r} must use an explicit tag (not latest) or digest")

        res = c.get("resources") or {}
        for section in ("requests", "limits"):
            for resource in ("cpu", "memory"):
                if resource not in (res.get(section) or {}):
                    add(f"container {cname}: missing resources.{section}.{resource}")

        non_root = sc.get("runAsNonRoot", pod_sc.get("runAsNonRoot"))
        if non_root is not True:
            add(f"container {cname}: runAsNonRoot must be true (pod or container securityContext)")
        uid = sc.get("runAsUser", pod_sc.get("runAsUser"))
        if uid == 0:
            add(f"container {cname}: runAsUser must not be 0 (root)")
        if sc.get("privileged") is True:
            add(f"container {cname}: privileged containers are not allowed")
        if sc.get("allowPrivilegeEscalation") is not False:
            add(f"container {cname}: securityContext.allowPrivilegeEscalation must be false")
        drops = ((sc.get("capabilities") or {}).get("drop")) or []
        if "ALL" not in drops:
            add(f"container {cname}: securityContext.capabilities.drop must include ALL")
        seccomp = (sc.get("seccompProfile") or pod_sc.get("seccompProfile") or {}).get("type")
        if seccomp not in ("RuntimeDefault", "Localhost"):
            add(f"container {cname}: seccompProfile.type must be RuntimeDefault (pod or container)")


def check_probes(pod: dict[str, Any], add: Any) -> None:
    for c in pod.get("containers") or []:
        cname = c.get("name", "<unnamed>")
        for probe in ("livenessProbe", "readinessProbe"):
            if not c.get(probe):
                add(f"container {cname}: missing {probe}")


def check_job_spec(job_spec: dict[str, Any], pod: dict[str, Any] | None, add: Any) -> None:
    if "backoffLimit" not in job_spec and "backoffLimitPerIndex" not in job_spec:
        add("Job spec must set backoffLimit (default 6 retries is rarely what you want)")
    if "ttlSecondsAfterFinished" not in job_spec:
        add("Job spec must set ttlSecondsAfterFinished so finished Jobs are garbage-collected")
    if pod is not None and pod.get("restartPolicy") not in ("Never", "OnFailure"):
        add("Job pod template restartPolicy must be Never or OnFailure")


def check_spark_application(doc: dict[str, Any], add: Any) -> None:
    spec = doc.get("spec") or {}
    image = spec.get("image")
    if image and not _image_ok(image):
        add(f"image {image!r} must use an explicit tag (not latest) or digest")
    for role in ("driver", "executor"):
        role_spec = spec.get(role) or {}
        for field in ("cores", "coreLimit", "memory"):
            if field not in role_spec:
                add(f"{role}: missing {field}")
        if REQUIRED_LABEL not in (role_spec.get("labels") or {}):
            add(f"{role}: missing label {REQUIRED_LABEL}")
        psc = role_spec.get("podSecurityContext") or {}
        if psc.get("runAsNonRoot") is not True:
            add(f"{role}: podSecurityContext.runAsNonRoot must be true")
        if (role_spec.get("securityContext") or {}).get("allowPrivilegeEscalation") is not False:
            add(f"{role}: securityContext.allowPrivilegeEscalation must be false")
    if not (spec.get("driver") or {}).get("serviceAccount"):
        add("driver: serviceAccount must be set (driver needs RBAC to create executors)")


def check_secret(doc: dict[str, Any], add: Any) -> None:
    if doc.get("data"):
        add("use stringData with placeholder values in git, never base64 `data`")
    for key, value in (doc.get("stringData") or {}).items():
        if str(value).strip().lower() not in PLACEHOLDER_SECRET_VALUES:
            add(f"stringData.{key} looks like a real value; commit placeholders only")


# ----------------------------------------------------------------------------- main API


def validate_document(doc: dict[str, Any], path: str) -> list[Finding]:
    kind = str(doc.get("kind", "<no kind>"))
    meta = doc.get("metadata") or {}
    name = str(meta.get("name") or meta.get("generateName") or "<no name>")
    findings: list[Finding] = []

    def add(message: str) -> None:
        findings.append(Finding(path, kind, name, message))

    if kind in NON_K8S_KINDS:
        return findings
    if "apiVersion" not in doc or "kind" not in doc:
        add("missing apiVersion or kind")
        return findings
    if not (meta.get("name") or meta.get("generateName")):
        add("missing metadata.name")
    if REQUIRED_LABEL not in (meta.get("labels") or {}):
        add(f"missing label {REQUIRED_LABEL}")

    pod = pod_spec_of(doc)
    if pod is not None:
        tmpl_meta = pod_template_metadata(doc)
        if tmpl_meta is not None and REQUIRED_LABEL not in (tmpl_meta.get("labels") or {}):
            add(f"pod template missing label {REQUIRED_LABEL}")
        check_containers(pod, add)
        if kind in PROBED_KINDS:
            check_probes(pod, add)

    spec = doc.get("spec") or {}
    if kind == "Job":
        check_job_spec(spec, pod, add)
    elif kind == "CronJob":
        if "concurrencyPolicy" not in spec:
            add("CronJob must set concurrencyPolicy explicitly (default Allow can overlap runs)")
        check_job_spec((spec.get("jobTemplate") or {}).get("spec") or {}, pod, add)
    elif kind == "SparkApplication":
        check_spark_application(doc, add)
    elif kind == "Secret":
        check_secret(doc, add)
    return findings


def validate_paths(roots: list[Path]) -> tuple[list[Finding], list[str], int]:
    """Returns (policy findings, parse errors, number of documents checked)."""
    findings: list[Finding] = []
    errors: list[str] = []
    count = 0
    for f in iter_manifest_files(roots):
        try:
            docs = load_documents(f)
        except yaml.YAMLError as exc:
            errors.append(f"{f}: YAML parse error: {exc}")
            continue
        for doc in docs:
            if not isinstance(doc, dict):
                errors.append(f"{f}: document is not a mapping")
                continue
            count += 1
            findings.extend(validate_document(doc, str(f)))
    return findings, errors, count


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    roots = [Path(a) for a in args] or [Path(__file__).resolve().parent.parent / "k8s"]
    findings, errors, count = validate_paths(roots)
    for e in errors:
        print(f"ERROR {e}")
    for f in findings:
        print(f"FAIL  {f}")
    status = "OK" if not (errors or findings) else "FAILED"
    print(
        f"{status}: {count} documents checked, {len(findings)} policy violations, {len(errors)} parse errors"
    )
    if errors:
        return 2
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
