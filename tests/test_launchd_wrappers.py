"""launchd wrapper 安装脚本测试。"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _write_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


@pytest.fixture()
def installed(tmp_path: Path):
    """在临时项目上跑一遍安装脚本，返回 (项目根, 假 HOME, 完成结果)。"""
    project_root = tmp_path / "project"
    fake_home = tmp_path / "home"
    fake_bin = tmp_path / "fake-bin"
    launchctl_log = tmp_path / "launchctl.log"
    python_path = project_root / ".venv" / "bin" / "python"

    python_path.parent.mkdir(parents=True)
    fake_home.mkdir()
    fake_bin.mkdir()
    _write_executable(python_path, "#!/usr/bin/env bash\nexit 0\n")
    _write_executable(
        fake_bin / "launchctl",
        "#!/usr/bin/env bash\n"
        f"echo \"$@\" >> \"{launchctl_log}\"\n"
        "exit 0\n",
    )
    (project_root / "config.py").write_text(
        'HOST = "127.0.0.1"\nPORT = 8000\n',
        encoding="utf-8",
    )

    env = os.environ.copy()
    env["HOME"] = str(fake_home)
    env["PATH"] = f"{fake_bin}{os.pathsep}{env['PATH']}"
    completed = subprocess.run(
        [str(PROJECT_ROOT / "scripts" / "install_launchd_wrappers.sh"), str(project_root)],
        text=True,
        capture_output=True,
        env=env,
        check=False,
    )
    return project_root, fake_home, completed


def test_install_generates_wrappers_supporting_dotvenv(installed) -> None:
    """生成的 wrapper 自解析安装目录，并在只有 .venv 时回退到其 Python。"""
    project_root, _fake_home, completed = installed
    assert completed.returncode == 0, completed.stdout + completed.stderr

    for name in ("launchd_app_wrapper.sh", "launchd_index_wrapper.sh", "launchd_probe_wrapper.sh"):
        wrapper = project_root / "scripts" / name
        assert wrapper.is_file(), name
        assert os.access(wrapper, os.X_OK), name
        content = wrapper.read_text(encoding="utf-8")
        # 不再写死安装目录：APP_DIR 由脚本位置自解析，搬迁后重跑安装即可
        assert 'APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"' in content
        assert '.venv/bin/python' in content


def test_install_hardens_plists(installed) -> None:
    """plist 必须带退避、退出超时与集中日志路径（S1）。"""
    project_root, fake_home, completed = installed
    assert completed.returncode == 0, completed.stdout + completed.stderr

    launch_agents = fake_home / "Library" / "LaunchAgents"
    plists = sorted(launch_agents.glob("com.jigger.everythingsearch.*.plist"))
    assert len(plists) == 3, [p.name for p in plists]

    by_suffix = {p.name.rsplit(".plist", 1)[0].split(".")[-2]: p for p in plists}
    assert set(by_suffix) == {"app", "index", "probe"}

    log_dir = fake_home / "Library" / "Logs" / "EverythingSearch"
    for kind, plist in by_suffix.items():
        content = plist.read_text(encoding="utf-8")
        assert "<key>ThrottleInterval</key>" in content
        assert "<key>ExitTimeOut</key>" in content
        assert "<key>StandardOutPath</key>" in content
        assert str(log_dir) in content

    app_plist = by_suffix["app"].read_text(encoding="utf-8")
    assert "<key>KeepAlive</key>" in app_plist
    # 仍然保持"永远拉起"：本次事故最坏的是停了没人知道，而不是重启太多
    assert "<true/>" in app_plist
    assert str(project_root / "scripts" / "launchd_app_wrapper.sh") in app_plist

    probe_plist = by_suffix["probe"].read_text(encoding="utf-8")
    assert "<key>StartInterval</key>" in probe_plist
    assert "<integer>60</integer>" in probe_plist

    # plist 必须能通过系统校验
    for plist in plists:
        lint = subprocess.run(
            ["plutil", "-lint", str(plist)], text=True, capture_output=True, check=False
        )
        assert lint.returncode == 0, lint.stderr


def test_install_writes_instance_metadata(installed) -> None:
    project_root, _fake_home, completed = installed
    assert completed.returncode == 0, completed.stdout + completed.stderr

    instance = (project_root / "scripts" / ".launchd_instance").read_text(encoding="utf-8")
    assert "LABEL_APP=com.jigger.everythingsearch.app." in instance
    assert "LABEL_INDEX=com.jigger.everythingsearch.index." in instance
    assert "LABEL_PROBE=com.jigger.everythingsearch.probe." in instance


def test_install_only_index_installs_single_job(tmp_path: Path) -> None:
    """--only index 只装定时索引，不应连带安装常驻服务与探针。"""
    project_root = tmp_path / "project"
    fake_home = tmp_path / "home"
    fake_bin = tmp_path / "fake-bin"
    python_path = project_root / "venv" / "bin" / "python"

    python_path.parent.mkdir(parents=True)
    fake_home.mkdir()
    fake_bin.mkdir()
    _write_executable(python_path, "#!/usr/bin/env bash\nexit 0\n")
    _write_executable(fake_bin / "launchctl", "#!/usr/bin/env bash\nexit 0\n")
    (project_root / "config.py").write_text('PORT = 8000\n', encoding="utf-8")

    env = os.environ.copy()
    env["HOME"] = str(fake_home)
    env["PATH"] = f"{fake_bin}{os.pathsep}{env['PATH']}"
    completed = subprocess.run(
        [
            str(PROJECT_ROOT / "scripts" / "install_launchd_wrappers.sh"),
            "--only",
            "index",
            str(project_root),
        ],
        text=True,
        capture_output=True,
        env=env,
        check=False,
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr
    plists = list((fake_home / "Library" / "LaunchAgents").glob("com.jigger.everythingsearch.*.plist"))
    assert len(plists) == 1
    assert ".index." in plists[0].name
