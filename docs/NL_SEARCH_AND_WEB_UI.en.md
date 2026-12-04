# Natural-Language Search and Web UI Behavior

[English](NL_SEARCH_AND_WEB_UI.en.md) | [中文](NL_SEARCH_AND_WEB_UI.md)

This document summarizes the **current implementation** and stays aligned with the search sections in `docs/PROJECT_MANUAL.en.md`. 

## 1. Goals

- When a DashScope API key is configured, the web UI uses the default smart flow: intent parsing -> structured search -> optional interpretation.
- When no key is configured, the browser does **not** call `/api/search/nl` or interpretation endpoints; it falls back to `GET /api/search` (sparse retrieval remains available; without a key, query embeddings cannot be generated and dense recall is skipped).
- When users explicitly ask for literal / exact matching, the model can emit `slots.match_mode = "exact_focus"` so the backend uses keyword-only retrieval (dense and rerank are skipped); an empty match returns an empty result.

## 2. Components and Data Flow


| Stage          | Module                                                         | Notes                                                                                                   |
| -------------- | -------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------- |
| Intent         | `everythingsearch/services/nl_search_service.py`               | DashScope JSON with `slots.q`, optional `match_mode`, `source`, dates, and limit                        |
| Search         | `everythingsearch/services/search_service.py` -> `retrieval/pipeline.py` | Passes `SearchRequest.exact_focus` / `filename_only` to `QueryPlanner`                        |
| Hybrid / exact | `everythingsearch/retrieval/pipeline.py`                       | `exactness_level="high"` uses FTS5 + file aggregation only; otherwise FTS5 + flat dense + RRF + rerank + aggregation |
| Interpretation | `everythingsearch/services/search_interpret_service.py`        | Streaming and non-streaming summary over the current hit list                                           |
| Rate limiting  | `everythingsearch/infra/rate_limiting.py`                      | `RATE_LIMIT_NL_PER_MIN`, `RATE_LIMIT_INTERPRET_PER_MIN`                                                 |
| Page           | `everythingsearch/templates/index.html`                        | `smart_search_available` decides whether the browser uses NL routes                                     |


## 3. API Summary

- **`POST /api/search/nl`**
  - Request body: `message`, optional `sidebar_source`, `date_field`, `date_from`, `date_to`, `limit`
  - Success: `kind: search_results`; `results` matches `/api/search`; `resolved` includes normalized `source`, `match_mode`, `exact_focus`, and related fields
- **`GET /api/search`**
  - Supports `source`, `date_field`, `date_from`, `date_to`, `path_filter`, `exact_focus`, `filename_only`, and `limit`; `exact_focus=1` or `filename_only=1` sets `exactness_level="high"`
- **`POST /api/search/interpret` / `POST /api/search/interpret/stream`**
  - Consume the current search results and produce a short explanation
  - Require an API key
  - Share per-IP rate limiting
