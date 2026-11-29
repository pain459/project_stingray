"""Tests for the offline Parquet compaction tool."""

from __future__ import annotations

import importlib.util
from datetime import UTC, datetime
from pathlib import Path

import pytest

from stingray.core.models import Measurement, MetricId, SensorId, utc_now
from stingray.storage.parquet_store import ParquetQuery, ParquetWriter

_ROOT = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location(
    "compact_parquet", _ROOT / "scripts" / "compact_parquet.py"
)
assert _SPEC is not None and _SPEC.loader is not None
compact = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(compact)


def _write_chunks(base_dir: Path, count: int) -> None:
    writer = ParquetWriter(base_dir, batch_size=1)
    for i in range(count):
        writer.add(
            Measurement(
                sensor=SensorId.SHT45,
                metric=MetricId.TEMPERATURE_C,
                value=20.0 + i,
                unit="degC",
                observed_at=utc_now(),
                received_at=utc_now(),
            )
        )


def test_dry_run_leaves_originals_in_place(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = tmp_path / "parquet"
    base.mkdir()
    archive = tmp_path / "archive"
    _write_chunks(base, 3)
    originals = set(base.rglob("*.parquet"))

    assert compact.main(["--base-dir", str(base), "--archive-root", str(archive)]) == 0
    assert "Would compact 3 files" in capsys.readouterr().out
    assert set(base.rglob("*.parquet")) == originals
    assert not archive.exists()


def test_apply_compacts_and_archives_originals(tmp_path: Path) -> None:
    base = tmp_path / "parquet"
    base.mkdir()
    archive = tmp_path / "archive"
    _write_chunks(base, 4)
    assert len(list(base.rglob("*.parquet"))) == 4

    assert compact.main(["--base-dir", str(base), "--archive-root", str(archive), "--apply"]) == 0

    compacted = list(base.rglob("*.parquet"))
    assert len(compacted) == 1
    assert compacted[0].name.startswith("chunk_compact_")
    assert not list(base.rglob("*.tmp"))
    assert len(list(archive.rglob("*.parquet"))) == 4

    pq = ParquetQuery(base)
    assert pq.count() == 4
    assert len(pq.latest()) == 1


def test_apply_preserves_hive_partition_in_archive(tmp_path: Path) -> None:
    base = tmp_path / "parquet"
    base.mkdir()
    archive = tmp_path / "archive"
    _write_chunks(base, 2)

    assert compact.main(["--base-dir", str(base), "--archive-root", str(archive), "--apply"]) == 0

    day_dir = next(base.glob("year=*/month=*/day=*"))
    rel = day_dir.relative_to(base)
    archived = list(archive.glob(f"compact-*/{rel}/*.parquet"))
    assert len(archived) == 2


def test_existing_archive_target_aborts_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FixedDatetime:
        @staticmethod
        def now(tz: object) -> datetime:
            return datetime(2026, 11, 29, 12, 0, tzinfo=UTC)

    monkeypatch.setattr(compact, "datetime", FixedDatetime)
    base = tmp_path / "parquet"
    base.mkdir()
    archive = tmp_path / "archive"
    _write_chunks(base, 2)
    day_dir = next(base.glob("year=*/month=*/day=*"))
    rel = day_dir.relative_to(base)
    target = archive / "compact-20261129T120000Z" / rel
    target.mkdir(parents=True)
    original_names = {p.name for p in day_dir.glob("*.parquet")}
    first = next(day_dir.glob("*.parquet"))
    (target / first.name).write_bytes(b"sentinel")

    assert compact.main(["--base-dir", str(base), "--archive-root", str(archive), "--apply"]) == 1
    assert {p.name for p in day_dir.glob("*.parquet")} == original_names
    assert (target / first.name).read_bytes() == b"sentinel"


def test_single_chunk_day_is_skipped(tmp_path: Path) -> None:
    base = tmp_path / "parquet"
    base.mkdir()
    archive = tmp_path / "archive"
    _write_chunks(base, 1)

    assert compact.main(["--base-dir", str(base), "--archive-root", str(archive), "--apply"]) == 0
    assert len(list(base.rglob("*.parquet"))) == 1
    assert not list(archive.rglob("*.parquet"))
