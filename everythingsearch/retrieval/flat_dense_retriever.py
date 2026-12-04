"""Flat NumPy 稠密检索器（精确余弦，替代 Chroma）。"""

from __future__ import annotations

import logging
from everythingsearch.indexing.chunk_store import fetch_chunks_by_ids
from everythingsearch.infra.settings import Settings
from everythingsearch.retrieval.embedding import EmbeddingProvider
from everythingsearch.retrieval.flat_dense_index import (
    FlatDenseIndex,
    get_flat_dense_index,
)
from everythingsearch.retrieval.models import QueryPlan, SearchCandidate

logger = logging.getLogger(__name__)


class FlatDenseRetriever:
    """基于内存 flat 矩阵的精确稠密检索器。"""

    def __init__(self, settings: Settings, embedding: EmbeddingProvider) -> None:
        self._settings = settings
        self._embedding = embedding
        self._sparse_index_path = settings.sparse_index_path
        self._index: FlatDenseIndex | None = None
        self._error: str | None = None
        try:
            self._index = get_flat_dense_index(settings)
        except Exception as exc:  # noqa: BLE001 - 初始化失败降级为 sparse-only
            self._error = str(exc)
            logger.exception("flat 稠密索引初始化失败: %s", exc)

    def health(self) -> tuple[str, int]:
        if self._index is None:
            return (f"error: {self._error or 'flat index not loaded'}", 0)
        if self._index.missing:
            return (
                f"error: {self._index.missing} chunks missing vectors",
                self._index.count,
            )
        return ("ok", self._index.count)

    def retrieve(self, plan: QueryPlan) -> list[SearchCandidate]:
        if not plan.dense_query.strip() or self._index is None:
            return []

        try:
            query_vector = self._embedding.embed_query(plan.dense_query)
            if not query_vector:
                return []
            hits = self._index.search(
                query_vector,
                plan.dense_top_k,
                source_filter=plan.source_filter,
                date_field=plan.date_field,
                date_from=plan.date_from,
                date_to=plan.date_to,
                path_filter=plan.path_filter,
            )
            if not hits:
                return []

            chunk_ids = [chunk_id for chunk_id, _score in hits]
            records = fetch_chunks_by_ids(self._sparse_index_path, chunk_ids)
            candidates: list[SearchCandidate] = []
            for chunk_id, score in hits:
                stored = records.get(chunk_id)
                if stored is None:
                    logger.error("flat 稠密候选无法回表: %s", chunk_id)
                    continue
                candidates.append(
                    SearchCandidate(
                        chunk_id=chunk_id,
                        file_id=stored.file_id,
                        filepath=stored.filepath,
                        filename=stored.filename,
                        chunk_type=stored.chunk_type,
                        content=stored.content,
                        title_path=stored.title_path,
                        source_type=stored.source_type,
                        filetype=stored.filetype,
                        sparse_rank=None,
                        dense_rank=len(candidates) + 1,
                        sparse_score=None,
                        dense_score=score,
                        fusion_score=0.0,
                        metadata={"mtime": stored.mtime, "ctime": stored.ctime},
                    )
                )
            return candidates
        except Exception as exc:  # noqa: BLE001 - 与 Chroma retriever 一致的降级
            logger.error("flat 稠密检索异常: %s", exc)
            return []
