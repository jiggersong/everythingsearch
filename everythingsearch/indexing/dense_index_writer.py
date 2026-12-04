"""稠密索引写入模块。"""

from __future__ import annotations

import logging
from typing import Protocol

from everythingsearch.infra.settings import Settings
from everythingsearch.indexing.chunk_models import IndexedChunk
from everythingsearch.indexing.dense_lifecycle import COLLECTION_NAME
from everythingsearch.retrieval.embedding import EmbeddingProvider

logger = logging.getLogger(__name__)

# Dense 仅存占位 document，正文由 ChunkStore（sparse_chunks）回表。
DENSE_DOCUMENT_PLACEHOLDER = " "


class DenseIndexWriter(Protocol):
    """稠密索引写入器协议。"""

    def upsert_chunks(self, chunks: list[IndexedChunk]) -> None:
        """写入或更新稠密索引块。"""

    def delete_file(self, file_id: str) -> None:
        """删除指定文件的所有稠密索引块。"""


_chroma_client_cache: dict[str, object] = {}


def _get_chroma_client(persist_directory: str):
    """获取或初始化 ChromaDB Client（单例），避免重复实例化导致内存泄漏。"""
    import os

    import chromadb

    path = os.path.abspath(persist_directory)
    if path not in _chroma_client_cache:
        _chroma_client_cache[path] = chromadb.PersistentClient(path=path)
    return _chroma_client_cache[path]


class ChromaDenseIndexWriter:
    """基于 ChromaDB 的稠密索引写入器（预计算向量 + 最小 metadata）。"""

    def __init__(self, settings: Settings, embedding: EmbeddingProvider) -> None:
        self._persist_directory = settings.persist_directory
        self._embedding = embedding
        self._collection_name = COLLECTION_NAME
        self._client = _get_chroma_client(self._persist_directory)

    def _get_collection(self):
        return self._client.get_or_create_collection(
            name=self._collection_name,
            metadata={"hnsw:space": "cosine"},
        )

    def upsert_chunks(self, chunks: list[IndexedChunk]) -> None:
        if not chunks:
            return

        texts = [chunk.embedding_text for chunk in chunks]
        vectors = self._embedding.embed_documents(texts)
        ids = [chunk.chunk_id for chunk in chunks]
        # 只保留检索过滤真正会用到的字段；filename/filetype/chunk_type/title_path
        # 由 ChunkStore 回表。Chroma 会为每个 string key 建倒排索引，按 chunk 重复
        # 存文件级字段会把 metadata SQLite 放大到 10 倍。
        metadatas = []
        for chunk in chunks:
            metadatas.append(
                {
                    "chunk_id": chunk.chunk_id,
                    "file_id": chunk.file_id,
                    "source_type": chunk.source_type,
                    "mtime": chunk.mtime,
                    "ctime": chunk.ctime,
                    "filepath": chunk.filepath,
                }
            )

        try:
            collection = self._get_collection()
            collection.upsert(
                ids=ids,
                embeddings=vectors,
                metadatas=metadatas,
                documents=[DENSE_DOCUMENT_PLACEHOLDER] * len(chunks),
            )
            logger.debug("成功 upsert %d 个稠密索引块", len(chunks))
        except Exception as exc:
            logger.error("写入稠密索引失败: %s", exc)
            raise

    def delete_file(self, file_id: str) -> None:
        if not file_id:
            return

        import chromadb

        try:
            collection = self._client.get_collection(self._collection_name)
            collection.delete(where={"file_id": file_id})
            logger.debug("已删除 file_id='%s' 的稠密索引", file_id)
        except (ValueError, chromadb.errors.NotFoundError):
            pass
        except Exception as exc:
            logger.error("删除稠密索引 (file_id=%s) 失败: %s", file_id, exc)


class FlatDenseIndexWriter:
    """Flat 后端写入器：只负责把向量写进 embedding cache。

    Flat 索引是 sparse_chunks + embedding_cache 的派生视图，服务启动时重建；
    这里不需要维护独立向量库。删除文件后，孤儿向量由 gc_embedding_cache.py 清理。
    """

    def __init__(self, settings, embedding: EmbeddingProvider) -> None:
        self._settings = settings
        self._embedding = embedding

    def upsert_chunks(self, chunks: list[IndexedChunk]) -> None:
        if not chunks:
            return
        self._embedding.embed_documents([chunk.embedding_text for chunk in chunks])

    def delete_file(self, file_id: str) -> None:
        # 向量按内容 hash 存放，删除文件不直接删向量；由 GC 按 live 集合回收。
        return


def create_dense_index_writer(settings, embedding: EmbeddingProvider):
    """按 DENSE_BACKEND 创建写入器；缺省走旧 Chroma 以兼容旧配置/测试。"""
    if getattr(settings, "dense_backend", "chroma") == "flat":
        return FlatDenseIndexWriter(settings, embedding)
    return ChromaDenseIndexWriter(settings, embedding)
