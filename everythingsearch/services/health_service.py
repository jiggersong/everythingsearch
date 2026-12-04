"""健康检查与运行态服务。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import logging
import os
import shutil
import sqlite3
import threading
import time
from typing import Callable, Protocol

from .. import __version__ as _default_version
from .search_service import SearchService

logger = logging.getLogger(__name__)

#: macOS 上被 iCloud/File Provider 标记为"未落地"的文件 flag（``st_flags``）。
_SF_DATALESS = 0x80000000
#: 可用空间低于该值时判定为降级（与 launchd preflight 的门槛保持一致）。
_MIN_FREE_BYTES = 2 * 1024 * 1024 * 1024

_chroma_lock = threading.Lock()
_chroma_clients: dict[str, object] = {}


def get_chroma_client(path: str):
    """返回进程级复用的 Chroma 客户端。

    为什么必须复用：``PersistentClient`` 每次构造都会打开 sqlite 连接并读元数据，
    健康检查由外部探针每 60 秒调用一次，反复新建客户端既慢又会堆积句柄。
    """
    client = _chroma_clients.get(path)
    if client is not None:
        return client
    with _chroma_lock:
        client = _chroma_clients.get(path)
        if client is None:
            import chromadb

            client = chromadb.PersistentClient(path=path)
            _chroma_clients[path] = client
    return client


class SupportsIsoFormat(Protocol):
    """支持 ``isoformat`` 的时间对象协议。"""

    def isoformat(self) -> str:
        """返回 ISO 格式时间字符串。"""


@dataclass(frozen=True)
class VectorDbHealth:
    """向量数据库健康状态。"""

    status: str
    document_count: int


@dataclass(frozen=True)
class StorageHealth:
    """本地存储健康状态（索引数据是否可读、磁盘是否够用）。"""

    status: str
    free_bytes: int
    dataless_files: int
    sparse_readable: bool


@dataclass(frozen=True)
class HealthSnapshot:
    """健康检查快照。"""

    ok: bool
    status: str
    version: str
    uptime: str
    uptime_seconds: int
    vectordb: VectorDbHealth
    storage: StorageHealth
    timestamp: str


class HealthService:
    """系统健康检查与预热服务。"""

    def __init__(
        self,
        *,
        search_service: SearchService,
        time_fn: Callable[[], float] = time.time,
        now_fn: Callable[[], SupportsIsoFormat] = datetime.now,
        version: str = _default_version,
    ) -> None:
        self._search_service = search_service
        self._time_fn = time_fn
        self._now_fn = now_fn
        self._version = version
        self._start_time = self._time_fn()
        self._warmup_done = False

    def warmup_vectordb(self) -> bool:
        """预热向量数据库，重复调用保持幂等。"""
        if self._warmup_done:
            return True
        try:
            self._warmup_done = True
            self._get_vectordb_health()
            logger.info("预热完成")
            return True
        except Exception as exc:
            logger.warning("预热失败: %s", exc)
            return False

    def ensure_warmup(self) -> bool:
        """确保系统已完成预热。"""
        return self.warmup_vectordb()

    def get_health_snapshot(self) -> HealthSnapshot:
        """获取当前服务健康状态快照。"""
        vectordb = self._get_vectordb_health()
        storage = self._get_storage_health()
        uptime_seconds = int(self._time_fn() - self._start_time)
        ok = vectordb.status == "ok" and storage.status == "ok"
        status = "healthy" if ok else "degraded"
        return HealthSnapshot(
            ok=ok,
            status=status,
            version=self._version,
            uptime=self._format_uptime(uptime_seconds),
            uptime_seconds=uptime_seconds,
            vectordb=vectordb,
            storage=storage,
            timestamp=self._now_fn().isoformat(),
        )

    def _get_vectordb_health(self) -> VectorDbHealth:
        """读取稠密索引的文档数量（flat 或 Chroma 后端）。"""
        try:
            from ..infra.settings import get_settings

            settings = get_settings()
            if getattr(settings, "dense_backend", "chroma") == "flat":
                health = getattr(self._search_service, "dense_health", None)
                if health is None:
                    return VectorDbHealth(
                        status="error: search service has no dense_health()",
                        document_count=0,
                    )
                status, document_count = health()
                return VectorDbHealth(status=status, document_count=document_count)

            client = get_chroma_client(settings.persist_directory)
            collection = client.get_collection("local_files")
            return VectorDbHealth(status="ok", document_count=collection.count())
        except Exception as exc:
            return VectorDbHealth(status=f"error: {str(exc)}", document_count=0)

    def _get_storage_health(self) -> StorageHealth:
        """检查索引数据所在磁盘：是否可读、是否有 dataless 文件、余量是否够。"""
        try:
            from ..infra.settings import get_settings

            settings = get_settings()
            free_bytes = shutil.disk_usage(
                self._nearest_existing_dir(settings.persist_directory)
            ).free
            dataless_files = self._count_dataless(self._critical_index_files(settings))
            sparse_readable = self._probe_sqlite_readable(settings.sparse_index_path)

            reasons = []
            if dataless_files:
                reasons.append(f"{dataless_files} 个索引文件被标记 dataless（未落地本地）")
            if free_bytes < _MIN_FREE_BYTES:
                reasons.append(f"可用空间 {free_bytes // (1024 * 1024)}MB < 2048MB")
            if not sparse_readable:
                reasons.append("稀疏索引不可读")
            status = "ok" if not reasons else "error: " + "；".join(reasons)
            return StorageHealth(
                status=status,
                free_bytes=free_bytes,
                dataless_files=dataless_files,
                sparse_readable=sparse_readable,
            )
        except Exception as exc:
            return StorageHealth(
                status=f"error: {str(exc)}",
                free_bytes=0,
                dataless_files=0,
                sparse_readable=False,
            )

    @staticmethod
    def _critical_index_files(settings) -> list[str]:
        """返回必须可读的索引数据文件（不遍历整个 data/，避免健康检查变慢）。"""
        files = [
            settings.index_state_db,
            settings.scan_cache_path,
            settings.embedding_cache_path,
            settings.sparse_index_path,
            os.path.join(settings.persist_directory, "chroma.sqlite3"),
        ]
        for dirpath, _dirnames, filenames in os.walk(settings.persist_directory):
            for name in filenames:
                if name.endswith((".bin", ".sqlite3")):
                    files.append(os.path.join(dirpath, name))
            if len(files) > 60:
                break
        return files

    @staticmethod
    def _nearest_existing_dir(path: str) -> str:
        """返回 path 自身或其最近的存在祖先目录（首次索引前数据目录可能还不存在）。"""
        candidate = os.path.abspath(path)
        while candidate and not os.path.isdir(candidate):
            parent = os.path.dirname(candidate)
            if parent == candidate:
                break
            candidate = parent
        return candidate

    @staticmethod
    def _count_dataless(paths: list[str]) -> int:
        """统计给定文件中被标记为 dataless 的数量。"""
        count = 0
        for path in paths:
            try:
                flags = os.stat(path).st_flags
            except OSError:
                continue
            if flags & _SF_DATALESS:
                count += 1
        return count

    @staticmethod
    def _probe_sqlite_readable(path: str) -> bool:
        """只读探测稀疏索引。

        文件不存在（首次索引前）视为"尚无可读数据"，不据此判定降级；
        文件存在但打不开/读不到 schema 才是真正的故障（dataless、损坏、权限）。
        """
        if not os.path.exists(path):
            return True
        try:
            connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)
        except sqlite3.Error:
            return False
        try:
            connection.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            return True
        except sqlite3.Error:
            return False
        finally:
            connection.close()

    @staticmethod
    def _format_uptime(uptime_seconds: int) -> str:
        """格式化运行时长。"""
        return (
            f"{uptime_seconds // 3600}h "
            f"{(uptime_seconds % 3600) // 60}m "
            f"{uptime_seconds % 60}s"
        )
