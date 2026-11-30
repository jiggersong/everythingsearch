"""搜索服务生命周期管理（launchd 与手动启动统一处理）。"""

from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from .paths import get_project_root

logger = logging.getLogger(__name__)

_DEFAULT_APP_LABEL = "com.jigger.everythingsearch.app"
_PROCESS_MARKERS = ("everythingsearch",)
_HEALTH_PATH = "/api/health"


@dataclass(frozen=True)
class LaunchdAppService:
    """launchd 管理的搜索服务描述。"""

    label: str
    plist_path: Path
    bootstrap_domain: str

    @property
    def job_target(self) -> str:
        return f"{self.bootstrap_domain}/{self.label}"


@dataclass(frozen=True)
class SearchServiceSnapshot:
    """索引前后搜索服务状态快照。"""

    launchd_was_loaded: bool
    service_was_running: bool


def resolve_launchd_app_service(project_root: Path | None = None) -> LaunchdAppService:
    """从项目实例文件解析当前安装对应的 launchd App 服务。"""
    root = project_root or get_project_root()
    label = _DEFAULT_APP_LABEL
    instance_file = root / "scripts" / ".launchd_instance"
    if instance_file.is_file():
        for line in instance_file.read_text(encoding="utf-8").splitlines():
            if line.startswith("LABEL_APP="):
                label = line.split("=", 1)[1].strip()
                break
    domain = f"gui/{os.getuid()}"
    plist_path = Path.home() / "Library/LaunchAgents" / f"{label}.plist"
    return LaunchdAppService(label=label, plist_path=plist_path, bootstrap_domain=domain)


def is_launchd_job_loaded(service: LaunchdAppService) -> bool:
    """判断 launchd job 是否已加载。"""
    result = subprocess.run(
        ["launchctl", "print", service.job_target],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode == 0


def _process_command(pid: int) -> str:
    result = subprocess.run(
        ["ps", "-p", str(pid), "-o", "command="],
        capture_output=True,
        text=True,
        check=False,
    )
    return (result.stdout or "").strip()


def _is_search_service_process(pid: int) -> bool:
    command = _process_command(pid).lower()
    if not command:
        return False
    return any(marker in command for marker in _PROCESS_MARKERS)


def list_search_service_pids(port: int) -> list[int]:
    """返回监听指定端口且属于 EverythingSearch 的进程 PID。"""
    result = subprocess.run(
        ["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return []

    pids: list[int] = []
    for line in result.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            pid = int(line)
        except ValueError:
            continue
        if _is_search_service_process(pid):
            pids.append(pid)
    return sorted(set(pids))


def capture_search_service_snapshot(port: int) -> SearchServiceSnapshot:
    """记录当前搜索服务是否在运行。"""
    service = resolve_launchd_app_service()
    pids = list_search_service_pids(port)
    return SearchServiceSnapshot(
        launchd_was_loaded=is_launchd_job_loaded(service),
        service_was_running=bool(pids),
    )


def _wait_port_listeners_gone(port: int, timeout_sec: float = 15.0) -> None:
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        if not list_search_service_pids(port):
            return
        time.sleep(0.5)
    raise RuntimeError("停止搜索服务超时，请稍后手动重启搜索服务。")


def _fetch_health_snapshot(port: int, timeout_sec: float = 2.0) -> dict | None:
    """读取 ``/api/health`` 快照。

    200 与 503（降级）都算"服务已响应"：503 时返回快照，让调用方能区分
    "进程没起来"与"起来了但数据不可用"，而不是把两者混成一句"重启超时"。
    其它状态码或不可达返回 ``None``。
    """
    url = f"http://127.0.0.1:{port}{_HEALTH_PATH}"
    try:
        with urllib.request.urlopen(url, timeout=timeout_sec) as response:  # noqa: S310 - 固定本机回环地址
            payload = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        if exc.code != 503:
            return None
        try:
            payload = exc.read().decode("utf-8", "replace")
        except OSError:
            return None
    except (urllib.error.URLError, OSError, ValueError):
        return None
    try:
        snapshot = json.loads(payload)
    except json.JSONDecodeError:
        return None
    return snapshot if isinstance(snapshot, dict) else None


def _describe_degraded(snapshot: dict) -> str:
    """把降级快照压缩成一句可读原因，便于日志定位。"""
    parts = []
    vectordb = snapshot.get("vectordb")
    if isinstance(vectordb, dict) and vectordb.get("status") != "ok":
        parts.append(f"vectordb={vectordb.get('status')}")
    storage = snapshot.get("storage")
    if isinstance(storage, dict) and storage.get("status") != "ok":
        parts.append(f"storage={storage.get('status')}")
    return "，".join(parts) or f"status={snapshot.get('status')}"


def _wait_service_healthy(
    port: int,
    timeout_sec: float = 30.0,
    *,
    max_uptime_seconds: int | None = None,
) -> None:
    """轮询健康检查，直到服务真正可用。

    为什么不用"等端口消失"：服务由 launchd ``KeepAlive`` 托管，进程一停就被重新拉起并
    立刻重新绑定端口，端口不存在"消失"的窗口，等待必然超时——这正是历史上反复出现
    "停止搜索服务超时/重启搜索服务超时"误报的根因。

    为什么用 ``/api/health`` 而不是端口或 PID：master 存活但 worker 启动失败时 PID 依然
    在，只有健康检查能识别"进程在、服务不可用"（2026-11-20 事故即为此形态）。

    ``max_uptime_seconds`` 用于确认"确实重启过"：若服务未真正重启，uptime 会持续增长并
    超过该阈值，从而不会把旧实例误判为新实例。
    """
    deadline = time.time() + timeout_sec
    last_reason = "未收到健康响应"
    last_snapshot: dict | None = None
    while time.time() < deadline:
        snapshot = _fetch_health_snapshot(port)
        if snapshot is not None:
            last_snapshot = snapshot
            ok = snapshot.get("ok") is True
            uptime = snapshot.get("uptime_seconds")
            uptime_int = uptime if isinstance(uptime, int) else None
            restart_confirmed = (
                max_uptime_seconds is None
                or uptime_int is None
                or uptime_int <= max_uptime_seconds
            )
            if ok and restart_confirmed:
                return
            last_reason = f"ok={ok} uptime_seconds={uptime}"
        time.sleep(0.5)

    if last_snapshot is not None:
        # 服务进程在、接口有响应，但自检不通过：这是"启动成功但数据不可用"，不是重启检测失败。
        raise RuntimeError(
            f"服务已启动但健康检查未通过（{_describe_degraded(last_snapshot)}）；"
            "请按提示处理（如 dataless 文件用 brctl download、磁盘不足先清理）。"
        )
    raise RuntimeError(
        f"重启搜索服务超时（{timeout_sec:.0f}s 内健康检查未通过，最后状态: {last_reason}）；"
        "请查看 ~/Library/Logs/EverythingSearch/app_launcher_*.log 与 logs/app_err.log，确认是否 worker 启动失败。"
    )


def _terminate_pids(pids: list[int]) -> None:
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            continue

    deadline = time.time() + 10.0
    while time.time() < deadline:
        alive = [pid for pid in pids if _pid_exists(pid)]
        if not alive:
            return
        time.sleep(0.5)

    for pid in pids:
        if _pid_exists(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                continue


def _pid_exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    else:
        return True


def _wait_launchd_unloaded(service: LaunchdAppService, timeout_sec: float = 10.0) -> bool:
    """等待 launchd job 真正卸载。

    为什么不能只判断一次：``launchctl bootout`` 返回时进程可能仍在优雅退出
    （gunicorn 收尾通常 1-2 秒），此时 job 仍处于 loaded 状态；若紧接着 bootstrap
    会报 "already loaded" 失败。
    """
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        if not is_launchd_job_loaded(service):
            return True
        time.sleep(0.2)
    return not is_launchd_job_loaded(service)


def _bootout_launchd_if_loaded(service: LaunchdAppService) -> bool:
    if not is_launchd_job_loaded(service):
        return False
    result = subprocess.run(
        ["launchctl", "bootout", service.job_target],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        stderr = (result.stderr or "").strip()
        raise RuntimeError(f"停止搜索服务失败: {stderr or result.returncode}")
    if not _wait_launchd_unloaded(service):
        raise RuntimeError("停止搜索服务失败，请稍后重试。")
    return True


def _bootstrap_launchd_if_needed(service: LaunchdAppService) -> None:
    if not service.plist_path.is_file():
        return
    if is_launchd_job_loaded(service):
        return
    result = subprocess.run(
        ["launchctl", "bootstrap", service.bootstrap_domain, str(service.plist_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        stderr = (result.stderr or "").strip()
        raise RuntimeError(f"启动搜索服务失败: {stderr or result.returncode}")


def stop_search_service(port: int) -> SearchServiceSnapshot:
    """停止搜索服务，返回停止前状态。"""
    snapshot = capture_search_service_snapshot(port)
    if not snapshot.service_was_running and not snapshot.launchd_was_loaded:
        return snapshot

    logger.info("正在停止搜索服务...")
    service = resolve_launchd_app_service()
    _bootout_launchd_if_loaded(service)

    pids = list_search_service_pids(port)
    if pids:
        _terminate_pids(pids)
        _wait_port_listeners_gone(port)

    logger.info("搜索服务已停止。")
    return snapshot


def restart_search_service(port: int, snapshot: SearchServiceSnapshot | None = None) -> bool:
    """重启或启动搜索服务以加载新索引。返回是否已成功拉起服务。"""
    snapshot = snapshot or capture_search_service_snapshot(port)
    service = resolve_launchd_app_service()
    has_plist = service.plist_path.is_file()

    should_manage = (
        snapshot.service_was_running
        or snapshot.launchd_was_loaded
        or has_plist
    )
    if not should_manage:
        logger.info("索引已更新。请重新启动搜索服务以加载新数据。")
        return False

    logger.info("正在重启搜索服务...")
    service = resolve_launchd_app_service()

    if service.plist_path.is_file():
        # 为什么用 bootout + bootstrap 而不是 kickstart -k：
        # plist 里为了压住崩溃重启风暴设了 ThrottleInterval=30，而 kickstart -k 同样受
        # 该节流约束——实测在刚启动后触发重启会让服务停机 26 秒（等节流窗口过去）。
        # bootout + bootstrap 是显式的"卸载再装载"，不受节流影响，停机约 2-4 秒。
        before = _fetch_health_snapshot(port)
        max_uptime_seconds: int | None = None
        if before is not None and isinstance(before.get("uptime_seconds"), int):
            # 预留 5 秒误差，用于确认重启后 uptime 确实回退
            max_uptime_seconds = int(before["uptime_seconds"]) + 5

        try:
            _bootout_launchd_if_loaded(service)
        except RuntimeError as exc:
            # 卸载超时（老进程收尾慢）：退回 kickstart -k，优先保证服务能起来
            logger.warning("%s；改用 kickstart 重启", exc)
            subprocess.run(
                ["launchctl", "kickstart", "-k", service.job_target],
                capture_output=True,
                text=True,
                check=False,
            )
        _bootstrap_launchd_if_needed(service)

        _wait_service_healthy(port, timeout_sec=30.0, max_uptime_seconds=max_uptime_seconds)
        logger.info("搜索服务已就绪。")
        return True

    pids = list_search_service_pids(port)
    if pids:
        _terminate_pids(pids)
        _wait_port_listeners_gone(port, timeout_sec=10.0)

    logger.info("索引已更新。请重新启动搜索服务以加载新数据。")
    return False


@contextmanager
def suspend_search_service_for_rebuild(port: int) -> Iterator[SearchServiceSnapshot]:
    """全量重建期间暂停搜索服务，结束后自动恢复。"""
    snapshot = stop_search_service(port)
    try:
        yield snapshot
    finally:
        if snapshot.service_was_running or snapshot.launchd_was_loaded:
            restart_search_service(port, snapshot)
