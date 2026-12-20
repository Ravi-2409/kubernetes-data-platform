"""Configuration loaded from environment variables (12-factor style).

On Kubernetes these variables come from a ConfigMap (non-secret settings) and a
Secret (the API key). Locally they come from your shell or a `.env` file.
Every setting has a safe default so the code also runs on a laptop with no setup.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path


class ConfigError(ValueError):
    """Raised when configuration is invalid. The ETL maps this to a non-retryable exit code."""


def _get(env: Mapping[str, str], key: str, default: str) -> str:
    value = env.get(key, default)
    return value.strip() if isinstance(value, str) else default


def _parse_date(raw: str, key: str) -> date:
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise ConfigError(f"{key} must be an ISO date (YYYY-MM-DD), got {raw!r}") from exc


def resolve_run_date(env: Mapping[str, str], today: date | None = None) -> date:
    """Decide which day the ETL should process.

    Precedence (highest first):
      1. SHIPDATA_RUN_DATE                   - explicit date (manual reruns / Airflow {{ ds }})
      2. SHIPDATA_BACKFILL_END_DATE + JOB_COMPLETION_INDEX
                                             - Indexed Job backfill: pod N processes end - N days
      3. default                             - "yesterday", the normal nightly CronJob behaviour
    """
    today = today or date.today()
    explicit = _get(env, "SHIPDATA_RUN_DATE", "")
    if explicit:
        return _parse_date(explicit, "SHIPDATA_RUN_DATE")

    backfill_end = _get(env, "SHIPDATA_BACKFILL_END_DATE", "")
    if backfill_end:
        end = _parse_date(backfill_end, "SHIPDATA_BACKFILL_END_DATE")
        raw_index = _get(env, "JOB_COMPLETION_INDEX", "0")
        try:
            index = int(raw_index)
        except ValueError as exc:
            raise ConfigError(f"JOB_COMPLETION_INDEX must be an int, got {raw_index!r}") from exc
        if index < 0:
            raise ConfigError("JOB_COMPLETION_INDEX must be >= 0")
        return end - timedelta(days=index)

    return today - timedelta(days=1)


@dataclass(frozen=True)
class EtlSettings:
    raw_dir: Path
    warehouse_path: Path
    export_dir: Path | None
    run_date: date
    max_reject_ratio: float

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None, today: date | None = None) -> EtlSettings:
        env = os.environ if env is None else env
        raw_ratio = _get(env, "SHIPDATA_MAX_REJECT_RATIO", "0.05")
        try:
            ratio = float(raw_ratio)
        except ValueError as exc:
            raise ConfigError(f"SHIPDATA_MAX_REJECT_RATIO must be a float, got {raw_ratio!r}") from exc
        if not 0.0 <= ratio <= 1.0:
            raise ConfigError("SHIPDATA_MAX_REJECT_RATIO must be between 0 and 1")
        export = _get(env, "SHIPDATA_EXPORT_DIR", "")
        return cls(
            raw_dir=Path(_get(env, "SHIPDATA_RAW_DIR", "data/raw")),
            warehouse_path=Path(_get(env, "SHIPDATA_WAREHOUSE_PATH", "data/warehouse/shipdata.duckdb")),
            export_dir=Path(export) if export else None,
            run_date=resolve_run_date(env, today),
            max_reject_ratio=ratio,
        )


@dataclass(frozen=True)
class ApiSettings:
    warehouse_path: Path
    api_key: str | None
    log_level: str

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> ApiSettings:
        env = os.environ if env is None else env
        key = _get(env, "SHIPDATA_API_KEY", "")
        return cls(
            warehouse_path=Path(_get(env, "SHIPDATA_WAREHOUSE_PATH", "data/warehouse/shipdata.duckdb")),
            # Empty key disables auth (local dev only). On Kubernetes it comes from a Secret.
            api_key=key or None,
            log_level=_get(env, "LOG_LEVEL", "INFO").upper(),
        )
