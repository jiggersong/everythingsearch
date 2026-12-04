"""轻量索引文件扫描测试。"""

from __future__ import annotations

from types import SimpleNamespace

from everythingsearch.indexing import file_scanner


class TestIndexingFileScanner:
    """测试不读取正文的索引盘点能力。"""

    def test_scan_disk_files_filters_supported_extensions(self, monkeypatch, tmp_path):
        """普通目录扫描应只返回受支持且非隐藏的文件。"""
        docs_dir = tmp_path / "docs"
        docs_dir.mkdir()
        (docs_dir / "a.md").write_text("a", encoding="utf-8")
        (docs_dir / "b.tmp").write_text("b", encoding="utf-8")
        (docs_dir / ".hidden.md").write_text("hidden", encoding="utf-8")

        settings = SimpleNamespace(
            target_dirs=(str(docs_dir),),
            supported_extensions=frozenset({".md"}),
            index_only_keywords=(),
        )
        monkeypatch.setattr(file_scanner, "get_settings", lambda: settings)
        monkeypatch.setattr(file_scanner, "require_target_dirs", lambda _settings: settings.target_dirs)

        result = file_scanner.scan_disk_files_for_index()

        assert list(result.keys()) == [str(docs_dir / "a.md")]
        assert list(result.values())[0][2] == "file"

    def test_scan_mweb_notes_respects_enable_flag(self, monkeypatch, tmp_path):
        """MWeb 未启用时不扫描目录。"""
        mweb_dir = tmp_path / "mweb"
        mweb_dir.mkdir()
        (mweb_dir / "note.md").write_text("note", encoding="utf-8")
        settings = SimpleNamespace(enable_mweb=False, mweb_dir=str(mweb_dir))
        monkeypatch.setattr(file_scanner, "get_settings", lambda: settings)

        assert file_scanner.scan_mweb_notes_for_index() == {}

    def test_scan_mweb_notes_returns_markdown_files(self, monkeypatch, tmp_path):
        """MWeb 扫描应只返回 Markdown 笔记。"""
        mweb_dir = tmp_path / "mweb"
        mweb_dir.mkdir()
        (mweb_dir / "note.md").write_text("note", encoding="utf-8")
        (mweb_dir / "asset.png").write_text("asset", encoding="utf-8")
        settings = SimpleNamespace(enable_mweb=True, mweb_dir=str(mweb_dir))
        monkeypatch.setattr(file_scanner, "get_settings", lambda: settings)

        result = file_scanner.scan_mweb_notes_for_index()

        assert list(result.keys()) == [str(mweb_dir / "note.md")]
        assert list(result.values())[0][2] == "mweb"

    def test_scan_disk_files_skips_dependency_and_build_dirs(self, monkeypatch, tmp_path):
        """依赖目录与构建产物目录必须整目录跳过，不进入索引盘点。"""
        docs_dir = tmp_path / "docs"
        (docs_dir / "keep").mkdir(parents=True)
        (docs_dir / "keep" / "a.md").write_text("a", encoding="utf-8")
        for blocked in ("node_modules", "dist", "build", "target", "vendor", "__pycache__"):
            blocked_dir = docs_dir / blocked / "pkg"
            blocked_dir.mkdir(parents=True)
            (blocked_dir / "noise.md").write_text("noise", encoding="utf-8")

        settings = SimpleNamespace(
            target_dirs=(str(docs_dir),),
            exclude_dirs=("node_modules", "dist", "build", "target", "vendor", "__pycache__"),
            supported_extensions=frozenset({".md"}),
            index_only_keywords=(),
        )
        monkeypatch.setattr(file_scanner, "get_settings", lambda: settings)
        monkeypatch.setattr(file_scanner, "require_target_dirs", lambda _settings: settings.target_dirs)

        result = file_scanner.scan_disk_files_for_index()

        assert list(result.keys()) == [str(docs_dir / "keep" / "a.md")]

    def test_scan_disk_files_respects_configured_exclude_dirs(self, monkeypatch, tmp_path):
        """排除名单由配置提供，可追加自定义目录名。"""
        docs_dir = tmp_path / "docs"
        (docs_dir / "custom").mkdir(parents=True)
        (docs_dir / "custom" / "noise.md").write_text("noise", encoding="utf-8")
        (docs_dir / "a.md").write_text("a", encoding="utf-8")

        settings = SimpleNamespace(
            target_dirs=(str(docs_dir),),
            exclude_dirs=("custom",),
            supported_extensions=frozenset({".md"}),
            index_only_keywords=(),
        )
        monkeypatch.setattr(file_scanner, "get_settings", lambda: settings)
        monkeypatch.setattr(file_scanner, "require_target_dirs", lambda _settings: settings.target_dirs)

        result = file_scanner.scan_disk_files_for_index()

        assert list(result.keys()) == [str(docs_dir / "a.md")]
