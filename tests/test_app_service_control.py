"""搜索服务生命周期管理测试。"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from everythingsearch.infra import app_service_control as asc


def test_resolve_launchd_app_service_reads_instance_label(tmp_path, monkeypatch):
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    (scripts_dir / ".launchd_instance").write_text(
        "LABEL_APP=com.example.app.test\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(asc, "get_project_root", lambda: tmp_path)

    service = asc.resolve_launchd_app_service()
    assert service.label == "com.example.app.test"
    assert service.plist_path == Path.home() / "Library/LaunchAgents/com.example.app.test.plist"
    assert service.bootstrap_domain == f"gui/{os.getuid()}"


def test_list_search_service_pids_filters_by_port_and_process_name(monkeypatch):
    monkeypatch.setattr(
        asc,
        "subprocess",
        type(
            "Subprocess",
            (),
            {
                "run": staticmethod(
                    lambda cmd, **kwargs: asc.subprocess.CompletedProcess(
                        cmd,
                        0,
                        "100\n200\n",
                        "",
                    )
                ),
                "CompletedProcess": asc.subprocess.CompletedProcess,
            },
        )(),
    )
    commands = {
        100: "gunicorn -c gunicorn.conf.py everythingsearch.app:app",
        200: "/usr/bin/python other_app.py",
    }
    monkeypatch.setattr(asc, "_process_command", lambda pid: commands.get(pid, ""))

    assert asc.list_search_service_pids(8000) == [100]


def test_stop_search_service_terminates_port_listeners(monkeypatch):
    service = asc.LaunchdAppService(
        label="com.test.app",
        plist_path=Path("/tmp/com.test.app.plist"),
        bootstrap_domain="gui/501",
    )
    monkeypatch.setattr(asc, "resolve_launchd_app_service", lambda: service)
    monkeypatch.setattr(asc, "is_launchd_job_loaded", lambda _service: False)
    monkeypatch.setattr(asc, "list_search_service_pids", lambda port: [123])
    terminated: list[int] = []
    monkeypatch.setattr(asc, "_terminate_pids", lambda pids: terminated.extend(pids))
    monkeypatch.setattr(asc, "_wait_port_listeners_gone", lambda port, timeout_sec=15.0: None)

    snapshot = asc.stop_search_service(8000)
    assert snapshot.service_was_running is True
    assert terminated == [123]


def test_restart_search_service_uses_launchd_when_plist_exists(monkeypatch, tmp_path):
    service = asc.LaunchdAppService(
        label="com.test.app",
        plist_path=tmp_path / "com.test.app.plist",
        bootstrap_domain="gui/501",
    )
    service.plist_path.write_text("plist", encoding="utf-8")
    calls: list[list[str]] = []

    monkeypatch.setattr(asc, "resolve_launchd_app_service", lambda: service)
    monkeypatch.setattr(asc, "is_launchd_job_loaded", lambda _service: True)
    monkeypatch.setattr(asc, "list_search_service_pids", lambda port: [321] if port == 8000 else [])

    terminated: list[int] = []
    monkeypatch.setattr(asc, "_terminate_pids", lambda pids: terminated.extend(pids))
    port_wait_calls: list[int] = []
    monkeypatch.setattr(asc, "_wait_port_listeners_gone", lambda *a, **k: port_wait_calls.append(1))
    monkeypatch.setattr(asc, "_fetch_health_snapshot", lambda port, timeout_sec=2.0: None)
    monkeypatch.setattr(asc, "_wait_service_healthy", lambda *a, **k: None)

    loaded = {"value": True}

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if cmd[1:2] == ["bootout"]:
            loaded["value"] = False
        elif cmd[1:2] == ["bootstrap"]:
            loaded["value"] = True
        return asc.subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(asc, "is_launchd_job_loaded", lambda _service: loaded["value"])
    monkeypatch.setattr(asc.subprocess, "run", fake_run)

    snapshot = asc.SearchServiceSnapshot(launchd_was_loaded=True, service_was_running=True)
    assert asc.restart_search_service(8000, snapshot) is True
    # 先卸载再装载：kickstart -k 会被 plist 的 ThrottleInterval 节流（实测停机 26s）
    assert ["launchctl", "bootout", service.job_target] in calls
    assert ["launchctl", "bootstrap", service.bootstrap_domain, str(service.plist_path)] in calls
    assert all("kickstart" not in call for call in calls)


def test_restart_search_service_does_not_kill_or_wait_for_port_under_launchd(monkeypatch, tmp_path):
    """回归用例：launchd 托管时不得手工 kill 进程、不得等待端口消失。

    历史 bug：重启流程 kill 掉进程后等端口 8000 消失，但 KeepAlive 会立刻重新拉起并
    重新绑定端口，端口永远不"消失"，于是每次重启都等满超时并误报
    "停止搜索服务超时"（2026-11-20 与 2026-11-30 均出现）。
    """
    service = asc.LaunchdAppService(
        label="com.test.app",
        plist_path=tmp_path / "com.test.app.plist",
        bootstrap_domain="gui/501",
    )
    service.plist_path.write_text("plist", encoding="utf-8")

    monkeypatch.setattr(asc, "resolve_launchd_app_service", lambda: service)
    loaded = {"value": True}
    # 进程一直在：模拟 KeepAlive 立刻拉起
    monkeypatch.setattr(asc, "list_search_service_pids", lambda port: [321])

    terminated: list[int] = []
    monkeypatch.setattr(asc, "_terminate_pids", lambda pids: terminated.extend(pids))
    port_wait_calls: list[int] = []
    monkeypatch.setattr(asc, "_wait_port_listeners_gone", lambda *a, **k: port_wait_calls.append(1))
    monkeypatch.setattr(asc, "_fetch_health_snapshot", lambda port, timeout_sec=2.0: None)
    monkeypatch.setattr(asc, "_wait_service_healthy", lambda *a, **k: None)
    def fake_run(cmd, **kwargs):
        if cmd[1:2] == ["bootout"]:
            loaded["value"] = False
        elif cmd[1:2] == ["bootstrap"]:
            loaded["value"] = True
        return asc.subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(asc, "is_launchd_job_loaded", lambda _service: loaded["value"])
    monkeypatch.setattr(asc.subprocess, "run", fake_run)

    snapshot = asc.SearchServiceSnapshot(launchd_was_loaded=True, service_was_running=True)
    assert asc.restart_search_service(8000, snapshot) is True
    assert terminated == [], "launchd 托管时不应手工 kill 进程"
    assert port_wait_calls == [], "launchd 托管时不应等待端口消失"


def test_restart_search_service_starts_when_plist_exists_even_if_stopped(monkeypatch, tmp_path):
    service = asc.LaunchdAppService(
        label="com.test.app",
        plist_path=tmp_path / "com.test.app.plist",
        bootstrap_domain="gui/501",
    )
    service.plist_path.write_text("plist", encoding="utf-8")
    calls: list[list[str]] = []

    monkeypatch.setattr(asc, "resolve_launchd_app_service", lambda: service)
    monkeypatch.setattr(asc, "is_launchd_job_loaded", lambda _service: False)
    listen_states = iter([[], [900]])

    def fake_list(port):
        try:
            return next(listen_states)
        except StopIteration:
            return [900]

    monkeypatch.setattr(asc, "list_search_service_pids", fake_list)
    monkeypatch.setattr(asc, "_terminate_pids", lambda pids: None)
    monkeypatch.setattr(asc, "_wait_port_listeners_gone", lambda *args, **kwargs: None)
    monkeypatch.setattr(asc, "_fetch_health_snapshot", lambda port, timeout_sec=2.0: None)
    monkeypatch.setattr(asc, "_wait_service_healthy", lambda *a, **k: None)

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return asc.subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(asc.subprocess, "run", fake_run)

    snapshot = asc.SearchServiceSnapshot(launchd_was_loaded=False, service_was_running=False)
    assert asc.restart_search_service(8000, snapshot) is True
    assert ["launchctl", "bootstrap", service.bootstrap_domain, str(service.plist_path)] in calls


def test_restart_search_service_without_plist_prompts_manual_restart(monkeypatch):
    service = asc.LaunchdAppService(
        label="com.test.app",
        plist_path=Path("/tmp/missing.plist"),
        bootstrap_domain="gui/501",
    )
    monkeypatch.setattr(asc, "resolve_launchd_app_service", lambda: service)

    list_calls = {"count": 0}

    def fake_list(port):
        list_calls["count"] += 1
        return [555] if list_calls["count"] == 1 else []

    monkeypatch.setattr(asc, "list_search_service_pids", fake_list)
    monkeypatch.setattr(asc, "_terminate_pids", lambda _pids: None)
    monkeypatch.setattr(asc, "_wait_port_listeners_gone", lambda *args, **kwargs: None)

    snapshot = asc.SearchServiceSnapshot(launchd_was_loaded=False, service_was_running=True)
    assert asc.restart_search_service(8000, snapshot) is False


def test_suspend_search_service_for_rebuild_restarts_on_exit(monkeypatch):
    events: list[str] = []

    def fake_stop(port):
        events.append("stop")
        return asc.SearchServiceSnapshot(launchd_was_loaded=False, service_was_running=True)

    def fake_restart(port, snapshot):
        events.append("restart")
        return True

    monkeypatch.setattr(asc, "stop_search_service", fake_stop)
    monkeypatch.setattr(asc, "restart_search_service", fake_restart)

    with asc.suspend_search_service_for_rebuild(8000):
        events.append("work")

    assert events == ["stop", "work", "restart"]


def test_wait_service_healthy_accepts_restarted_instance(monkeypatch):
    monkeypatch.setattr(
        asc,
        "_fetch_health_snapshot",
        lambda port, timeout_sec=2.0: {"ok": True, "uptime_seconds": 3},
    )

    # 不抛异常即通过：uptime 已回退到阈值内
    asc._wait_service_healthy(8000, timeout_sec=1.0, max_uptime_seconds=10)


def test_wait_service_healthy_rejects_stale_instance(monkeypatch):
    """旧实例仍在服务（uptime 未回退）时不应误判为重启成功。"""
    monkeypatch.setattr(
        asc,
        "_fetch_health_snapshot",
        lambda port, timeout_sec=2.0: {"ok": True, "uptime_seconds": 9999},
    )
    monkeypatch.setattr(asc.time, "sleep", lambda _seconds: None)

    with pytest.raises(RuntimeError, match="健康检查未通过"):
        asc._wait_service_healthy(8000, timeout_sec=0.05, max_uptime_seconds=10)


def test_wait_service_healthy_rejects_degraded_service(monkeypatch):
    """ok=false（如向量库读不到）时必须报错，不能当成可用。"""
    monkeypatch.setattr(
        asc,
        "_fetch_health_snapshot",
        lambda port, timeout_sec=2.0: {"ok": False, "uptime_seconds": 1},
    )
    monkeypatch.setattr(asc.time, "sleep", lambda _seconds: None)

    with pytest.raises(RuntimeError, match="健康检查未通过"):
        asc._wait_service_healthy(8000, timeout_sec=0.05)


def test_fetch_health_snapshot_reads_degraded_503_body(monkeypatch):
    """503 也要解析快照：否则"服务在但数据不可用"会被误判成"重启超时"。"""
    import io
    import urllib.error

    payload = b'{"ok": false, "status": "degraded"}'

    def fake_urlopen(url, timeout=2.0):
        raise urllib.error.HTTPError(url, 503, "Service Unavailable", {}, io.BytesIO(payload))

    monkeypatch.setattr(asc.urllib.request, "urlopen", fake_urlopen)

    snapshot = asc._fetch_health_snapshot(8000)

    assert snapshot is not None
    assert snapshot["ok"] is False


def test_wait_service_healthy_reports_degraded_instead_of_timeout(monkeypatch):
    """服务已响应但自检不通过时，报错文案必须区分于"重启超时"。"""
    degraded = {
        "ok": False,
        "status": "degraded",
        "uptime_seconds": 1,
        "vectordb": {"status": "ok", "document_count": 1},
        "storage": {"status": "error: 2 个索引文件被标记 dataless（未落地本地）"},
    }
    monkeypatch.setattr(
        asc, "_fetch_health_snapshot", lambda port, timeout_sec=2.0: degraded
    )
    monkeypatch.setattr(asc.time, "sleep", lambda _seconds: None)

    with pytest.raises(RuntimeError) as excinfo:
        asc._wait_service_healthy(8000, timeout_sec=0.05)

    message = str(excinfo.value)
    assert "服务已启动但健康检查未通过" in message
    assert "storage=" in message
    assert "重启搜索服务超时" not in message


def test_restart_falls_back_to_kickstart_when_bootout_does_not_unload(monkeypatch, tmp_path):
    """卸载卡住时不能把服务留在停止态：退回 kickstart -k 保证拉起来。"""
    service = asc.LaunchdAppService(
        label="com.test.app",
        plist_path=tmp_path / "com.test.app.plist",
        bootstrap_domain="gui/501",
    )
    service.plist_path.write_text("plist", encoding="utf-8")
    calls: list[list[str]] = []

    monkeypatch.setattr(asc, "resolve_launchd_app_service", lambda: service)
    monkeypatch.setattr(asc, "is_launchd_job_loaded", lambda _service: True)
    monkeypatch.setattr(asc, "_wait_launchd_unloaded", lambda _service, timeout_sec=10.0: False)
    monkeypatch.setattr(asc, "_fetch_health_snapshot", lambda port, timeout_sec=2.0: None)
    monkeypatch.setattr(asc, "_wait_service_healthy", lambda *a, **k: None)

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return asc.subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(asc.subprocess, "run", fake_run)

    snapshot = asc.SearchServiceSnapshot(launchd_was_loaded=True, service_was_running=True)
    assert asc.restart_search_service(8000, snapshot) is True
    assert ["launchctl", "kickstart", "-k", service.job_target] in calls
