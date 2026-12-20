"""Read-only access to the DuckDB warehouse.

We open a fresh read-only connection per request. That is cheap for DuckDB and has an
important side effect: after the ETL atomically replaces the warehouse file
(`os.replace`), the very next request sees the new data - no restart needed.
"""

from __future__ import annotations

import math
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from typing import Any

import duckdb


class WarehouseUnavailable(RuntimeError):
    """The warehouse file is missing or unreadable (the API is not ready)."""


def _clean(value: Any) -> Any:
    if isinstance(value, float) and math.isnan(value):
        return None
    return value


class Warehouse:
    def __init__(self, path: Path) -> None:
        self.path = path

    @contextmanager
    def _connect(self) -> Iterator[duckdb.DuckDBPyConnection]:
        if not self.path.exists():
            raise WarehouseUnavailable(f"warehouse file not found: {self.path}")
        try:
            con = duckdb.connect(str(self.path), read_only=True)
        except duckdb.Error as exc:  # corrupt or locked file
            raise WarehouseUnavailable(str(exc)) from exc
        try:
            yield con
        finally:
            con.close()

    def _rows(self, sql: str, params: list[Any] | None = None) -> list[dict[str, Any]]:
        with self._connect() as con:
            cur = con.execute(sql, params or [])
            cols = [d[0] for d in cur.description]
            return [{c: _clean(v) for c, v in zip(cols, row, strict=True)} for row in cur.fetchall()]

    def latest_run_date(self) -> date | None:
        rows = self._rows("SELECT max(run_date) AS d FROM etl_runs")
        return rows[0]["d"] if rows else None

    def list_hubs(self) -> list[str]:
        rows = self._rows("SELECT DISTINCT origin_hub FROM daily_hub_metrics ORDER BY 1")
        return [r["origin_hub"] for r in rows]

    def hub_metrics(self, hub: str, start: date | None, end: date | None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM daily_hub_metrics WHERE origin_hub = ?"
        params: list[Any] = [hub]
        if start:
            sql += " AND run_date >= ?"
            params.append(start)
        if end:
            sql += " AND run_date <= ?"
            params.append(end)
        return self._rows(sql + " ORDER BY run_date", params)

    def get_shipment(self, shipment_id: str) -> dict[str, Any] | None:
        rows = self._rows("SELECT * FROM shipments WHERE shipment_id = ?", [shipment_id])
        return rows[0] if rows else None

    def latest_run(self) -> dict[str, Any] | None:
        rows = self._rows("SELECT * FROM etl_runs ORDER BY finished_at DESC LIMIT 1")
        return rows[0] if rows else None
