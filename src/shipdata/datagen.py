"""Deterministic generator for raw shipment files.

Scenario: "Parcelwise Logistics" (fictional) moves parcels between 8 hubs. Every night
the operational system drops one CSV per day into object storage / a shared volume:

    <raw_dir>/dt=YYYY-MM-DD/shipments.csv

The generator intentionally injects realistic dirty data so the ETL has work to do:
duplicate rows (re-sent updates), missing hubs, negative weights, unknown status codes
and unparseable timestamps. Same seed + same dates => byte-identical files.

Run:  python -m shipdata.datagen --days 7 --end-date 2026-12-01 --out data/raw
"""

from __future__ import annotations

import argparse
import csv
import random
from collections.abc import Iterator
from datetime import date, datetime, timedelta
from pathlib import Path

HUBS = ["ATL", "CHI", "DAL", "DEN", "LAX", "NYC", "SEA", "MIA"]
CARRIERS = ["own-fleet", "partner-a", "partner-b"]
SERVICE_LEVELS = {"overnight": 12, "express": 24, "standard": 72}  # SLA in hours
STATUSES = ["delivered", "in_transit", "returned", "lost"]
STATUS_WEIGHTS = [0.86, 0.10, 0.03, 0.01]

COLUMNS = [
    "shipment_id",
    "origin_hub",
    "dest_hub",
    "carrier",
    "service_level",
    "status",
    "weight_kg",
    "cost_usd",
    "picked_up_at",
    "delivered_at",
    "updated_at",
]

TS_FMT = "%Y-%m-%dT%H:%M:%S"


def _rows_for_day(day: date, n: int, rng: random.Random) -> Iterator[dict[str, str]]:
    day_start = datetime(day.year, day.month, day.day)
    for i in range(n):
        origin, dest = rng.sample(HUBS, 2)
        service = rng.choices(list(SERVICE_LEVELS), weights=[0.15, 0.35, 0.50])[0]
        status = rng.choices(STATUSES, weights=STATUS_WEIGHTS)[0]
        carrier = rng.choice(CARRIERS)
        picked = day_start + timedelta(seconds=rng.randint(0, 86_399))
        sla = SERVICE_LEVELS[service]
        # Most parcels arrive within SLA; partner-b is slower to make metrics interesting.
        slowness = 1.35 if carrier == "partner-b" else 1.0
        transit_h = max(1.0, rng.gauss(sla * 0.75 * slowness, sla * 0.2))
        delivered = picked + timedelta(hours=transit_h) if status == "delivered" else None
        weight = round(rng.lognormvariate(1.0, 0.8), 2)
        cost = round(4.0 + weight * {"overnight": 3.1, "express": 1.9, "standard": 0.9}[service], 2)
        updated = (delivered or picked) + timedelta(minutes=rng.randint(1, 120))
        yield {
            "shipment_id": f"SHP-{day:%Y%m%d}-{i:06d}",
            "origin_hub": origin,
            "dest_hub": dest,
            "carrier": carrier,
            "service_level": service,
            "status": status,
            "weight_kg": f"{weight}",
            "cost_usd": f"{cost}",
            "picked_up_at": picked.strftime(TS_FMT),
            "delivered_at": delivered.strftime(TS_FMT) if delivered else "",
            "updated_at": updated.strftime(TS_FMT),
        }


def _corrupt(rows: list[dict[str, str]], rng: random.Random) -> list[dict[str, str]]:
    """Inject ~3% dirty data of different kinds, plus ~1.5% duplicate updates."""
    out: list[dict[str, str]] = []
    for row in rows:
        r = rng.random()
        if r < 0.006:
            row = {**row, "origin_hub": ""}
        elif r < 0.012:
            row = {**row, "weight_kg": f"-{row['weight_kg']}"}
        elif r < 0.018:
            row = {**row, "status": "UNKNOWN_42"}
        elif r < 0.024:
            row = {**row, "picked_up_at": "not-a-timestamp"}
        elif r < 0.030 and row["delivered_at"]:
            # delivered before picked up: a classic clock-skew bug upstream
            row = {**row, "delivered_at": "2000-01-01T00:00:00"}
        out.append(row)
        if rng.random() < 0.015:
            # The source re-sends a row with a later updated_at (e.g. status correction).
            dup = dict(row)
            dup["updated_at"] = (datetime.strptime(row["updated_at"], TS_FMT) + timedelta(hours=1)).strftime(
                TS_FMT
            )
            out.append(dup)
    return out


def generate(
    out_dir: Path, end_date: date, days: int = 7, rows_per_day: int = 2000, seed: int = 42
) -> list[Path]:
    """Write `days` daily partitions ending at `end_date` (inclusive). Returns written paths."""
    written: list[Path] = []
    for offset in range(days - 1, -1, -1):
        day = end_date - timedelta(days=offset)
        # Seed per day so each partition is reproducible on its own (idempotent backfills).
        rng = random.Random(f"{seed}-{day.isoformat()}")
        rows = _corrupt(list(_rows_for_day(day, rows_per_day, rng)), rng)
        part = out_dir / f"dt={day.isoformat()}"
        part.mkdir(parents=True, exist_ok=True)
        path = part / "shipments.csv"
        with path.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=COLUMNS)
            writer.writeheader()
            writer.writerows(rows)
        written.append(path)
    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate raw shipment CSV partitions.")
    parser.add_argument("--out", type=Path, default=Path("data/raw"))
    parser.add_argument("--end-date", type=date.fromisoformat, default=date.today() - timedelta(days=1))
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--rows-per-day", type=int, default=2000)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args(argv)
    paths = generate(args.out, args.end_date, args.days, args.rows_per_day, args.seed)
    for p in paths:
        print(f"wrote {p}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
