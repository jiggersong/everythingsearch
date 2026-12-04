"""embedding cache GC 脚本的可执行路径测试。"""

from __future__ import annotations

import sqlite3
from types import SimpleNamespace

import pytest

from everythingsearch.embedding_cache import (
    build_cache_key,
    hash_embedding_text,
    sanitize_embedding_text,
)
from scripts.gc_embedding_cache import run_gc


def _settings(tmp_path):
    return SimpleNamespace(
        sparse_index_path=str(tmp_path / "sparse.db"),
        embedding_cache_path=str(tmp_path / "embedding.db"),
        embedding_model="text-embedding-v4",
        embedding_dimensions=4,
        embed_vector_storage_format="blob_float32",
        embedding_document_text_type="document",
        embed_max_chars=600,
    )


def _hash(settings, text):
    key = build_cache_key(
        settings.embedding_model,
        settings.embedding_dimensions,
        settings.embed_vector_storage_format,
        settings.embedding_document_text_type,
    )
    return hash_embedding_text(key, sanitize_embedding_text(text, settings.embed_max_chars))


def _build(tmp_path, *, with_beta=True):
    settings = _settings(tmp_path)
    sparse = sqlite3.connect(settings.sparse_index_path)
    sparse.execute("CREATE TABLE sparse_chunks (content TEXT)")
    sparse.executemany(
        "INSERT INTO sparse_chunks VALUES (?)",
        [("alpha",), ("beta",)],
    )
    sparse.commit()
    sparse.close()

    cache = sqlite3.connect(settings.embedding_cache_path)
    cache.execute(
        "CREATE TABLE embeddings (text_hash TEXT PRIMARY KEY, "
        "vector_blob BLOB NOT NULL, created_at REAL)"
    )
    cache.execute(
        "INSERT INTO embeddings VALUES (?, ?, 0)",
        (_hash(settings, "alpha"), b"\x00" * 16),
    )
    if with_beta:
        cache.execute(
            "INSERT INTO embeddings VALUES (?, ?, 0)",
            (_hash(settings, "beta"), b"\x00" * 16),
        )
    dead = _hash(settings, "dead")
    cache.execute(
        "INSERT INTO embeddings VALUES (?, ?, 0)",
        (dead, b"\x00" * 16),
    )
    cache.commit()
    cache.close()
    return settings, dead


def test_run_gc_dry_run_keeps_rows(tmp_path):
    settings, dead = _build(tmp_path)
    stats = run_gc(settings, apply=False, backup=False)
    assert stats["total"] == 3
    assert stats["dead"] == 1
    with sqlite3.connect(settings.embedding_cache_path) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM embeddings WHERE text_hash = ?", (dead,)
        ).fetchone()[0] == 1


def test_run_gc_apply_removes_dead_rows(tmp_path):
    settings, dead = _build(tmp_path)
    stats = run_gc(settings, apply=True, backup=False)
    assert stats["dead"] == 1
    with sqlite3.connect(settings.embedding_cache_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0] == 2
        assert conn.execute(
            "SELECT COUNT(*) FROM embeddings WHERE text_hash = ?", (dead,)
        ).fetchone()[0] == 0


def test_run_gc_refuses_when_sample_not_fully_hit(tmp_path):
    settings, _dead = _build(tmp_path, with_beta=False)
    with pytest.raises(RuntimeError, match="抽样"):
        run_gc(settings, apply=False, backup=False)
