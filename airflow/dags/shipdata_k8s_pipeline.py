"""Airflow DAG: orchestrate the platform with KubernetesPodOperator + Spark Operator.

Why KubernetesPodOperator (KPO)? Each task runs in its OWN pod with its OWN image, so
the Airflow workers never need pandas/duckdb/spark installed, dependency conflicts
between teams disappear, and each task gets its own CPU/memory requests.

Compare with the KubernetesExecutor: there EVERY Airflow task (even a PythonOperator)
gets a fresh pod, built from the Airflow image. KPO is per-task and can use any image.
Both can be combined. See docs/07-operators-and-data-workloads.md.

This file needs `apache-airflow` and `apache-airflow-providers-cncf-kubernetes`, which
are not in this repo's requirements; CI only syntax-checks it.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from airflow import DAG
from airflow.providers.cncf.kubernetes.operators.pod import KubernetesPodOperator
from airflow.providers.cncf.kubernetes.operators.spark_kubernetes import (
    SparkKubernetesOperator,
)
from kubernetes.client import models as k8s

NAMESPACE = "shipdata-prod"
ETL_IMAGE = "ghcr.io/example-org/shipdata-etl:0.1.0"

# Same hardening as the raw manifests: non-root, no privilege escalation.
POD_SECURITY = k8s.V1PodSecurityContext(
    run_as_non_root=True,
    run_as_user=10001,
    fs_group=10001,
    seccomp_profile=k8s.V1SeccompProfile(type="RuntimeDefault"),
)
CONTAINER_SECURITY = k8s.V1SecurityContext(
    allow_privilege_escalation=False,
    read_only_root_filesystem=True,
    capabilities=k8s.V1Capabilities(drop=["ALL"]),
)
DATA_VOLUME = k8s.V1Volume(
    name="data",
    persistent_volume_claim=k8s.V1PersistentVolumeClaimVolumeSource(claim_name="shipdata-data"),
)
TMP_VOLUME = k8s.V1Volume(name="tmp", empty_dir=k8s.V1EmptyDirVolumeSource(size_limit="512Mi"))

default_args = {
    "owner": "data-platform",
    "retries": 2,
    "retry_delay": timedelta(minutes=5),
    "retry_exponential_backoff": True,
}

with DAG(
    dag_id="shipdata_nightly",
    start_date=datetime(2026, 11, 1),
    schedule="30 2 * * *",
    catchup=False,
    max_active_runs=1,  # same intent as CronJob concurrencyPolicy: Forbid
    default_args=default_args,
    tags=["kubernetes", "shipdata"],
) as dag:
    etl = KubernetesPodOperator(
        task_id="shipments_etl",
        name="shipments-etl",
        namespace=NAMESPACE,
        service_account_name="etl",
        image=ETL_IMAGE,
        # {{ ds }} = logical date: makes reruns/backfills of a given day deterministic.
        arguments=["--run-date", "{{ ds }}"],
        env_from=[k8s.V1EnvFromSource(config_map_ref=k8s.V1ConfigMapEnvSource(name="shipdata-config"))],
        container_resources=k8s.V1ResourceRequirements(
            requests={"cpu": "250m", "memory": "512Mi"},
            limits={"cpu": "1", "memory": "1Gi"},
        ),
        security_context=POD_SECURITY,
        container_security_context=CONTAINER_SECURITY,
        volumes=[DATA_VOLUME, TMP_VOLUME],
        volume_mounts=[
            k8s.V1VolumeMount(name="data", mount_path="/data"),
            k8s.V1VolumeMount(name="tmp", mount_path="/tmp"),
        ],
        labels={"app.kubernetes.io/name": "shipments-etl", "app.kubernetes.io/part-of": "shipdata"},
        get_logs=True,                       # stream pod logs into the Airflow task log
        on_finish_action="delete_succeeded_pod",  # keep failed pods for debugging
        startup_timeout_seconds=600,         # image pulls + node scale-up can be slow
    )

    route_metrics = SparkKubernetesOperator(
        task_id="daily_route_metrics",
        namespace=NAMESPACE,
        application_file="sparkapplication.yaml",  # templated copy of k8s/spark/...
        kubernetes_conn_id="kubernetes_default",
    )

    etl >> route_metrics
