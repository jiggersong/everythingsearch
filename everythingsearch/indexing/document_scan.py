import hashlib
import json
import os
import re
import signal
import sqlite3
import time
import unicodedata
import zlib
import yaml
from concurrent.futures import ThreadPoolExecutor, as_completed
from multiprocessing import Process, Queue
from queue import Empty as QueueEmpty

try:
    from langchain_text_splitters import RecursiveCharacterTextSplitter
except ImportError:
    from langchain.text_splitter import RecursiveCharacterTextSplitter

from langchain_chroma import Chroma
from langchain_core.documents import Document

from everythingsearch.embedding_cache import CachedEmbeddings
from everythingsearch.indexing.chunk_conversion import compact_title_path_for_settings
from everythingsearch.indexing.path_utils import normalize_path, strip_lone_surrogates
from everythingsearch.indexing.progress_estimator import estimate_tokens_from_texts
from everythingsearch.indexing.scan_filters import excluded_dir_names, filter_walk_dirs
from everythingsearch.indexing.progress_reporter import IndexProgressReporter
from everythingsearch.infra.settings import get_settings

import warnings
warnings.filterwarnings("ignore", category=UserWarning)

import logging
logging.getLogger("pypdf").setLevel(logging.ERROR)
logger = logging.getLogger(__name__)

import pypdf
import docx
import openpyxl
from pptx import Presentation

FILE_READ_TIMEOUT = 10
MAX_FILE_SIZE_MB = 100
XLSX_SKIP_SIZE_MB = 10
MAX_PDF_PAGES = 50
MAX_DOCX_PARAGRAPHS = 500
MAX_DOCX_TABLES = 20
MAX_DOCX_TABLE_ROWS = 500
MAX_XLSX_ROWS = 2000
MAX_PPTX_SLIDES = 50

ZIP_MAGIC = b'PK\x03\x04'


def _worker_count() -> int:
    """返回并行文件处理的 Worker 数量，自适应 CPU 核数（至少 4，留 1 核给系统）。"""
    cpu = os.cpu_count() or 4
    return max(4, cpu - 1)

# DashScope text-embedding-v2 单行最大 2048 Token，混合文本可能 1 字>1 token，保守截断
# 此处已迁移至 Settings 统一管理，为向下兼容保留局部默认值
EMBED_MAX_CHARS = 600

_splitter: RecursiveCharacterTextSplitter | None = None


def _get_splitter() -> RecursiveCharacterTextSplitter:
    """按需构建文本切分器，避免导入期绑定旧配置快照。"""
    global _splitter
    if _splitter is None:
        settings = get_settings()
        _splitter = RecursiveCharacterTextSplitter(
            chunk_size=settings.chunk_size,
            chunk_overlap=settings.chunk_overlap,
        )
    return _splitter


def _truncate_for_embed(text: str) -> str:
    """确保文本长度不超过 Embedding API 限制，空串返回空格"""
    settings = get_settings()
    max_chars = settings.embed_max_chars
    if not text or not text.strip():
        return " "
    if len(text) > max_chars:
        return text[:max_chars]
    return text


def calculate_batch_size(docs_list: list[Document]) -> int:
    """根据文档平均长度选择向量化 batch size（用于全量重建索引）。"""
    if not docs_list:
        return 50
    total_chars = sum(len(d.page_content) for d in docs_list)
    avg_chars = total_chars / len(docs_list)
    if avg_chars > 400:
        return 25
    if avg_chars > 200:
        return 40
    return 55


def _strip_lone_surrogates(text: str) -> str:
    """文件读取出口剥离孤立代理项（见 path_utils.strip_lone_surrogates）。"""
    return strip_lone_surrogates(text)


#: 缓存结构版本；改缓存字段/语义时 +1。
_SCAN_CACHE_SCHEMA_VERSION = "4"


def _scan_cache_version() -> str:
    """返回与"切块/解析配置"绑定的缓存版本。

    缓存按 filepath + mtime 命中，但 mtime 不能反映 CHUNK_SIZE / MAX_CONTENT_LENGTH
    等配置变化。把配置指纹写进缓存，避免改了切块参数后全量重建仍复用旧 chunk。
    """
    settings = get_settings()
    raw = "|".join(
        [
            _SCAN_CACHE_SCHEMA_VERSION,
            str(settings.chunk_size),
            str(settings.chunk_overlap),
            str(settings.max_content_length),
            str(settings.title_path_max_depth),
            str(settings.title_path_max_item_chars),
            str(settings.title_path_max_chars),
            str(settings.skip_aux_chunks_for_short_files),
        ]
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _init_scan_cache(conn: sqlite3.Connection):
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS scan_cache (
            filepath TEXT PRIMARY KEY,
            mtime REAL,
            size INTEGER,
            source_type TEXT,
            chunks_json BLOB,
            cache_version TEXT NOT NULL DEFAULT ''
        )
    """)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(scan_cache)")}
    if "cache_version" not in columns:
        conn.execute(
            "ALTER TABLE scan_cache ADD COLUMN cache_version TEXT NOT NULL DEFAULT ''"
        )
    if "size" not in columns:
        conn.execute("ALTER TABLE scan_cache ADD COLUMN size INTEGER")
    conn.commit()


def _load_cached_docs(
    conn: sqlite3.Connection,
    filepath: str,
    mtime: float,
    size: int | None = None,
) -> list[Document] | None:
    """若缓存存在、版本 + mtime + size 都匹配，返回缓存 Document，否则 None。"""
    row = conn.execute(
        "SELECT cache_version, mtime, size, chunks_json FROM scan_cache WHERE filepath = ?",
        (filepath,),
    ).fetchone()
    if row is None:
        return None
    cached_version, cached_mtime, cached_size, chunks_json = row
    if cached_version != _scan_cache_version():
        return None
    # mtime 是浮点，文件系统/SQLite 读写可能带来极小误差
    if cached_mtime is None or abs(float(cached_mtime) - float(mtime)) > 0.01:
        return None
    # 同 mtime 不同 size（rsync -t / 备份恢复）也视为变更
    if size is not None and cached_size is not None and int(cached_size) != int(size):
        return None
    try:
        if isinstance(chunks_json, (bytes, bytearray)):
            try:
                payload = zlib.decompress(chunks_json).decode("utf-8")
            except zlib.error:
                payload = bytes(chunks_json).decode("utf-8")
        else:
            payload = chunks_json
        chunks = json.loads(payload)
        return [Document(page_content=c["page_content"], metadata=c["metadata"]) for c in chunks]
    except (json.JSONDecodeError, KeyError, UnicodeDecodeError):
        return None


def _save_cached_docs(conn: sqlite3.Connection, filepath: str, mtime: float, source_type: str, docs: list[Document], *, size: int | None = None, auto_commit: bool = True):
    # 只缓存索引真正会用的 title_path 深度（PDF 的 headings 列表可能有数千条，
    # 索引侧本来就会 compact 到 3 条；缓存完整列表曾把 scan_cache 撑到 400 MB）。
    chunks = []
    for doc in docs:
        metadata = dict(doc.metadata)
        title_path = metadata.get("title_path")
        if isinstance(title_path, (list, tuple)):
            metadata["title_path"] = list(
                compact_title_path_for_settings(tuple(title_path))
            )
        chunks.append({"page_content": doc.page_content, "metadata": metadata})
    payload = json.dumps(chunks, ensure_ascii=False).encode("utf-8")
    conn.execute(
        "INSERT OR REPLACE INTO scan_cache "
        "(filepath, mtime, size, source_type, chunks_json, cache_version) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (
            filepath,
            mtime,
            size,
            source_type,
            zlib.compress(payload, 6),
            _scan_cache_version(),
        ),
    )
    if auto_commit:
        conn.commit()


def _prune_scan_cache(conn: sqlite3.Connection, valid_filepaths: set[str]):
    """删除已不存在于磁盘的文件的缓存条目（批量 DELETE 提升性能）"""
    cursor = conn.execute("SELECT filepath FROM scan_cache")
    to_delete = [row[0] for row in cursor.fetchall() if row[0] not in valid_filepaths]
    if not to_delete:
        return
    batch_size = 500  # SQLite IN 子句限制
    for i in range(0, len(to_delete), batch_size):
        batch = to_delete[i : i + batch_size]
        placeholders = ",".join("?" * len(batch))
        conn.execute(f"DELETE FROM scan_cache WHERE filepath IN ({placeholders})", batch)
    conn.commit()


def build_documents_for_path_cached(
    filepath: str, mtime: float, source_type: str, conn: sqlite3.Connection | None
) -> list[Document]:
    """为单个文件构建 Document，优先使用扫描缓存。供全量/增量索引共用。"""
    try:
        size = os.path.getsize(filepath)
    except OSError:
        size = None
    if conn:
        cached = _load_cached_docs(conn, filepath, mtime, size)
        if cached is not None:
            return cached
    if source_type == "file":
        filename = os.path.basename(filepath)
        _, ext = os.path.splitext(filename)
        ext = ext.lower()
        docs = build_documents_for_file(filepath, filename, ext, source_type="file")
    else:
        try:
            with open(filepath, "r", encoding="utf-8", errors="ignore") as f:
                content = f.read()
        except OSError:
            return []
        docs = build_documents_for_mweb(filepath, content)
    if conn and docs:
        _save_cached_docs(conn, filepath, mtime, source_type, docs, size=size)
    return docs


def _read_file_worker(
    filepath: str,
    ext: str,
    text_extensions: frozenset[str],
    media_extensions: frozenset[str],
    q: Queue,
):
    """在子进程中执行文件读取，返回 (content, headings)，可被父进程强制终止。"""
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    warnings.filterwarnings("ignore", category=UserWarning)
    logging.getLogger("pypdf").setLevel(logging.ERROR)
    text = ""
    headings = []
    try:
        if ext in text_extensions:
            with open(filepath, 'r', encoding='utf-8', errors='ignore') as f:
                text = f.read()

        elif ext == '.pdf':
            reader = pypdf.PdfReader(filepath)
            total_pages = len(reader.pages)
            pages_to_read = min(total_pages, MAX_PDF_PAGES)
            for i in range(pages_to_read):
                extracted = reader.pages[i].extract_text()
                if extracted:
                    text += extracted + "\n"
                    for line in extracted.split("\n"):
                        line = line.strip()
                        if line and len(line) < 80 and not line.endswith(("。", "，", "；", ".", ",", ";")):
                            headings.append(line)
            if total_pages > MAX_PDF_PAGES:
                text += f"\n[本文档共 {total_pages} 页，仅索引前 {MAX_PDF_PAGES} 页]\n"

        elif ext == '.docx':
            try:
                doc = docx.Document(filepath)
            except KeyError as e:
                logger.warning(
                    "docx 结构损坏，跳过结构化提取: %s: %s",
                    os.path.basename(filepath),
                    e,
                )
                q.put(("", []))
                return
            para_count = 0
            for para in doc.paragraphs:
                if para_count >= MAX_DOCX_PARAGRAPHS:
                    break
                if para.text.strip():
                    text += para.text + "\n"
                    para_count += 1
                    style_name = para.style.name if para.style else ""
                    if style_name.startswith("Heading") or style_name.startswith("标题"):
                        headings.append(para.text.strip())
            if len(doc.paragraphs) > MAX_DOCX_PARAGRAPHS:
                text += f"\n[本文档共 {len(doc.paragraphs)} 段，仅索引前 {MAX_DOCX_PARAGRAPHS} 段]\n"
            try:
                table_count = 0
                for table in doc.tables:
                    if table_count >= MAX_DOCX_TABLES:
                        break
                    row_count = 0
                    for row in table.rows:
                        if row_count >= MAX_DOCX_TABLE_ROWS:
                            break
                        cells = set()
                        row_parts = []
                        for cell in row.cells:
                            ct = cell.text.strip()
                            if ct and ct not in cells:
                                cells.add(ct)
                                row_parts.append(ct)
                        if row_parts:
                            text += " | ".join(row_parts) + "\n"
                        row_count += 1
                    table_count += 1
            except KeyError:
                pass

        elif ext == '.xlsx':
            wb = openpyxl.load_workbook(filepath, read_only=True, data_only=True)
            sheet_count = len(wb.worksheets)
            total_rows = 0
            for sheet in wb.worksheets:
                headings.append(sheet.title)
                text += f"Sheet: {sheet.title}\n"
                for row in sheet.iter_rows(values_only=True):
                    if total_rows >= MAX_XLSX_ROWS:
                        break
                    row_text = " ".join(str(cell) for cell in row if cell is not None)
                    if row_text.strip():
                        text += row_text + "\n"
                        total_rows += 1
                if total_rows >= MAX_XLSX_ROWS:
                    text += f"\n[表格共 {sheet_count} 个工作表，仅索引前 {MAX_XLSX_ROWS} 行]\n"
                    break
            wb.close()

        elif ext == '.pptx':
            prs = Presentation(filepath)
            total_slides = len(prs.slides)
            slides_to_read = min(total_slides, MAX_PPTX_SLIDES)
            for i in range(slides_to_read):
                slide = prs.slides[i]
                if slide.shapes.title and slide.shapes.title.text.strip():
                    headings.append(slide.shapes.title.text.strip())
                for shape in slide.shapes:
                    if hasattr(shape, "text") and shape.text.strip():
                        text += shape.text + "\n"
            if total_slides > MAX_PPTX_SLIDES:
                text += f"\n[本演示文稿共 {total_slides} 页，仅索引前 {MAX_PPTX_SLIDES} 页]\n"

        elif ext in media_extensions:
            pass

    except Exception as e:
        err_type = type(e).__name__
        logger.warning(
            "文件读取异常: %s: [%s] %s",
            os.path.basename(filepath),
            err_type,
            e,
        )

    cleaned_text = _strip_lone_surrogates(text.strip())
    cleaned_headings = [_strip_lone_surrogates(h) for h in headings]
    q.put((cleaned_text, cleaned_headings))


def _read_text_direct(filepath: str) -> str:
    """直接读取文本文件（不会挂起，无需子进程）"""
    with open(filepath, 'r', encoding='utf-8', errors='ignore') as f:
        return _strip_lone_surrogates(f.read())


def _read_via_subprocess(filepath: str, ext: str) -> tuple[str, list[str]]:
    """通过子进程读取办公文档，防止 C 扩展死锁。返回 (content, headings)。

    关键：先调用 q.get() 再 p.join()。若先 join 再 get，当子进程产出的文本
    超过 OS 管道缓冲（macOS 默认 ~16KB），子进程会阻塞在 q.put() 等待父进程
    读取，父进程阻塞在 p.join() 等待子进程退出 → 死锁直到超时。
    """
    settings = get_settings()
    q = Queue()
    p = Process(
        target=_read_file_worker,
        args=(filepath, ext, settings.text_extensions, settings.media_extensions, q),
    )
    p.start()

    try:
        content, headings = q.get(timeout=FILE_READ_TIMEOUT)
    except KeyboardInterrupt:
        p.terminate()
        p.join(timeout=5)
        if p.is_alive():
            p.kill()
            p.join()
        raise
    except QueueEmpty:
        p.terminate()
        p.join(timeout=5)
        if p.is_alive():
            p.kill()
            p.join()
        filename = normalize_path(os.path.basename(filepath))
        logger.warning("文件读取超时 (%ss): %s", FILE_READ_TIMEOUT, filename)
        return "", []
    else:
        p.join(timeout=5)
        if p.is_alive():
            p.terminate()
            p.join(timeout=5)
            if p.is_alive():
                p.kill()
                p.join()
        return content, headings


def _extract_md_headings(content: str) -> list[str]:
    """从 Markdown 内容中提取标题行"""
    return re.findall(r'^#{1,6}\s+(.+)$', content, re.MULTILINE)


def _title_path_for_chunk_metadata(raw: list[str], display_name: str) -> list[str]:
    """将章节路径转为可写入 Chroma 的 ``title_path`` 列表。

    ChromaDB 在 upsert 时要求列表型 metadata 不得为空；PDF/纯文本等无目录信息时，
    使用 ``display_name``（通常为文件名去扩展名或笔记标题）作为单元素回退。

    Args:
        raw: 从文档解析出的标题路径（可能为空）。
        display_name: 无标题时的展示名回退。

    Returns:
        非空的标题路径列表。
    """
    cleaned: list[str] = []
    for s in raw:
        if isinstance(s, str) and s.strip():
            cleaned.append(s.strip())
    if cleaned:
        return cleaned
    fb = (display_name or "").strip()
    return [fb] if fb else ["_"]


def _split_markdown_structurally(content: str, max_content_length: int) -> list[tuple[str, list[str]]]:
    """
    按 Markdown 标题结构对内容进行切块，保留结构化上下文 (BUG-007)。
    返回列表，每个元素为 (chunk_text, title_path)。
    """
    if not content.strip():
        return []
        
    if len(content) > max_content_length:
        content = content[:max_content_length]
        
    try:
        from langchain_text_splitters import MarkdownHeaderTextSplitter
    except ImportError:
        from langchain.text_splitter import MarkdownHeaderTextSplitter
        
    headers_to_split_on = [
        ("#", "H1"),
        ("##", "H2"),
        ("###", "H3"),
        ("####", "H4"),
        ("#####", "H5"),
        ("######", "H6"),
    ]
    
    md_splitter = MarkdownHeaderTextSplitter(headers_to_split_on=headers_to_split_on)
    try:
        header_splits = md_splitter.split_text(content)
    except Exception as e:
        logger.warning("MarkdownHeaderTextSplitter 解析失败: %s, 降级使用普通切块", e)
        return [(c, []) for c in _get_splitter().split_text(content)]
        
    results = []
    text_splitter = _get_splitter()
    
    for doc in header_splits:
        title_path = []
        for i in range(1, 7):
            key = f"H{i}"
            if key in doc.metadata:
                title_path.append(doc.metadata[key])
                
        sub_chunks = text_splitter.split_text(doc.page_content)
        for sub_chunk in sub_chunks:
            if sub_chunk.strip():
                results.append((sub_chunk, title_path))
                
    return results


def _is_valid_zip(filepath: str) -> bool:
    """Check if file starts with ZIP magic bytes (PK\\x03\\x04)."""
    try:
        with open(filepath, 'rb') as f:
            return f.read(4) == ZIP_MAGIC
    except OSError:
        return False


def load_file_content(filepath: str, ext: str) -> tuple[str, list[str]]:
    """读取文件内容 + 标题。返回 (content, headings)"""
    settings = get_settings()
    try:
        size_bytes = os.path.getsize(filepath)
        size_mb = size_bytes / (1024 * 1024)
        if size_mb > MAX_FILE_SIZE_MB:
            logger.warning("跳过超大文件 (%.0fMB): %s", size_mb, os.path.basename(filepath))
            return "", []
    except OSError:
        return "", []

    if ext in settings.text_extensions:
        try:
            content = _read_text_direct(filepath)
            if ext == '.md':
                # Bug-007: 提取带层级的 heading 用于 title_path
                headings = _extract_md_headings(content)
            else:
                headings = []
            return content, headings
        except Exception:
            return "", []

    if ext in settings.media_extensions:
        return "", []

    if ext in settings.office_extensions:
        if ext == '.xlsx' and size_mb > XLSX_SKIP_SIZE_MB:
            logger.warning(
                "xlsx 文件过大 (%.0fMB)，仅索引文件名: %s",
                size_mb,
                os.path.basename(filepath),
            )
            return "", []

        if ext in ('.xlsx', '.docx', '.pptx') and not _is_valid_zip(filepath):
            logger.warning(
                "非标准格式(加密/损坏)，仅索引文件名: %s",
                os.path.basename(filepath),
            )
            return "", []

        return _read_via_subprocess(filepath, ext)

    return "", []


def build_documents_for_file(filepath: str, filename: str, ext: str, source_type: str = "file") -> list[Document]:
    settings = get_settings()
    filepath_norm = normalize_path(filepath)
    filename_norm = normalize_path(filename)
    try:
        st = os.stat(filepath)
        mtime = st.st_mtime
        ctime = getattr(st, "st_birthtime", st.st_ctime)
    except OSError:
        mtime = 0
        ctime = 0
    base_meta = {
        "source": filepath_norm,
        "filename": filename_norm,
        "type": ext,
        "source_type": source_type,
        "mtime": mtime,
        "ctime": ctime,
    }

    documents = []

    # 支持多目录：找到文件所属的 target_dir 并计算相对路径（优先匹配最长前缀）
    path_parts = filepath_norm
    for d in sorted(settings.target_dirs, key=len, reverse=True):
        if filepath_norm.startswith(d + "/") or filepath_norm == d:
            path_parts = filepath_norm[len(d) :].lstrip("/")
            break
    name_doc_text = _truncate_for_embed(f"文件名: {filename_norm}\n路径: {path_parts}")
    documents.append(Document(page_content=name_doc_text, metadata={**base_meta, "chunk_type": "filename"}))

    content, headings = load_file_content(filepath, ext)

    if headings:
        # 提取唯一的标题列表，并放入 title_path 元数据中
        unique_headings = list(dict.fromkeys(headings))
        headings_text = "\n".join(unique_headings)
        heading_content = _truncate_for_embed(f"[{filename_norm}]\n{headings_text}")
        documents.append(Document(
            page_content=heading_content,
            metadata={
                **base_meta,
                "chunk_type": "heading",
                "title_path": _title_path_for_chunk_metadata(
                    unique_headings,
                    os.path.splitext(filename_norm)[0].strip() or filename_norm,
                ),
            },
        ))

    if not content:
        return documents

    if ext == ".md":
        md_title_fallback = os.path.splitext(filename_norm)[0].strip() or filename_norm
        structured_chunks = _split_markdown_structurally(content, settings.max_content_length)
        for idx, (chunk_text, title_path) in enumerate(structured_chunks):
            formatted_text = _truncate_for_embed(f"[{filename_norm}]\n{chunk_text}")
            documents.append(Document(
                page_content=formatted_text,
                metadata={
                    **base_meta, 
                    "chunk_type": "content", 
                    "chunk_idx": idx,
                    "title_path": _title_path_for_chunk_metadata(list(title_path), md_title_fallback),
                },
            ))
    else:
        if len(content) > settings.max_content_length:
            content = content[:settings.max_content_length]

        chunks = _get_splitter().split_text(content)
        plain_title_fallback = os.path.splitext(filename_norm)[0].strip() or filename_norm

        for idx, chunk in enumerate(chunks):
            chunk_text = _truncate_for_embed(f"[{filename_norm}]\n{chunk}")
            documents.append(Document(
                page_content=chunk_text,
                metadata={
                    **base_meta, 
                    "chunk_type": "content", 
                    "chunk_idx": idx,
                    "title_path": _title_path_for_chunk_metadata(
                        list(dict.fromkeys(headings)), plain_title_fallback
                    ),
                },
            ))

    if settings.skip_aux_chunks_for_short_files:
        content_docs = [doc for doc in documents if doc.metadata.get("chunk_type") == "content"]
        if len(content_docs) <= 2:
            documents = content_docs

    return documents


def scan_files(progress_reporter: IndexProgressReporter | None = None):
    """扫描 TARGET_DIR 中的普通文件并解析为 Document 列表。

    未缓存的办公文档（PDF/docx/xlsx/pptx）通过线程池并行处理，
    避免单个文件读取超时阻塞整体进度。

    Args:
        progress_reporter: 可选的进度上报器，传入后每解析一个文件会记录扫描进度。
            扫描阶段调用 ``add_scanned_file`` 而非 ``add_processed_file``，
            避免进度百分比在索引写入前就跳到 100%。

    Returns:
        tuple[list[Document], float]: (文档列表, 耗时秒数)。
    """
    settings = get_settings()
    documents = []
    target_dirs = require_target_dirs(settings)
    logger.info("开始扫描目录: %s", target_dirs)

    if settings.index_only_keywords:
        logger.info("过滤关键词: %s", settings.index_only_keywords)

    cache_path = settings.scan_cache_path
    conn = None
    if cache_path:
        conn = sqlite3.connect(cache_path, timeout=30)
        _init_scan_cache(conn)

    start = time.time()
    file_count = 0
    scanned = 0
    cache_hits = 0

    # Phase 1: 遍历目录，收集有效文件，命中缓存则直接追加
    candidates = []  # (filepath, filename, ext, mtime)

    blocked_dirs = excluded_dir_names(settings)
    for target_dir in target_dirs:
        if not os.path.isdir(target_dir):
            logger.warning("跳过不存在的目录: %s", target_dir)
            continue
        for root, dirs, files in os.walk(target_dir):
            dirs[:] = filter_walk_dirs(dirs, excluded=blocked_dirs)

            for file in files:
                if file.startswith('.'):
                    continue
                scanned += 1

                raw_path = os.path.join(root, file)
                filepath = normalize_path(raw_path)

                if settings.index_only_keywords:
                    if not any(kw in filepath for kw in settings.index_only_keywords):
                        continue

                _, ext = os.path.splitext(file)
                ext = ext.lower()
                if ext not in settings.supported_extensions:
                    continue

                if ext in (settings.text_extensions | settings.office_extensions):
                    try:
                        if os.path.getsize(filepath) > MAX_FILE_SIZE_MB * 1024 * 1024:
                            continue
                    except OSError:
                        continue

                try:
                    stat = os.stat(filepath)
                    mtime = stat.st_mtime
                    size = stat.st_size
                except OSError:
                    mtime = 0
                    size = None

                if conn:
                    cached = _load_cached_docs(conn, filepath, mtime, size)
                    if cached is not None:
                        documents.extend(cached)
                        file_count += 1
                        cache_hits += 1
                        if progress_reporter:
                            progress_reporter.add_scanned_file(
                                len(cached),
                                estimate_tokens_from_texts([doc.page_content for doc in cached]),
                            )
                        if file_count % 50 == 0:
                            logger.info(
                                "扫描进度: 已捕获 %s 个文件 (扫描 %s, 缓存命中 %s)",
                                file_count,
                                scanned,
                                cache_hits,
                            )
                        continue

                candidates.append((filepath, file, ext, mtime, size))

    # Phase 2: 并行处理未缓存文件，办公文档各自在独立子进程中读取
    if candidates:
        max_workers = min(_worker_count(), len(candidates))
        executor = ThreadPoolExecutor(max_workers=max_workers)
        kb_interrupt = False
        try:
            future_to_info = {}
            for filepath, filename, ext, mtime, size in candidates:
                future = executor.submit(build_documents_for_file, filepath, filename, ext)
                future_to_info[future] = (filepath, filename, ext, mtime, size)

            for future in as_completed(future_to_info):
                filepath, filename, ext, mtime, size = future_to_info[future]
                try:
                    file_docs = future.result()
                except Exception:
                    file_docs = []

                documents.extend(file_docs)
                file_count += 1

                if conn and file_docs:
                    _save_cached_docs(conn, filepath, mtime, "file", file_docs, size=size, auto_commit=False)

                if progress_reporter:
                    progress_reporter.add_scanned_file(
                        len(file_docs),
                        estimate_tokens_from_texts([doc.page_content for doc in file_docs]),
                    )

                if file_count % 50 == 0:
                    if conn:
                        conn.commit()
                    logger.info("扫描进度: 已捕获 %s 个文件 (扫描 %s)", file_count, scanned)
        except KeyboardInterrupt:
            logger.info("用户中断扫描，正在清理...")
            kb_interrupt = True
        finally:
            executor.shutdown(wait=False, cancel_futures=True)

        if kb_interrupt:
            if conn:
                conn.commit()
                conn.close()
            raise KeyboardInterrupt

    if conn:
        conn.commit()
        conn.close()

    duration = time.time() - start
    hit_info = f", 缓存命中 {cache_hits}" if cache_hits else ""
    logger.info(
        "扫描完成: %s 个文件 -> %s 个文档片段 (扫描 %s 个%s)",
        file_count,
        len(documents),
        scanned,
        hit_info,
    )
    return documents, duration


def _parse_front_matter(content: str) -> tuple[dict, str]:
    """Parse YAML front matter from markdown content. Returns (metadata, body)."""
    if not content.startswith("---"):
        return {}, content
    end = content.find("\n---", 3)
    if end == -1:
        return {}, content
    try:
        meta = yaml.safe_load(content[3:end]) or {}
    except yaml.YAMLError:
        meta = {}
    body = content[end + 4:].strip()
    return meta, body


def build_documents_for_mweb(filepath: str, content: str) -> list[Document]:
    """Build document chunks for a single MWeb exported markdown note."""
    settings = get_settings()
    filepath_norm = normalize_path(filepath)
    meta, body = _parse_front_matter(content)

    title = meta.get("title", "")
    if not title:
        m = re.search(r'^#\s+(.+)$', body, re.MULTILINE)
        title = m.group(1).strip() if m else os.path.splitext(os.path.basename(filepath))[0]

    categories = meta.get("categories", [])
    category_str = categories[0] if categories else ""
    mweb_uuid = str(meta.get("mweb_uuid", ""))
    try:
        st = os.stat(filepath)
        mtime = st.st_mtime
        ctime = getattr(st, "st_birthtime", st.st_ctime)
    except OSError:
        mtime = 0
        ctime = 0

    base_meta = {
        "source": filepath_norm,
        "filename": title,
        "type": ".md",
        "source_type": "mweb",
        "mweb_uuid": mweb_uuid,
        "categories": category_str,
        "mtime": mtime,
        "ctime": ctime,
    }

    documents = []

    name_doc = _truncate_for_embed(f"笔记: {title}\n分类: {category_str}")
    documents.append(Document(page_content=name_doc, metadata={**base_meta, "chunk_type": "filename"}))

    headings = _extract_md_headings(body)
    unique_headings = list(dict.fromkeys(headings)) if headings else []
    
    if headings:
        heading_text = _truncate_for_embed(f"[{title}]\n" + "\n".join(unique_headings))
        documents.append(Document(
            page_content=heading_text, 
            metadata={
                **base_meta,
                "chunk_type": "heading",
                "title_path": _title_path_for_chunk_metadata(
                    unique_headings,
                    (title or "").strip() or os.path.splitext(os.path.basename(filepath_norm))[0],
                ),
            }
        ))

    if not body:
        return documents

    structured_chunks = _split_markdown_structurally(body, settings.max_content_length)
    mweb_title_fallback = (title or "").strip() or os.path.splitext(os.path.basename(filepath_norm))[0]
    for idx, (chunk_text, title_path) in enumerate(structured_chunks):
        formatted_text = _truncate_for_embed(f"[{title}]\n{chunk_text}")
        documents.append(Document(
            page_content=formatted_text,
            metadata={
                **base_meta, 
                "chunk_type": "content", 
                "chunk_idx": idx,
                "title_path": _title_path_for_chunk_metadata(list(title_path), mweb_title_fallback),
            },
        ))

    if settings.skip_aux_chunks_for_short_files:
        content_docs = [doc for doc in documents if doc.metadata.get("chunk_type") == "content"]
        if len(content_docs) <= 2:
            documents = content_docs

    return documents


def _build_mweb_docs(filepath: str) -> list[Document]:
    """读取 MWeb 笔记文件并构建 Document 列表（供并行调用）。"""
    try:
        with open(filepath, 'r', encoding='utf-8', errors='ignore') as f:
            content = f.read()
    except OSError:
        return []
    return build_documents_for_mweb(filepath, content)


def scan_mweb_notes(progress_reporter: IndexProgressReporter | None = None):
    """扫描 MWeb 导出的 Markdown 笔记并解析为 Document 列表。

    未缓存的笔记通过线程池并行处理。

    Args:
        progress_reporter: 可选的进度上报器，传入后每解析一篇笔记会记录扫描进度。
            扫描阶段调用 ``add_scanned_file`` 而非 ``add_processed_file``。

    Returns:
        tuple[list[Document], float]: (文档列表, 耗时秒数)。
    """
    settings = get_settings()
    if not settings.enable_mweb:
        logger.info("已关闭 MWeb 数据源（ENABLE_MWEB=False），跳过 MWeb 扫描。")
        return [], 0.0
    mweb_dir = settings.mweb_dir
    if not mweb_dir or not os.path.isdir(mweb_dir):
        logger.warning("MWeb 目录不存在: %s", mweb_dir)
        return [], 0.0

    cache_path = settings.scan_cache_path
    conn = None
    if cache_path:
        conn = sqlite3.connect(cache_path, timeout=30)
        _init_scan_cache(conn)

    documents = []
    logger.info("开始扫描 MWeb 笔记: %s", mweb_dir)
    start = time.time()
    note_count = 0
    cache_hits = 0

    # Phase 1: 遍历目录，命中缓存则直接追加
    candidates = []  # (filepath, mtime)

    blocked_dirs = excluded_dir_names(settings)
    for root, dirs, files in os.walk(mweb_dir):
        dirs[:] = filter_walk_dirs(dirs, excluded=blocked_dirs)
        for file in files:
            if not file.endswith('.md') or file.startswith('.'):
                continue
            filepath = normalize_path(os.path.join(root, file))
            try:
                stat = os.stat(filepath)
                mtime = stat.st_mtime
                size = stat.st_size
            except OSError:
                mtime = 0
                size = None

            if conn:
                cached = _load_cached_docs(conn, filepath, mtime, size)
                if cached is not None:
                    documents.extend(cached)
                    note_count += 1
                    cache_hits += 1
                    if progress_reporter:
                        progress_reporter.add_scanned_file(
                            len(cached),
                            estimate_tokens_from_texts([doc.page_content for doc in cached]),
                        )
                    if note_count % 50 == 0:
                        logger.info(
                            "MWeb 扫描进度: 已捕获 %s 篇笔记 (缓存命中 %s)",
                            note_count,
                            cache_hits,
                        )
                    continue

            candidates.append((filepath, mtime, size))

    # Phase 2: 并行处理未缓存笔记
    if candidates:
        max_workers = min(_worker_count(), len(candidates))
        executor = ThreadPoolExecutor(max_workers=max_workers)
        kb_interrupt = False
        try:
            future_to_info = {}
            for filepath, mtime, size in candidates:
                future = executor.submit(_build_mweb_docs, filepath)
                future_to_info[future] = (filepath, mtime, size)

            for future in as_completed(future_to_info):
                filepath, mtime, size = future_to_info[future]
                try:
                    note_docs = future.result()
                except Exception:
                    note_docs = []

                documents.extend(note_docs)
                note_count += 1

                if conn and note_docs:
                    _save_cached_docs(conn, filepath, mtime, "mweb", note_docs, size=size, auto_commit=False)

                if progress_reporter:
                    progress_reporter.add_scanned_file(
                        len(note_docs),
                        estimate_tokens_from_texts([doc.page_content for doc in note_docs]),
                    )

                if note_count % 50 == 0:
                    if conn:
                        conn.commit()
                    logger.info("MWeb 扫描进度: 已捕获 %s 篇笔记", note_count)
        except KeyboardInterrupt:
            logger.info("用户中断 MWeb 扫描，正在清理...")
            kb_interrupt = True
        finally:
            executor.shutdown(wait=False, cancel_futures=True)

        if kb_interrupt:
            if conn:
                conn.commit()
                conn.close()
            raise KeyboardInterrupt

    if conn:
        conn.commit()
        conn.close()

    duration = time.time() - start
    hit_info = f", 缓存命中 {cache_hits}" if cache_hits else ""
    logger.info(
        "MWeb 扫描完成: %s 篇笔记 -> %s 个文档片段%s",
        note_count,
        len(documents),
        hit_info,
    )
    return documents, duration


