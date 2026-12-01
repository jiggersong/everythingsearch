#!/usr/bin/env python3
"""macdocs 导出端：把 sparse_index.db + MWeb 导出目录变成正文包 / manifest / assets。

契约：dev_docs/macdocs-v1.6/final/02-本机Agent规格-v1.6.pdf（§4.2–§4.6、§5）

用法：
    python scripts/export_macdocs.py --check           # 只统计，不落盘
    python scripts/export_macdocs.py --write <dir>     # 写一个包到指定目录
    python scripts/export_macdocs.py --check --json    # 机器可读

设计要点（都是踩过的坑，改之前先读规格 §10）：
  * 文档只取 source_type='file' 且 chunk_type='content'，否则笔记重复入库、正文串味；
  * 每个 content 块以 "[文件名]" 开头，必须先剥再 dedup_join，否则去重叠命中率≈0；
  * 标题还原用 heading 块的清单 + 行首定位，不用 title_path（同文件内恒定）；
  * sections 一律在占位符替换 / 截断之后算，否则越界会被云端整包拒收。
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import re
import sqlite3
import sys
import time
import urllib.parse
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from typing import Iterable

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:  # 允许 `python scripts/export_macdocs.py` 直接跑
    sys.path.insert(0, ROOT)

SCHEMA = "macdocs/1.4"

SPARSE_DB = os.path.join(ROOT, "data", "sparse_index.db")
MWEB_ROOT = os.path.join(ROOT, "data", "mweb_export", "MWeb")
CACHE_DIR = os.path.join(os.path.expanduser("~"), "Library", "Caches", "macdocs")

MIN_CHARS = 20
MAX_CHARS = 200_000
MAX_IMAGE_BYTES = 20 * 1024 * 1024
DEDUP_MIN_OVERLAP = 40
DEDUP_MAX_SCAN = 400

CODE_EXT = {".py", ".js", ".css", ".ts", ".java", ".go", ".sql", ".sh",
            ".json", ".yaml", ".yml"}
ASSET_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".tiff", ".bmp", ".svg",
             ".zip", ".rar", ".7z", ".mp4", ".key", ".ai", ".exe", ".psd"}
SKIP_PATH = ("/axure/", "/node_modules/", "/dist/", "/.git/", "/__pycache__/", "/.venv/")
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".tiff", ".bmp"}

IMG_RES = (re.compile(r'!\[[^\]]*\]\(([^)\s]+)'),
           re.compile(r'<img[^>]+src=["\']([^"\']+)'))
HEAD_RE = re.compile(r"^(#{1,3})\s+(.+)$", re.M)
SHEET_RE = re.compile(r"(?m)^Sheet: (.+)$")
CJK_RE = re.compile(r"[\u4e00-\u9fff]")
TAG_BLOCK_RE = re.compile(r"^tags:\s*\n((?:\s*-\s*.+\n?)+)", re.M)
TAG_INLINE_RE = re.compile(r"^tags:\s*\[(.*?)\]", re.M)
TAG_SINGLE_RE = re.compile(r"^tags:\s*([^\[\n].*)$", re.M)


# --------------------------------------------------------------------------- 基础工具
def seq_now() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def file_md5(path: str) -> str:
    h = hashlib.md5()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def strip_chunk_prefix(text: str, filename: str) -> str:
    """每个 content 块都以 "[文件名]" 开头，不去掉的话 dedup_join 完全失效。"""
    prefix = "[" + filename + "]"
    if text.startswith(prefix):
        return text[len(prefix):].lstrip("\n")
    return text


def dedup_join(parts: Iterable[str], min_overlap: int = DEDUP_MIN_OVERLAP,
               max_scan: int = DEDUP_MAX_SCAN) -> str:
    parts = list(parts)
    if not parts:
        return ""
    out = parts[0]
    for nxt in parts[1:]:
        k = 0
        hi = min(len(out), len(nxt), max_scan)
        for n in range(hi, min_overlap - 1, -1):
            if out[-n:] == nxt[:n]:
                k = n
                break
        out += nxt[k:]
    return out


def find_line_start(text: str, needle: str) -> int | None:
    """只在行首命中；find 会命中句中词，插进去会把正文写坏。"""
    pos = 0
    while True:
        i = text.find(needle, pos)
        if i < 0:
            return None
        if (i == 0 or text[i - 1] == "\n") and not text[i:].startswith("#"):
            return i
        pos = i + 1


def heading_ok(line: str) -> bool:
    line = line.strip()
    return (2 <= len(line) <= 60
            and len(CJK_RE.findall(line)) >= 2
            and not line.endswith(("_", "|")))


def sections_from(content: str) -> list[dict]:
    marks = list(HEAD_RE.finditer(content))
    if not marks:
        return [{"i": 0, "title": "正文", "start": 0, "end": len(content)}]
    secs = [{"i": j, "title": m.group(2).strip(), "start": m.start(),
             "end": marks[j + 1].start() if j + 1 < len(marks) else len(content)}
            for j, m in enumerate(marks)]
    if content[:marks[0].start()].strip():
        secs.insert(0, {"i": 0, "title": "开头", "start": 0, "end": marks[0].start()})
        for j, s in enumerate(secs):
            s["i"] = j
    return secs


def truncate(content: str) -> tuple[str, bool]:
    if len(content) <= MAX_CHARS:
        return content, False
    return content[:MAX_CHARS], True


# --------------------------------------------------------------------------- MWeb
def strip_frontmatter(text: str) -> tuple[str, list[str]]:
    if not text.startswith("---\n"):
        return text, []
    end = text.find("\n---\n", 3)
    if end < 0:
        return text, []
    fm = text[4:end]
    return text[end + 5:], parse_tags(fm)


def parse_tags(fm: str) -> list[str]:
    m = TAG_BLOCK_RE.search(fm)
    if m:
        return [x.strip().lstrip("- ").strip().strip('"\'')
                for x in m.group(1).splitlines() if x.strip()]
    m = TAG_INLINE_RE.search(fm)
    if m:
        return [x.strip().strip('"\'') for x in m.group(1).split(",") if x.strip()]
    m = TAG_SINGLE_RE.search(fm)
    if m:
        return [m.group(1).strip().strip('"\'')]
    return []


def resolve_image(md_dir: str, stem: str, ref: str) -> str | None:
    """MWeb 的真实约定是 <笔记名>_media/，不是 md 目录相对路径。"""
    media_dir = os.path.join(md_dir, stem + "_media")
    candidates = [
        os.path.normpath(os.path.join(md_dir, ref)),
        os.path.normpath(os.path.join(media_dir, os.path.basename(ref))),
    ]
    if ref.startswith("media/"):
        candidates.append(os.path.normpath(os.path.join(media_dir, ref[len("media/"):])))
    for cand in candidates:
        if os.path.isfile(cand):
            return cand
    return None


def replace_images(text: str, md_dir: str, stem: str, assets: dict,
                   md5_cache: dict, stats: Counter) -> tuple[str, list[dict]]:
    images: list[dict] = []
    index_of: dict[str, int] = {}

    def handle(m: re.Match) -> str:
        raw = m.group(1)
        if raw.startswith(("http://", "https://", "data:")):
            return m.group(0)
        ref = urllib.parse.unquote(raw)
        path = resolve_image(md_dir, stem, ref)
        if path is None:
            stats["missing"] += 1
            return "［图缺失：%s］" % os.path.basename(ref)
        ext = os.path.splitext(path)[1].lower()
        if ext not in IMAGE_EXT:
            return m.group(0)
        try:
            size = os.path.getsize(path)
        except OSError:
            stats["missing"] += 1
            return "［图缺失：%s］" % os.path.basename(path)
        if size > MAX_IMAGE_BYTES:
            stats["skipped_image"] += 1
            return "［图跳过：%s］" % os.path.basename(path)
        md5 = md5_cache.get(path)
        if md5 is None:
            md5 = file_md5(path)
            md5_cache[path] = md5
        name = os.path.basename(path)
        if md5 not in index_of:
            images.append({"md5": md5, "name": name})
            index_of[md5] = len(images)
            assets.setdefault(md5, (path, ext, size))
        return "［图 %d：%s］" % (index_of[md5], name)

    for rx in IMG_RES:
        text = rx.sub(handle, text)
    return text, images


def build_mweb_rows(mweb_root: str, assets: dict, md5_cache: dict,
                    stats: Counter) -> list[dict]:
    rows: list[dict] = []
    if not os.path.isdir(mweb_root):
        return rows
    for dirpath, dirnames, filenames in os.walk(mweb_root):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        for name in sorted(filenames):
            if not name.endswith(".md"):
                continue
            path = os.path.join(dirpath, name)
            try:
                with open(path, encoding="utf-8", errors="replace") as fh:
                    text = fh.read()
            except OSError:
                stats["dropped"] += 1
                continue
            text, tags = strip_frontmatter(text)
            text = text.lstrip("\n")
            stem = name[:-3]
            content, images = replace_images(text, dirpath, stem, assets, md5_cache, stats)
            content, truncated = truncate(content)
            if len(content) < MIN_CHARS:
                stats["short"] += 1
                continue
            st = os.stat(path)
            rel = os.path.relpath(path, mweb_root)
            row = {
                "doc_id": "mweb:" + rel,
                "kind": "mweb",
                "title": stem,
                "rel_path": rel,
                "path": os.path.abspath(path),
                "chars": len(content),
                "mtime": st.st_mtime,
                "ctime": st.st_ctime,
                "tags": tags,
                "sections": sections_from(content),
                "images": images,
                "content": content,
            }
            if truncated:
                row["truncated"] = True
            rows.append(row)
    return rows


# --------------------------------------------------------------------------- 文档
def load_sparse_rows(db_path: str) -> dict[str, dict]:
    """一次读全库；77k 行约 400MB 页面，实测 0.7 秒。"""
    if not os.path.isfile(db_path):
        raise FileNotFoundError("索引库不存在: %s" % db_path)
    conn = sqlite3.connect("file:%s?mode=ro" % urllib.parse.quote(db_path), uri=True)
    try:
        cur = conn.execute(
            "SELECT filepath, filename, filetype, chunk_type, content, "
            "metadata_json, mtime, ctime, source_type FROM sparse_chunks")
        files: dict[str, dict] = {}
        for fp, fn, ft, ctype, content, mj, mt, ct, stype in cur:
            info = files.get(fp)
            if info is None:
                info = files[fp] = {"filename": fn, "filetype": ft, "mtime": mt,
                                    "ctime": ct, "source_type": stype,
                                    "content": [], "headings": []}
            if ctype == "content":
                try:
                    idx = json.loads(mj).get("chunk_idx", 0)
                except (ValueError, AttributeError):
                    idx = 0
                info["content"].append((idx, content))
            elif ctype == "heading":
                info["headings"].append(content)
        return files
    finally:
        conn.close()


def insert_headings(body: str, heading_blobs: Iterable[str], filename: str,
                    filetype: str) -> str:
    """用 heading 块的标题清单在正文里做行首定位，命中才插 "## "。"""
    if filetype == ".xlsx":
        return body  # sheet 名已经由 Sheet: 行转成标题
    seen: set[str] = set()
    ordered: list[str] = []
    for blob in heading_blobs:
        for line in strip_chunk_prefix(blob, filename).split("\n"):
            line = line.strip()
            if not line or line in seen or not heading_ok(line):
                continue
            seen.add(line)
            ordered.append(line)
    out = body
    for line in ordered:
        pos = find_line_start(out, line)
        if pos is None:
            continue
        out = out[:pos] + "## " + out[pos:]
    return out


def build_doc_rows(files: dict[str, dict], stats: Counter) -> list[dict]:
    rows: list[dict] = []
    for fp, info in files.items():
        if info["source_type"] != "file":
            continue  # 笔记已由 mweb 分支处理，不能再进一遍
        fn, ft = info["filename"], info["filetype"]
        low = fp.lower()
        if ft in CODE_EXT:
            stats["code"] += 1
            continue
        if ft in ASSET_EXT:
            stats["asset"] += 1
            continue
        if any(bad in low for bad in SKIP_PATH):
            stats["path"] += 1
            continue
        parts = info["content"]
        if not parts:
            stats["nochunk"] += 1
            continue
        parts.sort(key=lambda x: x[0])
        body = dedup_join([strip_chunk_prefix(c, fn) for _, c in parts])
        if ft == ".xlsx":
            body = SHEET_RE.sub(r"## \1", body)
        body = insert_headings(body, info["headings"], fn, ft)
        body, truncated = truncate(body)
        if len(body) < MIN_CHARS:
            stats["short"] += 1
            continue
        row = {
            "doc_id": "file:" + os.path.abspath(fp),
            "kind": "doc",
            "title": fn,
            "path": os.path.abspath(fp),
            "chars": len(body),
            "mtime": info["mtime"],
            "ctime": info["ctime"],
            "tags": [],
            "sections": sections_from(body),
            "content": body,
        }
        if truncated:
            row["truncated"] = True
        rows.append(row)
    return rows


# --------------------------------------------------------------------------- 打包
@dataclass
class Package:
    seq: str
    rows: list[dict]
    content_hash: str
    counts: dict
    chars: dict
    sections: dict
    assets: dict                      # md5 -> (path, ext, bytes)
    assets_new: list                  # [(md5, path, ext)]
    missing: int
    skipped_image: int
    exported_at: str
    db_snapshot_at: str
    build_seconds: float
    extra: dict = field(default_factory=dict)

    @property
    def assets_bytes(self) -> int:
        return sum(v[2] for v in self.assets.values())

    def manifest(self) -> dict:
        return {
            "schema": SCHEMA,
            "exported_at": self.exported_at,
            "content_hash": self.content_hash,
            "counts": self.counts,
            "assets": {
                "new": len(self.assets_new),
                "total": len(self.assets),
                "bytes": self.assets_bytes,
                "missing": self.missing,
            },
            "chars": self.chars,
            "sections": self.sections,
            "db_snapshot_at": self.db_snapshot_at,
        }


def build_package(seq: str | None = None, already_uploaded: Iterable[str] = (),
                  mweb_root: str | None = None, db_path: str | None = None) -> Package:
    mweb_root = mweb_root or MWEB_ROOT
    db_path = db_path or SPARSE_DB
    t0 = time.time()
    seq = seq or seq_now()
    snapshot_at = now_iso()
    uploaded = set(already_uploaded)

    assets: dict[str, tuple[str, str, int]] = {}
    md5_cache: dict[str, str] = {}
    stats: Counter = Counter()

    mweb_rows = build_mweb_rows(mweb_root, assets, md5_cache, stats)
    doc_rows = build_doc_rows(load_sparse_rows(db_path), stats)
    rows = sorted(mweb_rows + doc_rows, key=lambda r: r["doc_id"])

    h = hashlib.sha256()
    for row in rows:
        h.update(row["doc_id"].encode())
        h.update(b"\x00")
        h.update(row["content"].encode())
        h.update(b"\x00")
        h.update(",".join(sorted(i["md5"] for i in row.get("images", []))).encode())
        h.update(b"\x00")
    content_hash = "sha256:" + h.hexdigest()

    counts = {
        "mweb": len(mweb_rows),
        "doc": len(doc_rows),
        "skipped_code": stats["code"],
        "skipped_asset": stats["asset"],
        "skipped_nochunk": stats["nochunk"],
        "skipped_short": stats["short"],
        "skipped_path": stats["path"],
        "dropped": stats["dropped"],
    }
    chars = {
        "mweb": sum(r["chars"] for r in mweb_rows),
        "doc": sum(r["chars"] for r in doc_rows),
    }
    sections = {
        "mweb": sum(len(r["sections"]) for r in mweb_rows),
        "doc": sum(len(r["sections"]) for r in doc_rows),
    }
    assets_new = [(md5, path, ext) for md5, (path, ext, _b) in sorted(assets.items())
                  if md5 not in uploaded]

    return Package(
        seq=seq, rows=rows, content_hash=content_hash, counts=counts, chars=chars,
        sections=sections, assets=assets, assets_new=assets_new,
        missing=stats["missing"], skipped_image=stats["skipped_image"],
        exported_at=snapshot_at, db_snapshot_at=snapshot_at,
        build_seconds=time.time() - t0,
    )


def package_files(pkg: Package) -> tuple[str, str, str]:
    base = "macdocs_%s" % pkg.seq
    return base + ".jsonl.gz", base + ".manifest.json", base + ".sha256"


def write_package(pkg: Package, out_dir: str) -> dict:
    """写 jsonl.gz / manifest / sha256，并把本次新增图片复制到 assets/。"""
    os.makedirs(out_dir, exist_ok=True)
    jsonl_name, manifest_name, sha_name = package_files(pkg)
    jsonl_path = os.path.join(out_dir, jsonl_name)
    manifest_path = os.path.join(out_dir, manifest_name)
    sha_path = os.path.join(out_dir, sha_name)

    payload = "\n".join(json.dumps(r, ensure_ascii=False) for r in pkg.rows).encode()
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", compresslevel=6, mtime=0) as gz:
        gz.write(payload)
    blob = buf.getvalue()
    with open(jsonl_path, "wb") as fh:
        fh.write(blob)
    digest = hashlib.sha256(blob).hexdigest()

    with open(manifest_path, "w", encoding="utf-8") as fh:
        json.dump(pkg.manifest(), fh, ensure_ascii=False, indent=1)
        fh.write("\n")
    with open(sha_path, "w", encoding="utf-8") as fh:
        fh.write("%s  %s\n" % (digest, jsonl_name))

    assets_dir = os.path.join(out_dir, "assets")
    if pkg.assets_new:
        os.makedirs(assets_dir, exist_ok=True)
        for md5, src, ext in pkg.assets_new:
            dst = os.path.join(assets_dir, md5 + ext)
            if not os.path.exists(dst):
                with open(src, "rb") as fh_in, open(dst, "wb") as fh_out:
                    while True:
                        block = fh_in.read(1 << 20)
                        if not block:
                            break
                        fh_out.write(block)

    return {"jsonl": jsonl_path, "manifest": manifest_path, "sha256": sha_path,
            "sha256_hex": digest, "bytes": len(blob), "raw_bytes": len(payload)}


def sweep_old_packages(out_dir: str, keep_seq: str | None = None) -> None:
    """只删自己生成的 macdocs_* 文件，保留 keep_seq 那一版，不动 assets/。"""
    if not os.path.isdir(out_dir):
        return
    keep_prefix = "macdocs_%s." % keep_seq if keep_seq else None
    for name in os.listdir(out_dir):
        if not name.startswith("macdocs_"):
            continue
        if keep_prefix and name.startswith(keep_prefix):
            continue
        path = os.path.join(out_dir, name)
        if not os.path.isfile(path):
            continue
        try:
            os.unlink(path)
        except OSError:
            pass


# --------------------------------------------------------------------------- CLI
def main(argv: list[str]) -> int:
    import argparse
    parser = argparse.ArgumentParser(description="macdocs 导出")
    parser.add_argument("--check", action="store_true", help="只统计，不落盘")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    parser.add_argument("--write", metavar="DIR", help="写包到目录")
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args(argv)

    pkg = build_package()
    manifest = pkg.manifest()

    if args.write:
        info = write_package(pkg, args.write)
        manifest = dict(manifest)
        manifest["_package"] = {
            "jsonl": info["jsonl"],
            "gzip_bytes": info["bytes"],
            "raw_bytes": info["raw_bytes"],
            "sha256": info["sha256_hex"],
        }

    if args.json:
        print(json.dumps(manifest, ensure_ascii=False, indent=2))
        return 0

    if not args.quiet:
        print("rows      : %d (mweb %d / doc %d)"
              % (len(pkg.rows), pkg.counts["mweb"], pkg.counts["doc"]))
        print("chars     : %d (mweb %d / doc %d)"
              % (sum(pkg.chars.values()), pkg.chars["mweb"], pkg.chars["doc"]))
        print("sections  : %d (mweb %d / doc %d)"
              % (sum(pkg.sections.values()), pkg.sections["mweb"], pkg.sections["doc"]))
        print("assets    : %d (bytes %d, missing %d, new %d)"
              % (len(pkg.assets), pkg.assets_bytes, pkg.missing, len(pkg.assets_new)))
        print("skipped   : code %d / asset %d / nochunk %d / short %d / path %d"
              % (pkg.counts["skipped_code"], pkg.counts["skipped_asset"],
                 pkg.counts["skipped_nochunk"], pkg.counts["skipped_short"],
                 pkg.counts["skipped_path"]))
        print("hash      : %s" % pkg.content_hash)
        print("build     : %.2fs" % pkg.build_seconds)
    if args.write:
        print("package   : %s (%d bytes)" % (manifest["_package"]["jsonl"],
                                             manifest["_package"]["gzip_bytes"]))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
