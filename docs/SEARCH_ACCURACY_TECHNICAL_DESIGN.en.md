# Search Architecture and Accuracy Technical Design

[English](SEARCH_ACCURACY_TECHNICAL_DESIGN.en.md) | [中文](SEARCH_ACCURACY_TECHNICAL_DESIGN.md)

## 1. Status

This document describes the current retrieval architecture, index structures, and accuracy trade-offs in EverythingSearch; it corresponds to the implemented main pipeline.

Design constraints:

1. Search may call a remote rerank API.
2. The embedding model is replaceable; switching models requires an index rebuild.
3. The sparse index uses a separate SQLite FTS5 database.
4. Code-file search is not a first-class scenario; no dedicated code-structure chunking is used.

## 2. Goals

The design follows these priorities:

1. Accuracy first, especially Top1, Top3, and Top10 result quality.
2. Performance second, but bounded with candidate limits, timeouts, and fallbacks.
3. Index formats may evolve; upgrades are handled by migration scripts or a full rebuild.
4. External models may change, but the main pipeline interfaces must remain stable.

## 3. Query Pipeline

```text
SearchRequest
  -> QueryPlanner
  -> SparseRetriever
  -> DenseRetriever
  -> CandidateFusion
  -> Reranker
  -> FileAggregator
  -> ResultPresenter
```

Responsibilities:

- `QueryPlanner`: Classifies the query and produces sparse, dense, fusion, and rerank parameters.
- `SparseRetriever`: Uses SQLite FTS5 for literal retrieval across filename, heading, path, and content fields.
- `DenseRetriever`: Uses embeddings for semantic recall.
- `CandidateFusion`: Uses RRF to merge sparse and dense candidates.
- `Reranker`: Performs second-stage ranking over the fused TopN candidates.
- `FileAggregator`: Converts chunk-level relevance into file-level ranking.
- `ResultPresenter`: Converts ranked files into the existing API / UI result shape.

## 4. Indexing Pipeline

```text
FileScanner
  -> DocumentParser
  -> StructuralChunker
  -> ChunkNormalizer
  -> SparseIndexWriter
  -> DenseIndexWriter
  -> Checkpoint / Staging
```

Indexing writes two indexes:

- Sparse index: `data/sparse_index.db`, used for FTS5 / BM25 retrieval.
- Dense index: vectors live in `embedding_cache.db`; at service start, a NumPy flat exact matrix is built from `sparse_chunks` + `embedding_cache`. Chroma is an optional fallback backend only.

## 5. Technology Choices

| Layer | Choice | Decision |
| --- | --- | --- |
| Sparse index | SQLite FTS5 (contentless + rowid deletes) | Current implementation |
| Dense index | NumPy flat exact cosine (matrix built at service start) | Current default; Chroma optional fallback |
| Embedding | `text-embedding-v4` (1024-dim) | Current default; replaceable, rebuild needed when changed |
| Fusion | RRF | Current implementation |
| Reranker | DashScope `qwen3-rerank` remote provider | Current default |
| File aggregation | Custom file aggregation scorer | Current implementation |
| Evaluation | Top1 Accuracy, MRR@10, NDCG@10, Recall@10/50, P50/P95 Latency | Default metrics |
| SQLite | 3.43+ | Required by FTS5 `contentless_delete` |

## 6. Module Layout

Module layout:

```text
everythingsearch/
├── retrieval/
│   ├── models.py
│   ├── query_planner.py
│   ├── sparse_retriever.py
│   ├── flat_dense_index.py
│   ├── flat_dense_retriever.py
│   ├── dense_retriever.py          # Chroma optional fallback
│   ├── fusion.py
│   ├── reranking.py
│   └── aggregation.py
├── indexing/
│   ├── document_scan.py
│   ├── chunk_models.py
│   ├── chunk_conversion.py
│   ├── sparse_index_writer.py
│   ├── dense_index_writer.py
│   └── pipeline_indexer.py
└── evaluation/
    ├── metrics.py
    ├── benchmark_runner.py
    └── datasets/
```

## 7. Core Data Models

### 7.1 `IndexedChunk`

```python
@dataclass(frozen=True)
class IndexedChunk:
    chunk_id: str
    file_id: str
    filepath: str
    filename: str
    source_type: str
    filetype: str
    chunk_type: Literal["filename", "heading", "content", "table", "slide", "code"]
    title_path: tuple[str, ...]
    content: str
    embedding_text: str
    sparse_text: str
    chunk_index: int
    mtime: float
    ctime: float
    metadata: Mapping[str, str | int | float | bool]
```

### 7.2 `QueryPlan`

```python
@dataclass(frozen=True)
class QueryPlan:
    raw_query: str
    normalized_query: str
    sparse_query: str
    dense_query: str
    query_type: Literal["exact", "semantic", "hybrid", "filename", "code"]
    exactness_level: Literal["low", "medium", "high"]
    source_filter: str | None
    date_field: Literal["mtime", "ctime"]
    date_from: float | None
    date_to: float | None
    sparse_top_k: int
    dense_top_k: int
    fusion_top_k: int
    rerank_top_k: int
    path_filter: str | None = None
    filename_only: bool = False
```

### 7.3 `SearchCandidate`

```python
@dataclass(frozen=True)
class SearchCandidate:
    chunk_id: str
    file_id: str
    filepath: str
    filename: str
    chunk_type: str
    content: str
    title_path: tuple[str, ...]
    source_type: str
    filetype: str
    sparse_rank: int | None
    dense_rank: int | None
    sparse_score: float | None
    dense_score: float | None
    fusion_score: float
    rerank_rank: int | None
    rerank_score: float | None
    metadata: Mapping[str, str | int | float | bool]
```

## 8. Sparse Retrieval Design

Database:

```text
data/sparse_index.db
```

Core table:

```sql
CREATE TABLE sparse_chunks (
    chunk_id TEXT PRIMARY KEY,
    file_id TEXT NOT NULL,
    filepath TEXT NOT NULL,
    filename TEXT NOT NULL,
    source_type TEXT NOT NULL,
    filetype TEXT NOT NULL,
    chunk_type TEXT NOT NULL,
    title_path TEXT NOT NULL,
    content TEXT NOT NULL,
    mtime REAL NOT NULL,
    ctime REAL NOT NULL,
    metadata_json TEXT NOT NULL
);
```

```sql
CREATE VIRTUAL TABLE sparse_chunks_fts USING fts5(
    filename,
    path_text,
    heading_text,
    content_text,
    content = '',
    contentless_delete = 1,
    tokenize = 'unicode61'
);
```

FTS rows are joined to `sparse_chunks` by `rowid`: tokenized text is not stored twice, and deletes use rowid.

Default BM25 field weights:

```text
filename: 8.0
path_text: 3.0
heading_text: 4.0
content_text: 1.0
```

**Query construction (`QueryPlanner._build_sparse_query`)**:

- User input is segmented with jieba `cut_for_search`; each token becomes an FTS5 clause joined with `AND`.
- Alphanumeric/CJK-only tokens use prefix match (`token*`); tokens with special characters use quoted exact match.
- **Skip punctuation-only tokens**: `unicode61` does not index `.`, `-`, etc. For `report.pdf`, jieba may emit `report`, `.`, `pdf`; requiring `"."` used to yield zero hits. Tokens with no searchable character (`[a-zA-Z0-9` + CJK]) are dropped.
- When `filename_only=true`, the query is wrapped as `{filename} : …` to search the filename field only.

If benchmark results show that `unicode61` is insufficient for Chinese short terms, people names, or filename fragments, evaluate a trigram auxiliary index.

## 9. Dense Retrieval Design

Dense retrieval uses a NumPy flat exact index by default, still behind a single interface:

- Vectors live only in `embedding_cache.db`;
- At service start, live chunks are joined from `sparse_chunks`, vectors are loaded, and a normalized matrix is built;
- Queries use matmul + argpartition; source/date/path filters use boolean masks;
- Chroma is an optional fallback (`DENSE_BACKEND="chroma"`) implementing the same interface.

```python
class DenseRetriever(Protocol):
    def retrieve(self, plan: QueryPlan) -> list[SearchCandidate]:
        """Run vector recall."""
```

Embedding provider interface:

```python
class EmbeddingProvider(Protocol):
    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        """Generate document vectors."""

    def embed_query(self, text: str) -> list[float]:
        """Generate a query vector."""
```

Default configuration:

```python
EMBEDDING_MODEL = "text-embedding-v4"
EMBEDDING_DIMENSIONS = 1024
EMBED_MAX_CHARS = 600
```

The model is configurable; switching models requires an index rebuild.

### 9.1 DashScope Embedding API rate limits and retries (Mainland China)

Indexing and query-time embeddings call the Alibaba Cloud DashScope **Text Embedding** API. Official limits are in the [rate-limit documentation](https://help.aliyun.com/zh/model-studio/rate-limit); `text-embedding-v1` through `v4` **share** the same quota:

| Metric | Official | Notes |
|--------|----------|-------|
| RPS | 30 | Requests per second |
| TPM | 1,200,000 | Input tokens per minute (output excluded) |
| Batch size (v3/v4) | 10 | Max items per SDK / HTTP `input` call |

Additional notes:

- The docs also mention **per-second** RPS/TPS caps; bursts can still trigger 429; throttling usually clears within about one minute.
- Defaults `EMBED_RATE_RPS_LIMIT=28` and `EMBED_RATE_TPM_LIMIT=1_100_000` sit slightly below the official caps; `EMBED_MAX_INFLIGHT` caps concurrent in-flight requests.

**Implementation layers** (`everythingsearch/embedding_cache.py` + `everythingsearch/infra/`):

1. **`embed_rate_limiter.DualTokenBucketRateLimiter`**: RPS + TPM dual token buckets before each call; quota is consumed per SDK batch (10 for v4).
2. **`dashscope_embed_client.call_dashscope_text_embeddings`**: calls the DashScope SDK directly and parses `status_code` / `code` / `message`—**not** langchain `embed_with_retry` (which could raise `KeyError: 'request'` when wrapping non-200 responses in `requests.HTTPError`, hiding real 429/5xx).
3. **`call_with_retry`**: exponential backoff + jitter for 429, 5xx, `Throttling.*`, etc.; 429 waits at least 5s, capped by `EMBED_BACKOFF_MAX_MS` (default 60s). Default `EMBED_RETRY_MAX=5` (six attempts total); exhaustion raises `EmbeddingApiFatalError`, indexing **exits 1** with checkpoint preserved—resume with `--resume --keep-caches`. Non-retriable errors (e.g. 401) fail immediately.

See `etc/config.example.py` and PROJECT_MANUAL §3 for related settings.

## 10. Fusion and Rerank

Fusion uses RRF by default:

```text
rrf_score = sum(weight(source) / (k + rank(source)))
```

Default parameters:

```text
k = 60
sparse_weight = 1.0
dense_weight = 1.0
```

Reranker interface:

```python
class Reranker(Protocol):
    def rerank(
        self,
        query: str,
        candidates: list[SearchCandidate],
        top_n: int,
    ) -> list[RerankedCandidate]:
        """Run second-stage ranking over fused candidates."""
```

Default configuration:

```python
RERANK_MODEL = "qwen3-rerank"
RERANK_TOP_N = 50
RERANK_MAX_DOC_CHARS = 2000
SEARCH_TIMEOUT_SECONDS = 30
```

Reranking shares the end-to-end timeout budget with recall; on timeout or error it falls back to RRF order.

Fallback rules:

- Reranker timeout: use fusion order.
- Reranker rate limit: use fusion order and log the fallback.
- Invalid reranker response: use fusion order.
- Fallbacks must not return empty results.

## 11. File-Level Aggregation

File-level ranking aggregates over candidate chunks.

```python
class FileAggregator(Protocol):
    def aggregate(
        self,
        candidates: list[RerankedCandidate],
        plan: QueryPlan,
    ) -> list[FileRankResult]:
        """Aggregate chunk-level results into file-level results."""
```

Default scoring:

```text
file_score =
  best_rerank_score * 0.70
  + second_rerank_score * 0.15
  + third_rerank_score * 0.05
  + filename_bonus
  + heading_bonus
  + exact_phrase_bonus
  + multi_hit_bonus
  - large_file_penalty
```

**Grouping key**: Chunks are merged by **physical `filepath`** before scoring (`file_id` is used only when `filepath` is empty). Path is the most stable join key across sparse and dense indexes and avoids duplicate file entries caused by chunk metadata differences.

All weights are configurable and tuned with benchmark results.

## 12. Chunking Strategy

Lightweight chunking around document structure; no code AST parsing:

- Markdown: split by heading hierarchy; headings enter `title_path`.
- PDF / Word / Excel / PPT: extract text, then split recursively by characters; short PDF title-like lines enter `title_path`.
- Code: treat as plain text; not a first-class scenario.

Current parameters:

```text
CHUNK_SIZE = 500
CHUNK_OVERLAP = 80
MAX_CONTENT_LENGTH = 20000
EMBED_MAX_CHARS = 600
RERANK_MAX_DOC_CHARS = 2000
```

## 13. Benchmark

Evaluation dataset:

```text
everythingsearch/evaluation/datasets/search_eval.jsonl
```

Line format:

```json
{
  "query": "quarterly budget excel",
  "query_type": "hybrid",
  "relevant_files": [
    {"filepath": "/abs/path/budget.xlsx", "grade": 3}
  ],
  "must_include": [],
  "notes": "budget-topic query"
}
```

Required metrics:

- `Top1Accuracy`
- `Recall@10`
- `Recall@50`
- `MRR@10`
- `NDCG@10`
- `P50LatencyMs`
- `P95LatencyMs`
- `RerankFallbackRate`

Current comparison: `flat` (default) vs `chroma` (optional fallback).

## 14. Extension Points

- **Add a dense backend**: implement the `DenseRetriever` interface and switch with `DENSE_BACKEND`.
- **Tune tokenization**: change index and query sides together; validate with benchmark Recall@10/50, Top1/Top3, and MRR. Do not change tokenization merely to save space.
- **Tune parsing/chunking**: keep the `IndexedChunk` contract unchanged.

## 15. References

- SQLite FTS5 official documentation: <https://www.sqlite.org/fts5.html>
- Chroma metadata / where filter official documentation: <https://docs.trychroma.com/docs/querying-collections/metadata-filtering>
- Alibaba Cloud Model Studio embedding official documentation: <https://www.alibabacloud.com/help/en/model-studio/user-guide/embedding>
- Alibaba Cloud Model Studio text rerank official documentation: <https://www.alibabacloud.com/help/en/model-studio/text-rerank-api>
