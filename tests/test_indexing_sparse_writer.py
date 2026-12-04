"""稀疏索引写入模块单元测试。"""

import json
import sqlite3
import tempfile
from pathlib import Path

import pytest

from everythingsearch.infra.settings import Settings
from everythingsearch.indexing.chunk_models import IndexedChunk
from everythingsearch.indexing.sparse_index_writer import SQLiteSparseIndexWriter

@pytest.fixture
def temp_db_path():
    with tempfile.NamedTemporaryFile(suffix=".db") as f:
        yield f.name

@pytest.fixture
def mock_settings(temp_db_path, monkeypatch):
    # 创建一个能用的设置实例
    # 用到的只有 sparse_index_path
    class MockSettings:
        sparse_index_path = temp_db_path
    return MockSettings()

@pytest.fixture
def sample_chunks():
    return [
        IndexedChunk(
            chunk_id="c1",
            file_id="f1",
            filepath="/tmp/test1.md",
            filename="test1.md",
            source_type="file",
            filetype=".md",
            chunk_type="content",
            title_path=("Header",),
            content="这是一段包含人工智能的中文测试文本。",
            embedding_text="...",
            sparse_text="这是一段包含人工智能的中文测试文本。",
            chunk_index=0,
            mtime=123.0,
            ctime=123.0,
            metadata={"author": "AI"}
        ),
        IndexedChunk(
            chunk_id="c2",
            file_id="f2",
            filepath="/tmp/test2.py",
            filename="test2.py",
            source_type="file",
            filetype=".py",
            chunk_type="code",
            title_path=(),
            content="def hello_world(): print('hello')",
            embedding_text="...",
            sparse_text="def hello_world(): print('hello')",
            chunk_index=0,
            mtime=124.0,
            ctime=124.0,
            metadata={}
        )
    ]

def test_sparse_index_writer_init(mock_settings):
    writer = SQLiteSparseIndexWriter(mock_settings)
    # 验证表被创建
    conn = sqlite3.connect(mock_settings.sparse_index_path)
    cursor = conn.cursor()
    cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='sparse_chunks'")
    assert cursor.fetchone() is not None
    cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='sparse_chunks_fts'")
    assert cursor.fetchone() is not None

def test_sparse_index_writer_upsert(mock_settings, sample_chunks):
    writer = SQLiteSparseIndexWriter(mock_settings)
    writer.upsert_chunks(sample_chunks)
    
    conn = sqlite3.connect(mock_settings.sparse_index_path)
    cursor = conn.cursor()
    cursor.execute("SELECT chunk_id FROM sparse_chunks")
    rows = cursor.fetchall()
    assert len(rows) == 2
    
    # contentless FTS 不存储原文，用 MATCH + rowid join 验证分词命中
    cursor.execute(
        "SELECT c.chunk_id FROM sparse_chunks_fts f "
        "JOIN sparse_chunks c ON c.rowid = f.rowid "
        "WHERE sparse_chunks_fts MATCH ?",
        ("人工智能",),
    )
    assert "c1" in {row[0] for row in cursor.fetchall()}

def test_sparse_index_writer_delete(mock_settings, sample_chunks):
    writer = SQLiteSparseIndexWriter(mock_settings)
    writer.upsert_chunks(sample_chunks)
    
    writer.delete_file("f1")
    
    conn = sqlite3.connect(mock_settings.sparse_index_path)
    cursor = conn.cursor()
    cursor.execute("SELECT chunk_id FROM sparse_chunks")
    rows = cursor.fetchall()
    assert len(rows) == 1
    assert rows[0][0] == "c2"
    
    cursor.execute("SELECT COUNT(*) FROM sparse_chunks_fts")
    assert cursor.fetchone()[0] == 1
    cursor.execute(
        "SELECT c.chunk_id FROM sparse_chunks_fts f "
        "JOIN sparse_chunks c ON c.rowid = f.rowid "
        "WHERE sparse_chunks_fts MATCH ?",
        ("人工智能",),
    )
    assert cursor.fetchall() == []


def test_writer_rejects_legacy_fts_schema(mock_settings):
    """旧 content 存储型 FTS 必须显式迁移，不能静默混写。"""
    conn = sqlite3.connect(mock_settings.sparse_index_path)
    conn.execute(
        "CREATE TABLE sparse_chunks (chunk_id TEXT PRIMARY KEY, file_id TEXT, "
        "filepath TEXT, filename TEXT, source_type TEXT, filetype TEXT, "
        "chunk_type TEXT, title_path TEXT, content TEXT, mtime REAL, ctime REAL, "
        "metadata_json TEXT)"
    )
    conn.execute(
        "CREATE VIRTUAL TABLE sparse_chunks_fts USING fts5("
        "filename, path_text, heading_text, content_text, "
        "chunk_id UNINDEXED, file_id UNINDEXED, tokenize='unicode61')"
    )
    conn.commit()
    conn.close()

    with pytest.raises(RuntimeError, match="旧版 sparse FTS"):
        SQLiteSparseIndexWriter(mock_settings)


def test_upsert_chunks_forwards_skip_fts_delete(mock_settings, sample_chunks, monkeypatch):
    """upsert_chunks 必须把 skip_fts_delete 透传给 write_prepared。"""
    writer = SQLiteSparseIndexWriter(mock_settings)
    seen: list[bool] = []

    def fake_write(conn, prepared, *, skip_fts_delete=False):
        seen.append(skip_fts_delete)

    monkeypatch.setattr(writer, "write_prepared", fake_write)
    writer.upsert_chunks(sample_chunks, skip_fts_delete=True)
    writer.upsert_chunks(sample_chunks)
    assert seen == [True, False]


def test_upsert_after_file_delete_keeps_single_fts_row(mock_settings, sample_chunks):
    """增量路径：整文件删除后 skip_fts_delete 不会留下重复 FTS 行。"""
    writer = SQLiteSparseIndexWriter(mock_settings)
    chunk = sample_chunks[0]
    writer.upsert_chunks([chunk])
    writer.delete_file(chunk.file_id)
    writer.upsert_chunks([chunk], skip_fts_delete=True)

    conn = sqlite3.connect(mock_settings.sparse_index_path)
    assert conn.execute("SELECT COUNT(*) FROM sparse_chunks").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM sparse_chunks_fts").fetchone()[0] == 1


def test_upsert_default_path_replaces_fts_row(mock_settings, sample_chunks):
    """默认路径（不跳过删除）重复 upsert 同一 chunk 不应产生重复 FTS 行。"""
    writer = SQLiteSparseIndexWriter(mock_settings)
    chunk = sample_chunks[0]
    writer.upsert_chunks([chunk])
    writer.upsert_chunks([chunk])

    conn = sqlite3.connect(mock_settings.sparse_index_path)
    assert conn.execute("SELECT COUNT(*) FROM sparse_chunks_fts").fetchone()[0] == 1


def test_skip_fts_delete_same_rowid_replaces_without_duplicates(mock_settings, sample_chunks):
    """同 rowid 重写即使 skip_fts_delete=True 也应覆盖而非重复（contentless FTS）。"""
    from dataclasses import replace

    writer = SQLiteSparseIndexWriter(mock_settings)
    chunk = sample_chunks[0]
    writer.upsert_chunks([chunk])
    updated = replace(
        chunk,
        content="这是更新后的内容。",
        embedding_text="这是更新后的内容。",
        sparse_text="这是更新后的内容。",
    )
    writer.upsert_chunks([updated], skip_fts_delete=True)

    conn = sqlite3.connect(mock_settings.sparse_index_path)
    assert conn.execute("SELECT COUNT(*) FROM sparse_chunks").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM sparse_chunks_fts").fetchone()[0] == 1
    assert conn.execute(
        "SELECT COUNT(*) FROM sparse_chunks_fts WHERE sparse_chunks_fts MATCH ?",
        ("更新",),
    ).fetchone()[0] == 1
    assert conn.execute(
        "SELECT COUNT(*) FROM sparse_chunks_fts WHERE sparse_chunks_fts MATCH ?",
        ("人工智能",),
    ).fetchone()[0] == 0
