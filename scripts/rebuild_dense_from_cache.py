#!/usr/bin/env python3
"""从 embedding cache 重建 Chroma collection（不调用 embedding API）。

注意：仅用于 DENSE_BACKEND="chroma" 的回退后端；默认的 flat 后端在服务启动时
从 sparse_chunks + embedding_cache 构建内存矩阵，不需要本脚本。

用途：
1. 清理 HNSW 的墓碑/超配容量（当前 total_elements_added=99,900，live=61,697）；
2. 迁移到精简后的 metadata（chunk_id/file_id/source_type/mtime/ctime/filepath）；
3. 不改动 sparse 索引，不重新解析文件，不产生 embedding 费用。

用法：
    ./venv/bin/python scripts/rebuild_dense_from_cache.py           # dry-run
    ./venv/bin/python scripts/rebuild_dense_from_cache.py --apply   # 重建并切换

安全：
- 默认 dry-run，只校验向量是否齐全；
- 新 collection 先以 <name>_new 建立并校验 count/抽样查询，通过后才删除旧集合并改名；
- 全程持有 IndexRunLock("gc")，避免与索引任务并发；
- 失败时旧 collection 不动，新 collection 留在 <name>_new 供排查。
"""

from __future__ import annotations

import argparse
import hashlib
import os
import sqlite3
from contextlib import closing
import sys
import time

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import chromadb  # noqa: E402

from everythingsearch.indexing.dense_lifecycle import COLLECTION_NAME  # noqa: E402
from everythingsearch.indexing.dense_index_writer import DENSE_DOCUMENT_PLACEHOLDER  # noqa: E402
from everythingsearch.infra.index_run_lock import IndexRunLock  # noqa: E402
from everythingsearch.infra.settings import get_settings  # noqa: E402

BATCH_SIZE = 500


def _doc_cache_key(settings) -> str:
    dim = str(settings.embedding_dimensions) if settings.embedding_dimensions else ""
    base = (
        f"{settings.embedding_model}|d={dim}"
        f"|fmt={settings.embed_vector_storage_format}"
    )
    return f"{base}|text_type={settings.embedding_document_text_type}"


def _sanitize(text: str, max_chars: int) -> str:
    if not text or not text.strip():
        return " "
    return text[:max_chars] if len(text) > max_chars else text


def _hash(key: str, text: str) -> str:
    return hashlib.sha256(f"{key}::{text}".encode("utf-8")).hexdigest()


def _load_chunks(sparse_path: str, key: str, max_chars: int):
    sql = (
        "SELECT chunk_id, file_id, filepath, source_type, mtime, ctime, content "
        "FROM sparse_chunks ORDER BY rowid"
    )
    with closing(sqlite3.connect(sparse_path, timeout=60)) as conn:
        rows = conn.execute(sql).fetchall()
    chunks = []
    hashes = []
    for chunk_id, file_id, filepath, source_type, mtime, ctime, content in rows:
        chunks.append(
            {
                "chunk_id": str(chunk_id),
                "file_id": str(file_id or ""),
                "filepath": str(filepath or ""),
                "source_type": str(source_type or ""),
                "mtime": float(mtime or 0.0),
                "ctime": float(ctime or 0.0),
            }
        )
        hashes.append(_hash(key, _sanitize(content or "", max_chars)))
    return chunks, hashes


def _fetch_vectors(cache_path: str, hashes: list[str]) -> dict[str, bytes]:
    result: dict[str, bytes] = {}
    unique = list(dict.fromkeys(hashes))
    with closing(sqlite3.connect(cache_path, timeout=60)) as conn:
        for i in range(0, len(unique), BATCH_SIZE):
            batch = unique[i : i + BATCH_SIZE]
            placeholders = ",".join("?" * len(batch))
            rows = conn.execute(
                f"SELECT text_hash, vector_blob FROM embeddings "
                f"WHERE text_hash IN ({placeholders})",
                batch,
            ).fetchall()
            for text_hash, blob in rows:
                if blob is not None:
                    result[text_hash] = blob
    return result


def _to_float_list(blob: bytes, storage_format: str) -> list[float]:
    if storage_format == "blob_float16":
        import numpy as np

        return np.frombuffer(blob, dtype=np.float16).astype(np.float32).tolist()
    import array

    arr = array.array("f")
    arr.frombytes(blob)
    return arr.tolist()


def _collection_size_mb(path: str) -> float:
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            total += os.path.getsize(os.path.join(root, name))
    return total / 1e6


def main() -> int:
    parser = argparse.ArgumentParser(description="rebuild dense collection from cache")
    parser.add_argument("--apply", action="store_true", help="执行重建（默认 dry-run）")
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
    key = _doc_cache_key(settings)
    max_chars = settings.embed_max_chars
    chunks, hashes = _load_chunks(settings.sparse_index_path, key, max_chars)
    print(f"chunks        : {len(chunks)}")
    print(f"distinct hash : {len(set(hashes))}")

    vectors = _fetch_vectors(settings.embedding_cache_path, hashes)
    missing = [h for h in hashes if h not in vectors]
    print(f"vectors found : {len(vectors)}")
    print(f"missing       : {len(missing)}")
    if missing:
        print("❌ 有 chunk 在 cache 里找不到向量，拒绝重建（避免丢数据）。")
        return 1
    if not apply:
        print("dry-run 完成；确认后加 --apply。")
        return 0

    before_mb = _collection_size_mb(settings.persist_directory)
    print(f"chroma before : {before_mb:.0f} MB")

    client = chromadb.PersistentClient(path=settings.persist_directory)
    new_name = f"{COLLECTION_NAME}_new"
    try:
        client.delete_collection(new_name)
        print(f"已清理残留 collection: {new_name}")
    except Exception:
        pass

    new_col = client.create_collection(
        name=new_name,
        metadata={"hnsw:space": "cosine"},
    )

    started = time.time()
    for i in range(0, len(chunks), BATCH_SIZE):
        batch_chunks = chunks[i : i + BATCH_SIZE]
        batch_hashes = hashes[i : i + BATCH_SIZE]
        new_col.add(
            ids=[c["chunk_id"] for c in batch_chunks],
            embeddings=[_to_float_list(vectors[h], settings.embed_vector_storage_format) for h in batch_hashes],
            metadatas=[
                {
                    "chunk_id": c["chunk_id"],
                    "file_id": c["file_id"],
                    "source_type": c["source_type"],
                    "mtime": c["mtime"],
                    "ctime": c["ctime"],
                    "filepath": c["filepath"],
                }
                for c in batch_chunks
            ],
            documents=[DENSE_DOCUMENT_PLACEHOLDER] * len(batch_chunks),
        )
        done = min(i + BATCH_SIZE, len(chunks))
        if done % 5000 == 0 or done == len(chunks):
            print(f"  added {done}/{len(chunks)} ({time.time() - started:.0f}s)")

    count = new_col.count()
    print(f"new collection count: {count}")
    if count != len(chunks):
        print("❌ count 不一致，保留旧 collection 与新 collection 供排查。")
        return 1

    # 抽样查询：用第一条向量查自己，确认 HNSW 可用。
    probe = new_col.query(
        query_embeddings=[_to_float_list(vectors[hashes[0]], settings.embed_vector_storage_format)],
        n_results=1,
        include=["distances"],
    )
    probe_id = probe["ids"][0][0] if probe.get("ids") else None
    if probe_id != chunks[0]["chunk_id"]:
        print(f"❌ 抽样查询异常：期望 {chunks[0]['chunk_id']}，实际 {probe_id}")
        return 1
    print(f"抽样查询 OK: {probe_id}")

    # 切换：删除旧集合，把 new 改名为正式名。
    try:
        client.delete_collection(COLLECTION_NAME)
        print(f"已删除旧 collection: {COLLECTION_NAME}")
    except Exception as exc:
        print(f"删除旧 collection 失败（继续改名）: {exc}")
    new_col.modify(name=COLLECTION_NAME)
    print(f"已改名: {new_name} -> {COLLECTION_NAME}")

    collections = sorted(c.name for c in client.list_collections())
    print(f"collections: {collections}")
    after_mb = _collection_size_mb(settings.persist_directory)
    print(f"chroma after  : {after_mb:.0f} MB ({before_mb - after_mb:+.0f} MB)")
    print(f"总耗时 {time.time() - started:.1f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
