# Changelog

[English](CHANGELOG.en.md) | [中文](CHANGELOG.md)

## [2.6.0] - 2026-12-04

> This release focuses on three things: **a smaller index, more reliable incremental indexing, and an observable search pipeline**. The default dense backend moves from Chroma to a local exact index, together with an index-format upgrade. On the same corpus (5,935 files / 61,697 chunks), index + cache usage drops from **1.93 GiB to ~279 MiB (-85.6%)**, and local dense recall becomes exact instead of approximate.

### Highlights

- **The index no longer eats the disk**: same corpus, 1.93 GiB → ~279 MiB; no more periodic `data/` cleanup.
- **Faster and exact search**: local dense recall takes ~6 ms per query (vs ~500 ms with Chroma) and returns exact Top-K instead of approximate results.
- **More reliable incremental indexing**: a parse failure no longer deletes the old index; rsync/backup-restore cases with unchanged mtime but changed content are now detected.
- **Observable and maintainable**: search-pipeline logs and request durations are persisted; a new `make index-gc` cleans caches and compacts databases in one command.

### Problems solved

| Before | After |
| --- | --- |
| Index/cache footprint is large (measured 1.93 GiB); backups, machine moves, and disk alerts are painful | ~279 MiB for the same index size, about -85.6% |
| The vector store needs capacity/tombstone/metadata maintenance; deleted files do not reclaim space | The dense index is a local exact matrix; vectors are stored once, deletions take effect immediately, and no ANN structure needs maintenance |
| Incremental updates delete FTS rows per chunk, which gets slow with many files | Deletes are row-located: a 77-chunk file drops from ~3.9 s to ~5 ms |
| A parse failure deletes the old index first, so the file may disappear from search | Read succeeds before deleting; on failure the old index is kept and the next run retries |
| `rsync`/backup restores with unchanged mtime but changed content are missed | mtime + size are both checked; legacy state databases are backfilled automatically |
| Search-pipeline logs are invisible, so slow queries cannot be diagnosed | `logs/app_info.log` plus request durations in the access log |
| Caches and indexes only grow; no maintenance entry point | `make index-gc` (GC + VACUUM + FTS optimize) |

### New and improved

**A smaller local index**
- The sparse index no longer stores a second copy of tokenized text; deletes are row-located. `sparse_index.db` goes from 387 to 138 MiB.
- Dense retrieval now defaults to a local exact index (`DENSE_BACKEND="flat"`). Vectors live in `embedding_cache.db` and are loaded at service start; Chroma remains an optional fallback (`DENSE_BACKEND="chroma"`).
- The vector cache supports float16 + 16 KB pages (`EMBED_VECTOR_STORAGE_FORMAT="blob_float16"`), and the parse cache is compressed. The vector cache drops from 589 to ~123 MiB; the parse cache drops from 400 to ~15 MiB.

**Faster and more accurate local search**
- Dense recall moves from approximate ANN to an exact matrix; Top-K overlaps the previous version 9–10/10 in A/B tests, with the differences coming from the old approximate index missing results.
- source / date / path filters run directly on the local index; the date-range filter also fixes an error in the previous Chroma path.

**More reliable incremental indexing**
- Read-before-delete: on a parse failure the old index is kept, the state database is not updated, and the next run retries.
- Change detection now includes size; legacy state databases with empty `size` are backfilled automatically.
- FTS rows are no longer deleted per chunk; Sparse delete failures are no longer swallowed.
- New `make index-gc`: embedding cache GC + scan/sparse VACUUM + FTS optimize. Dry-run by default; run with `ARGS="--apply"` (briefly pauses the service).

**Observability**
- `everythingsearch` pipeline logs (QueryPlan / Recall / Fusion / local index build) go to `logs/app_info.log`.
- Access logs include request duration for slow-query diagnosis.

**Configuration and migrations**
- New `DENSE_BACKEND` (`flat` / `chroma`) and `EMBED_VECTOR_STORAGE_FORMAT` (`blob_float16` / `blob_float32`) settings.
- New migration scripts: `migrate_sparse_fts_contentless.py`, `migrate_embedding_cache_float16.py`, `rebuild_dense_from_cache.py` (for the Chroma fallback).
- `INSTALL` / `README` now state the hard SQLite >= 3.43 requirement and a self-check command; `install.sh` enforces it before installing.

### Upgrading from 2.5.8

1. **SQLite version**: 3.43+ is required. Check with `python -c "import sqlite3; print(sqlite3.sqlite_version)"`; `install.sh` enforces it, and manual installs should verify it first.
2. **Sparse index format**: the old full-text index needs a migration; choose one:
   - Stop the service and run `./venv/bin/python scripts/migrate_sparse_fts_contentless.py --apply` (~40 s, no re-parsing/re-embedding);
   - Or run `make index-full` to rebuild.
3. **Vector format (optional)**: to use float16 and save disk:
   - Stop the service and run `./venv/bin/python scripts/migrate_embedding_cache_float16.py --apply`;
   - Set `EMBED_VECTOR_STORAGE_FORMAT = "blob_float16"` in `config.py`.
   - If you do not migrate, keep `"blob_float32"`; functionality is unchanged.
4. **Chroma directory**: `data/chroma_db` is no longer created by default. If it exists from a previous install, you can remove it after confirming the new index works. Switching back to `DENSE_BACKEND="chroma"` requires `make index-full`.
5. **First start**: the service builds the local exact index from `sparse_chunks` + `embedding_cache` in about 0.5–1 s; `/api/health` still reports `document_count=61,697`.

### Compatibility and rollback

- Migration scripts back up (`*.bak`), verify counts/samples, and only then swap; failures can be rolled back from the backup.
- An old `config.py` remains usable: missing `DENSE_BACKEND` / `EMBED_VECTOR_STORAGE_FORMAT` fall back to `flat` / `blob_float32`; skipping the vector-format migration does not affect functionality.
- Rolling back the code to 2.5.8 also requires restoring the index format (the old code does not understand the new sparse index or local dense index). Use a pre-migration backup, or run `make index-full` with the old code.

### Verification

- 392 automated tests pass.
- Real data: 5,935 files, 61,697 chunks; index + cache 1,932 MiB → 278.8 MiB.
- Four real queries plus source/date/path/exact/filename filter regressions pass; `/api/health` returns 200.

## [2.5.8] - 2026-11-30

### Reliability (post-incident remediation for the 2026-11-20 outage)

- **Startup preflight**: before launching gunicorn, the launchd entrypoint verifies the install location (never inside iCloud/TCC-protected folders), the interpreter, readability of critical sources, that `data/` has no dataless files, and that at least 2 GB is free. Failures emit one `FATAL[74/75/78]` line with a remediation hint instead of a traceback buried in a 10 MB log.
- **Index evidence**: the incremental-index wrapper no longer `exec`s (the old form lost the exit code, so launchd always saw success). stdout/stderr go to `~/Library/Logs/EverythingSearch/index_*.log`, and failures raise a desktop notification.
- **Index-root drift guard**: renaming or removing an entry in `TARGET_DIR` now raises an alert instead of silently indexing whatever remains — exactly the failure mode seen on 2026-11-30.
- **External health probe**: a dedicated launchd job (every 60 s) calls `/api/health` and notifies on state changes. It is independent of the service process, so it can detect "the process never came up".
- **Stricter `/api/health`**: returns 503 when degraded (previously always 200), adds a `storage` section (`free_bytes` / `dataless_files` / `sparse_readable`), and reuses a process-wide Chroma client instead of building one per request.
- **Hardened plists**: `ThrottleInterval=30`, `ExitTimeOut=20`, logs centralized under `~/Library/Logs/EverythingSearch`; the installer also removes zombie instances and legacy fixed labels.
- **Restart via bootout + bootstrap**: `launchctl kickstart -k` is subject to `ThrottleInterval` too (a restart right after start left the service down for 26 s in testing); an explicit unload/reload brings it back in ~2-4 s and falls back to kickstart if unloading stalls, so the service is never left stopped.
- **Restart diagnostics**: when the service answers but self-checks fail, the error is "service started but health check failed (storage=…)" rather than a generic restart timeout.

### Index scope

- **Dependency/build directories excluded**: new `INDEX_EXCLUDE_DIRS` (`node_modules`, `dist`, `build`, `target`, `vendor`, `__pycache__`, `.venv`, `venv`, `.next`, `.cache`) keeps generated trees out of the index.

### Installer

- `install.sh` now delegates launchd setup to `scripts/install_launchd_wrappers.sh` (single source of truth); the duplicated wrapper/plist generation was removed and `--only app|index` was added.

## [2.5.7] - 2026-08-17

### Models & compatibility

- **Default generative model**: intent recognition and result interpretation now default to `qwen3.7-flash` instead of the soon-to-retire `qwen-turbo` (DashScope sunset on 2026-10-10).
- **Multimodal endpoint**: Qwen3.6/3.7 models are served only via DashScope’s multimodal native API; NL and interpretation (including streaming) now use `MultiModalConversation` and flatten `[{"text": ...}]` parts.
- **Thinking disabled**: generation calls set `enable_thinking=False` for stable JSON Mode and lower latency/cost.
- **Upstream error passthrough**: catch `DashScopeException` (current SDK has no `DashScopeError`) so business errors are not swallowed into a generic 502.

### Docs & tests

- INSTALL / PROJECT_MANUAL (EN & ZH) defaults aligned with code.
- Added `tests/test_llm_call_contract.py` covering endpoint, message shape, thinking flag, and error detail passthrough.

## [2.5.6] - 2026-07-08

### Search experience

- **Searches are less likely to hang**: the full pipeline—including rerank—shares the `SEARCH_TIMEOUT_SECONDS` budget; on rerank timeout or failure, results fall back to fusion order instead of blocking the service.
- **Exact keyword searches are faster**: precise-match queries skip the remote rerank step for snappier responses and no extra DashScope usage.
- **Fewer false duplicate merges**: pre-rerank dedup now compares full content, so chunks in the same file with similar openings but different bodies are kept instead of collapsed.

## [2.5.5] - 2026-06-01

### Maintenance

- **Auto-cleanup after successful full rebuild**: physically removes `rebuild_staging.db` and `rebuild_checkpoint.db` (including `-wal`/`-shm`) to reclaim disk space; failed or interrupted runs keep them for `--resume`.

## [2.5.4] - 2026-05-29

### Maintenance

- **Dropped version upgrade and legacy runtime paths**: removed `scripts/upgrade.sh` and its tests; install/manual docs now describe update via pull, reinstall deps, and `make index-full`.
- **Single config source**: business settings load only from `config.py` and code defaults (`MY_API_KEY`, `TARGET_DIR`, `PORT`, etc.); gunicorn and `run_app.sh` bind/display port from `config.py`; `apply_sdk_environment()` still injects the key for the DashScope SDK only.
- **Stricter index/retrieval contract**: embedding cache is blob-only; dense metadata is required with no `source`/`type` fallbacks; incremental deletes use `file_id` only; aggregation groups by `file_id` only.
- **Module cleanup**: removed `everythingsearch/indexer.py` and `build_index()`; scan/document build lives in `everythingsearch/indexing/document_scan.py`.
- **Scripts**: launchd metadata is required only for daemon subcommands; `dev` works without `.launchd_instance`; removed `NL_SEARCH_ENABLED` and `EMBEDDING_TEXT_TYPE_ENABLED`.

### Documentation

- README, INSTALL, PROJECT_MANUAL, OpenClaw, and the Agent Skill aligned with the new contract; `SEARCH_TOP_K` documented as the NL search default limit cap.

## [2.5.3] - 2026-05-29

### Fixes

- **`run_app.sh start`**: after full-rebuild `bootout` unloads the launchd job, `start` now `bootstrap`s then `kickstart`s instead of failing silently.

## [2.5.2] - 2026-05-29

### Fixes

- **Auto-start search service after full index**: when a launchd plist is installed, indexing completion now bootstraps and kickstarts the service even if it was stopped before rebuild; full rebuild also calls `_reload_app_service_after_indexing()` as a fallback; logs a clear manual start hint when no plist is present.

## [2.5.1] - 2026-05-29

### Indexing & storage

- **Index run lock**: `index_run_lock` (`data/index_run.lock`) blocks overlapping scheduled incremental and manual/full runs; incremental skips (exit 0), full rebuild refuses (exit 1).
- **Search service lifecycle**: full rebuild auto-suspends/restores the search service; incremental auto-restarts after writes (`app_service_control`).
- **Embedding API retry fix**: new `dashscope_embed_client` calls DashScope SDK directly, fixing 429/5xx hidden behind `KeyError: 'request'`; exponential backoff + jitter; `EmbeddingApiFatalError` when exhausted.
- **Dense batch size**: default `INDEXER_BATCH_SIZE` is now **50** (Chroma upsert outer cap); Embedding API batch size remains SDK-driven (10 for v4).
- **Rate-limit defaults**: `EMBED_RATE_RPS_LIMIT=28`, `EMBED_RATE_TPM_LIMIT=1_100_000`, `EMBED_BACKOFF_MAX_MS=60000`, aligned with official `text-embedding-v4` quota with headroom.

### Documentation

- **Technical design**: `SEARCH_ACCURACY_TECHNICAL_DESIGN` §9.1 documents DashScope official limits and client retry design.
- **INSTALL / PROJECT_MANUAL (EN & ZH)**: auto service suspend/restart, embedding limit summary, resume and lock behavior.

## [2.5.0] - 2026-05-28

> **Note**: From v2.5.0, `make index-full` performs a true full rebuild by default (wipes embedding and scan caches). Advanced flags `--keep-*`, `--resume`, and `--dry-run` ship with this release.

### Indexing & storage

- **Faster Sparse writes**: `SPARSE_INDEX_BATCH_SIZE` (default 5000), parallel jieba tokenization + single-connection bulk writes, less frequent checkpoints; `sparse_optimize` runs by default (`--skip-sparse-optimize` to skip).
- **True full rebuild by default**: `incremental --full` wipes embedding / scan caches and derived indexes unless `--keep-*` is set; `--resume` always keeps both caches and continues from checkpoint.
- **Environment prep**: `full_rebuild_environment` prints remove/keep summary before work; `--dry-run` previews only.
- **Embedding cache & limits (from v2.4)**: `embed_rate_limiter` RPS+TPM dual bucket; from v2.5.1 remote calls use `dashscope_embed_client` (see [2.5.1]).

### Documentation

- **Full-rebuild semantics**: INSTALL / PROJECT_MANUAL / README (EN & ZH) now agree—`make index-full` **by default** wipes embedding cache, scan cache, and derived indexes (true full rebuild); advanced users opt in with `--keep-embedding-cache`, `--keep-scan-cache`, or `--keep-caches`; `--resume` continues after interruption and **always keeps** both caches.
- **Technical manual**: pending settings such as `SPARSE_INDEX_BATCH_SIZE`; PROJECT_MANUAL §4.5 aligned with §6 CLI docs.
- **Agent Skill**: `skills/everythingsearch-local/SKILL.md` §9—indexing is out of scope; agents must not wipe caches on their own.
- **Makefile help**: `index-full` and `ARGS=` advanced usage notes.

## [2.4.0] - 2026-05-28

### Indexing & storage

- **Embedding upgrade**: config template defaults to `text-embedding-v4` (1024-dim) with separate `document`/`query` `text_type`; `etc/config.example.py` adds rebuild, rate-limit, and checkpoint path samples.
- **Sparse/dense split**: chunk body and `title_path` live in `sparse_index.db`; Chroma keeps minimal metadata; retrieval hydrates text via `chunk_store`.
- **Shared chunking**: new `chunk_conversion` module; full and incremental indexing share `docs_to_indexed_chunks()`.
- **Resumable full rebuild**: `rebuild_checkpoint` / `rebuild_staging` with phase resume; staging uses `sequence_no` for correct resume offsets.
- **Embedding cache & limits**: cache keys include model/dimensions/text_type/storage format; vectors stored as `blob_float32`; `embed_rate_limiter` enforces RPS+TPM with 429 backoff.
- **Failure semantics**: `build_pipeline_index()` failures make `incremental` exit with code 1 (including dense-missing full fallback), so half-finished runs are not treated as success.

### Documentation

- **README / PROJECT_MANUAL (EN & ZH)**: document v2.4.0 full-rebuild steps, `text-embedding-v4`, and new config keys.
- **Internal dev docs**: index optimization plans and runbooks moved to `dev_docs/` (gitignored, not shipped with the open-source tree).

## [2.3.8] - 2026-05-22

### Documentation

- **OpenClaw skill avoids Unicode display traps**: Updated `everythingsearch-local` so agents save search responses to a `mktemp` JSON file and parse them with Python, instead of treating terminal Chinese display glitches as corrupted data and repeating the same search.
- **Safer file-opening workflow**: Clarified that follow-up file operations must reuse the parsed `filepath` from the saved API response, with system `open` preferred for local OpenClaw actions and no filesystem search fallback while EverythingSearch is available.

## [2.3.7] - 2026-05-15

### Documentation

- **OpenClaw install now includes launchd scheduled indexing**: README Agent flow adds `./scripts/install_launchd_wrappers.sh` to register the background web service and ~30-minute incremental indexing without prompts, and clarifies when Full Disk Access is actually needed.
- **OpenClaw integration guide aligned**: `OPENCLAW_INTEGRATION` links to the README non-interactive path; environment checks bootstrap launchd before `status` / `index-svc-status`.

## [2.3.6] - 2026-05-15

### Documentation

- **README now includes an Agent non-interactive install path**: Added a copy-paste flow for OpenClaw/Agent usage that avoids `./scripts/install.sh` prompts and uses explicit venv setup, dependency install, non-interactive `config.py` updates, and health checks.
- **Fewer agent-side installation pitfalls**: Documented guardrails (always use `./venv/bin/python` and `./venv/bin/pip`, prefer absolute paths, validate `TARGET_DIR` first) to reduce path ambiguity and “installed but no indexed data” failures.
- **Integration preference guidance**: README now explicitly recommends that Agents with localhost HTTP support use `skills/everythingsearch-local/SKILL.md` and prefer `GET /api/search` for deterministic retrieval.

## [2.3.5] - 2026-05-15

### Retrieval fixes

- **Full-filename search**: Fixed a bug where queries like `茶饮行业解决方案.pptx` produced FTS clauses requiring a literal `.` token (from jieba), while the `unicode61` tokenizer never indexes punctuation — so exact filenames failed to match. `QueryPlanner` now skips tokens with no searchable characters.
- **Duplicate results**: Fixed duplicate CLI/Web entries when legacy Chroma rows lacked a stable `file_id` and the same physical file was grouped under different IDs. `FileAggregator` now groups by `filepath` first.

### Documentation

- **“File not found” troubleshooting**: Expanded the INSTALL FAQ with step-by-step checks for “not in index” vs “not on disk”.

## [2.3.4] - 2026-05-11

A handful of PDFs with embedded math symbols had been stalling `make index` around the 70% mark: pypdf would emit unpaired UTF-16 surrogates, the SQLite scan-cache write then died with `UnicodeEncodeError`, and the whole run aborted. This release strips those half-legal characters the moment a file is read, so nothing downstream ever sees them — and adds a fallback for a separate case where Chroma was silently dropping heading chunks.

### Indexing stability

- **Lone UTF-16 surrogates**: PDF/Office text extraction occasionally produces unpaired surrogates (U+D800–U+DFFF); downstream SQLite cache writes and embedding HTTP calls then fail with UTF-8 encoding errors and abort the run. They're now stripped right after a file is read. Normal characters (math letters, emoji, other SMP-plane glyphs) pass through unchanged.
- **`title_path` fallback for heading chunks**: When a document's heading list is empty or whitespace-only, Chroma rejects the upsert and the heading chunk is dropped. Heading chunks now use the same fallback chain as content chunks, falling back to the file's display name (or the note's title).

### Service management

- **App restart wait**: `make app-restart` now polls for the new PID at short intervals (up to 20s), replacing the two fixed `sleep` blocks that over-waited on fast machines and falsely flagged success as failure on slow ones.

## [2.3.3] - 2026-05-07

### Fixes & Improvements

- **Rerank model migration**: Switched the default `RERANK_MODEL` from `gte-rerank` to `qwen3-rerank` to align with upstream model deprecation.
- **Documentation alignment**: Updated `INSTALL` and `PROJECT_MANUAL` (both Chinese and English) so default rerank model docs match runtime defaults.
- **Test alignment**: Updated default model in `test_retrieval_reranking` settings fixture to keep test semantics consistent with production defaults.

## [2.3.2] - 2026-05-01

### Multi-instance & ops

- **launchd multi-instance**: Per-install directory gets a unique 12-hex suffix from `sha256(absolute path)`; separate Labels/plists for the web app and scheduled incremental indexing; wrappers live under each clone’s `scripts/`. `run_app.sh` / `Makefile` read `scripts/.launchd_instance*` so multiple installs and ports can run on one Mac.
- **Scheduled incremental logs**: `incremental_YYYY-MM-DD.log` now uses the same structured logging format as `cli.log` (no shell `stdout` redirect from the installer).

## [2.3.1] - 2026-05-01

### Fixes & Improvements

- **Installer experience**: Default install path now uses the current directory; added the welcome screen, time estimates, port-conflict handling, and macOS Full Disk Access guidance. The permission guide now copies the real Python path automatically.
- **Service management**: Added `Makefile` commands for launchd app autostart and scheduled indexing.
- **Index stability**: Fixed scan-cache `database locked` issues under concurrent access and added timeout protection to incremental file reads.
- **Progress reporting**: Fixed inaccurate full/incremental indexing progress across multiple phases. Dense writes now report chunk progress instead of repeatedly showing `100%` near the end of first indexing.
- **Pipeline fix**: Restored the missing `Document` import in the full pipeline indexer.

## [2.3.0] - 2026-04-30

### 🚀 Performance

- **Full pipeline parallelization**: Adaptive CPU-core-aware worker pool (`max(4, cpu-1)`) for file scanning; incremental indexing split into parallel read+chunk and sequential write phases; Document→Chunk conversion parallelized. ~2× faster full rebuild, 3-5× faster incremental on a 12-core Mac.
- **Office document size caps**: PDF (50 pages), docx (500 paragraphs / 20 tables), xlsx (2000 rows), pptx (50 slides) — prevents oversized files from stalling the entire pipeline.

### 🐞 Fixes

- **Subprocess pipe deadlock**: Fixed `multiprocessing.Queue` pipe buffer deadlock when reading office documents (call `q.get()` before `p.join()`); timeout reduced to 10s.
- **Ctrl+C graceful shutdown**: All index entry points (full, incremental, CLI) now handle KeyboardInterrupt cleanly without traceback leaks.

### 📘 Docs

- **Design doc**: Added `dev_docs/parallel-indexing-plan.zh-CN.md`.
- **`PROJECT_MANUAL`**: Updated office-document timeout description.

## [2.2.2] - 2026-04-29

### Fixes & improvements

- **Index progress and cost hints**: Full rebuilds and incremental updates now print file scale, estimated chunks, estimated tokens, and estimated duration before work starts; long runs log key progress every 30 seconds and end with a short summary.

## [2.2.1] - 2026-04-28

### Fixes & improvements

- **Search pipeline**: Fix inverted relevance percentage; apply `SCORE_THRESHOLD` after aggregation only when rerank scores exist (skip on RRF-only fallback); implement `AGG_EXACT_BONUS` for query-in-content (query length ≥ 2); add aggregation tests.
- **Health**: Vector DB document count now reads Chroma `local_files` collection count.

## [2.2.0] - 2026-04-27

The project keeps shipping updates across releases. To help users on older installs upgrade smoothly to the latest version, I've added an automated upgrade script so you can one-click upgrade your local project to the newest bits and pick up the latest features without a painful manual merge.

### 🚀 One-Click Upgrade

- **`scripts/upgrade.sh`** (macOS): Defaults to probing `~/Documents/code/EverythingSearch`, and accepts an explicit path to your old install. It classifies the upgrade scenario from on-disk layout (legacy Chroma layout, whether the FTS5 sparse index already exists, and so on), `rsync`s new code into the old tree while preserving `config.py` and `data/` until backup and merge are done, snapshots critical files under `upgrade_backups_<timestamp>/`, regenerates `config.py` from the new `etc/config.example.py` with parsed values for `MY_API_KEY`, `TARGET_DIR`, and MWeb-related fields, then cleans incompatible vector stores or only scan caches depending on the scenario, reinstalls dependencies from `requirements/base.txt`, refreshes launchd wrappers, and optionally guides you through a foreground full reindex with `caffeinate` to prevent sleep.

### 📘 Documentation

- **`INSTALL` / `INSTALL.en`**: Adds a full "Version upgrade" section (prep work, command examples, step-by-step walkthrough, post-upgrade checks, and FAQs) and lists `upgrade.sh` in the file manifest.
- **`README` / `README.zh-CN`**: Adds a short version-upgrade section with a pointer to the install guide for the full walkthrough.
- **`PROJECT_MANUAL` / `PROJECT_MANUAL.en`**: Supplements the manual with upgrade steps aligned to the script, so readers who already went through the technical manual can line up their actions with the same path.

## [2.1.2] - 2026-04-27

Many macOS users can get confused by prompts like "Python wants to access data from other apps": this is not a broken build. When background jobs do not have Full Disk Access, macOS blocks each scheduled indexing run with a permission gate. This patch writes the guidance into the install docs and prints the exact paths and steps directly in the installer flow, so users are much less likely to get stuck. No functional search code changed; this is purely a documentation and installation UX hardening pass.

### 📘 Documentation & Install Guidance

- **Install docs**: Added a required **Full Disk Access** section to `INSTALL` - how to print the real Python path from the current venv, why `/bin/bash` must also be added, how to jump straight to the privacy panel from Terminal, and why Homebrew micro-version upgrades may require re-authorization due to path changes.
- **`scripts/install.sh`**: If launchd background services are selected during installation, the script now prints a prominent step-by-step guide at the end, prompts to open the Full Disk Access settings page, and echoes the current interpreter path so users do not have to guess.
- **`scripts/install_launchd_wrappers.sh`**: Adds a short reminder at the end that points users to `INSTALL` and System Settings, so users running only the wrapper installation still see the guidance.

## [2.1.1] - 2026-04-27

After releasing the new architecture a few days ago, I still encountered a few bugs during my own use. This minor release focuses on fortifying the robustness of the underlying retrieval Pipeline, while patching a few deeply hidden edge-case bugs. The overall experience is much "smoother" now, so I highly recommend everyone grab this quick update.

### 🚀 Core Optimizations

- **True Anti-Hang Single-Path Timeout (BUG-004)**: Previously, the `with ThreadPoolExecutor` context block looked elegant, but if an LLM or retrieval API completely hung due to network issues, the main thread would still get dragged into a blocking wait upon exiting the `with` block. This time, I abandoned the implicit context manager in favor of direct lifecycle control (`shutdown(wait=False)` + force cancelling pending tasks). It truly returns immediately when the time is up, so you'll never have to worry about a single anomalous path dragging down the entire query again.
- **Structural Semantic Chunking for Markdown (BUG-007)**: When processing `.md` files or exported MWeb notes before, mechanically chopping text by length caused chunks to indiscriminately inherit *all* headings in the document. I've now brought in LangChain's `MarkdownHeaderTextSplitter`. Text chunks now accurately carry their own specific H1-H6 heading hierarchy, bumping the contextual understanding during vector searches up a solid tier.

### 🐞 Regression Fixes

- **Fixed missing SQLite transactions**: During the dual-writer architecture rewrite, I missed wrapping the `cursor.executemany` operations inside a transaction block, causing bulk operations to miss out on native atomicity and performance optimizations. These are now strictly wrapped within the `with conn:` context.
- **Fixed broken "filler word" stripping in intent recognition**: To prevent injection risks, I previously slapped on a full `html.escape` a bit too hastily. This ended up escaping characters needed for Regex matching, breaking the intelligent search's ability to strip out conversational filler words (like "please find me..."). It's now been dialed back to only filter `<` and `>`, keeping things safe without damaging the business logic.
- **Fixed ghost entries in incremental indexing**: Previously, when the incremental scanner detected a modified file, the old SQLite FTS records weren't being cleaned up, causing duplicate ghost snippets in search results. I've now made sure that updating a file thoroughly uproots the old entries first.

## [2.1.0] - 2026-04-25

I've been playing around with LLM agents like OpenClaw lately, and I realized that letting them directly search my local files would be incredibly powerful! So in this release, I added a command-line interface to the main program, turning it into a robust local file search plugin for agents.

### 🚀 New Features

- **A Super Brain for Agents (CLI)**: You can now use the `python -m everythingsearch search "query" --json` command to get clean, machine-readable JSON search results straight to the terminal.
- **Out-of-the-box OpenClaw Integration Guide**: To make it easy for beginners, I wrote a tutorial on exactly how to configure the "System Prompt" for OpenClaw. Just copy and paste, and your agent instantly gains "local eyes"!
- **Backward-compatible Command Dispatching**: Refactored the command entry point in `__main__.py`. It has zero impact on your existing `make app` commands or background services, so you can upgrade safely.

## [2.0.0] - 2026-04-25

This is the biggest evolution since EverythingSearch was born. During my own heavy daily use, I found that relying purely on vector search wasn't precise enough when looking for specific filenames, and the old UI wasn't quite smooth enough. So, I decided to completely rewrite the underlying search architecture and the frontend UI. For those who want to fork and hack on it, the codebase structure is much more comfortable to work with now.

### 🚀 Experience Upgrades

- **Brand New Conversational UI**: I rebuilt the Web UI to have a conversational style similar to DeepSeek. The search box now supports multi-line input and features a handy toolbar at the bottom. You can easily toggle "AI Mode" on and off, making the whole search and reading experience much more modern and immersive.
- **Transformed Search Accuracy**: I used to run into issues where search results weren't ranked correctly. This time, I introduced a mature architecture: "Multi-way Retrieval + RRF Fusion + LLM Reranking". Combined with the new SQLite FTS5 sparse index, the hit rate and ranking quality have improved drastically, whether you're searching for exact filenames or fuzzy document content.

### 🛠 Architecture & Tech Evolution

- **Complete Retrieval Core Refactor**: I deleted the bloated monolithic file and split the core search logic into a standard retrieval pipeline (`retrieval.pipeline`). It now includes query planning, multi-way retrieval, score fusion, file-level aggregation, and full integration with Rerank models. It's highly extensible and fun to play with.
- **Code Cleanup & Tech Debt Reduction**: I cleaned up leftover test scripts and redundant logs from the early days. I further isolated `app.py`'s routing duties and request interception boundaries, and fixed dependency issues broken during the refactor. The project structure is incredibly clear now, perfect for anyone looking to fork and mod it.

## [1.5.2] - 2026-04-23

This release mainly fixes a minor annoyance I encountered myself: "The file is indexed, so why can't I find it on the page yet?"

### 🐞 Bug Fixes

- **Cache invalidates properly now**: Previously, the search result cache didn't refresh when the index updated. Now, whenever index data changes (whether via a manual `make index` or the scheduled background job), the search cache immediately invalidates. You'll instantly see your latest files.
- **Exact mode behaves better**: Fixed a bug where the backend wasn't correctly receiving and processing "Exact Mode" requests from the Web UI. Now, a normal search initiated by hitting Enter will reliably prioritize literal matches in filenames and paths.

## [1.5.1] - 2026-04-13

To make simple file searches faster, I separated the functional entries on the UI.

### 🚀 New Features

- **Search modes are finally split**: I added a standalone "AI Mode" toggle in the search box. By default, hitting Enter triggers a lightning-fast keyword exact search. When you only remember the vague meaning of something, you can click "AI Mode" to let the LLM help you find it.
- **Localized quick stat prompts**: During normal keyword searches, we no longer wait around for the cloud LLM to generate a "smart interpretation." Instead, the frontend quickly prompts "Found X related results for you," instantly speeding up the response time for normal searches.

## [1.5.0] - 2026-04-08

In this version, I officially introduced LLM "intent understanding" into the main search pipeline. As long as you have a DashScope Key configured, the system will automatically guess what you're trying to search for. It's starting to feel more and more like a "smart assistant."

### 🚀 New Features

- **Search files with natural language**: You can now speak to it plainly. The system translates your plain text into structured query conditions. If the model realizes you're actually looking for a specific file, it automatically triggers `exact_focus` to take the exact-search shortcut. I also optimized the cache keys to isolate different search modes.

### 🐞 Bug Fixes

- Fixed an issue where the "Guess you're looking for" badge was randomly assigned. It now only shows up on the most relevant, top-ranked result.
- Fixed a bug where, during consecutive searches, the "smart interpretation" from the previous round would bleed into the new search.
- Added fault tolerance to backend endpoints. If it receives weird JSON data, it will gently return a 400 instead of crashing the service with a 500.

## [1.4.0] - 2026-04-01

This was a massive overhaul of the underlying infrastructure. I thoroughly cleaned up the code and natively integrated MWeb notes, which I use all the time.

### 🚀 New Features

- **Zero-config MWeb integration**: Finally, no more wrestling with tedious export scripts. Now, just set `ENABLE_MWEB=True` in the config, and the program automatically takes over scanning and indexing your MWeb library. Truly out-of-the-box.
- **Config and infrastructure standardization**: Introduced strongly-typed `settings.py` to consolidate environment variables and configs that used to be scattered everywhere, complete with fallback handling.
- **Decoupled core modules**: Extracted all the logic that used to be crammed into the routing file into standalone services (`services/`). File management, search concurrency, and health checks all have their own specific jobs now. It looks so much cleaner.

### 🛡 Security & Stability

- **Strict request validation**: Shipped `request_validation.py`, so you no longer have to worry about illegal search requests crashing the backend.
- **Path traversal prevention**: Added strict rules to the low-level `file_access.py`. Any attempt to read files outside the indexed directories is ruthlessly blocked, keeping the local host secure.

## [1.3.3] - 2026-03-31

### 🛠 Improvements

- **Makefile additions**: Added a `make help` target, so it's easy to look up commands when you forget them.
- **Documentation cleanup**: Added English UI design documentation and aligned variable descriptions across various supporting docs and tables.

## [1.3.2] - 2026-03-31

### 🚀 UI Experience

- **A fresh coat of paint**: Revamped the visuals and interactions of the search page. Borrowed design guidelines from Apple and Google to optimize typography, the pill-shaped search box, focus feedback, filter cards, and button sizes. Supported system-level reduced motion settings. Overall, it looks much cleaner and more modern without breaking existing API behavior.

## [1.3.1] - 2026-03-27

### 🐞 Bug Fixes

- **Fixed a ChromaDB upgrade disaster**: Upgraded `chromadb` to 1.5.5. Previously, under the new Python 3.14 and Pydantic 2, the old Chroma would throw a bunch of type inference errors and break the incremental indexer. Switched to Pydantic v2 validators, and everything is back to normal.

## [1.3.0] - 2026-03-26

### 🛠 Improvements

- **Bilingual documentation bundle**: Completed bilingual (English/Chinese) versions of all core docs (including README, install guides, tech manual, and changelog) with toggle links at the top. Should be much friendlier for folks used to reading English docs.
- **Entry point cleanup**: Standardized `README.md` as the English entry and `README.zh-CN.md` as the Chinese entry, killing off redundant files.

## [1.2.3] - 2026-03-26

### 🛠 Improvements

- **Fixed script launch errors**: Changed all relative imports in the incremental indexing script to absolute imports, fixing the occasional `ImportError` when running the script directly.
- **Added Makefile shortcuts**: Added a Makefile to the root directory. Now you can just run `make app` or `make index` to start the service, check status, or run indexing, instead of typing out long script paths every time.

## [1.2.1] - 2026-03-23

### 🛠 Improvements

- **Logs finally rotate daily**: The old, ever-growing single log file was way too inelegant. Configured Gunicorn's rotation strategy so app and error logs split daily (kept for 90 days). Launchd daemon outputs now write daily as well.
- Added daily log rotation support for dev mode too.
- **Note**: Upgraders remember to re-run `scripts/install_launchd_wrappers.sh` to update the background daemon.

## [1.2.0] - 2026-03-23

### 🛠 Architecture Tweaks

- **Moved code around**: Reorganized the project layout. Docs went into `docs/`, scripts into `scripts/`, all business code into `everythingsearch/`, and cache/data unified into `data/`. The structure looks much better now.
- **Standardized entry points**: Unified all launch commands to standard module launches like `python -m everythingsearch.app`.
- Changed frontend icon referencing so it doesn't hardcode static paths anymore.

## [1.1.0] - 2025-03-23

### 🚀 New Features

- **Health status probe**: Added a `GET /api/health` endpoint to easily check how the vector db is doing, document counts, and memory cache footprint (just don't expose it to the public internet).
- **Manual cache clear endpoint**: Added `POST /api/cache/clear`. If you just finished indexing and don't want to restart the service, one click instantly clears the query cache.
- **Added timeout protection to search**: Used system alarms to add a ~30-second timeout to single searches, preventing deadlocks or slow queries from freezing the process.
- **Refactored Embedding cache**: Switched to SQLite WAL mode and connection pooling, massively improving query and write performance.

## [1.0.0] - Previously

The initial public release. Implemented local file semantic search based on ChromaDB, incremental indexing, and a minimalist Web UI. This is where the dream started.
