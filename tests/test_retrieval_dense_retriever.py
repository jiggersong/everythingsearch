"""稠密检索模块单元测试。"""

import tempfile
import pytest

from langchain_core.documents import Document

from everythingsearch.infra.settings import Settings
from everythingsearch.indexing.dense_index_writer import ChromaDenseIndexWriter
from everythingsearch.retrieval.dense_retriever import ChromaDenseRetriever
from everythingsearch.retrieval.models import QueryPlan
from everythingsearch.indexing.chunk_models import IndexedChunk

class DummyEmbedding:
    def embed_documents(self, texts):
        # 简单返回 0.1, 或者根据文本不同返回不同的向量以便测试
        # 测试用例里我们只要它不崩溃就行
        return [[0.1] * 10 for _ in texts]
        
    def embed_query(self, text):
        return [0.1] * 10

@pytest.fixture
def temp_chroma_dir():
    with tempfile.TemporaryDirectory() as d:
        yield d

@pytest.fixture
def mock_settings(temp_chroma_dir):
    class MockSettings:
        persist_directory = temp_chroma_dir
        sparse_index_path = temp_chroma_dir + "/sparse.db"

    return MockSettings()

@pytest.fixture
def populated_db(mock_settings):
    embedding = DummyEmbedding()
    writer = ChromaDenseIndexWriter(mock_settings, embedding)
    chunks = [
        IndexedChunk(
            chunk_id="c1",
            file_id="f1",
            filepath="/docs/test.md",
            filename="test.md",
            source_type="file",
            filetype=".md",
            chunk_type="content",
            title_path=(),
            content="test content 1",
            embedding_text="test content 1",
            sparse_text="",
            chunk_index=0,
            mtime=1.0,
            ctime=1.0,
            metadata={"source_type": "file"}
        )
    ]
    writer.upsert_chunks(chunks)
    return mock_settings, embedding

def test_dense_retriever_basic(populated_db):
    settings, embedding = populated_db
    retriever = ChromaDenseRetriever(settings, embedding)
    
    plan = QueryPlan(
        raw_query="test",
        normalized_query="test",
        sparse_query="test",
        dense_query="test",
        query_type="semantic",
        exactness_level="medium",
        source_filter=None,
        date_field="mtime",
        date_from=None,
        date_to=None,
        sparse_top_k=10,
        dense_top_k=10,
        fusion_top_k=10,
        rerank_top_k=10
    )
    
    # 猴子补丁 similarity_search_with_score 以避免实际的向量运算距离都一样
    original_search = retriever._db.similarity_search_with_score
    def mock_search(*args, **kwargs):
        # 假设 distance 是 0.3
        doc = Document(
            page_content="test content 1",
            metadata={
                "chunk_id": "c1",
                "file_id": "f1",
                "filepath": "/test/f1.txt",
                "filename": "f1.txt",
                "source_type": "file",
                "filetype": ".txt",
                "chunk_type": "content",
            },
        )
        return [(doc, 0.3)]
    
    retriever._db.similarity_search_with_score = mock_search
    
    results = retriever.retrieve(plan)
    assert len(results) == 1
    assert results[0].chunk_id == "c1"
    assert results[0].dense_score == pytest.approx(0.7) # 1.0 - 0.3


def test_dense_retriever_fills_fields_from_chunk_store(temp_chroma_dir):
    """新 metadata 只带过滤字段，展示字段必须从 sparse_chunks 回表。"""
    from everythingsearch.indexing.sparse_index_writer import SQLiteSparseIndexWriter

    settings = type("S", (), {})()
    settings.persist_directory = temp_chroma_dir
    settings.sparse_index_path = temp_chroma_dir + "/sparse.db"

    chunk = IndexedChunk(
        chunk_id="c9",
        file_id="f9",
        filepath="/docs/real.md",
        filename="real.md",
        source_type="file",
        filetype="md",
        chunk_type="content",
        title_path=("Header", "Sub"),
        content="from sparse store",
        embedding_text="from sparse store",
        sparse_text="from sparse store",
        chunk_index=3,
        mtime=11.0,
        ctime=22.0,
        metadata={},
    )
    SQLiteSparseIndexWriter(settings).upsert_chunks([chunk])
    ChromaDenseIndexWriter(settings, DummyEmbedding()).upsert_chunks([chunk])

    retriever = ChromaDenseRetriever(settings, DummyEmbedding())
    # 新 collection metadata 只有 6 个过滤字段，没有 filename/filetype/chunk_type/title_path
    retriever._db.similarity_search_with_score = lambda *a, **k: [
        (
            Document(
                page_content=" ",
                metadata={
                    "chunk_id": "c9",
                    "file_id": "f9",
                    "source_type": "file",
                    "mtime": 11.0,
                    "ctime": 22.0,
                    "filepath": "/docs/real.md",
                },
            ),
            0.2,
        )
    ]

    plan = QueryPlan(
        raw_query="test",
        normalized_query="test",
        sparse_query="test",
        dense_query="test",
        query_type="semantic",
        exactness_level="medium",
        source_filter=None,
        date_field="mtime",
        date_from=None,
        date_to=None,
        sparse_top_k=10,
        dense_top_k=10,
        fusion_top_k=10,
        rerank_top_k=10,
    )
    results = retriever.retrieve(plan)

    assert len(results) == 1
    hit = results[0]
    assert hit.filename == "real.md"
    assert hit.filetype == "md"
    assert hit.chunk_type == "content"
    assert hit.title_path == ("Header", "Sub")
    assert hit.content == "from sparse store"
    assert hit.metadata["ctime"] == pytest.approx(22.0)


def _make_plan(**overrides):
    base = dict(
        raw_query="q",
        normalized_query="q",
        sparse_query="",
        dense_query="q",
        query_type="hybrid",
        exactness_level="medium",
        source_filter=None,
        date_field="mtime",
        date_from=None,
        date_to=None,
        sparse_top_k=10,
        dense_top_k=10,
        fusion_top_k=10,
        rerank_top_k=10,
    )
    base.update(overrides)
    return QueryPlan(**base)


def test_dense_retriever_date_range_splits_operators(temp_chroma_dir):
    """Chroma 1.5.5 每个字段表达式只能有一个操作符，日期区间必须用 $and 拆开。"""
    settings = type("S", (), {})()
    settings.persist_directory = temp_chroma_dir
    settings.sparse_index_path = temp_chroma_dir + "/sparse.db"
    retriever = ChromaDenseRetriever(settings, DummyEmbedding())
    captured = {}

    def fake_search(*args, **kwargs):
        captured["filter"] = kwargs.get("filter")
        captured["k"] = kwargs.get("k")
        return []

    retriever._db.similarity_search_with_score = fake_search
    retriever.retrieve(_make_plan(date_from=100.0, date_to=200.0))

    assert captured["filter"] == {
        "$and": [{"mtime": {"$gte": 100.0}}, {"mtime": {"$lte": 200.0}}]
    }


def test_dense_retriever_path_filter_post_filters_and_overfetches(temp_chroma_dir):
    """path_filter 不在 Chroma 侧过滤（$contains 不可用），改为过采样后回表过滤。"""
    settings = type("S", (), {})()
    settings.persist_directory = temp_chroma_dir
    settings.sparse_index_path = temp_chroma_dir + "/sparse.db"
    retriever = ChromaDenseRetriever(settings, DummyEmbedding())
    captured = {}

    def _doc(chunk_id, filepath):
        return Document(
            page_content=" ",
            metadata={
                "chunk_id": chunk_id,
                "file_id": "f-" + chunk_id,
                "filepath": filepath,
                "filename": "x.md",
                "source_type": "file",
                "filetype": "md",
                "chunk_type": "content",
            },
        )

    def fake_search(*args, **kwargs):
        captured["k"] = kwargs.get("k")
        captured["filter"] = kwargs.get("filter")
        return [
            (_doc("c1", "/a/x.md"), 0.1),
            (_doc("c2", "/b/y.md"), 0.2),
            (_doc("c3", "/a/z.md"), 0.3),
        ]

    retriever._db.similarity_search_with_score = fake_search
    results = retriever.retrieve(_make_plan(path_filter="/a/", dense_top_k=2))

    assert captured["k"] == 6  # 3x 过采样
    assert captured["filter"] is None  # path_filter 不下推
    assert [c.chunk_id for c in results] == ["c1", "c3"]
    assert [c.dense_rank for c in results] == [1, 2]


def test_chroma_retriever_health(populated_db):
    settings, embedding = populated_db
    retriever = ChromaDenseRetriever(settings, embedding)
    assert retriever.health() == ("ok", 1)
