from datetime import date

import duckdb

from shipdata.etl import job
from shipdata.etl.job import EXIT_CONFIG, EXIT_DATA_QUALITY, EXIT_INPUT_MISSING, EXIT_OK, run
from tests.conftest import END_DATE, make_settings


def counts(path, run_date):
    con = duckdb.connect(str(path), read_only=True)
    try:
        q = "SELECT count(*) FROM {} WHERE run_date = ?"
        return {
            t: con.execute(q.format(t), [run_date]).fetchone()[0]
            for t in ("shipments", "daily_hub_metrics", "rejects")
        }
    finally:
        con.close()


def test_run_loads_all_tables(raw_dir, tmp_path):
    wh = tmp_path / "wh" / "shipdata.duckdb"
    stats = run(make_settings(raw_dir, wh))
    c = counts(wh, END_DATE)
    assert c["shipments"] == stats.rows_loaded > 0
    assert c["rejects"] == stats.rows_rejected > 0
    assert c["daily_hub_metrics"] == 8  # one row per origin hub
    assert stats.rows_in == stats.rows_loaded + stats.rows_rejected + stats.duplicates_dropped


def test_rerun_is_idempotent(raw_dir, tmp_path):
    wh = tmp_path / "wh" / "shipdata.duckdb"
    run(make_settings(raw_dir, wh))
    first = counts(wh, END_DATE)
    run(make_settings(raw_dir, wh))
    assert counts(wh, END_DATE) == first
    con = duckdb.connect(str(wh), read_only=True)
    assert con.execute("SELECT count(*) FROM etl_runs").fetchone()[0] == 2  # audit keeps both
    con.close()


def test_publish_leaves_no_temp_files(raw_dir, tmp_path):
    wh = tmp_path / "wh" / "shipdata.duckdb"
    run(make_settings(raw_dir, wh))
    assert sorted(p.name for p in wh.parent.iterdir()) == ["shipdata.duckdb"]


def test_partitions_are_independent(raw_dir, tmp_path):
    wh = tmp_path / "wh" / "shipdata.duckdb"
    run(make_settings(raw_dir, wh, date(2026, 11, 30)))
    before = counts(wh, date(2026, 11, 30))
    run(make_settings(raw_dir, wh, END_DATE))
    assert counts(wh, date(2026, 11, 30)) == before


def test_parquet_export(raw_dir, tmp_path):
    wh = tmp_path / "wh" / "shipdata.duckdb"
    exports = tmp_path / "exports"
    run(make_settings(raw_dir, wh, export_dir=exports))
    part = exports / "shipments" / f"run_date={END_DATE}" / "part-0.parquet"
    assert part.exists()
    con = duckdb.connect()
    n = con.execute("SELECT count(*) FROM read_parquet(?)", [part.as_posix()]).fetchone()[0]
    con.close()
    assert n == counts(wh, END_DATE)["shipments"]


def test_main_exit_codes(raw_dir, tmp_path, monkeypatch):
    wh = tmp_path / "wh" / "shipdata.duckdb"
    monkeypatch.setenv("SHIPDATA_RAW_DIR", str(raw_dir))
    monkeypatch.setenv("SHIPDATA_WAREHOUSE_PATH", str(wh))
    monkeypatch.setenv("SHIPDATA_MAX_REJECT_RATIO", "0.2")

    assert job.main(["--run-date", str(END_DATE)]) == EXIT_OK
    assert job.main(["--run-date", "2020-01-01"]) == EXIT_INPUT_MISSING  # retryable
    assert job.main(["--run-date", "01/12/2026"]) == EXIT_CONFIG  # non-retryable

    monkeypatch.setenv("SHIPDATA_MAX_REJECT_RATIO", "0.001")  # strict gate
    assert job.main(["--run-date", str(END_DATE)]) == EXIT_DATA_QUALITY  # non-retryable


def test_exit_codes_match_cronjob_pod_failure_policy():
    """The manifest and the code must agree on which exit codes are non-retryable."""
    import yaml

    from tests.conftest import REPO_ROOT

    cron = yaml.safe_load((REPO_ROOT / "k8s/base/etl-cronjob.yaml").read_text())
    rules = cron["spec"]["jobTemplate"]["spec"]["podFailurePolicy"]["rules"]
    fail_codes = {c for r in rules if r["action"] == "FailJob" for c in r["onExitCodes"]["values"]}
    assert fail_codes == {EXIT_CONFIG, EXIT_DATA_QUALITY}
    assert EXIT_INPUT_MISSING not in fail_codes
