"""增量索引「先读后删」与 skip_fts_delete 接线测试。"""

from __future__ import annotations

import sqlite3
from types import SimpleNamespace

import chromadb

from everythingsearch import incremental


def _settings(tmp_path):
    return SimpleNamespace(
        index_state_db=str(tmp_path / "state.db"),
        sparse_index_path=str(tmp_path / "sparse.db"),
        persist_directory=str(tmp_path / "chroma"),
        scan_cache_path=str(tmp_path / "scan_cache.db"),
        embedding_model="text-embedding-v2",
        embedding_cache_path=str(tmp_path / "embedding.db"),
        rebuild_staging_path=str(tmp_path / "staging.db"),
        rebuild_checkpoint_path=str(tmp_path / "checkpoint.db"),
        index_run_lock_path=str(tmp_path / "index_run.lock"),
        port=8000,
        enable_mweb=False,
        mweb_export_script=None,
    )


def _write_state(db_path: str, filepath: str, mtime: float) -> None:
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS file_index ("
        "filepath TEXT PRIMARY KEY, mtime REAL, source_type TEXT, indexed_at REAL)"
    )
    conn.execute(
        "INSERT OR REPLACE INTO file_index VALUES (?, ?, ?, ?)",
        (filepath, mtime, "file", 0.0),
    )
    conn.commit()
    conn.close()


def _read_state_mtime(db_path: str, filepath: str) -> float | None:
    conn = sqlite3.connect(db_path)
    row = conn.execute(
        "SELECT mtime FROM file_index WHERE filepath = ?", (filepath,)
    ).fetchone()
    conn.close()
    return row[0] if row else None


class _FakeCollection:
    def __init__(self) -> None:
        self.deleted: list[dict] = []

    def delete(self, where):
        self.deleted.append(where)


class _FakeClient:
    def __init__(self, collection: _FakeCollection) -> None:
        self._collection = collection

    def list_collections(self):
        return [SimpleNamespace(name="local_files")]

    def get_collection(self, name):
        return self._collection


class _FakeProvider:
    def __init__(self, *args, **kwargs) -> None:
        pass

    def stats_snapshot(self):
        return SimpleNamespace(
            cache_hit_text_count=0,
            uncached_text_count=0,
            remote_batch_count=0,
        )


def _patch_common(monkeypatch, settings, filepath, new_mtime):
    monkeypatch.setattr(incremental, "get_settings", lambda: settings)
    monkeypatch.setattr(incremental, "require_target_dirs", lambda _s: (str(filepath.parent),))
    monkeypatch.setattr(incremental, "require_dashscope_api_key", lambda _s: "fake-key")
    monkeypatch.setattr(incremental, "apply_sdk_environment", lambda _s: None)
    monkeypatch.setattr(
        incremental,
        "scan_disk_files_for_index",
        lambda: {str(filepath): (new_mtime, 0, "file")},
    )
    monkeypatch.setattr(incremental, "scan_mweb_notes_for_index", lambda: {})
    monkeypatch.setattr(
        incremental, "load_historical_chunks_per_file", lambda *a, **k: None
    )
    monkeypatch.setattr(
        incremental, "estimate_tokens_from_texts", lambda texts: 0
    )
    monkeypatch.setattr(incremental, "_reload_app_service_after_indexing", lambda: None)
    monkeypatch.setattr(incremental, "_save_cached_docs", lambda *a, **k: None)
    monkeypatch.setattr(incremental, "DashScopeEmbeddingProvider", _FakeProvider)

    collection = _FakeCollection()
    monkeypatch.setattr(
        chromadb,
        "PersistentClient",
        lambda path: _FakeClient(collection),
    )
    return collection


def test_parse_failure_keeps_old_index_and_state(monkeypatch, tmp_path):
    """解析失败时：不删旧索引、不写状态库、不写 sparse。"""
    settings = _settings(tmp_path)
    filepath = tmp_path / "a.md"
    filepath.write_text("hello", encoding="utf-8")
    _write_state(settings.index_state_db, str(filepath), 1.0)
    _patch_common(monkeypatch, settings, filepath, new_mtime=2.0)

    deleted_files: list[str] = []
    monkeypatch.setattr(
        incremental, "_delete_chunks", lambda *a, **k: deleted_files.append(a[1])
    )

    def _raise(*args, **kwargs):
        raise RuntimeError("parse boom")

    monkeypatch.setattr(incremental, "build_documents_for_path_cached", _raise)

    class _FakeDenseWriter:
        def __init__(self, *a, **k):
            pass

        def upsert_chunks(self, chunks):
            raise AssertionError("解析失败时不应写 Dense")

        def delete_file(self, file_id):
            pass

    class _FakeSparseWriter:
        def __init__(self, *a, **k):
            pass

        def upsert_chunks(self, chunks, **kwargs):
            raise AssertionError("解析失败时不应写 Sparse")

        def delete_file(self, file_id):
            pass

    monkeypatch.setattr(incremental, "ChromaDenseIndexWriter", _FakeDenseWriter)
    monkeypatch.setattr(incremental, "SQLiteSparseIndexWriter", _FakeSparseWriter)

    incremental._run_incremental_impl()

    assert deleted_files == []
    assert _read_state_mtime(settings.index_state_db, str(filepath)) == 1.0


def test_success_path_reads_before_delete_and_skips_fts_delete(monkeypatch, tmp_path):
    """读取成功后：先删旧索引、再写新索引，且 Sparse upsert 跳过逐 chunk 删除。"""
    settings = _settings(tmp_path)
    filepath = tmp_path / "a.md"
    filepath.write_text("hello", encoding="utf-8")
    _write_state(settings.index_state_db, str(filepath), 1.0)
    _patch_common(monkeypatch, settings, filepath, new_mtime=3.0)

    deleted_files: list[str] = []
    monkeypatch.setattr(
        incremental, "_delete_chunks", lambda *a, **k: deleted_files.append(a[1])
    )

    docs = [SimpleNamespace(page_content="hello", metadata={"source_type": "file"})]
    monkeypatch.setattr(
        incremental, "build_documents_for_path_cached", lambda *a, **k: docs
    )
    chunks = [SimpleNamespace(chunk_id="c1", file_id="fid")]
    monkeypatch.setattr(
        incremental, "docs_to_indexed_chunks", lambda *a, **k: chunks
    )

    seen: dict[str, object] = {}

    class _FakeDenseWriter:
        def __init__(self, *a, **k):
            pass

        def upsert_chunks(self, chunks):
            seen["dense_written"] = True

        def delete_file(self, file_id):
            pass

    class _FakeSparseWriter:
        def __init__(self, *a, **k):
            pass

        def upsert_chunks(self, chunks, **kwargs):
            seen["skip_fts_delete"] = kwargs.get("skip_fts_delete")

        def delete_file(self, file_id):
            pass

    monkeypatch.setattr(incremental, "ChromaDenseIndexWriter", _FakeDenseWriter)
    monkeypatch.setattr(incremental, "SQLiteSparseIndexWriter", _FakeSparseWriter)

    incremental._run_incremental_impl()

    assert deleted_files == [str(filepath)]
    assert seen["dense_written"] is True
    assert seen["skip_fts_delete"] is True
    assert _read_state_mtime(settings.index_state_db, str(filepath)) == 3.0
