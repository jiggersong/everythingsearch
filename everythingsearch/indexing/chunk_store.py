"""ChunkStore：以 sparse_chunks 表为权威正文与文件级元数据来源。"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class ChunkRecord:
    """稀疏库中的 chunk 正文与文件级字段。

    Dense 索引只保留少量过滤字段（file_id/source_type/mtime/ctime/filepath），
    其余展示字段（filename/filetype/chunk_type/title_path）一律回表，避免在
    Chroma metadata 里按 chunk 重复存储。
    """

    chunk_id: str
    content: str
    title_path: tuple[str, ...]
    file_id: str
    filepath: str
    filename: str
    source_type: str
    filetype: str
    chunk_type: str
    mtime: float
    ctime: float


def fetch_chunks_by_ids(sparse_index_path: str, chunk_ids: list[str]) -> dict[str, ChunkRecord]:
    """按 chunk_id 批量读取正文、title_path 与文件级元数据。"""
    if not chunk_ids:
        return {}
    db_file = Path(sparse_index_path)
    if not db_file.is_file():
        return {}

    unique_ids = list(dict.fromkeys(chunk_ids))
    result: dict[str, ChunkRecord] = {}
    placeholders = ",".join("?" * len(unique_ids))
    sql = (
        f"SELECT chunk_id, content, title_path, file_id, filepath, filename, "
        f"source_type, filetype, chunk_type, mtime, ctime FROM sparse_chunks "
        f"WHERE chunk_id IN ({placeholders})"
    )
    with sqlite3.connect(str(db_file), timeout=30.0) as conn:
        rows = conn.execute(sql, unique_ids).fetchall()
    for row in rows:
        (
            chunk_id,
            content,
            title_path_json,
            file_id,
            filepath,
            filename,
            source_type,
            filetype,
            chunk_type,
            mtime,
            ctime,
        ) = row
        try:
            parsed = json.loads(title_path_json or "[]")
            title_path = tuple(parsed) if isinstance(parsed, list) else ()
        except (TypeError, ValueError):
            title_path = ()
        result[str(chunk_id)] = ChunkRecord(
            chunk_id=str(chunk_id),
            content=str(content or ""),
            title_path=title_path,
            file_id=str(file_id or ""),
            filepath=str(filepath or ""),
            filename=str(filename or ""),
            source_type=str(source_type or ""),
            filetype=str(filetype or ""),
            chunk_type=str(chunk_type or ""),
            mtime=float(mtime or 0.0),
            ctime=float(ctime or 0.0),
        )
    return result
