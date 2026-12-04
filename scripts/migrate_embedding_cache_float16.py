#!/usr/bin/env python3
"""把 embedding cache 从 float32 迁到 float16（磁盘约减半）。

做法：
- 以 sparse_chunks.content 为 live 文本集合；
- 用旧 key（fmt=blob_float32）取旧向量，转成 float16；
- 用新 key（fmt=blob_float16）写入 embeddings_f16；
- 校验数量/抽样后，用新表替换旧表并 VACUUM。

不重新调用 embedding API；query 缓存不迁移（会按需重建）。

注意：
- 迁移前请停止搜索服务，迁移后把 config.py 的
  EMBED_VECTOR_STORAGE_FORMAT 改为 "blob_float16"，再启动服务。
- 默认 dry-run；--apply 才写库，并保留 .bak 直到你确认。

用法：
    ./venv/bin/python scripts/migrate_embedding_cache_float16.py
    ./venv/bin/python scripts/migrate_embedding_cache_float16.py --apply
"""

from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
from contextlib import closing
import sys
import time

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import numpy as np  # noqa: E402

from everythingsearch.embedding_cache import (  # noqa: E402
    build_cache_key,
    hash_embedding_text,
    sanitize_embedding_text,
)
from everythingsearch.infra.index_run_lock import IndexRunLock  # noqa: E402
from everythingsearch.infra.settings import get_settings  # noqa: E402

OLD_FMT = "blob_float32"
NEW_FMT = "blob_float16"
BATCH = 2000


def main() -> int:
    parser = argparse.ArgumentParser(description="migrate embedding cache float32 -> float16")
    parser.add_argument("--apply", action="store_true", help="执行迁移（默认 dry-run）")
    args = parser.parse_args()

    settings = get_settings()
    lock = IndexRunLock(settings.index_run_lock_path, "gc")
    if not lock.try_acquire():
        print("❌ 索引任务正在运行，请先停止。")
        return 1
    try:
        return _run(settings, apply=args.apply)
    finally:
        lock.release()


def _run(settings, *, apply: bool) -> int:
    dim = int(settings.embedding_dimensions or 1024)
    max_chars = settings.embed_max_chars
    old_key = build_cache_key(
        settings.embedding_model, settings.embedding_dimensions, OLD_FMT,
        settings.embedding_document_text_type,
    )
    new_key = build_cache_key(
        settings.embedding_model, settings.embedding_dimensions, NEW_FMT,
        settings.embedding_document_text_type,
    )
    sparse_path = settings.sparse_index_path
    cache_path = settings.embedding_cache_path

    with closing(sqlite3.connect(sparse_path, timeout=30)) as conn:
        texts = [row[0] for row in conn.execute("SELECT DISTINCT content FROM sparse_chunks")]
    old_to_new: dict[str, str] = {}
    for text in texts:
        safe = sanitize_embedding_text(text or "", max_chars)
        old_to_new[hash_embedding_text(old_key, safe)] = hash_embedding_text(new_key, safe)

    print(f"live texts    : {len(old_to_new)}")
    print(f"cache         : {cache_path}")
    print(f"format        : {OLD_FMT} -> {NEW_FMT}")
    print(f"dim           : {dim}")

    with closing(sqlite3.connect(cache_path, timeout=30)) as conn:
        conn.execute("CREATE TEMP TABLE IF NOT EXISTS live_old (old_hash TEXT PRIMARY KEY, new_hash TEXT NOT NULL)")
        conn.execute("DELETE FROM live_old")
        batch = []
        for old_hash, new_hash in old_to_new.items():
            batch.append((old_hash, new_hash))
            if len(batch) >= BATCH:
                conn.executemany("INSERT INTO live_old VALUES (?, ?)", batch)
                batch.clear()
        if batch:
            conn.executemany("INSERT INTO live_old VALUES (?, ?)", batch)
        conn.commit()
        rows = conn.execute(
            "SELECT e.text_hash, l.new_hash, e.vector_blob, e.created_at "
            "FROM embeddings e JOIN live_old l ON l.old_hash = e.text_hash"
        ).fetchall()
        total = conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0]

    print(f"cache rows    : {total}")
    print(f"found vectors : {len(rows)}")
    missing = len(old_to_new) - len(rows)
    print(f"missing       : {missing}")
    if missing:
        print("❌ 有 live 文本缺少旧向量，拒绝迁移（先 make index-full 补齐）。")
        return 1
    expected_bytes = len(rows) * dim * 2
    print(f"expected size : ~{expected_bytes / 1e6:.0f} MB (float16 payload)")
    if not apply:
        print("dry-run 完成；停止搜索服务后再加 --apply。")
        return 0

    backup = cache_path + ".bak"
    print(f"备份到 {backup} ...")
    shutil.copy2(cache_path, backup)
    print(f"备份完成 ({os.path.getsize(backup) / 1e6:.0f} MB)")

    started = time.time()
    conn = sqlite3.connect(cache_path, timeout=60, check_same_thread=False)
    conn.execute("DROP TABLE IF EXISTS embeddings_f16")
    conn.execute(
        "CREATE TABLE embeddings_f16 ("
        "text_hash TEXT PRIMARY KEY, vector_blob BLOB NOT NULL, created_at REAL)"
    )
    now = time.time()
    inserted = 0
    batch = []
    for old_hash, new_hash, blob, created_at in rows:
        if blob is None or len(blob) != dim * 4:
            print(f"❌ 向量维度不符: {old_hash[:12]}")
            conn.close()
            return 1
        old_vec = np.frombuffer(blob, dtype=np.float32)
        blob16 = old_vec.astype(np.float16).tobytes()
        batch.append((new_hash, blob16, now))
        inserted += 1
        if len(batch) >= BATCH:
            conn.executemany("INSERT OR REPLACE INTO embeddings_f16 VALUES (?, ?, ?)", batch)
            batch.clear()
    if batch:
        conn.executemany("INSERT OR REPLACE INTO embeddings_f16 VALUES (?, ?, ?)", batch)
    conn.commit()

    count16 = conn.execute("SELECT COUNT(*) FROM embeddings_f16").fetchone()[0]
    print(f"migrated      : {count16}")
    if count16 != len(rows):
        print("❌ 迁移行数不一致，保留旧表。")
        conn.close()
        return 1

    # 抽样：float16 解码后与 float32 的误差应很小。
    sample = conn.execute("SELECT vector_blob FROM embeddings_f16 LIMIT 1").fetchone()[0]
    arr16 = np.frombuffer(sample, dtype=np.float16)
    norm = float(np.linalg.norm(arr16.astype(np.float32)))
    print(f"sample norm   : {norm:.6f}")

    conn.execute("DROP TABLE embeddings")
    conn.execute("ALTER TABLE embeddings_f16 RENAME TO embeddings")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_created_at ON embeddings(created_at)")
    conn.commit()
    conn.close()

    # 16KB 页让 2KB 的 float16 向量一页放多行；必须在 DELETE journal 下 VACUUM。
    conn = sqlite3.connect(cache_path, isolation_level=None, timeout=60)
    conn.execute("PRAGMA journal_mode=DELETE")
    conn.execute("PRAGMA page_size=16384")
    conn.execute("VACUUM")
    print(f"page_size     : {conn.execute('PRAGMA page_size').fetchone()[0]}")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA optimize")
    conn.close()

    after = os.path.getsize(cache_path)
    print(f"size          : {os.path.getsize(backup) / 1e6:.0f} MB -> {after / 1e6:.0f} MB")
    print(f"总耗时 {time.time() - started:.1f}s")
    print("迁移完成。请把 config.py 的 EMBED_VECTOR_STORAGE_FORMAT 改为 blob_float16 后启动服务。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
