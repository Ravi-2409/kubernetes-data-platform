import csv
from datetime import date

from shipdata.datagen import COLUMNS, generate


def test_generator_is_deterministic(tmp_path):
    a = generate(tmp_path / "a", date(2026, 12, 1), days=2, rows_per_day=200, seed=1)
    b = generate(tmp_path / "b", date(2026, 12, 1), days=2, rows_per_day=200, seed=1)
    assert [p.read_bytes() for p in a] == [p.read_bytes() for p in b]


def test_different_seed_gives_different_data(tmp_path):
    a = generate(tmp_path / "a", date(2026, 12, 1), days=1, rows_per_day=200, seed=1)
    b = generate(tmp_path / "b", date(2026, 12, 1), days=1, rows_per_day=200, seed=2)
    assert a[0].read_bytes() != b[0].read_bytes()


def test_partition_layout_and_header(tmp_path):
    paths = generate(tmp_path, date(2026, 12, 1), days=3, rows_per_day=50)
    assert [p.parent.name for p in paths] == ["dt=2026-11-29", "dt=2026-11-30", "dt=2026-12-01"]
    with paths[0].open() as fh:
        assert next(csv.reader(fh)) == COLUMNS


def test_generator_injects_duplicates_and_dirty_rows(tmp_path):
    (path,) = generate(tmp_path, date(2026, 12, 1), days=1, rows_per_day=3000)
    with path.open() as fh:
        rows = list(csv.DictReader(fh))
    ids = [r["shipment_id"] for r in rows]
    assert len(ids) > len(set(ids)), "expected re-sent duplicate rows"
    assert any(r["status"] == "UNKNOWN_42" for r in rows)
    assert any(r["weight_kg"].startswith("-") for r in rows)
