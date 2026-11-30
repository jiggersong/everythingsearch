"""健康检查服务测试：存储自检与降级判定。"""

from __future__ import annotations

import sqlite3
from types import SimpleNamespace

import pytest

from everythingsearch.infra import settings as settings_module
from everythingsearch.services import health_service as hs
from everythingsearch.services.health_service import HealthService, VectorDbHealth


def _settings(tmp_path):
    data_dir = tmp_path / "data"
    (data_dir / "chroma_db").mkdir(parents=True)
    return SimpleNamespace(
        persist_directory=str(data_dir / "chroma_db"),
        index_state_db=str(data_dir / "index_state.db"),
        scan_cache_path=str(data_dir / "scan_cache.db"),
        embedding_cache_path=str(data_dir / "embedding_cache.db"),
        sparse_index_path=str(data_dir / "sparse_index.db"),
    )


def _service() -> HealthService:
    return HealthService(search_service=object())


def test_storage_health_ok_with_fresh_data_dir(monkeypatch, tmp_path):
    settings = _settings(tmp_path)
    monkeypatch.setattr(settings_module, "get_settings", lambda: settings)
    monkeypatch.setattr(
        hs.shutil, "disk_usage", lambda _path: SimpleNamespace(free=10 * 1024 ** 3)
    )

    storage = _service()._get_storage_health()

    assert storage.status == "ok"
    assert storage.dataless_files == 0
    assert storage.sparse_readable is True


def test_storage_health_flags_dataless_files(monkeypatch, tmp_path):
    """dataless（未落地）文件必须让存储健康转为 error —— 这正是 11-20 事故的形态。"""
    settings = _settings(tmp_path)
    monkeypatch.setattr(settings_module, "get_settings", lambda: settings)
    monkeypatch.setattr(
        hs.shutil, "disk_usage", lambda _path: SimpleNamespace(free=10 * 1024 ** 3)
    )
    monkeypatch.setattr(HealthService, "_count_dataless", staticmethod(lambda _paths: 2))

    storage = _service()._get_storage_health()

    assert storage.status.startswith("error")
    assert storage.dataless_files == 2


def test_storage_health_flags_low_disk(monkeypatch, tmp_path):
    settings = _settings(tmp_path)
    monkeypatch.setattr(settings_module, "get_settings", lambda: settings)
    monkeypatch.setattr(hs.shutil, "disk_usage", lambda _path: SimpleNamespace(free=1024))

    storage = _service()._get_storage_health()

    assert storage.status.startswith("error")
    assert "2048MB" in storage.status


def test_storage_health_uses_nearest_existing_dir(monkeypatch, tmp_path):
    """数据目录尚未创建时不应抛异常（首次索引前）。"""
    settings = _settings(tmp_path)
    settings.persist_directory = str(tmp_path / "missing" / "chroma_db")
    monkeypatch.setattr(settings_module, "get_settings", lambda: settings)
    monkeypatch.setattr(hs.shutil, "disk_usage", lambda _path: SimpleNamespace(free=10 * 1024 ** 3))

    storage = _service()._get_storage_health()

    assert storage.status == "ok"


def test_probe_sqlite_readable(tmp_path):
    missing = tmp_path / "missing.db"
    assert HealthService._probe_sqlite_readable(str(missing)) is True

    real = tmp_path / "real.db"
    connection = sqlite3.connect(real)
    connection.execute("CREATE TABLE t (a INTEGER)")
    connection.commit()
    connection.close()
    assert HealthService._probe_sqlite_readable(str(real)) is True

    broken = tmp_path / "broken.db"
    broken.write_text("not a sqlite database", encoding="utf-8")
    assert HealthService._probe_sqlite_readable(str(broken)) is False


def test_get_health_snapshot_is_degraded_when_storage_not_ok(monkeypatch, tmp_path):
    settings = _settings(tmp_path)
    monkeypatch.setattr(settings_module, "get_settings", lambda: settings)
    monkeypatch.setattr(hs.shutil, "disk_usage", lambda _path: SimpleNamespace(free=1024))
    monkeypatch.setattr(
        HealthService,
        "_get_vectordb_health",
        lambda self: VectorDbHealth(status="ok", document_count=1),
    )

    snapshot = _service().get_health_snapshot()

    assert snapshot.ok is False
    assert snapshot.status == "degraded"
    assert snapshot.storage.status.startswith("error")
