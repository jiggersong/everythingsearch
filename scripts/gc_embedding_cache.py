#!/usr/bin/env python3
"""embedding cache 垃圾回收：删除当前索引不再引用的向量。

背景：CachedEmbeddings 的 key = sha256(f"{cache_key}::{text}")，只增不删。
每次全量重建都会留下上一代向量；实测 130,922 行里只有 52,820 个文本可达。

用法：
    ./venv/bin/python scripts/gc_embedding_cache.py            # dry-run（默认）
    ./venv/bin/python scripts/gc_embedding_cache.py --apply    # 暂停服务、备份后实删 + VACUUM

`--apply` 会短暂暂停并恢复搜索服务（VACUUM 需要独占）。
`index_gc.py` 复用 `run_gc()`，由调用方统一暂停服务。
"""

from __future__ import annotations

import argparse
import hashlib
import os
import random
import shutil
import sqlite3
import sys
import time
from contextlib import closing

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from everythingsearch.embedding_cache import (  # noqa: E402
    build_cache_key,
    hash_embedding_text,
    sanitize_embedding_text,
)
from everythingsearch.infra.settings import get_settings  # noqa: E402
from everythingsearch.infra.index_run_lock import IndexRunLock  # noqa: E402
from everythingsearch.infra.app_service_control import (  # noqa: E402
    suspend_search_service_for_rebuild,
)


def _doc_cache_key(settings) -> str:
    return build_cache_key(
        settings.embedding_model,
        settings.embedding_dimensions,
        settings.embed_vector_storage_format,
        settings.embedding_document_text_type,
    )


def _live_hashes(sparse_path: str, key: str, max_chars: int) -> set[str]:
    uri = f"file:{sparse_path}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=30)) as conn:
        rows = conn.execute("SELECT content FROM sparse_chunks").fetchall()
    return {
        hash_embedding_text(key, sanitize_embedding_text(text or "", max_chars))
        for (text,) in rows
    }


def _count(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> int:
    return int(conn.execute(sql, params).fetchone()[0])


def _sample_hits(conn, key, max_chars, texts, n=100, seed=0) -> tuple[int, int]:
    random.seed(seed)
    sample = random.sample(texts, min(n, len(texts)))
    hits = 0
    for text in sample:
        text_hash = hash_embedding_text(
            key, sanitize_embedding_text(text or "", max_chars)
        )
        if conn.execute(
            "SELECT 1 FROM embeddings WHERE text_hash = ? LIMIT 1", (text_hash,)
        ).fetchone():
            hits += 1
    return hits, len(sample)


def run_gc(settings, *, apply: bool = False, backup: bool = True) -> dict:
    """执行（或 dry-run）embedding cache GC；调用方负责持有 IndexRunLock。

    注意：live 集合只包含 document 哈希，query 向量缓存会被一并清掉；
    下一次语义查询会重新 embed（单条查询成本很小）。
    """
    sparse_path = settings.sparse_index_path
    cache_path = settings.embedding_cache_path
    key = _doc_cache_key(settings)
    max_chars = settings.embed_max_chars
    print(f"cache key : {key}")
    print(f"max_chars : {max_chars}")
    print(f"sparse    : {sparse_path}")
    print(f"cache     : {cache_path}")

    started = time.time()
    with closing(sqlite3.connect(sparse_path, timeout=30)) as sparse_conn:
        texts = [row[0] for row in sparse_conn.execute("SELECT content FROM sparse_chunks")]
    live = _live_hashes(sparse_path, key, max_chars)
    print(f"chunks    : {len(texts)}")
    print(f"live hash : {len(live)}")

    with closing(sqlite3.connect(cache_path, timeout=30)) as conn:
        total = _count(conn, "SELECT COUNT(*) FROM embeddings")
        hits, sampled = _sample_hits(conn, key, max_chars, texts)
        db_bytes = os.path.getsize(cache_path)
        print(f"cache rows: {total}")
        print(f"dead rows : {total - len(live)}  (~{(total - len(live)) * 4096 / 1e6:.0f} MB)")
        print(f"sample    : {hits}/{sampled} 可达文本命中")
        if sampled and hits != sampled:
            raise RuntimeError("抽样不是 100% 命中，拒绝继续（避免误删）")
        stats = {
            "total": total,
            "live": len(live),
            "dead": total - len(live),
            "db_bytes_before": db_bytes,
            "db_bytes_after": db_bytes,
        }
        if not apply:
            print("dry-run 完成；确认后加 --apply。")
            return stats

        if backup:
            backup_path = cache_path + ".bak"
            print(f"备份到 {backup_path} ...")
            shutil.copy2(cache_path, backup_path)
            print(f"备份完成 ({os.path.getsize(backup_path) / 1e6:.0f} MB)")

        conn.execute("CREATE TEMP TABLE live_hash (hash TEXT PRIMARY KEY)")
        batch: list[tuple[str]] = []
        for text_hash in live:
            batch.append((text_hash,))
            if len(batch) >= 5000:
                conn.executemany("INSERT OR IGNORE INTO live_hash VALUES (?)", batch)
                batch.clear()
        if batch:
            conn.executemany("INSERT OR IGNORE INTO live_hash VALUES (?)", batch)
        conn.commit()

        deleted = conn.execute(
            "DELETE FROM embeddings WHERE text_hash NOT IN (SELECT hash FROM live_hash)"
        ).rowcount
        conn.commit()
        print(f"删除 {deleted} 行")

        remaining = _count(conn, "SELECT COUNT(*) FROM embeddings")
        print(f"剩余 {remaining} 行")
        conn.execute("VACUUM")
        after = os.path.getsize(cache_path)
        print(f"VACUUM 完成：{db_bytes / 1e6:.0f} MB → {after / 1e6:.0f} MB")
        stats["db_bytes_after"] = after

    print(f"总耗时 {time.time() - started:.1f}s")
    return stats


def main() -> int:
    parser = argparse.ArgumentParser(description="embedding cache GC")
    parser.add_argument("--apply", action="store_true", help="实删（默认只 dry-run）")
    parser.add_argument("--no-backup", action="store_true", help="实删前不复制 .bak")
    args = parser.parse_args()

    settings = get_settings()
    # 用 flock 判断而不是只看锁文件：进程退出后 JSON 会残留，但 flock 已释放。
    lock = IndexRunLock(settings.index_run_lock_path, "gc")
    if not lock.try_acquire():
        print("❌ 索引任务正在运行，请先停止。")
        return 1
    try:
        if args.apply:
            with suspend_search_service_for_rebuild(settings.port):
                run_gc(settings, apply=True, backup=not args.no_backup)
        else:
            run_gc(settings, apply=False, backup=False)
        return 0
    except RuntimeError as exc:
        print(f"❌ {exc}")
        return 1
    finally:
        lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
