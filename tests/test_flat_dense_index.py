"""Flat NumPy 稠密索引测试。"""

from __future__ import annotations

import numpy as np
import sqlite3
from types import SimpleNamespace

import pytest

from everythingsearch.embedding_cache import (
    build_cache_key,
    hash_embedding_text,
    sanitize_embedding_text,
)
from everythingsearch.indexing.chunk_models import IndexedChunk
from everythingsearch.indexing.sparse_index_writer import SQLiteSparseIndexWriter
from everythingsearch.retrieval.flat_dense_index import (
    build_flat_dense_index,
    get_flat_dense_index,
)


def _settings(tmp_path, storage_format="blob_float32"):
    return SimpleNamespace(
        sparse_index_path=str(tmp_path / "sparse.db"),
        embedding_cache_path=str(tmp_path / "embedding.db"),
        embedding_model="text-embedding-v4",
        embedding_dimensions=4,
        embed_vector_storage_format=storage_format,
        embedding_document_text_type="document",
        embed_max_chars=600,
    )


def _chunk(chunk_id, file_id, filepath, source_type, mtime, content):
    return IndexedChunk(
        chunk_id=chunk_id,
        file_id=file_id,
        filepath=filepath,
        filename=filepath.rsplit("/", 1)[-1],
        source_type=source_type,
        filetype="md",
        chunk_type="content",
        title_path=(),
        content=content,
        embedding_text=content,
        sparse_text=content,
        chunk_index=0,
        mtime=mtime,
        ctime=mtime,
        metadata={},
    )


def _vector(values, storage_format="blob_float32"):
    dtype = np.float16 if storage_format == "blob_float16" else np.float32
    return np.asarray(values, dtype=dtype).tobytes()


def _build(tmp_path, storage_format="blob_float32"):
    settings = _settings(tmp_path, storage_format)
    chunks = [
        _chunk("c1", "f1", "/A/a.md", "file", 1.0, "alpha"),
        _chunk("c2", "f2", "/B/b.md", "mweb", 2.0, "beta"),
        _chunk("c3", "f1", "/A/a.md", "file", 3.0, "alpha"),
    ]
    SQLiteSparseIndexWriter(settings).upsert_chunks(chunks)

    key = build_cache_key(
        settings.embedding_model,
        settings.embedding_dimensions,
        settings.embed_vector_storage_format,
        settings.embedding_document_text_type,
    )
    vectors = {
        "alpha": [1.0, 0.0, 0.0, 0.0],
        "beta": [0.0, 1.0, 0.0, 0.0],
    }
    conn = sqlite3.connect(settings.embedding_cache_path)
    conn.execute(
        "CREATE TABLE embeddings (text_hash TEXT PRIMARY KEY, "
        "vector_blob BLOB NOT NULL, created_at REAL)"
    )
    for text, vector in vectors.items():
        text_hash = hash_embedding_text(
            key, sanitize_embedding_text(text, settings.embed_max_chars)
        )
        conn.execute(
            "INSERT INTO embeddings VALUES (?, ?, 0)",
            (text_hash, _vector(vector, storage_format)),
        )
    conn.commit()
    conn.close()
    return settings


def test_build_and_exact_search(tmp_path):
    settings = _build(tmp_path)
    index = build_flat_dense_index(settings)

    assert index.count == 3
    assert index.missing == 0
    hits = index.search([1.0, 0.0, 0.0, 0.0], top_k=2)
    assert {chunk_id for chunk_id, _score in hits} == {"c1", "c3"}
    assert all(score == pytest.approx(1.0) for _cid, score in hits)


def test_filters(tmp_path):
    settings = _build(tmp_path)
    index = build_flat_dense_index(settings)

    mweb = index.search([1.0, 0.0, 0.0, 0.0], top_k=5, source_filter="mweb")
    assert [chunk_id for chunk_id, _ in mweb] == ["c2"]

    recent = index.search([1.0, 0.0, 0.0, 0.0], top_k=5, date_from=2.5)
    assert [chunk_id for chunk_id, _ in recent] == ["c3"]

    in_a = index.search([1.0, 0.0, 0.0, 0.0], top_k=5, path_filter="/A/")
    assert {chunk_id for chunk_id, _ in in_a} == {"c1", "c3"}

    with_date = index.search(
        [1.0, 0.0, 0.0, 0.0],
        top_k=5,
        source_filter="file",
        date_from=0.0,
        date_to=2.0,
    )
    assert [chunk_id for chunk_id, _ in with_date] == ["c1"]


def test_missing_vector_is_excluded_and_reported(tmp_path):
    settings = _build(tmp_path)
    key = build_cache_key(
        settings.embedding_model,
        settings.embedding_dimensions,
        settings.embed_vector_storage_format,
        settings.embedding_document_text_type,
    )
    beta_hash = hash_embedding_text(
        key, sanitize_embedding_text("beta", settings.embed_max_chars)
    )
    conn = sqlite3.connect(settings.embedding_cache_path)
    conn.execute("DELETE FROM embeddings WHERE text_hash = ?", (beta_hash,))
    conn.commit()
    conn.close()

    index = build_flat_dense_index(settings)
    assert index.missing == 1
    assert index.search([1.0, 0.0, 0.0, 0.0], top_k=5, source_filter="mweb") == []


def test_singleton_cache_reuses_index(tmp_path):
    settings = _build(tmp_path)
    first = get_flat_dense_index(settings)
    second = get_flat_dense_index(settings)
    assert first is second


class _FakeEmbedding:
    def embed_query(self, text):
        return [1.0, 0.0, 0.0, 0.0]

    def embed_documents(self, texts):
        return [[1.0, 0.0, 0.0, 0.0] for _ in texts]


def test_retriever_fills_fields_from_chunk_store(tmp_path):
    from everythingsearch.retrieval.flat_dense_retriever import FlatDenseRetriever
    from everythingsearch.retrieval.models import QueryPlan

    settings = _build(tmp_path)
    retriever = FlatDenseRetriever(settings, _FakeEmbedding())
    plan = QueryPlan(
        raw_query="alpha",
        normalized_query="alpha",
        sparse_query="",
        dense_query="alpha",
        query_type="semantic",
        exactness_level="medium",
        source_filter=None,
        date_field="mtime",
        date_from=None,
        date_to=None,
        sparse_top_k=10,
        dense_top_k=2,
        fusion_top_k=10,
        rerank_top_k=2,
    )
    results = retriever.retrieve(plan)

    assert {c.chunk_id for c in results} == {"c1", "c3"}
    assert [c.dense_rank for c in results] == [1, 2]
    assert results[0].filename == "a.md"
    assert results[0].filepath == "/A/a.md"
    assert results[0].content == "alpha"
    assert results[0].metadata["mtime"] in (1.0, 3.0)
    assert retriever.health() == ("ok", 3)


def test_build_float16(tmp_path):
    settings = _build(tmp_path, storage_format="blob_float16")
    index = build_flat_dense_index(settings)

    assert index.count == 3
    assert index.missing == 0
    hits = index.search([1.0, 0.0, 0.0, 0.0], top_k=2)
    assert {chunk_id for chunk_id, _score in hits} == {"c1", "c3"}


def test_singleton_not_invalidated_by_cache_mtime(tmp_path):
    """query embedding 写入会改 cache mtime，但不应触发 flat 矩阵重建。"""
    import os

    settings = _build(tmp_path)
    first = get_flat_dense_index(settings)
    os.utime(settings.embedding_cache_path, None)
    second = get_flat_dense_index(settings)
    assert first is second


def test_path_filter_single_match(tmp_path):
    settings = _build(tmp_path)
    index = build_flat_dense_index(settings)
    hits = index.search([1.0, 0.0, 0.0, 0.0], top_k=5, path_filter="/B/")
    assert [chunk_id for chunk_id, _score in hits] == ["c2"]
