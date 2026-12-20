"""Static checks on manifests, Kustomize wiring and the Helm chart.

No cluster is needed: these run in CI next to kubeconform (schema validation).
"""

from __future__ import annotations

import copy
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from scripts.validate_manifests import validate_document, validate_paths
from tests.conftest import REPO_ROOT

K8S = REPO_ROOT / "k8s"
CHART = REPO_ROOT / "charts" / "data-api"


def load_all(path: Path) -> list[dict]:
    return [d for d in yaml.safe_load_all(path.read_text()) if d]


def base_objects() -> dict[tuple[str, str], dict]:
    objs = {}
    for f in (K8S / "base").glob("*.yaml"):
        if f.name == "kustomization.yaml":
            continue
        for d in load_all(f):
            objs[(d["kind"], d["metadata"]["name"])] = d
    return objs


# --------------------------------------------------------------------- policy checks


def test_repo_manifests_pass_policy():
    findings, errors, count = validate_paths([K8S])
    assert errors == []
    assert [str(f) for f in findings] == []
    assert count >= 25


def test_validator_cli_exit_code():
    result = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "validate_manifests.py"), str(K8S)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout
    assert result.stdout.strip().startswith("OK")


@pytest.fixture()
def good_deployment() -> dict:
    return copy.deepcopy(base_objects()[("Deployment", "data-api")])


def messages(doc: dict) -> list[str]:
    return [f.message for f in validate_document(doc, "test.yaml")]


def container(doc: dict) -> dict:
    return doc["spec"]["template"]["spec"]["containers"][0]


def test_good_deployment_is_clean(good_deployment):
    assert messages(good_deployment) == []


def test_missing_memory_limit_is_flagged(good_deployment):
    del container(good_deployment)["resources"]["limits"]["memory"]
    assert any("resources.limits.memory" in m for m in messages(good_deployment))


def test_missing_probe_is_flagged(good_deployment):
    del container(good_deployment)["readinessProbe"]
    assert any("readinessProbe" in m for m in messages(good_deployment))


def test_root_user_is_flagged(good_deployment):
    pod = good_deployment["spec"]["template"]["spec"]
    pod["securityContext"]["runAsNonRoot"] = False
    pod["securityContext"]["runAsUser"] = 0
    msgs = messages(good_deployment)
    assert any("runAsNonRoot" in m for m in msgs)
    assert any("must not be 0" in m for m in msgs)


@pytest.mark.parametrize("image", ["shipdata-api", "shipdata-api:latest", "ghcr.io/x/api:latest"])
def test_untagged_or_latest_image_is_flagged(good_deployment, image):
    container(good_deployment)["image"] = image
    assert any("explicit tag" in m for m in messages(good_deployment))


def test_digest_pinned_image_is_allowed(good_deployment):
    container(good_deployment)["image"] = "ghcr.io/x/api@sha256:" + "a" * 64
    assert messages(good_deployment) == []


def test_privilege_escalation_and_caps_are_flagged(good_deployment):
    sc = container(good_deployment)["securityContext"]
    sc["allowPrivilegeEscalation"] = True
    sc["capabilities"]["drop"] = []
    msgs = messages(good_deployment)
    assert any("allowPrivilegeEscalation" in m for m in msgs)
    assert any("capabilities.drop" in m for m in msgs)


def test_missing_label_is_flagged(good_deployment):
    del good_deployment["metadata"]["labels"]["app.kubernetes.io/name"]
    assert any("missing label" in m for m in messages(good_deployment))


def test_cronjob_rules():
    cron = copy.deepcopy(base_objects()[("CronJob", "shipments-etl")])
    assert messages(cron) == []
    del cron["spec"]["concurrencyPolicy"]
    del cron["spec"]["jobTemplate"]["spec"]["ttlSecondsAfterFinished"]
    cron["spec"]["jobTemplate"]["spec"]["template"]["spec"]["restartPolicy"] = "Always"
    msgs = messages(cron)
    assert any("concurrencyPolicy" in m for m in msgs)
    assert any("ttlSecondsAfterFinished" in m for m in msgs)
    assert any("restartPolicy" in m for m in msgs)


def test_secret_with_real_looking_value_is_flagged():
    secret = copy.deepcopy(base_objects()[("Secret", "shipdata-api-secret")])
    assert messages(secret) == []
    secret["stringData"]["api-key"] = "sk_live_9f8e7d6c5b4a"
    assert any("real value" in m for m in messages(secret))


def test_spark_application_rules():
    app = load_all(K8S / "spark" / "sparkapplication.yaml")[0]
    assert messages(app) == []
    del app["spec"]["executor"]["memory"]
    app["spec"]["driver"]["podSecurityContext"]["runAsNonRoot"] = False
    msgs = messages(app)
    assert any("executor: missing memory" in m for m in msgs)
    assert any("driver: podSecurityContext.runAsNonRoot" in m for m in msgs)


def test_invalid_yaml_is_reported(tmp_path):
    bad = tmp_path / "bad.yaml"
    bad.write_text("apiVersion: v1\nkind: ConfigMap\nmetadata: [unclosed\n")
    _, errors, _ = validate_paths([bad])
    assert errors and "YAML parse error" in errors[0]


# --------------------------------------------------------------------- YAML everywhere


def all_yaml_files() -> list[Path]:
    files = [p for p in REPO_ROOT.rglob("*.y*ml") if ".git" not in p.parts]
    return [p for p in files if "templates" not in p.parts]  # Helm templates aren't YAML yet


@pytest.mark.parametrize("path", all_yaml_files(), ids=lambda p: str(p.relative_to(REPO_ROOT)))
def test_every_yaml_file_parses(path):
    docs = load_all(path)
    assert docs, f"{path} is empty"


# --------------------------------------------------------------------- Kustomize wiring


def kustomizations() -> list[Path]:
    return sorted(K8S.rglob("kustomization.yaml"))


@pytest.mark.parametrize("kfile", kustomizations(), ids=lambda p: str(p.relative_to(K8S)))
def test_kustomization_references_exist(kfile):
    k = yaml.safe_load(kfile.read_text())
    refs = list(k.get("resources", [])) + [p["path"] for p in k.get("patches", [])]
    for ref in refs:
        assert (kfile.parent / ref).exists(), f"{kfile}: {ref} does not exist"


def test_base_kustomization_lists_every_manifest():
    k = yaml.safe_load((K8S / "base" / "kustomization.yaml").read_text())
    on_disk = {p.name for p in (K8S / "base").glob("*.yaml")} - {"kustomization.yaml"}
    assert set(k["resources"]) == on_disk


@pytest.mark.parametrize("overlay", ["dev", "prod"])
def test_overlay_patches_target_base_objects(overlay):
    objs = base_objects()
    k = yaml.safe_load((K8S / "overlays" / overlay / "kustomization.yaml").read_text())
    for patch in k["patches"]:
        doc = load_all(K8S / "overlays" / overlay / patch["path"])[0]
        key = (doc["kind"], doc["metadata"]["name"])
        assert key in objs, f"{overlay}/{patch['path']} targets missing {key}"


def test_overlays_use_distinct_namespaces():
    namespaces = {
        o: yaml.safe_load((K8S / "overlays" / o / "kustomization.yaml").read_text())["namespace"]
        for o in ("dev", "prod")
    }
    assert namespaces == {"dev": "shipdata-dev", "prod": "shipdata-prod"}


# --------------------------------------------------------------------- object relationships


def test_selectors_line_up():
    objs = base_objects()
    dep = objs[("Deployment", "data-api")]
    pod_labels = dep["spec"]["template"]["metadata"]["labels"]
    selector = dep["spec"]["selector"]["matchLabels"]
    assert selector.items() <= pod_labels.items(), "Deployment selector must match its pods"
    assert objs[("Service", "data-api")]["spec"]["selector"].items() <= pod_labels.items()
    assert objs[("PodDisruptionBudget", "data-api")]["spec"]["selector"]["matchLabels"].items() <= (
        pod_labels.items()
    )
    hpa = objs[("HorizontalPodAutoscaler", "data-api")]["spec"]["scaleTargetRef"]
    assert (hpa["kind"], hpa["name"]) == ("Deployment", "data-api")
    ing = objs[("Ingress", "data-api")]["spec"]["rules"][0]["http"]["paths"][0]["backend"]["service"]
    assert ing["name"] == "data-api"


def test_volumes_and_config_references_exist():
    objs = base_objects()
    dep = objs[("Deployment", "data-api")]["spec"]["template"]["spec"]
    claims = {v["persistentVolumeClaim"]["claimName"] for v in dep["volumes"] if "persistentVolumeClaim" in v}
    assert claims <= {name for kind, name in objs if kind == "PersistentVolumeClaim"}
    c = dep["containers"][0]
    assert ("ConfigMap", c["envFrom"][0]["configMapRef"]["name"]) in objs
    assert ("Secret", c["env"][0]["valueFrom"]["secretKeyRef"]["name"]) in objs
    assert ("ServiceAccount", dep["serviceAccountName"]) in objs


def test_namespace_enforces_restricted_pod_security():
    ns = base_objects()[("Namespace", "shipdata")]
    assert ns["metadata"]["labels"]["pod-security.kubernetes.io/enforce"] == "restricted"


def test_rbac_role_is_least_privilege():
    role = base_objects()[("Role", "pipeline-runner")]
    for rule in role["rules"]:
        assert "*" not in rule["verbs"] and "*" not in rule["resources"]
        assert "secrets" not in rule["resources"]
        assert "pods/exec" not in rule["resources"]


# --------------------------------------------------------------------- Helm chart


def _value_paths(d: dict, prefix: str = "") -> set[str]:
    paths = set()
    for k, v in d.items():
        p = f"{prefix}.{k}" if prefix else k
        paths.add(p)
        if isinstance(v, dict):
            paths |= _value_paths(v, p)
    return paths


def test_chart_metadata():
    chart = yaml.safe_load((CHART / "Chart.yaml").read_text())
    assert chart["apiVersion"] == "v2"
    assert chart["name"] == "data-api"


def test_helm_templates_only_reference_defined_values():
    defined = _value_paths(yaml.safe_load((CHART / "values.yaml").read_text()))
    used = set()
    for tpl in (CHART / "templates").rglob("*"):
        if tpl.is_file():
            used |= set(re.findall(r"\.Values\.([A-Za-z0-9_.]+)", tpl.read_text()))
    missing = sorted(u for u in used if u not in defined)
    assert missing == []


def test_prod_values_only_override_known_keys():
    defined = _value_paths(yaml.safe_load((CHART / "values.yaml").read_text()))
    prod = _value_paths(yaml.safe_load((CHART / "values-prod.yaml").read_text()))
    # annotation maps are free-form, so ignore keys below *.annotations
    unknown = sorted(p for p in prod - defined if ".annotations." not in p)
    assert unknown == []


# --------------------------------------------------------------------- non-runnable code


@pytest.mark.parametrize(
    "path",
    sorted((REPO_ROOT / "airflow").rglob("*.py")) + sorted((REPO_ROOT / "spark").rglob("*.py")),
    ids=lambda p: p.name,
)
def test_airflow_and_spark_code_compiles(path):
    compile(path.read_text(), str(path), "exec")


@pytest.mark.parametrize("overlay", ["dev", "prod"])
def test_overlay_rolebinding_subject_matches_overlay_namespace(overlay):
    k = yaml.safe_load((K8S / "overlays" / overlay / "kustomization.yaml").read_text())
    patch = load_all(K8S / "overlays" / overlay / "patches" / "rbac-subject.yaml")[0]
    assert {s["namespace"] for s in patch["subjects"]} == {k["namespace"]}
