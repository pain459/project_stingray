#!/usr/bin/env python3
"""Compact tiny Parquet chunks into one verified file per day partition.

Run this only while stingray.service is stopped, so the writer cannot add a
chunk mid-compaction. By default the script is a read-only dry run; pass
``--apply`` to write compact chunks and move originals into an archive.

Originals are *moved*, never deleted. The archive preserves the Hive partition
layout under ``<archive-root>/compact-<UTC timestamp>/``. Any error for a day
leaves that day's originals untouched.

Example (on the Pi, from /opt/stingray/current):

    .venv/bin/python scripts/compact_parquet.py --apply
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

DEFAULT_BASE_DIR = Path("/mnt/stingray/parquet")
DEFAULT_ARCHIVE_ROOT = Path("/mnt/stingray/archive")


def _fsync_dir(path: Path) -> None:
    """Persist a directory entry after a rename or move."""
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _day_dirs(base_dir: Path):
    """Yield (day directory, relative path) for well-formed Hive partitions."""
    if not base_dir.is_dir():
        return
    for year_dir in sorted(base_dir.glob("year=*")):
        if not year_dir.is_dir():
            continue
        for month_dir in sorted(year_dir.glob("month=*")):
            if not month_dir.is_dir():
                continue
            for day_dir in sorted(month_dir.glob("day=*")):
                if day_dir.is_dir():
                    yield day_dir, Path(year_dir.name) / month_dir.name / day_dir.name


def _read_sources(day_dir: Path, min_files: int) -> tuple[list[Path], pa.Table | None]:
    """Read and concatenate all chunks in a day, verifying the row count."""
    sources = sorted(p for p in day_dir.glob("*.parquet") if p.is_file())
    if len(sources) < min_files:
        return sources, None
    if any(day_dir.glob("*.tmp")):
        raise RuntimeError(f"writer temp file present in {day_dir}; stop the service first")

    tables = [pq.read_table(path) for path in sources]
    combined = pa.concat_tables(tables, promote_options="default")
    expected_rows = sum(table.num_rows for table in tables)
    if combined.num_rows != expected_rows:
        raise RuntimeError(
            f"row count mismatch in {day_dir}: {combined.num_rows} != {expected_rows}"
        )
    return sources, combined.sort_by([("observed_epoch", "ascending")])


def _write_compact(day_dir: Path, table: pa.Table, expected_rows: int) -> Path:
    """Write, fsync and verify a compact chunk before returning its path."""
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    final = day_dir / f"chunk_compact_{stamp}_{uuid.uuid4().hex[:8]}.parquet"
    tmp = day_dir / f"{final.name}.tmp"
    try:
        with tmp.open("wb") as fh:
            pq.write_table(table, fh, compression="zstd")
            fh.flush()
            os.fsync(fh.fileno())
        if tmp.stat().st_size == 0:
            raise RuntimeError(f"refusing to publish empty compact chunk: {tmp}")
        if pq.read_table(tmp).num_rows != expected_rows:
            raise RuntimeError(f"compact chunk verification failed: {tmp}")
        os.replace(tmp, final)
        _fsync_dir(day_dir)
    finally:
        if tmp.exists():
            tmp.unlink()
    return final


def compact_day(
    day_dir: Path,
    rel_path: Path,
    archive_dir: Path,
    *,
    min_files: int,
    apply_changes: bool,
) -> tuple[int, int]:
    """Compact one day. Returns (files merged, rows preserved)."""
    sources, table = _read_sources(day_dir, min_files)
    if table is None:
        return 0, 0
    rows = table.num_rows

    if not apply_changes:
        return len(sources), rows

    target_dir = archive_dir / rel_path
    for path in sources:
        if (target_dir / path.name).exists():
            raise RuntimeError(f"archive target already exists: {target_dir / path.name}")
    target_dir.mkdir(parents=True, exist_ok=True)

    final = _write_compact(day_dir, table, rows)
    for path in sources:
        shutil.move(str(path), str(target_dir / path.name))
    _fsync_dir(target_dir)
    print(f"  wrote {final.name}; archived {len(sources)} originals to {target_dir}")
    return len(sources), rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-dir", type=Path, default=DEFAULT_BASE_DIR)
    parser.add_argument("--archive-root", type=Path, default=DEFAULT_ARCHIVE_ROOT)
    parser.add_argument("--min-files", type=int, default=2)
    parser.add_argument(
        "--apply",
        action="store_true",
        help="write compact chunks and move originals (default: dry run)",
    )
    args = parser.parse_args(argv)

    if args.min_files < 2:
        parser.error("--min-files must be at least 2")

    archive_dir = args.archive_root / ("compact-" + datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ"))
    if not args.base_dir.is_dir():
        print(f"Parquet directory not found: {args.base_dir}", file=sys.stderr)
        return 1
    if args.apply:
        archive_dir.mkdir(parents=True, exist_ok=True)
        _fsync_dir(args.archive_root)
        print(f"Archive: {archive_dir}")

    total_files = 0
    total_rows = 0
    days = 0
    for day_dir, rel_path in _day_dirs(args.base_dir):
        try:
            merged, rows = compact_day(
                day_dir,
                rel_path,
                archive_dir,
                min_files=args.min_files,
                apply_changes=args.apply,
            )
        except Exception as exc:
            print(f"FAILED {day_dir}: {exc}", file=sys.stderr)
            return 1
        if merged:
            days += 1
            total_files += merged
            total_rows += rows
            label = "DRY RUN" if not args.apply else "COMPACT"
            print(f"{label} {rel_path}: {merged} files, {rows} rows")

    print(
        f"{'Would compact' if not args.apply else 'Compacted'} {total_files} files "
        f"({total_rows} rows) across {days} day(s)."
    )
    if not args.apply:
        print("Dry run only; no files changed. Re-run with --apply while the service is stopped.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
