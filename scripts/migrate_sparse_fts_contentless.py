#!/usr/bin/env python3
"""把 sparse_index.db 的 FTS 从 content 存储型迁移到 contentless + rowid 删除。

做什么：
- 保留 sparse_chunks 表与 rowid 不变；
- 删除旧 sparse_chunks_fts（含 content 影子表，约 164 MiB）；
- 重新创建 contentless FTS（content='' + contentless_delete=1）；
- 从 sparse_chunks.content 重新分词并填充 FTS（不重新解析文件、不重新 embed）。

要求：SQLite >= 3.43（contentless_delete）。本机 3.53。

用法：
    ./venv/bin/python scripts/migrate_sparse_fts_contentless.py           # dry-run
    ./venv/bin/python scripts/migrate_sparse_fts_contentless.py --apply   # 备份后迁移

安全：
- 全程持有 IndexRunLock("gc")；
- --apply 前把 sparse_index.db 复制为 .bak；
- 迁移可重复执行（会重建 FTS）；失败时 sparse_chunks 原文仍在，可重跑或 make index-full。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from everythingsearch.infra.index_run_lock import IndexRunLock  # noqa: E402
from everythingsearch.infra.settings import get_settings  # noqa: E402
from everythingsearch.indexing.chunk_conversion import compact_title_path  # noqa: E402
from everythingsearch.indexing.sparse_index_writer import SQLiteSparseIndexWriter  # noqa: E402

BATCH_SIZE = 2000
INSERT_SQL = """
    INSERT INTO sparse_chunks_fts (rowid, filename, path_text, heading_text, content_text)
    VALUES (?, ?, ?, ?, ?)
"""


def _fts_schema(conn: sqlite3.Connection) -> str:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE name = 'sparse_chunks_fts'"
    ).fetchone()
    return (row[0] if row else "") or ""


def _is_contentless(conn: sqlite3.Connection) -> bool:
    return "contentless_delete" in _fts_schema(conn).lower()


def _load_rows(conn: sqlite3.Connection) -> list[tuple]:
    return conn.execute(
        "SELECT rowid, filename, filepath, title_path, content "
        "FROM sparse_chunks ORDER BY rowid"
    ).fetchall()


def _prepare(writer: SQLiteSparseIndexWriter, row: tuple) -> tuple:
    rowid, filename, filepath, title_path_json, content = row
    try:
        parsed = json.loads(title_path_json or "[]")
    except (TypeError, ValueError):
        parsed = []
    title_path = tuple(parsed) if isinstance(parsed, list) else ()
    heading = " ".join(compact_title_path(title_path))
    return (
        int(rowid),
        writer._tokenize_text(filename or ""),
        writer._tokenize_text((filepath or "")[-180:]),
        writer._tokenize_text(heading),
        writer._tokenize_text(content or ""),
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="migrate sparse FTS to contentless")
    parser.add_argument("--apply", action="store_true", help="执行迁移（默认 dry-run）")
    args = parser.parse_args()

    if sqlite3.sqlite_version_info < (3, 43):
        print(f"❌ 需要 SQLite >= 3.43，当前 {sqlite3.sqlite_version}")
        return 1

    settings = get_settings()
    db_path = settings.sparse_index_path
    lock = IndexRunLock(settings.index_run_lock_path, "gc")
    if not lock.try_acquire():
        print("❌ 索引任务正在运行，请先停止。")
        return 1

    try:
        return _run(settings, db_path, apply=args.apply)
    finally:
        lock.release()


def _run(settings, db_path: str, *, apply: bool) -> int:
    before = os.path.getsize(db_path)
    conn = sqlite3.connect(db_path, timeout=60)
    rows = _load_rows(conn)
    old_contentless = _is_contentless(conn)
    print(f"sqlite        : {sqlite3.sqlite_version}")
    print(f"sparse        : {db_path} ({before / 1e6:.0f} MB)")
    print(f"chunks        : {len(rows)}")
    print(f"fts contentless: {old_contentless}")
    if not apply:
        print("dry-run 完成；确认后加 --apply。")
        conn.close()
        return 0

    backup = db_path + ".bak"
    print(f"备份到 {backup} ...")
    conn.close()
    shutil.copy2(db_path, backup)
    print(f"备份完成 ({os.path.getsize(backup) / 1e6:.0f} MB)")

    started = time.time()

    # 1) 删旧 FTS（含 content 影子表）
    conn = sqlite3.connect(db_path, timeout=60)
    conn.execute("DROP TABLE IF EXISTS sparse_chunks_fts")
    conn.commit()
    conn.close()

    # 2) 用 writer 创建 contentless FTS（同时校验 schema）
    writer = SQLiteSparseIndexWriter(settings)

    # 3) 并行分词 + 分批写入
    conn = sqlite3.connect(db_path, timeout=60, check_same_thread=False)
    cpu = os.cpu_count() or 4
    workers = min(8, max(4, cpu - 1))
    done = 0
    with ThreadPoolExecutor(max_workers=workers) as executor:
        for start in range(0, len(rows), BATCH_SIZE):
            batch = rows[start : start + BATCH_SIZE]
            prepared = list(executor.map(lambda r: _prepare(writer, r), batch))
            conn.executemany(INSERT_SQL, prepared)
            conn.commit()
            done += len(prepared)
            if done % 10000 == 0 or done == len(rows):
                print(f"  tokenized/inserted {done}/{len(rows)} ({time.time() - started:.0f}s)")

    conn.execute("INSERT INTO sparse_chunks_fts(sparse_chunks_fts) VALUES('optimize')")
    conn.commit()
    integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
    count = conn.execute("SELECT COUNT(*) FROM sparse_chunks_fts").fetchone()[0]
    sample = conn.execute(
        "SELECT c.chunk_id FROM sparse_chunks_fts f "
        "JOIN sparse_chunks c ON c.rowid = f.rowid "
        "WHERE sparse_chunks_fts MATCH ? LIMIT 3",
        ("数据安全",),
    ).fetchall()
    print(f"fts count     : {count}")
    print(f"integrity     : {integrity}")
    print(f"sample MATCH  : {sample}")
    if count != len(rows) or integrity != "ok":
        print("❌ 校验失败，保留 .bak 供排查。")
        conn.close()
        return 1

    conn.execute("VACUUM")
    conn.execute("PRAGMA optimize")
    conn.close()
    after = os.path.getsize(db_path)
    print(f"size          : {before / 1e6:.0f} MB -> {after / 1e6:.0f} MB")
    print(f"总耗时 {time.time() - started:.1f}s")
    print(f"迁移完成；确认无误后可删除 {backup}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
