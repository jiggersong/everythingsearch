# 自然语言搜索与 Web UI 行为说明

本文档描述 **当前实现** 与 `docs/PROJECT_MANUAL.md` 中搜索章节一致的设计要点。

## 1. 目标

- Web 端在已配置 DashScope API Key 时，**默认**使用「意图识别 → 结构化检索 → 可选智能解读」，无需页面开关。
- 未配置 Key 时，前端**不调用** `/api/search/nl` 与解读接口，仅使用 `GET /api/search`（稀疏检索仍可用；未配置 Key 时无法生成查询向量，稠密召回降级为空）。
- 用户明确要求**字面/精确**查找时，由大模型输出 `slots.match_mode = "exact_focus"`，后端只走关键词倒排（跳过稠密与 rerank）；无命中时返回空结果。

## 2. 组件与数据流


| 环节    | 模块                                                            | 说明                                                                       |
| ----- | ------------------------------------------------------------- | ------------------------------------------------------------------------ |
| 意图    | `everythingsearch/services/nl_search_service.py`              | DashScope JSON：`slots.q`、可选 `match_mode`、`source`、时间等                    |
| 检索    | `everythingsearch/services/search_service.py` → `retrieval/pipeline.py` | `SearchRequest.exact_focus` / `filename_only` 传给 `QueryPlanner` |
| 混合/精确 | `everythingsearch/retrieval/pipeline.py`                      | `exactness_level="high"` 时只走 FTS5 + 文件聚合；否则 FTS5 + flat 稠密 + RRF + rerank + 聚合 |
| 解读    | `everythingsearch/services/search_interpret_service.py`       | 流式/非流式；依赖结果中的 `tag`（精确匹配 / 语义匹配）                                         |
| 限流    | `everythingsearch/infra/rate_limiting.py`                     | `RATE_LIMIT_NL_PER_MIN`、`RATE_LIMIT_INTERPRET_PER_MIN`                   |
| 页面    | `everythingsearch/templates/index.html`                       | `smart_search_available` 控制是否走 NL                                        |


## 3. API 契约摘要

- `**POST /api/search/nl`**  
  - 请求体：`message`、可选 `sidebar_source`、`date_field`、`date_from`、`date_to`、`limit`。  
  - 成功：`kind: search_results`，`results` 同 `/api/search`，`resolved` 含归一化后的 `source`、`match_mode`、`exact_focus` 等。
- `**GET /api/search**`
  - 支持 `source`、`date_field`、`date_from`、`date_to`、`path_filter`、`exact_focus`、`filename_only`、`limit`；`exact_focus=1` 或 `filename_only=1` 时 `exactness_level="high"`。

