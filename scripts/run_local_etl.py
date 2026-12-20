#!/usr/bin/env python3
"""Run the ETL locally for a range of days (what the Indexed backfill Job does on k8s).

python scripts/run_local_etl.py --end-date 2026-12-01 --days 7
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from shipdata.etl import job


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--end-date", type=date.fromisoformat, required=True)
    parser.add_argument("--days", type=int, default=7)
    args = parser.parse_args()

    os.environ.setdefault("SHIPDATA_RAW_DIR", "data/raw")
    os.environ.setdefault("SHIPDATA_WAREHOUSE_PATH", "data/warehouse/shipdata.duckdb")
    os.environ.setdefault("SHIPDATA_EXPORT_DIR", "data/exports")
    for offset in range(args.days - 1, -1, -1):
        day = args.end_date - timedelta(days=offset)
        code = job.main(["--run-date", day.isoformat()])
        if code != job.EXIT_OK:
            print(f"ETL failed for {day} with exit code {code}", file=sys.stderr)
            return code
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
