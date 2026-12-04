"""稠密检索模块。"""

from __future__ import annotations

import json
import logging
from typing import Protocol

import chromadb
from langchain_chroma import Chroma

from everythingsearch.indexing.chunk_store import fetch_chunks_by_ids
from everythingsearch.indexing.dense_lifecycle import COLLECTION_NAME
from everythingsearch.infra.settings import Settings
from everythingsearch.retrieval.embedding import EmbeddingProvider
from everythingsearch.retrieval.models import QueryPlan, SearchCandidate

logger = logging.getLogger(__name__)

#: 旧 collection 的过渡期回退字段（新 collection 只有 chunk_id/file_id/
#: source_type/mtime/ctime/filepath，其余字段回表 sparse_chunks）。
_DENSE_FALLBACK_META = (
    "file_id",
    "filepath",
    "filename",
    "source_type",
    "filetype",
    "chunk_type",
)


class DenseRetriever(Protocol):
    """稠密检索器协议。"""

    def retrieve(self, plan: QueryPlan) -> list[SearchCandidate]:
        """执行稠密检索并返回候选。"""


_chroma_client_cache = {}

def _get_chroma_client(persist_directory: str):
    """获取或初始化 ChromaDB Client（单例），避免重复实例化导致内存泄漏 (BUG-009)。"""
    import os
    path = os.path.abspath(persist_directory)
    if path not in _chroma_client_cache:
        _chroma_client_cache[path] = chromadb.PersistentClient(path=path)
    return _chroma_client_cache[path]

class ChromaDenseRetriever:
    """基于 ChromaDB 的稠密检索器。"""

    def __init__(self, settings: Settings, embedding: EmbeddingProvider) -> None:
        self._persist_directory = settings.persist_directory
        self._embedding = embedding
        self._collection_name = COLLECTION_NAME
        self._sparse_index_path = settings.sparse_index_path
        self._client = _get_chroma_client(self._persist_directory)

        # 封装的 Langchain Chroma 实例
        self._db = Chroma(
            client=self._client,
            collection_name=self._collection_name,
            embedding_function=self._embedding,
            collection_metadata={"hnsw:space": "cosine"}
        )

    def health(self) -> tuple[str, int]:
        """返回 (status, document_count)，与 FlatDenseRetriever 接口一致。"""
        try:
            collection = self._client.get_collection(self._collection_name)
            return ("ok", int(collection.count()))
        except Exception as exc:  # noqa: BLE001 - 健康检查不抛
            return (f"error: {str(exc)}", 0)

    def retrieve(self, plan: QueryPlan) -> list[SearchCandidate]:
        if not plan.dense_query.strip():
            return []

        try:
            # 构建过滤条件。
            # Chroma 1.5.5 要求每个 "字段 -> 操作符" 表达式只能有一个操作符，
            # 日期区间必须拆成两个条件再用 $and 组合，不能写成
            # {"mtime": {"$gte": x, "$lte": y}}（会抛 "exactly one operator"）。
            conditions: list[dict] = []
            if plan.source_filter:
                conditions.append({"source_type": plan.source_filter})
            if plan.date_from is not None:
                conditions.append({plan.date_field: {"$gte": plan.date_from}})
            if plan.date_to is not None:
                conditions.append({plan.date_field: {"$lte": plan.date_to}})
            if not conditions:
                filter_arg = None
            elif len(conditions) == 1:
                filter_arg = conditions[0]
            else:
                filter_arg = {"$and": conditions}

            # Chroma 1.5.5 的 metadata $contains 实测不可用（对 filepath 恒返回 0），
            # path_filter 改为过采样后回表过滤；其它过滤仍下推给 Chroma。
            query_k = plan.dense_top_k
            if plan.path_filter:
                query_k = max(plan.dense_top_k, min(plan.dense_top_k * 3, 1000))

            # similarity_search_with_score 返回 (Document, distance)
            # 在 hnsw:space="cosine" 时，distance 是 余弦距离 (0 到 2)
            results = self._db.similarity_search_with_score(
                query=plan.dense_query,
                k=query_k,
                filter=filter_arg,
            )

            chunk_ids: list[str] = []
            parsed_rows: list[tuple] = []
            skipped_missing_id = 0
            for doc, distance in results:
                meta = doc.metadata.copy()
                chunk_id = str(meta.get("chunk_id") or "").strip()
                if not chunk_id:
                    skipped_missing_id += 1
                    logger.error("稠密检索候选缺少 chunk_id，已跳过")
                    continue
                chunk_ids.append(chunk_id)
                parsed_rows.append((doc, distance, meta, chunk_id))

            if skipped_missing_id:
                logger.error("稠密检索跳过 %s 条缺少 chunk_id 的候选", skipped_missing_id)

            chunk_records = fetch_chunks_by_ids(self._sparse_index_path, chunk_ids)

            candidates = []
            skipped_missing_meta = 0
            for doc, distance, meta, chunk_id in parsed_rows:
                stored = chunk_records.get(chunk_id)
                if stored is not None:
                    # 新路径：稀疏库是正文与文件级字段的权威来源。
                    file_id = stored.file_id
                    filepath = stored.filepath
                    filename = stored.filename
                    source_type = stored.source_type
                    filetype = stored.filetype
                    chunk_type = stored.chunk_type
                    content = stored.content
                    title_path = stored.title_path
                    mtime = stored.mtime
                    ctime = stored.ctime
                else:
                    # 过渡期/降级路径：兼容旧 collection 的完整 metadata。
                    missing = [
                        key for key in _DENSE_FALLBACK_META
                        if not str(meta.get(key) or "").strip()
                    ]
                    if missing:
                        skipped_missing_meta += 1
                        logger.error(
                            "稠密检索候选缺少必填 metadata %s（chunk_id=%r）且无法回表",
                            missing,
                            chunk_id,
                        )
                        continue
                    file_id = str(meta["file_id"])
                    filepath = str(meta["filepath"])
                    filename = str(meta["filename"])
                    source_type = str(meta["source_type"])
                    filetype = str(meta["filetype"])
                    chunk_type = str(meta["chunk_type"])
                    content = doc.page_content if doc.page_content.strip() else ""
                    try:
                        title_path = tuple(json.loads(meta.get("title_path", "[]") or "[]"))
                    except (TypeError, ValueError):
                        title_path = ()
                    mtime = float(meta.get("mtime") or 0.0)
                    ctime = float(meta.get("ctime") or 0.0)

                if plan.path_filter and plan.path_filter not in filepath:
                    continue

                # 分数转换: 余弦距离转化为相似度 (1 - distance)
                # 这样就保证了值越大越相似（在 0~1 的范围内）
                dense_score = max(0.0, 1.0 - distance)

                candidates.append(SearchCandidate(
                    chunk_id=chunk_id,
                    file_id=file_id,
                    filepath=filepath,
                    filename=filename,
                    chunk_type=chunk_type,
                    content=content,
                    title_path=title_path,
                    source_type=source_type,
                    filetype=filetype,
                    sparse_rank=None,
                    dense_rank=len(candidates) + 1,
                    sparse_score=None,
                    dense_score=dense_score,
                    fusion_score=0.0,
                    metadata={"mtime": mtime, "ctime": ctime},
                ))
                if len(candidates) >= plan.dense_top_k:
                    break

            if skipped_missing_meta:
                logger.error("稠密检索跳过 %s 条无法回表的候选", skipped_missing_meta)

            return candidates
        except Exception as exc:
            logger.error("稠密检索发生异常: %s", exc)
            return []
