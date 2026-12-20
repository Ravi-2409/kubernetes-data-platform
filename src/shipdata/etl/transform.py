"""Transform: validate, deduplicate, enrich and aggregate shipments.

All functions are pure (DataFrame in, DataFrame out) so they are easy to unit test
without Kubernetes, Docker or a database.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

import pandas as pd

from shipdata.datagen import HUBS, SERVICE_LEVELS, STATUSES

TS_FMT = "%Y-%m-%dT%H:%M:%S"


@dataclass(frozen=True)
class CleanResult:
    clean: pd.DataFrame
    rejects: pd.DataFrame  # original columns + `reject_reason`
    duplicates_dropped: int


def _reason_series(df: pd.DataFrame) -> pd.Series:
    """Return the first failing rule per row ('' when the row is valid)."""
    picked = pd.to_datetime(df["picked_up_at"], format=TS_FMT, errors="coerce")
    delivered = pd.to_datetime(df["delivered_at"].replace("", None), format=TS_FMT, errors="coerce")
    updated = pd.to_datetime(df["updated_at"], format=TS_FMT, errors="coerce")
    weight = pd.to_numeric(df["weight_kg"], errors="coerce")
    cost = pd.to_numeric(df["cost_usd"], errors="coerce")

    # Order matters: the first rule that fails is the reported reason.
    rules: list[tuple[str, pd.Series]] = [
        ("missing_shipment_id", df["shipment_id"].eq("")),
        ("unknown_origin_hub", ~df["origin_hub"].isin(HUBS)),
        ("unknown_dest_hub", ~df["dest_hub"].isin(HUBS)),
        ("unknown_service_level", ~df["service_level"].isin(list(SERVICE_LEVELS))),
        ("unknown_status", ~df["status"].isin(STATUSES)),
        ("bad_weight", weight.isna() | (weight <= 0)),
        ("bad_cost", cost.isna() | (cost < 0)),
        ("bad_picked_up_at", picked.isna()),
        ("bad_updated_at", updated.isna()),
        ("bad_delivered_at", df["delivered_at"].ne("") & delivered.isna()),
        ("delivered_before_pickup", delivered.notna() & picked.notna() & (delivered < picked)),
        ("delivered_without_timestamp", df["status"].eq("delivered") & df["delivered_at"].eq("")),
    ]
    reason = pd.Series("", index=df.index, dtype=object)
    for name, failed in rules:
        reason = reason.mask(reason.eq("") & failed.fillna(True), name)
    return reason


def clean(raw: pd.DataFrame) -> CleanResult:
    """Validate rows, split rejects, cast types and keep the latest version per shipment."""
    reasons = _reason_series(raw)
    rejects = raw[reasons.ne("")].copy()
    rejects["reject_reason"] = reasons[reasons.ne("")]

    good = raw[reasons.eq("")].copy()
    good["picked_up_at"] = pd.to_datetime(good["picked_up_at"], format=TS_FMT)
    good["delivered_at"] = pd.to_datetime(
        good["delivered_at"].replace("", None), format=TS_FMT, errors="coerce"
    )
    good["updated_at"] = pd.to_datetime(good["updated_at"], format=TS_FMT)
    good["weight_kg"] = good["weight_kg"].astype(float)
    good["cost_usd"] = good["cost_usd"].astype(float)

    before = len(good)
    # Deduplicate: the source may re-send a shipment; the latest updated_at wins.
    good = (
        good.sort_values(["shipment_id", "updated_at"])
        .drop_duplicates(subset="shipment_id", keep="last")
        .reset_index(drop=True)
    )
    return CleanResult(
        clean=good, rejects=rejects.reset_index(drop=True), duplicates_dropped=before - len(good)
    )


def enrich(df: pd.DataFrame, run_date: date) -> pd.DataFrame:
    """Add derived business columns used by the API and the metrics table."""
    out = df.copy()
    out["run_date"] = pd.Timestamp(run_date).date()
    out["lane"] = out["origin_hub"] + "->" + out["dest_hub"]
    out["sla_hours"] = out["service_level"].map(SERVICE_LEVELS).astype(int)
    transit = (out["delivered_at"] - out["picked_up_at"]).dt.total_seconds() / 3600.0
    out["transit_hours"] = transit.round(2)
    out["on_time"] = out["status"].eq("delivered") & (out["transit_hours"] <= out["sla_hours"])
    return out


def daily_hub_metrics(enriched: pd.DataFrame) -> pd.DataFrame:
    """One row per (run_date, origin_hub): volume, on-time rate, transit percentiles, cost."""
    delivered = enriched[enriched["status"].eq("delivered")]
    base = enriched.groupby(["run_date", "origin_hub"], as_index=False).agg(
        shipments=("shipment_id", "count"),
        total_cost_usd=("cost_usd", "sum"),
        total_weight_kg=("weight_kg", "sum"),
    )
    deliv = delivered.groupby(["run_date", "origin_hub"], as_index=False).agg(
        delivered=("shipment_id", "count"),
        on_time=("on_time", "sum"),
        avg_transit_hours=("transit_hours", "mean"),
        p95_transit_hours=("transit_hours", lambda s: s.quantile(0.95)),
    )
    out = base.merge(deliv, on=["run_date", "origin_hub"], how="left")
    out[["delivered", "on_time"]] = out[["delivered", "on_time"]].fillna(0).astype(int)
    out["on_time_rate"] = (out["on_time"] / out["delivered"].where(out["delivered"] > 0)).round(4)
    for col in ["total_cost_usd", "total_weight_kg", "avg_transit_hours", "p95_transit_hours"]:
        out[col] = out[col].astype(float).round(2)
    return out[
        [
            "run_date",
            "origin_hub",
            "shipments",
            "delivered",
            "on_time",
            "on_time_rate",
            "avg_transit_hours",
            "p95_transit_hours",
            "total_cost_usd",
            "total_weight_kg",
        ]
    ].sort_values("origin_hub", ignore_index=True)
