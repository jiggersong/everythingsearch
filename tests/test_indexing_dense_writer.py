"""稠密索引写入模块单元测试。"""

import tempfile
import pytest

from everythingsearch.infra.settings import Settings
from everythingsearch.indexing.chunk_models import IndexedChunk
from everythingsearch.indexing.dense_index_writer import (
    DENSE_DOCUMENT_PLACEHOLDER,
    ChromaDenseIndexWriter,
)

class DummyEmbedding:
    def embed_documents(self, texts):
        # 简单返回假向量
        return [[0.1] * 1536 for _ in texts]
        
    def embed_query(self, text):
        return [0.1] * 1536

@pytest.fixture
def temp_chroma_dir():
    with tempfile.TemporaryDirectory() as d:
        yield d

@pytest.fixture
def mock_settings(temp_chroma_dir):
    class MockSettings:
        persist_directory = temp_chroma_dir
    return MockSettings()

@pytest.fixture
def sample_chunks():
    return [
        IndexedChunk(
            chunk_id="c1",
            file_id="f1",
            filepath="/tmp/test1.md",
            filename="test1.md",
            source_type="file",
            filetype=".md",
            chunk_type="content",
            title_path=("Header",),
            content="Real content",
            embedding_text="Embedding content",
            sparse_text="Sparse content",
            chunk_index=0,
            mtime=123.0,
            ctime=123.0,
            metadata={"author": "AI"}
        )
    ]

def test_dense_index_writer_upsert(mock_settings, sample_chunks):
    writer = ChromaDenseIndexWriter(mock_settings, DummyEmbedding())
    writer.upsert_chunks(sample_chunks)
    
    # 验证数据写入 Chroma
    col = writer._client.get_collection("local_files")
    assert col.count() == 1
    
    data = col.get(include=["embeddings", "documents", "metadatas"])
    assert "c1" in data["ids"]

    idx = data["ids"].index("c1")
    assert data["documents"][idx] == DENSE_DOCUMENT_PLACEHOLDER
    assert len(data["embeddings"][idx]) > 0
    meta = data["metadatas"][idx]
    assert meta["file_id"] == "f1"
    assert meta["chunk_id"] == "c1"

def test_dense_index_writer_delete(mock_settings, sample_chunks):
    writer = ChromaDenseIndexWriter(mock_settings, DummyEmbedding())
    writer.upsert_chunks(sample_chunks)
    
    writer.delete_file("f1")
    
    col = writer._client.get_collection("local_files")
    assert col.count() == 0


def test_flat_dense_writer_only_embeds_without_chroma():
    from types import SimpleNamespace
    from everythingsearch.indexing.dense_index_writer import FlatDenseIndexWriter, create_dense_index_writer

    seen = {"texts": []}

    class FakeEmbedding:
        def embed_documents(self, texts):
            seen["texts"].extend(texts)
            return [[0.1] * 4 for _ in texts]

    chunk = IndexedChunk(
        chunk_id="c1",
        file_id="f1",
        filepath="/tmp/test1.md",
        filename="test1.md",
        source_type="file",
        filetype=".md",
        chunk_type="content",
        title_path=(),
        content="x",
        embedding_text="embed me",
        sparse_text="x",
        chunk_index=0,
        mtime=1.0,
        ctime=1.0,
        metadata={},
    )
    settings = SimpleNamespace(dense_backend="flat", persist_directory="/tmp/unused-chroma")
    writer = create_dense_index_writer(settings, FakeEmbedding())
    assert isinstance(writer, FlatDenseIndexWriter)

    writer.upsert_chunks([chunk])
    writer.delete_file("f1")  # no-op, must not raise

    assert seen["texts"] == ["embed me"]
