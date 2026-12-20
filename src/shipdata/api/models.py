"""Pydantic response models: the API's public contract (also drives the OpenAPI docs)."""

from __future__ import annotations

from datetime import date, datetime

from pydantic import BaseModel


class Health(BaseModel):
    status: str


class Readiness(BaseModel):
    status: str
    warehouse: str
    latest_run_date: date | None = None


class Shipment(BaseModel):
    shipment_id: str
    run_date: date
    origin_hub: str
    dest_hub: str
    lane: str
    carrier: str
    service_level: str
    status: str
    weight_kg: float
    cost_usd: float
    picked_up_at: datetime
    delivered_at: datetime | None = None
    sla_hours: int
    transit_hours: float | None = None
    on_time: bool


class HubDailyMetrics(BaseModel):
    run_date: date
    origin_hub: str
    shipments: int
    delivered: int
    on_time: int
    on_time_rate: float | None = None
    avg_transit_hours: float | None = None
    p95_transit_hours: float | None = None
    total_cost_usd: float
    total_weight_kg: float


class EtlRun(BaseModel):
    run_id: str
    run_date: date
    rows_in: int
    rows_loaded: int
    rows_rejected: int
    duplicates_dropped: int
    started_at: datetime
    finished_at: datetime
