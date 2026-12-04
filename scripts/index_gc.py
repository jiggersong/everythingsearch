#!/usr/bin/env python3
"""索引维护：embedding cache GC + scan/sparse VACUUM + FTS optimize。

建议每周或每次全量重建后运行一次；会短暂暂停搜索服务（VACUUM 需要独占）。
默认 dry-run；`--apply` 才执行写操作。

用法：
    ./venv/bin/python scripts/index_gc.py            # dry-run
    ./venv/bin/python scripts/index_gc.py --apply    # 执行（暂停/恢复服务）
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import time

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from everythingsearch.infra.app_service_control import (  # noqa: E402
    suspend_search_service_for_rebuild,
)
from everythingsearch.infra.index_run_lock import IndexRunLock  # noqa: E402
from everythingsearch.infra.settings import get_settings  # noqa: E402
from scripts.gc_embedding_cache import run_gc  # noqa: E402


def _size(path: str) -> int:
    return os.path.getsize(path) if os.path.exists(path) else 0


def _vacuum_sqlite(path: str, *, optimize_sql: str | None = None) -> None:
    if not os.path.exists(path):
        return
    before = _size(path)
    conn = sqlite3.connect(path, isolation_level=None, timeout=60)
    try:
        if optimize_sql:
            conn.execute(optimize_sql)
        conn.execute("PRAGMA optimize")
        conn.execute("VACUUM")
        conn.execute("PRAGMA optimize")
    finally:
        conn.close()
    after = _size(path)
    print(f"  {path}: {before / 1e6:.0f} MB -> {after / 1e6:.0f} MB")


def main() -> int:
    parser = argparse.ArgumentParser(description="index maintenance (GC + VACUUM)")
    parser.add_argument("--apply", action="store_true", help="执行（默认 dry-run）")
    parser.add_argument("--backup", action="store_true", help="GC 前备份 embedding cache")
    args = parser.parse_args()

    settings = get_settings()
    lock = IndexRunLock(settings.index_run_lock_path, "gc")
    if not lock.try_acquire():
        print("❌ 索引任务正在运行，请稍后再试。")
        return 1

    started = time.time()
    try:
        if not args.apply:
            run_gc(settings, apply=False, backup=False)
            print("dry-run 完成；确认后加 --apply（会短暂暂停搜索服务）。")
            return 0

        with suspend_search_service_for_rebuild(settings.port):
            print("== embedding cache GC ==")
            stats = run_gc(settings, apply=True, backup=args.backup)
            print(
                f"  cache: {stats['db_bytes_before'] / 1e6:.0f} MB -> "
                f"{stats['db_bytes_after'] / 1e6:.0f} MB"
            )

            print("== scan_cache VACUUM ==")
            _vacuum_sqlite(settings.scan_cache_path)

            print("== sparse_index VACUUM + FTS optimize ==")
            _vacuum_sqlite(
                settings.sparse_index_path,
                optimize_sql=(
                    "INSERT INTO sparse_chunks_fts(sparse_chunks_fts) "
                    "VALUES('optimize')"
                ),
            )

        print(f"维护完成，总耗时 {time.time() - started:.1f}s")
        return 0
    finally:
        lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
