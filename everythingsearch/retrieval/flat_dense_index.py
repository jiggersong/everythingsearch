"""Flat NumPy 稠密索引：从 sparse_chunks + embedding cache 构建的精确余弦检索。

为什么不用 Chroma：
- 本机只有 6 万 chunk，HNSW 的近似收益远小于它的容量/墓碑/元数据开销；
- 61,697 × 1024 × float32 ≈ 241 MiB，一次 matmul 约 6–20 ms，且召回 100% 精确；
- 向量本来就存在 embedding_cache（content-addressed），不需要第二份向量库。

构建是只读的：sparse_chunks 提供 live chunk 与过滤字段，embedding_cache 提供向量。
服务重启后重建（增量索引本来就会重启服务），因此不需要在线更新矩阵。
"""

from __future__ import annotations

import logging
import os
import sqlite3
from contextlib import closing
import threading
import time
from dataclasses import dataclass
from typing import Iterable

import numpy as np

from everythingsearch.embedding_cache import (
    build_cache_key,
    hash_embedding_text,
    sanitize_embedding_text,
)
from everythingsearch.infra.settings import Settings

logger = logging.getLogger(__name__)


@dataclass
class FlatDenseIndex:
    """不可变的 flat 向量索引。"""

    ids: list[str]
    vectors: np.ndarray  # (N, dim) float32，已 L2 归一化
    valid: np.ndarray  # (N,) bool，向量齐全且非零
    source_codes: np.ndarray  # (N,) int16
    source_names: list[str]
    mtimes: np.ndarray  # (N,) float64
    ctimes: np.ndarray  # (N,) float64
    filepaths: list[str]
    missing: int = 0
    built_at: float = 0.0

    @property
    def count(self) -> int:
        return len(self.ids)

    def search(
        self,
        query_vector: Iterable[float],
        top_k: int,
        *,
        source_filter: str | None = None,
        date_field: str = "mtime",
        date_from: float | None = None,
        date_to: float | None = None,
        path_filter: str | None = None,
    ) -> list[tuple[str, float]]:
        """返回 [(chunk_id, cosine_similarity)]，按分数降序。"""
        if top_k <= 0 or not self.ids:
            return []
        query = np.asarray(query_vector, dtype=np.float32)
        if query.ndim != 1 or query.size != self.vectors.shape[1]:
            logger.error(
                "flat 查询维度不匹配: query=%s index=%s",
                query.shape,
                self.vectors.shape,
            )
            return []
        norm = float(np.linalg.norm(query))
        if norm == 0.0:
            return []
        query = query / norm

        mask = self.valid
        if source_filter:
            try:
                code = self.source_names.index(source_filter)
            except ValueError:
                return []
            mask = mask & (self.source_codes == code)
        date_values = self.mtimes if date_field == "mtime" else self.ctimes
        if date_from is not None:
            mask = mask & (date_values >= float(date_from))
        if date_to is not None:
            mask = mask & (date_values <= float(date_to))
        if path_filter:
            path_mask = np.fromiter(
                (path_filter in filepath for filepath in self.filepaths),
                dtype=bool,
                count=len(self.filepaths),
            )
            mask = mask & path_mask

        candidate_count = int(mask.sum())
        if candidate_count == 0:
            return []
        if candidate_count == len(self.ids):
            scores = self.vectors @ query
            row_ids = np.arange(len(self.ids))
        else:
            # 过滤后取子矩阵：精确检索，不需要过采样。
            scores = self.vectors[mask] @ query
            row_ids = np.flatnonzero(mask)

        k = min(int(top_k), int(scores.size))
        if k <= 0:
            return []
        part = np.argpartition(-scores, k - 1)[:k]
        order = part[np.argsort(-scores[part], kind="stable")]
        return [
            (self.ids[int(row_ids[pos])], float(scores[pos]))
            for pos in order
        ]


_INDEX_CACHE: dict[tuple, FlatDenseIndex] = {}
_CACHE_LOCK = threading.Lock()


def _mtime_ns(path: str) -> int:
    try:
        return os.stat(path).st_mtime_ns
    except OSError:
        return 0


def build_flat_dense_index(settings: Settings) -> FlatDenseIndex:
    """从 sparse_chunks + embedding_cache 构建 flat 索引。"""
    started = time.time()
    sparse_path = settings.sparse_index_path
    cache_path = settings.embedding_cache_path
    dim = int(settings.embedding_dimensions or 1024)
    key = build_cache_key(
        settings.embedding_model,
        settings.embedding_dimensions,
        settings.embed_vector_storage_format,
        settings.embedding_document_text_type,
    )
    max_chars = settings.embed_max_chars
    vector_dtype = (
        np.float16
        if settings.embed_vector_storage_format == "blob_float16"
        else np.float32
    )
    vector_itemsize = np.dtype(vector_dtype).itemsize

    if not os.path.isfile(sparse_path):
        logger.warning("flat 索引：sparse 索引不存在: %s", sparse_path)
        return FlatDenseIndex(
            ids=[],
            vectors=np.zeros((0, dim), dtype=np.float32),
            valid=np.zeros(0, dtype=bool),
            source_codes=np.zeros(0, dtype=np.int16),
            source_names=[],
            mtimes=np.zeros(0, dtype=np.float64),
            ctimes=np.zeros(0, dtype=np.float64),
            filepaths=[],
            missing=0,
            built_at=time.time(),
        )

    with closing(sqlite3.connect(sparse_path, timeout=30.0)) as conn:
        rows = conn.execute(
            "SELECT chunk_id, filepath, source_type, mtime, ctime, content "
            "FROM sparse_chunks ORDER BY rowid"
        ).fetchall()

    total = len(rows)
    ids = [str(row[0]) for row in rows]
    filepaths = [str(row[1] or "") for row in rows]
    source_names: list[str] = []
    source_index: dict[str, int] = {}
    source_codes = np.empty(total, dtype=np.int16)
    mtimes = np.empty(total, dtype=np.float64)
    ctimes = np.empty(total, dtype=np.float64)
    hash_to_rows: dict[str, list[int]] = {}

    for i, row in enumerate(rows):
        source_type = str(row[2] or "")
        code = source_index.get(source_type)
        if code is None:
            code = len(source_names)
            source_index[source_type] = code
            source_names.append(source_type)
        source_codes[i] = code
        mtimes[i] = float(row[3] or 0.0)
        ctimes[i] = float(row[4] or 0.0)
        text = sanitize_embedding_text(str(row[5] or ""), max_chars)
        hash_to_rows.setdefault(hash_embedding_text(key, text), []).append(i)

    vectors = np.zeros((total, dim), dtype=np.float32)
    valid = np.zeros(total, dtype=bool)

    if not os.path.isfile(cache_path):
        logger.error("flat 索引：embedding cache 不存在: %s", cache_path)
    else:
        with closing(sqlite3.connect(cache_path, timeout=30.0)) as conn:
            cursor = conn.execute("SELECT text_hash, vector_blob FROM embeddings")
            for text_hash, blob in cursor:
                row_indexes = hash_to_rows.get(text_hash)
                if not row_indexes or blob is None:
                    continue
                if len(blob) != dim * vector_itemsize:
                    logger.warning(
                        "flat 索引：向量维度不符 (%s != %s)，跳过 %s",
                        len(blob) // vector_itemsize,
                        dim,
                        text_hash[:12],
                    )
                    continue
                vector = np.frombuffer(blob, dtype=vector_dtype).astype(
                    np.float32, copy=False
                )
                for row_index in row_indexes:
                    vectors[row_index] = vector
                    valid[row_index] = True

    # L2 归一化；零向量视为无效。
    norms = np.linalg.norm(vectors, axis=1)
    zero = norms == 0.0
    if np.any(zero):
        valid &= ~zero
    norms[zero] = 1.0
    vectors /= norms[:, None]

    missing = int(total - int(valid.sum()))
    if missing:
        logger.error("flat 索引：%s/%s 个 chunk 缺少可用向量", missing, total)
    index = FlatDenseIndex(
        ids=ids,
        vectors=vectors,
        valid=valid,
        source_codes=source_codes,
        source_names=source_names,
        mtimes=mtimes,
        ctimes=ctimes,
        filepaths=filepaths,
        missing=missing,
        built_at=time.time(),
    )
    logger.info(
        "flat 索引构建完成: %s chunks, dim=%s, missing=%s, %.1fs",
        total,
        dim,
        missing,
        time.time() - started,
    )
    return index


def get_flat_dense_index(settings: Settings) -> FlatDenseIndex:
    """进程级单例；sparse 索引 mtime 变化时重建（query 缓存写入不触发）。"""
    # 只按 sparse 索引的 mtime 失效：query embedding 会写 cache，若把 cache mtime
    # 计入 key，任何一次 query 缓存写入都会让下一次 getter 重建 241 MiB 矩阵。
    # 索引变更（sparse mtime 变化）后服务本来就会重启，重启时重建即可。
    cache_key = (
        os.path.abspath(settings.sparse_index_path),
        _mtime_ns(settings.sparse_index_path),
    )
    index = _INDEX_CACHE.get(cache_key)
    if index is not None:
        return index
    with _CACHE_LOCK:
        index = _INDEX_CACHE.get(cache_key)
        if index is None:
            index = build_flat_dense_index(settings)
            _INDEX_CACHE.clear()
            _INDEX_CACHE[cache_key] = index
    return index
