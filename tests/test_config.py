from datetime import date
from pathlib import Path

import pytest

from shipdata.config import ApiSettings, ConfigError, EtlSettings, resolve_run_date

TODAY = date(2026, 12, 19)


def test_default_run_date_is_yesterday():
    assert resolve_run_date({}, TODAY) == date(2026, 12, 18)


def test_explicit_run_date_wins_over_backfill():
    env = {"SHIPDATA_RUN_DATE": "2026-11-05", "SHIPDATA_BACKFILL_END_DATE": "2026-12-01"}
    assert resolve_run_date(env, TODAY) == date(2026, 11, 5)


def test_indexed_job_backfill_uses_completion_index():
    env = {"SHIPDATA_BACKFILL_END_DATE": "2026-12-01", "JOB_COMPLETION_INDEX": "3"}
    assert resolve_run_date(env, TODAY) == date(2026, 11, 28)


@pytest.mark.parametrize(
    "env",
    [
        {"SHIPDATA_RUN_DATE": "12/01/2026"},
        {"SHIPDATA_BACKFILL_END_DATE": "2026-12-01", "JOB_COMPLETION_INDEX": "x"},
        {"SHIPDATA_BACKFILL_END_DATE": "2026-12-01", "JOB_COMPLETION_INDEX": "-1"},
        {"SHIPDATA_MAX_REJECT_RATIO": "1.5"},
        {"SHIPDATA_MAX_REJECT_RATIO": "abc"},
    ],
)
def test_invalid_config_raises(env):
    with pytest.raises(ConfigError):
        EtlSettings.from_env(env, TODAY)


def test_etl_settings_defaults():
    s = EtlSettings.from_env({}, TODAY)
    assert s.raw_dir == Path("data/raw")
    assert s.export_dir is None
    assert s.max_reject_ratio == 0.05


def test_api_settings_empty_key_disables_auth():
    assert ApiSettings.from_env({"SHIPDATA_API_KEY": ""}).api_key is None
    assert ApiSettings.from_env({"SHIPDATA_API_KEY": "s3cr3t", "LOG_LEVEL": "debug"}).log_level == "DEBUG"
