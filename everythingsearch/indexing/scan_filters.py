"""扫描阶段的目录排除规则。

为什么需要独立模块：索引扫描有多处 ``os.walk``（普通目录 / MWeb 导出），
历史上只跳过以 ``.`` 开头的隐藏目录，``node_modules``、``dist`` 这类
**依赖与构建产物目录**会被整包扫描并向量化，既消耗 embedding token，
又把大量机器生成的噪声写进检索结果（2026-11-30 复核时确认的真实缺陷）。
排除名单统一由 ``config.INDEX_EXCLUDE_DIRS`` 提供，本模块只负责判定。
"""

from __future__ import annotations

from typing import Iterable, Protocol

#: 配置缺省时的兜底排除目录（与 config.INDEX_EXCLUDE_DIRS 保持一致）。
DEFAULT_EXCLUDE_DIRS: tuple[str, ...] = (
    "node_modules",
    "dist",
    "build",
    "target",
    "vendor",
    "__pycache__",
    ".venv",
    "venv",
    ".next",
    ".cache",
)


class _SupportsExcludeDirs(Protocol):
    """只声明本模块需要的最小配置协议，避免导入完整 Settings。"""

    exclude_dirs: tuple[str, ...]


def excluded_dir_names(settings: _SupportsExcludeDirs | None = None) -> frozenset[str]:
    """返回当前生效的排除目录名集合。

    Args:
        settings: 运行时配置；为 ``None`` 时退回 ``DEFAULT_EXCLUDE_DIRS``。

    Returns:
        frozenset[str]: 目录名集合（仅按名字匹配，不涉及路径）。
    """
    names = set(DEFAULT_EXCLUDE_DIRS)
    if settings is not None:
        names.update(name for name in getattr(settings, "exclude_dirs", ()) if name)
    return frozenset(names)


def filter_walk_dirs(
    dirs: Iterable[str],
    *,
    excluded: frozenset[str] | None = None,
) -> list[str]:
    """过滤 ``os.walk`` 给出的子目录列表（原地裁剪必须这样返回再赋值）。

    Args:
        dirs: ``os.walk`` 的 ``dirs`` 列表。
        excluded: 预计算的排除集合，批量扫描时传入可避免每层重复构建。

    Returns:
        list[str]: 需要继续遍历的子目录。
    """
    blocked = excluded if excluded is not None else excluded_dir_names()
    return [name for name in dirs if not name.startswith(".") and name not in blocked]
