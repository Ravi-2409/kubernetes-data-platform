from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from shipdata.api.main import create_app
from shipdata.config import ApiSettings

KEY = {"X-API-Key": "test-key"}


@pytest.fixture()
def client(warehouse: Path) -> TestClient:
    return TestClient(create_app(ApiSettings(warehouse, "test-key", "WARNING")))


@pytest.fixture()
def empty_client(tmp_path: Path) -> TestClient:
    return TestClient(create_app(ApiSettings(tmp_path / "missing.duckdb", None, "WARNING")))


def test_liveness_does_not_depend_on_warehouse(empty_client):
    assert empty_client.get("/healthz").json() == {"status": "ok"}


def test_readiness_fails_without_warehouse(empty_client):
    r = empty_client.get("/readyz")
    assert r.status_code == 503
    assert "warehouse unavailable" in r.json()["detail"]


def test_readiness_ok_with_warehouse(client):
    r = client.get("/readyz")
    assert r.status_code == 200
    assert r.json()["latest_run_date"] == "2026-12-01"


def test_api_key_required(client):
    assert client.get("/v1/hubs").status_code == 401
    assert client.get("/v1/hubs", headers={"X-API-Key": "wrong"}).status_code == 401
    assert client.get("/v1/hubs", headers=KEY).status_code == 200


def test_probes_do_not_require_api_key(client):
    assert client.get("/healthz").status_code == 200
    assert client.get("/metrics").status_code == 200


def test_list_hubs(client):
    assert client.get("/v1/hubs", headers=KEY).json() == sorted(
        ["ATL", "CHI", "DAL", "DEN", "LAX", "NYC", "SEA", "MIA"]
    )


def test_hub_metrics_with_date_filter(client):
    r = client.get("/v1/hubs/atl/metrics", headers=KEY)  # case-insensitive hub
    assert r.status_code == 200
    assert [m["run_date"] for m in r.json()] == ["2026-11-30", "2026-12-01"]
    r = client.get("/v1/hubs/ATL/metrics?start=2026-12-01", headers=KEY)
    assert [m["run_date"] for m in r.json()] == ["2026-12-01"]


def test_hub_metrics_validation(client):
    assert client.get("/v1/hubs/ATL/metrics?start=2026-12-02&end=2026-12-01", headers=KEY).status_code == 422
    assert client.get("/v1/hubs/ATL/metrics?start=not-a-date", headers=KEY).status_code == 422
    assert client.get("/v1/hubs/XXX/metrics", headers=KEY).status_code == 404


def test_get_shipment(client):
    hub_rows = client.get("/v1/hubs/ATL/metrics", headers=KEY).json()
    assert hub_rows
    r = client.get("/v1/shipments/SHP-20261201-000001", headers=KEY)
    if r.status_code == 404:  # that id may have been rejected as dirty; try the next one
        r = client.get("/v1/shipments/SHP-20261201-000002", headers=KEY)
    body = r.json()
    assert r.status_code == 200
    assert body["lane"] == f"{body['origin_hub']}->{body['dest_hub']}"
    assert client.get("/v1/shipments/NOPE", headers=KEY).status_code == 404


def test_latest_run(client):
    body = client.get("/v1/runs/latest", headers=KEY).json()
    assert body["run_date"] == "2026-12-01"
    assert body["rows_loaded"] > 0


def test_metrics_use_route_templates_not_raw_paths(client):
    client.get("/v1/shipments/NOPE-1", headers=KEY)
    client.get("/v1/shipments/NOPE-2", headers=KEY)
    text = client.get("/metrics").text
    assert 'route="/v1/shipments/{shipment_id}",status="404"} 2' in text
    assert "NOPE-1" not in text
    assert "shipdata_http_request_duration_seconds_bucket" in text


def test_api_sees_new_data_after_atomic_swap(client, raw_dir, warehouse):
    """The ETL replaces the file; the next request must see it without a restart."""
    from datetime import date

    from shipdata.datagen import generate
    from shipdata.etl.job import run
    from tests.conftest import make_settings

    generate(raw_dir, date(2026, 12, 2), days=1, rows_per_day=300, seed=7)
    run(make_settings(raw_dir, warehouse, date(2026, 12, 2)))
    assert client.get("/readyz").json()["latest_run_date"] == "2026-12-02"
