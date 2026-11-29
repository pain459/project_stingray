"""Unit tests for Parquet storage: writer, queries, retention."""

from __future__ import annotations

import os
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from stingray.core.models import Measurement, MetricId, SensorId, utc_now
from stingray.storage.parquet_store import (
    ParquetQuery,
    ParquetWriter,
    apply_retention,
    connect_read_limited,
)


def _measurement(
    sensor: SensorId = SensorId.SHT45,
    metric: MetricId = MetricId.TEMPERATURE_C,
    value: float = 25.0,
    observed: datetime | None = None,
) -> Measurement:
    obs = observed if observed is not None else utc_now()
    return Measurement(
        sensor=sensor,
        metric=metric,
        value=value,
        unit="degC" if metric is MetricId.TEMPERATURE_C else "ppm",
        observed_at=obs,
        received_at=utc_now(),
    )


@pytest.fixture
def storage_dir(tmp_path: Path) -> Path:
    d = tmp_path / "parquet"
    d.mkdir()
    return d


@pytest.fixture(autouse=True)
def _clear_validated_file_cache() -> Iterator[None]:
    from stingray.storage import parquet_store

    def clear() -> None:
        with parquet_store._validated_files_lock:
            parquet_store._validated_files.clear()

    clear()
    yield
    clear()


class TestWriter:
    def test_write_and_read_back(self, storage_dir: Path) -> None:
        writer = ParquetWriter(storage_dir, batch_size=100)
        m = _measurement(value=21.5)
        writer.add(m)
        written = writer.flush()
        assert written == 1
        pq = ParquetQuery(storage_dir)
        rows = pq.latest()
        assert len(rows) == 1
        assert rows[0]["value"] == 21.5
        assert rows[0]["sensor"] == "sht45"

    def test_batch_triggers_flush(self, storage_dir: Path) -> None:
        writer = ParquetWriter(storage_dir, batch_size=3)
        for i in range(3):
            writer.add(_measurement(value=float(i)))
        # Buffer should be empty after auto-flush.
        assert len(writer) == 0
        assert writer.total_written == 3

    def test_persistence_across_restart(self, storage_dir: Path) -> None:
        w1 = ParquetWriter(storage_dir, batch_size=10)
        w1.add(_measurement(value=99.9))
        w1.flush()
        # Simulate restart: new writer + query on the same directory
        pq = ParquetQuery(storage_dir)
        rows = pq.latest()
        assert len(rows) == 1
        assert rows[0]["value"] == 99.9

    def test_files_created_on_disk(self, storage_dir: Path) -> None:
        writer = ParquetWriter(storage_dir, batch_size=10)
        writer.add(_measurement(value=1.0))
        writer.flush()
        # Should have at least one parquet file in the tree
        files = list(storage_dir.rglob("*.parquet"))
        assert len(files) >= 1
        # No .tmp files should remain
        tmps = list(storage_dir.rglob("*.tmp"))
        assert len(tmps) == 0

    def test_second_writer_does_not_overwrite_first(self, storage_dir: Path) -> None:
        first = ParquetWriter(storage_dir, batch_size=10)
        first.add(_measurement(value=1.0, observed=datetime(2026, 11, 28, 1, 0, tzinfo=UTC)))
        first.flush()

        # A restarted process starts with a fresh module state. Its first
        # chunk must not reuse the previous process's filename.
        second = ParquetWriter(storage_dir, batch_size=10)
        second.add(_measurement(value=2.0, observed=datetime(2026, 11, 28, 2, 0, tzinfo=UTC)))
        second.flush()

        files = list(storage_dir.rglob("*.parquet"))
        assert len(files) == 2
        assert ParquetQuery(storage_dir).count() == 2

    def test_flush_fsyncs_file_and_directory(
        self, storage_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[int] = []
        real_fsync = os.fsync

        def record(fd: int) -> None:
            calls.append(fd)
            real_fsync(fd)

        monkeypatch.setattr("stingray.storage.parquet_store.os.fsync", record)

        writer = ParquetWriter(storage_dir, batch_size=10)
        writer.add(_measurement(value=1.0))
        writer.flush()

        # One fsync for the file's bytes, one for the renamed directory entry.
        assert len(calls) >= 2
        assert not list(storage_dir.rglob("*.tmp"))

    def test_empty_chunk_is_not_published(
        self, storage_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def write_nothing(table: object, where: object, **kwargs: object) -> None:
            return None

        monkeypatch.setattr("stingray.storage.parquet_store.pq.write_table", write_nothing)

        writer = ParquetWriter(storage_dir, batch_size=10)
        writer.add(_measurement(value=1.0))
        with pytest.raises(OSError, match="empty parquet chunk"):
            writer.flush()

        assert list(storage_dir.rglob("*.parquet")) == []
        assert list(storage_dir.rglob("*.tmp")) == []


class TestReadThreadBudget:
    def test_read_connections_do_not_use_duckdb_default_thread_count(self) -> None:
        con = connect_read_limited()
        try:
            threads = con.execute("SELECT current_setting('threads')").fetchone()
            assert threads is not None
            assert 1 <= int(threads[0]) <= 2
        finally:
            con.close()


class TestQueries:
    def test_range_filters(self, storage_dir: Path) -> None:
        writer = ParquetWriter(storage_dir)
        t0 = datetime(2026, 1, 1, tzinfo=UTC)
        for i in range(5):
            writer.add(
                _measurement(
                    observed=t0 + timedelta(minutes=i),
                    value=float(i),
                )
            )
        writer.flush()
        pq = ParquetQuery(storage_dir)
        start = t0 + timedelta(minutes=1)
        end = t0 + timedelta(minutes=3)
        rows = pq.range(start=start, end=end)
        assert len(rows) == 3
        assert [r["value"] for r in rows] == [1.0, 2.0, 3.0]

    def test_range_pagination(self, storage_dir: Path) -> None:
        writer = ParquetWriter(storage_dir)
        t0 = datetime(2026, 1, 1, tzinfo=UTC)
        for i in range(10):
            writer.add(_measurement(observed=t0 + timedelta(minutes=i), value=float(i)))
        writer.flush()
        pq = ParquetQuery(storage_dir)
        page1 = pq.range(limit=4)
        page2 = pq.range(limit=4, offset=4)
        assert len(page1) == 4
        assert len(page2) == 4

    def test_latest_with_filter(self, storage_dir: Path) -> None:
        writer = ParquetWriter(storage_dir)
        now = utc_now()
        writer.add(_measurement(observed=now - timedelta(minutes=5), value=1.0))
        writer.add(
            _measurement(
                sensor=SensorId.SCD4X,
                metric=MetricId.CO2_PPM,
                value=400.0,
                observed=now - timedelta(minutes=4),
            )
        )
        writer.flush()
        pq = ParquetQuery(storage_dir)
        rows = pq.latest(sensor=SensorId.SCD4X, metric="co2_ppm")
        assert len(rows) == 1
        assert rows[0]["value"] == 400.0

    def test_count(self, storage_dir: Path) -> None:
        writer = ParquetWriter(storage_dir)
        for i in range(4):
            writer.add(_measurement(value=float(i)))
        writer.flush()
        assert ParquetQuery(storage_dir).count() == 4

    def test_count_with_filter(self, storage_dir: Path) -> None:
        writer = ParquetWriter(storage_dir)
        writer.add(_measurement(sensor=SensorId.SHT45, value=1.0))
        writer.add(_measurement(sensor=SensorId.SCD4X, metric=MetricId.CO2_PPM, value=400.0))
        writer.flush()
        pq = ParquetQuery(storage_dir)
        assert pq.count(sensor=SensorId.SHT45) == 1
        assert pq.count(sensor=SensorId.SCD4X) == 1

    def test_range_with_stats(self, storage_dir: Path) -> None:
        writer = ParquetWriter(storage_dir)
        now = utc_now()
        for i in range(10):
            writer.add(
                _measurement(
                    observed=now - timedelta(minutes=60 - i),
                    value=float(i),
                )
            )
        writer.flush()
        pq = ParquetQuery(storage_dir)
        samples, stats = pq.range_with_stats(hours=2, limit=100)
        assert len(samples) > 0
        assert stats is not None
        assert stats["min"] >= 0
        assert stats["max"] <= 9
        assert stats["count"] > 0

    def test_range_with_stats_explicit_window(self, storage_dir: Path) -> None:
        writer = ParquetWriter(storage_dir)
        t0 = utc_now() - timedelta(hours=8)
        for i in range(8):
            writer.add(_measurement(observed=t0 + timedelta(hours=i), value=float(i)))
        writer.flush()
        pq = ParquetQuery(storage_dir)
        end = t0 + timedelta(hours=6)
        samples, stats = pq.range_with_stats(
            hours=24,
            limit=100,
            start=t0,
            end=end,
        )
        assert stats is not None
        assert stats["count"] == 7
        assert len(samples) >= 6
        assert samples[-1][0] - samples[0][0] >= timedelta(hours=5).total_seconds()
        assert samples[-1][0] <= end.timestamp() + 900

    def test_query_ignores_zero_byte_chunks(self, storage_dir: Path) -> None:
        writer = ParquetWriter(storage_dir, batch_size=10)
        observed = utc_now()
        writer.add(_measurement(value=7.0, observed=observed))
        writer.flush()

        day_dir = next(storage_dir.glob("year=*/month=*/day=*"))
        (day_dir / "chunk_00000000000000000000000000000000.parquet").touch()

        pq = ParquetQuery(storage_dir)
        assert pq.count() == 1
        rows = pq.latest()
        assert len(rows) == 1
        assert rows[0]["value"] == 7.0
        samples, stats = pq.range_with_stats(
            hours=24,
            start=observed,
            end=observed + timedelta(days=1),
        )
        assert len(samples) == 1
        assert stats is not None

    def test_query_with_only_invalid_chunks_returns_empty(self, storage_dir: Path) -> None:
        day_dir = storage_dir / "year=2026/month=01/day=01"
        day_dir.mkdir(parents=True)
        (day_dir / "chunk_bad.parquet").write_bytes(b"PAR1")

        pq = ParquetQuery(storage_dir)
        assert pq.count() == 0
        assert pq.latest() == []
        assert pq.range_with_stats(hours=24) == ([], None)


class TestRetention:
    def test_purge_old_files(self, storage_dir: Path) -> None:
        writer = ParquetWriter(storage_dir)
        old = utc_now() - timedelta(days=60)
        new = utc_now() - timedelta(days=1)
        writer.add(_measurement(observed=old, value=1.0))
        writer.add(_measurement(observed=new, value=2.0))
        writer.flush()
        deleted = apply_retention(storage_dir, retention_days=30)
        assert deleted >= 1
        # Recent data should still be queryable
        pq = ParquetQuery(storage_dir)
        assert pq.count() >= 1

    def test_purge_only_expired(self, storage_dir: Path) -> None:
        writer = ParquetWriter(storage_dir)
        recent = utc_now() - timedelta(days=1)
        writer.add(_measurement(observed=recent, value=1.0))
        writer.flush()
        deleted = apply_retention(storage_dir, retention_days=30)
        assert deleted == 0
        assert ParquetQuery(storage_dir).count() == 1


class TestPartitionPruning:
    def test_usable_files_prunes_old_day_partitions(self, storage_dir: Path) -> None:
        writer = ParquetWriter(storage_dir)
        old = utc_now() - timedelta(days=10)
        new = utc_now()
        writer.add(_measurement(observed=old, value=1.0))
        writer.add(_measurement(observed=new, value=2.0))
        writer.flush()

        pq = ParquetQuery(storage_dir)
        assert len(pq._usable_files()) == 2
        recent = pq._usable_files(start=new - timedelta(hours=1))
        assert len(recent) == 1
        assert f"day={new.day:02d}" in recent[0]
        assert old.date() != new.date()

    def test_range_prunes_future_day_partitions(self, storage_dir: Path) -> None:
        writer = ParquetWriter(storage_dir)
        now = utc_now()
        writer.add(_measurement(observed=now, value=1.0))
        writer.add(_measurement(observed=now + timedelta(days=2), value=2.0))
        writer.flush()

        pq = ParquetQuery(storage_dir)
        assert pq.count() == 2
        assert len(pq._usable_files(end=now + timedelta(hours=1))) == 1
        assert [row["value"] for row in pq.range(end=now + timedelta(hours=1))] == [1.0]

    def test_latest_ignores_stale_partition(self, storage_dir: Path) -> None:
        writer = ParquetWriter(storage_dir)
        old = utc_now() - timedelta(days=10)
        writer.add(_measurement(observed=old, value=1.0))
        writer.add(_measurement(observed=utc_now(), value=2.0))
        writer.flush()

        rows = ParquetQuery(storage_dir).latest()
        assert len(rows) == 1
        assert rows[0]["value"] == 2.0


class TestValidatedFileCache:
    def test_unchanged_files_are_not_revalidated(
        self, storage_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        writer = ParquetWriter(storage_dir)
        writer.add(_measurement(value=1.0))
        writer.flush()

        real_check = ParquetQuery._is_usable_parquet
        checked: list[str] = []

        def counting(path: str) -> bool:
            checked.append(path)
            return real_check(path)

        monkeypatch.setattr(ParquetQuery, "_is_usable_parquet", staticmethod(counting))
        pq = ParquetQuery(storage_dir)
        assert pq.count() == 1
        assert checked
        first_pass = len(checked)
        assert pq.count() == 1
        assert len(checked) == first_pass

    def test_new_file_is_validated_after_cache(
        self, storage_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pq = ParquetQuery(storage_dir)
        assert pq._usable_files() == []

        real_check = ParquetQuery._is_usable_parquet
        checked: list[str] = []

        def counting(path: str) -> bool:
            checked.append(path)
            return real_check(path)

        monkeypatch.setattr(ParquetQuery, "_is_usable_parquet", staticmethod(counting))
        writer = ParquetWriter(storage_dir, batch_size=1)
        writer.add(_measurement(value=3.0))
        assert len(pq._usable_files()) == 1
        assert len(checked) == 1
        assert pq.count() == 1
        assert len(checked) == 1


class TestFaultInjection:
    def test_write_to_non_writable_path(self, tmp_path: Path) -> None:
        # Simulate a read-only filesystem by making the base dir a file
        bad_path = tmp_path / "is_a_file"
        bad_path.write_text("not a dir")
        writer = ParquetWriter(bad_path, batch_size=10)
        writer.add(_measurement(value=1.0))
        with pytest.raises((OSError, Exception)):
            writer.flush()
