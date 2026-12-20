"""Load: publish a run's results into the DuckDB warehouse, atomically and idempotently.

Two properties matter for any batch job running on Kubernetes, where pods get retried,
evicted and rescheduled at any time:

* Idempotency - re-running the job for the same run_date gives the same end state.
  We DELETE the run_date partition and INSERT it again inside one transaction.
* Atomic publish - readers (the data API) never see a half-written file. We work on a
  temporary copy of the warehouse and `os.replace()` it over the live file at the end.
  `os.replace` is atomic on POSIX file systems when source and target are in the same
  directory, which is why the temp file lives next to the real one.

DuckDB allows ONE writer process per database file. That is why the backfill Job in
k8s/base/etl-backfill-job.yaml uses `parallelism: 1`. At real scale you would write
partitioned Parquet/Iceberg to object storage instead, where each partition is
independent and many pods can write in parallel.
"""

from __future__ import annotations

import os
import shutil
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

import duckdb
import pandas as pd

DDL = [
    """
    CREATE TABLE IF NOT EXISTS shipments (
        shipment_id VARCHAR, run_date DATE, origin_hub VARCHAR, dest_hub VARCHAR,
        lane VARCHAR, carrier VARCHAR, service_level VARCHAR, status VARCHAR,
        weight_kg DOUBLE, cost_usd DOUBLE, picked_up_at TIMESTAMP, delivered_at TIMESTAMP,
        updated_at TIMESTAMP, sla_hours INTEGER, transit_hours DOUBLE, on_time BOOLEAN
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS daily_hub_metrics (
        run_date DATE, origin_hub VARCHAR, shipments INTEGER, delivered INTEGER,
        on_time INTEGER, on_time_rate DOUBLE, avg_transit_hours DOUBLE,
        p95_transit_hours DOUBLE, total_cost_usd DOUBLE, total_weight_kg DOUBLE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS rejects (
        run_date DATE, shipment_id VARCHAR, reject_reason VARCHAR, raw_row VARCHAR
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS etl_runs (
        run_id VARCHAR, run_date DATE, rows_in INTEGER, rows_loaded INTEGER,
        rows_rejected INTEGER, duplicates_dropped INTEGER,
        started_at TIMESTAMP, finished_at TIMESTAMP
    )
    """,
]

SHIPMENT_COLS = [
    "shipment_id",
    "run_date",
    "origin_hub",
    "dest_hub",
    "lane",
    "carrier",
    "service_level",
    "status",
    "weight_kg",
    "cost_usd",
    "picked_up_at",
    "delivered_at",
    "updated_at",
    "sla_hours",
    "transit_hours",
    "on_time",
]


@dataclass(frozen=True)
class RunStats:
    run_id: str
    run_date: date
    rows_in: int
    rows_loaded: int
    rows_rejected: int
    duplicates_dropped: int
    started_at: datetime


def _rejects_frame(rejects: pd.DataFrame, run_date: date) -> pd.DataFrame:
    if rejects.empty:
        return pd.DataFrame(columns=["run_date", "shipment_id", "reject_reason", "raw_row"])
    raw_cols = [c for c in rejects.columns if c != "reject_reason"]
    return pd.DataFrame(
        {
            "run_date": pd.Timestamp(run_date).date(),
            "shipment_id": rejects["shipment_id"].astype(str),
            "reject_reason": rejects["reject_reason"].astype(str),
            "raw_row": rejects[raw_cols].astype(str).agg("|".join, axis=1),
        }
    )


def publish(
    warehouse_path: Path,
    shipments: pd.DataFrame,
    metrics: pd.DataFrame,
    rejects: pd.DataFrame,
    stats: RunStats,
    export_dir: Path | None = None,
) -> Path:
    """Write one run_date partition into the warehouse and atomically swap it live."""
    warehouse_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = warehouse_path.with_name(f".{warehouse_path.name}.{uuid.uuid4().hex}.tmp")
    if warehouse_path.exists():
        shutil.copy2(warehouse_path, tmp_path)

    rej = _rejects_frame(rejects, stats.run_date)
    ship = shipments[SHIPMENT_COLS]
    try:
        con = duckdb.connect(str(tmp_path))
        try:
            for stmt in DDL:
                con.execute(stmt)
            con.register("ship_df", ship)
            con.register("metrics_df", metrics)
            con.register("rej_df", rej)
            con.execute("BEGIN TRANSACTION")
            for table in ("shipments", "daily_hub_metrics", "rejects"):
                con.execute(f"DELETE FROM {table} WHERE run_date = ?", [stats.run_date])
            con.execute("INSERT INTO shipments SELECT * FROM ship_df")
            con.execute("INSERT INTO daily_hub_metrics SELECT * FROM metrics_df")
            con.execute("INSERT INTO rejects SELECT * FROM rej_df")
            con.execute(
                "INSERT INTO etl_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    stats.run_id,
                    stats.run_date,
                    stats.rows_in,
                    stats.rows_loaded,
                    stats.rows_rejected,
                    stats.duplicates_dropped,
                    stats.started_at.replace(tzinfo=None),
                    datetime.now(UTC).replace(tzinfo=None),
                ],
            )
            con.execute("COMMIT")
            if export_dir is not None:
                _export_parquet(con, export_dir, stats.run_date)
            con.execute("CHECKPOINT")
        finally:
            con.close()
        os.replace(tmp_path, warehouse_path)  # atomic swap: readers see old OR new, never half
    finally:
        if tmp_path.exists():
            tmp_path.unlink()
        wal = tmp_path.with_name(tmp_path.name + ".wal")
        if wal.exists():
            wal.unlink()
    return warehouse_path


def _export_parquet(con: duckdb.DuckDBPyConnection, export_dir: Path, run_date: date) -> None:
    """Also write the partition as Parquet (the lake-friendly format other engines read)."""
    for table in ("shipments", "daily_hub_metrics"):
        target = export_dir / table / f"run_date={run_date.isoformat()}"
        target.mkdir(parents=True, exist_ok=True)
        out = (target / "part-0.parquet").as_posix().replace("'", "''")
        con.execute(
            f"COPY (SELECT * EXCLUDE (run_date) FROM {table} WHERE run_date = DATE '{run_date}') "
            f"TO '{out}' (FORMAT PARQUET)"
        )
