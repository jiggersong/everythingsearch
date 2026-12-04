# 检索架构与准确率技术设计

[English](SEARCH_ACCURACY_TECHNICAL_DESIGN.en.md) | [中文](SEARCH_ACCURACY_TECHNICAL_DESIGN.md)

## 1. 状态

本文档描述 EverythingSearch 当前的检索架构、索引结构与准确率取舍，对应已实现的主链路。

设计约束：

1. 搜索时允许调用远端 rerank API。
2. embedding 模型可替换；切换模型后需要重建索引。
3. 稀疏索引使用独立的 SQLite FTS5 数据库。
4. 代码文件检索不作为一等场景，不做代码结构专用切块。

## 2. 设计目标

设计按以下优先级执行：

1. 准确率优先，重点提升 Top1、Top3、Top10 结果质量。
2. 性能次级，但必须通过候选规模、超时和降级策略保持可控。
3. 索引格式可以随架构演进；升级通过迁移脚本或全量重建完成。
4. 外部模型可替换，主链路接口必须稳定。

## 3. 查询链路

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

职责划分：

- `QueryPlanner`：判断查询类型，生成稀疏、稠密、融合、rerank 的执行参数。
- `SparseRetriever`：基于 SQLite FTS5 处理文件名、标题、路径、正文的字面检索。
- `DenseRetriever`：基于 embedding 向量处理语义召回。
- `CandidateFusion`：用 RRF 融合稀疏与稠密候选。
- `Reranker`：对融合后的 TopN 候选做二阶段精排。
- `FileAggregator`：把 chunk 级结果聚合成文件级排序。
- `ResultPresenter`：输出当前 API / UI 可消费的结果格式。

## 4. 索引链路

```text
FileScanner
  -> DocumentParser
  -> StructuralChunker
  -> ChunkNormalizer
  -> SparseIndexWriter
  -> DenseIndexWriter
  -> Checkpoint / Staging
```

索引侧同时写入两套索引：

- 稀疏索引：`data/sparse_index.db`，用于 FTS5 / BM25 检索。
- 稠密索引：向量存放在 `embedding_cache.db`；服务启动时从 `sparse_chunks` + `embedding_cache` 构建 NumPy flat 精确矩阵。Chroma 仅作为可选回退后端。

## 5. 技术选型

| 层级 | 选型 | 结论 |
| --- | --- | --- |
| 稀疏索引 | SQLite FTS5（contentless + rowid 删除） | 当前实现 |
| 稠密索引 | NumPy flat 精确余弦（服务启动时构建矩阵） | 当前默认；Chroma 可选回退 |
| embedding | `text-embedding-v4`（1024 维） | 当前默认；可替换，切换需重建索引 |
| 融合 | RRF | 当前实现 |
| reranker | DashScope `qwen3-rerank` 远端 Provider | 当前默认 |
| 文件聚合 | 自研 file aggregation scorer | 当前实现 |
| 评测 | Top1 Accuracy、MRR@10、NDCG@10、Recall@10/50、P50/P95 Latency | 默认指标 |
| SQLite | 3.43+ | FTS5 `contentless_delete` 要求 |

## 6. 模块结构

模块结构：

```text
everythingsearch/
├── retrieval/
│   ├── models.py
│   ├── query_planner.py
│   ├── sparse_retriever.py
│   ├── flat_dense_index.py
│   ├── flat_dense_retriever.py
│   ├── dense_retriever.py          # Chroma 可选回退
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

## 7. 核心数据模型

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

## 8. 稀疏检索设计

数据库：

```text
data/sparse_index.db
```

核心表：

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

FTS 通过 `rowid` 与 `sparse_chunks` 关联：不重复保存分词正文，删除按 rowid 完成。

默认 BM25 字段权重：

```text
filename: 8.0
path_text: 3.0
heading_text: 4.0
content_text: 1.0
```

**查询构造（`QueryPlanner._build_sparse_query`）**：

- 用户输入经 jieba `cut_for_search` 分词后，每个 token 转为 FTS5 子句并用 `AND` 连接。
- 纯字母/数字/CJK 的 token 使用前缀匹配（`token*`）；含特殊字符的 token 使用引号精确匹配。
- **跳过纯标点 token**：`unicode61` 不会把 `.`、`-` 等标点编入倒排表。jieba 可能把 `报告.pdf` 切成 `报告`、`.`、`pdf`；`.` 不会进入倒排表，因此不含任何可检索字符（`[a-zA-Z0-9` + CJK]）的 token 会被丢弃，避免完整文件名反而 0 命中。
- `filename_only=true` 时，整体查询包装为 `{filename} : …`，仅在文件名字段检索。

如果 benchmark 证明 `unicode61` 对中文短词、人名或文件名片段效果不足，再评估 trigram 辅助索引。

## 9. 稠密检索设计

稠密检索默认使用 NumPy flat 精确索引，仍通过统一接口访问：

- 向量唯一存放在 `embedding_cache.db`；
- 服务启动时从 `sparse_chunks` 关联 live chunk，读取向量并构建归一化矩阵；
- 查询时做 matmul + argpartition，source/date/path 用布尔 mask；
- Chroma 仅作为可选回退（`DENSE_BACKEND="chroma"`），实现同一接口。

```python
class DenseRetriever(Protocol):
    def retrieve(self, plan: QueryPlan) -> list[SearchCandidate]:
        """执行向量召回。"""
```

embedding Provider 接口：

```python
class EmbeddingProvider(Protocol):
    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        """生成文档向量。"""

    def embed_query(self, text: str) -> list[float]:
        """生成查询向量。"""
```

默认配置：

```python
EMBEDDING_MODEL = "text-embedding-v4"
EMBEDDING_DIMENSIONS = 1024
EMBED_MAX_CHARS = 600
```

模型可通过配置替换；切换模型后需要重建索引。

### 9.1 DashScope Embedding API 限速与重试（中国内地）

索引构建与查询侧 embedding 均调用阿里云 DashScope **Text Embedding** API。官方限流以 [模型限流说明](https://help.aliyun.com/zh/model-studio/rate-limit) 为准；`text-embedding-v1`～`v4` **共用**同一配额：

| 指标 | 官方值 | 说明 |
|------|--------|------|
| RPS | 30 | 每秒调用次数 |
| TPM | 1,200,000 | 每分钟**输入** Token（不含输出） |
| 单批条数（v3/v4） | 10 | SDK / HTTP 单次 `input` 上限 |

补充说明：

- 文档另有**秒级** RPS/TPS 限制；突发流量仍可能触发 429，限流通常约 1 分钟内恢复。
- 项目客户端默认 `EMBED_RATE_RPS_LIMIT=28`、`EMBED_RATE_TPM_LIMIT=1_100_000`，略低于官方上限以留余量；`EMBED_MAX_INFLIGHT` 控制并发 in-flight 请求数。

**实现分层**（`everythingsearch/embedding_cache.py` + `everythingsearch/infra/`）：

1. **`embed_rate_limiter.DualTokenBucketRateLimiter`**：发请求前按 **RPS + TPM** 双桶占槽；按 DashScope SDK 实际批大小（v4 为 10）逐批申请配额。
2. **`dashscope_embed_client.call_dashscope_text_embeddings`**：直连 `dashscope` SDK，解析 `status_code` / `code` / `message`，**不再**经 langchain `embed_with_retry`（避免非 200 响应被 `requests.HTTPError` 包装时触发 `KeyError: 'request'`，掩盖真实 429/5xx）。
3. **`call_with_retry`**：对 429、5xx、`Throttling.*` 等可重试错误做**指数退避 + 抖动**；429 首次等待不低于 5s，上限 `EMBED_BACKOFF_MAX_MS`（默认 60s）。默认 `EMBED_RETRY_MAX=5`（共 6 次尝试）；耗尽后抛出 `EmbeddingApiFatalError`，全量/增量索引 **exit 1**，checkpoint 保留，可用 `--resume --keep-caches` 续跑。401 等不可重试错误立即失败。

相关配置见 `etc/config.example.py` 与 PROJECT_MANUAL §3 配置表。

## 10. 融合与 rerank

融合默认使用 RRF：

```text
rrf_score = sum(weight(source) / (k + rank(source)))
```

默认参数：

```text
k = 60
sparse_weight = 1.0
dense_weight = 1.0
```

reranker 接口：

```python
class Reranker(Protocol):
    def rerank(
        self,
        query: str,
        candidates: list[SearchCandidate],
        top_n: int,
    ) -> list[RerankedCandidate]:
        """对融合候选进行二阶段精排。"""
```

默认配置：

```python
RERANK_MODEL = "qwen3-rerank"
RERANK_TOP_N = 50
RERANK_MAX_DOC_CHARS = 2000
SEARCH_TIMEOUT_SECONDS = 30
```

重排与召回共享端到端超时预算；超时或异常时回退到 RRF 顺序。

降级规则：

- reranker 超时：使用 fusion 排序。
- reranker 限流：使用 fusion 排序并记录日志。
- reranker 返回异常：使用 fusion 排序。
- 降级不得返回空结果。

## 11. 文件聚合排序

文件级排序在候选 chunk 上聚合。

```python
class FileAggregator(Protocol):
    def aggregate(
        self,
        candidates: list[RerankedCandidate],
        plan: QueryPlan,
    ) -> list[FileRankResult]:
        """将 chunk 级结果聚合为文件级结果。"""
```

默认评分：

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

**分组键**：聚合前按**物理文件路径** `filepath` 归并 chunk（`filepath` 为空时回退 `file_id`）。路径是跨稀疏/稠密索引最稳定的关联键，也能避免同一文件因 chunk 元数据差异被重复展示。

所有权重均可配置，按 benchmark 调整。

## 12. 切块策略

按文档结构做轻量切分，不做代码 AST：

- Markdown：按标题层级切分，标题进入 `title_path`。
- PDF / Word / Excel / PPT：抽取文本后按字符递归切分；PDF 的短标题行进入 `title_path`。
- 代码：按普通文本处理，不作为一等场景。

当前参数：

```text
CHUNK_SIZE = 500
CHUNK_OVERLAP = 80
MAX_CONTENT_LENGTH = 20000
EMBED_MAX_CHARS = 600
RERANK_MAX_DOC_CHARS = 2000
```

## 13. Benchmark

评测集：

```text
everythingsearch/evaluation/datasets/search_eval.jsonl
```

单行格式：

```json
{
  "query": "季度预算 excel",
  "query_type": "hybrid",
  "relevant_files": [
    {"filepath": "/abs/path/budget.xlsx", "grade": 3}
  ],
  "must_include": [],
  "notes": "预算主题查询"
}
```

必须输出指标：

- `Top1Accuracy`
- `Recall@10`
- `Recall@50`
- `MRR@10`
- `NDCG@10`
- `P50LatencyMs`
- `P95LatencyMs`
- `RerankFallbackRate`

当前对照：`flat`（默认）与 `chroma`（可选回退）。

## 14. 扩展点

- **新增稠密后端**：实现 `DenseRetriever` 接口，通过 `DENSE_BACKEND` 切换。
- **调整分词**：索引与查询双侧同步修改，用 benchmark 的 Recall@10/50、Top1/Top3、MRR 验证；不为了省空间改分词。
- **调整解析/切块**：保持 `IndexedChunk` 契约不变。

## 15. References

- SQLite FTS5 官方文档：<https://www.sqlite.org/fts5.html>
- Chroma metadata / where filter 官方文档：<https://docs.trychroma.com/docs/querying-collections/metadata-filtering>
- Alibaba Cloud Model Studio embedding 官方文档：<https://www.alibabacloud.com/help/en/model-studio/user-guide/embedding>
- Alibaba Cloud Model Studio text rerank 官方文档：<https://www.alibabacloud.com/help/en/model-studio/text-rerank-api>
