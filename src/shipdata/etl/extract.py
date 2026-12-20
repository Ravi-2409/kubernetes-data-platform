"""Extract: read one raw daily partition as strings (no type coercion yet).

Reading everything as `str` is deliberate: type parsing happens in `transform.py`,
where a bad value becomes a *rejected row with a reason* instead of a crash.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pandas as pd

from shipdata.datagen import COLUMNS


class InputMissingError(FileNotFoundError):
    """The partition for the run date has not landed yet. Retryable (exit code 3)."""


def partition_path(raw_dir: Path, run_date: date) -> Path:
    return raw_dir / f"dt={run_date.isoformat()}" / "shipments.csv"


def read_partition(raw_dir: Path, run_date: date) -> pd.DataFrame:
    path = partition_path(raw_dir, run_date)
    if not path.exists():
        raise InputMissingError(f"raw partition not found: {path}")
    df = pd.read_csv(path, dtype=str, keep_default_na=False)
    missing = [c for c in COLUMNS if c not in df.columns]
    if missing:
        # A schema change upstream is not something a retry will fix.
        raise ValueError(f"raw file {path} is missing columns: {missing}")
    return df[COLUMNS]
