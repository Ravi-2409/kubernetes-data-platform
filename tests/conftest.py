"""Shared fixtures: a tiny generated dataset and a warehouse built from it."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from shipdata.config import EtlSettings
from shipdata.datagen import generate
from shipdata.etl.job import run

END_DATE = date(2026, 12, 1)
REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture()
def raw_dir(tmp_path: Path) -> Path:
    out = tmp_path / "raw"
    generate(out, END_DATE, days=2, rows_per_day=400, seed=7)
    return out


def make_settings(raw_dir: Path, warehouse: Path, run_date: date = END_DATE, **kw) -> EtlSettings:
    return EtlSettings(
        raw_dir=raw_dir,
        warehouse_path=warehouse,
        export_dir=kw.get("export_dir"),
        run_date=run_date,
        max_reject_ratio=kw.get("max_reject_ratio", 0.10),
    )


@pytest.fixture()
def warehouse(raw_dir: Path, tmp_path: Path) -> Path:
    path = tmp_path / "wh" / "shipdata.duckdb"
    for day in (date(2026, 11, 30), END_DATE):
        run(make_settings(raw_dir, path, day))
    return path
