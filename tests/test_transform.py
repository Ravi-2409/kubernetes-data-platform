from datetime import date

import pandas as pd
import pytest

from shipdata.datagen import COLUMNS
from shipdata.etl.transform import clean, daily_hub_metrics, enrich

RUN_DATE = date(2026, 12, 1)


def row(**overrides) -> dict[str, str]:
    base = {
        "shipment_id": "SHP-1",
        "origin_hub": "ATL",
        "dest_hub": "NYC",
        "carrier": "own-fleet",
        "service_level": "express",
        "status": "delivered",
        "weight_kg": "2.5",
        "cost_usd": "8.75",
        "picked_up_at": "2026-12-01T08:00:00",
        "delivered_at": "2026-12-02T06:00:00",
        "updated_at": "2026-12-02T06:30:00",
    }
    return {**base, **overrides}


def frame(*rows: dict[str, str]) -> pd.DataFrame:
    return pd.DataFrame(list(rows), columns=COLUMNS)


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"shipment_id": ""}, "missing_shipment_id"),
        ({"origin_hub": ""}, "unknown_origin_hub"),
        ({"dest_hub": "XXX"}, "unknown_dest_hub"),
        ({"service_level": "teleport"}, "unknown_service_level"),
        ({"status": "UNKNOWN_42"}, "unknown_status"),
        ({"weight_kg": "-1"}, "bad_weight"),
        ({"weight_kg": "abc"}, "bad_weight"),
        ({"cost_usd": "-3"}, "bad_cost"),
        ({"picked_up_at": "not-a-timestamp"}, "bad_picked_up_at"),
        ({"delivered_at": "2000-01-01T00:00:00"}, "delivered_before_pickup"),
        ({"delivered_at": ""}, "delivered_without_timestamp"),
    ],
)
def test_each_rule_rejects_with_reason(overrides, reason):
    result = clean(frame(row(**overrides)))
    assert result.clean.empty
    assert result.rejects["reject_reason"].tolist() == [reason]


def test_first_failing_rule_is_reported():
    result = clean(frame(row(origin_hub="", weight_kg="-1")))
    assert result.rejects["reject_reason"].tolist() == ["unknown_origin_hub"]


def test_in_transit_without_delivery_is_valid():
    result = clean(frame(row(status="in_transit", delivered_at="")))
    assert len(result.clean) == 1
    assert pd.isna(result.clean.loc[0, "delivered_at"])


def test_dedup_keeps_latest_update():
    older = row(status="in_transit", delivered_at="", updated_at="2026-12-01T09:00:00")
    newer = row(updated_at="2026-12-02T07:00:00")
    result = clean(frame(newer, older))
    assert result.duplicates_dropped == 1
    assert result.clean.loc[0, "status"] == "delivered"


def test_enrich_computes_transit_and_on_time():
    late = row(shipment_id="SHP-2", delivered_at="2026-12-02T10:00:00")  # 26h > 24h SLA
    out = enrich(clean(frame(row(), late)).clean, RUN_DATE).set_index("shipment_id")
    assert out.loc["SHP-1", "transit_hours"] == 22.0
    assert bool(out.loc["SHP-1", "on_time"]) is True
    assert bool(out.loc["SHP-2", "on_time"]) is False
    assert out.loc["SHP-1", "lane"] == "ATL->NYC"
    assert out.loc["SHP-1", "sla_hours"] == 24


def test_daily_hub_metrics_aggregates_per_origin():
    rows = [
        row(shipment_id="A"),
        row(shipment_id="B", delivered_at="2026-12-02T10:00:00"),
        row(shipment_id="C", status="in_transit", delivered_at=""),
        row(shipment_id="D", origin_hub="SEA", dest_hub="LAX"),
    ]
    metrics = daily_hub_metrics(enrich(clean(frame(*rows)).clean, RUN_DATE)).set_index("origin_hub")
    atl = metrics.loc["ATL"]
    assert atl["shipments"] == 3
    assert atl["delivered"] == 2
    assert atl["on_time"] == 1
    assert atl["on_time_rate"] == 0.5
    assert metrics.loc["SEA", "shipments"] == 1


def test_hub_with_no_deliveries_has_null_rate():
    metrics = daily_hub_metrics(enrich(clean(frame(row(status="lost", delivered_at=""))).clean, RUN_DATE))
    assert metrics.loc[0, "delivered"] == 0
    assert pd.isna(metrics.loc[0, "on_time_rate"])
