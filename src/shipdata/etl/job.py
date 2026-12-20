"""ETL entrypoint: `python -m shipdata.etl.job [--run-date YYYY-MM-DD]`.

Exit codes are part of the contract with Kubernetes. The CronJob's `podFailurePolicy`
(k8s/base/etl-cronjob.yaml) uses them to decide whether a retry can help:

    0  success
    2  configuration error         -> FailJob immediately (retrying won't fix config)
    3  input partition missing     -> retry with backoff (the file may still land)
    4  data-quality gate failed    -> FailJob immediately (bad data needs a human)
    1  anything unexpected         -> retry with backoff (could be transient)
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import uuid
from datetime import UTC, datetime

from shipdata.config import ConfigError, EtlSettings
from shipdata.etl.extract import InputMissingError, read_partition
from shipdata.etl.load import RunStats, publish
from shipdata.etl.transform import clean, daily_hub_metrics, enrich
from shipdata.logging_utils import configure_logging

EXIT_OK = 0
EXIT_UNEXPECTED = 1
EXIT_CONFIG = 2
EXIT_INPUT_MISSING = 3
EXIT_DATA_QUALITY = 4

log = logging.getLogger("shipdata.etl")


class DataQualityError(RuntimeError):
    pass


def run(settings: EtlSettings) -> RunStats:
    started = datetime.now(UTC)
    run_id = uuid.uuid4().hex[:12]
    ctx = {"run_id": run_id, "run_date": settings.run_date.isoformat()}
    log.info("etl started", extra=ctx)

    raw = read_partition(settings.raw_dir, settings.run_date)
    result = clean(raw)
    rows_in = len(raw)
    reject_ratio = len(result.rejects) / rows_in if rows_in else 1.0
    log.info(
        "validation finished",
        extra={
            **ctx,
            "rows_in": rows_in,
            "rejected": len(result.rejects),
            "duplicates_dropped": result.duplicates_dropped,
            "reject_ratio": round(reject_ratio, 4),
        },
    )
    if reject_ratio > settings.max_reject_ratio:
        raise DataQualityError(
            f"reject ratio {reject_ratio:.2%} exceeds limit {settings.max_reject_ratio:.2%}"
        )

    enriched = enrich(result.clean, settings.run_date)
    metrics = daily_hub_metrics(enriched)
    stats = RunStats(
        run_id=run_id,
        run_date=settings.run_date,
        rows_in=rows_in,
        rows_loaded=len(enriched),
        rows_rejected=len(result.rejects),
        duplicates_dropped=result.duplicates_dropped,
        started_at=started,
    )
    publish(settings.warehouse_path, enriched, metrics, result.rejects, stats, settings.export_dir)
    log.info(
        "etl finished",
        extra={**ctx, "rows_loaded": stats.rows_loaded, "warehouse": str(settings.warehouse_path)},
    )
    return stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the nightly shipments ETL for one day.")
    parser.add_argument("--run-date", type=str, default=None, help="YYYY-MM-DD (default: env/yesterday)")
    args = parser.parse_args(argv)
    configure_logging()
    try:
        env = dict(os.environ)
        if args.run_date:
            env["SHIPDATA_RUN_DATE"] = args.run_date
        settings = EtlSettings.from_env(env)
    except ConfigError as exc:
        log.error("invalid configuration", extra={"error": str(exc)})
        return EXIT_CONFIG
    try:
        run(settings)
    except InputMissingError as exc:
        log.warning("input missing, will be retried", extra={"error": str(exc)})
        return EXIT_INPUT_MISSING
    except DataQualityError as exc:
        log.error("data quality gate failed", extra={"error": str(exc)})
        return EXIT_DATA_QUALITY
    except Exception:
        log.exception("unexpected failure")
        return EXIT_UNEXPECTED
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
