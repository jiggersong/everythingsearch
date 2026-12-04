# 更新日志 (Changelog)

[English](CHANGELOG.en.md) | [中文](CHANGELOG.md)

## [2.6.0] - 2026-12-04

> 本次版本聚焦三件事：**把索引占用降下来、把增量索引做稳、把搜索链路变得可观察**。默认稠密后端从 Chroma 切换为本地精确索引，并伴随一次索引格式升级；在同一份资料（5,935 个文件 / 61,697 个文档片段）上，索引与缓存从 **1.93 GiB 降到约 279 MiB（-85.6%）**，本地稠密召回从“近似”变为“精确”。

### 亮点

- **索引不再“吃硬盘”**：同一份资料，索引与缓存从 1.93 GiB 降到约 279 MiB；长期使用不再需要频繁清理 `data/`。
- **搜索更快、更准**：本地稠密召回单次约 6 ms（旧 Chroma 约 500 ms），返回精确 Top-K，而不是近似结果。
- **增量更稳**：解析失败不会再删掉旧索引；`rsync`/备份恢复这类“mtime 没变但内容变了”的文件也能识别。
- **可观察、可维护**：搜索链路日志和请求耗时落盘；新增 `make index-gc`，一条命令完成缓存回收与数据库整理。

### 解决了什么问题

| 之前的痛点 | 现在的表现 |
| --- | --- |
| 索引/缓存占用大（实测 1.93 GiB），备份、换机、磁盘告警都难受 | 约 279 MiB（同一索引规模），约 -85.6% |
| 向量库需要容量/墓碑/元数据维护，删文件后空间不回收 | 稠密索引是本地精确矩阵，向量只存一份；删文件即失效，不需要维护 ANN 结构 |
| 增量修改/新增文件时逐 chunk 删除 FTS，文件一多就慢 | 按行定位删除，77 个 chunk 的文件从约 3.9 s 降到约 5 ms |
| 解析失败会“先删旧索引”，文件可能直接搜不到 | 先读成功再删旧；失败保留旧索引，下一轮重试 |
| `mtime` 不变但内容变了（rsync/备份恢复）会被漏掉 | mtime + size 双条件判断，旧状态库自动回填 |
| 搜索链路日志看不到，慢查询无法定位 | `logs/app_info.log` + 访问日志耗时 |
| 缓存/索引长期只增不减，缺少维护入口 | `make index-gc`（GC + VACUUM + FTS optimize） |

### 新增与改进

**更省的本地索引**
- 稀疏索引不再重复保存一份分词正文；删除改为按行定位，`sparse_index.db` 387 → 138 MiB。
- 稠密索引默认使用本地精确索引（`DENSE_BACKEND="flat"`），向量统一存放在 `embedding_cache.db`，服务启动时加载；Chroma 保留为可选回退（`DENSE_BACKEND="chroma"`）。
- 向量缓存支持 float16 + 16 KB 页（`EMBED_VECTOR_STORAGE_FORMAT="blob_float16"`），解析缓存使用压缩存储；缓存占用从 589 MiB 降到约 123 MiB，解析缓存从 400 MiB 降到约 15 MiB。

**更快、更准的本地搜索**
- 稠密召回从近似 ANN 变为精确矩阵检索，Top-K 结果与旧版 A/B 重合 9–10/10；差异来自旧版近似漏召回。
- source / 日期 / 路径过滤在本地索引上直接完成；日期区间过滤修复了旧版在 Chroma 下会报错的问题。

**更稳的增量索引**
- 先读后删：解析失败保留旧索引，状态库不更新，下一轮自动重试。
- 变更检测加入 size；旧状态库 `size` 为空时自动回填。
- 不再逐 chunk 删除 FTS；Sparse 删除失败不再只告警。
- 新增 `make index-gc`：embedding cache GC + scan/sparse VACUUM + FTS optimize；默认 dry-run，`ARGS="--apply"` 执行（会短暂暂停服务）。

**可观察性**
- `everythingsearch` 的链路日志（QueryPlan / Recall / Fusion / 本地索引构建）落盘到 `logs/app_info.log`。
- 访问日志增加请求耗时，便于定位慢查询。

**配置与迁移**
- 新增 `DENSE_BACKEND`（`flat` / `chroma`）和 `EMBED_VECTOR_STORAGE_FORMAT`（`blob_float16` / `blob_float32`）配置项。
- 新增迁移脚本：`migrate_sparse_fts_contentless.py`、`migrate_embedding_cache_float16.py`、`rebuild_dense_from_cache.py`（Chroma 回退用）。
- `INSTALL` / `README` 增加 SQLite ≥ 3.43 的硬性约束与自查命令；`install.sh` 在安装前强制检查。

### 升级说明（从 2.5.8）

1. **SQLite 版本**：需要 3.43+。自查：`python -c "import sqlite3; print(sqlite3.sqlite_version)"`；`install.sh` 会强制检查，手动安装请先确认。
2. **稀疏索引格式升级**：旧版全文索引需要迁移，二选一：
   - 停服务后运行 `./venv/bin/python scripts/migrate_sparse_fts_contentless.py --apply`（约 40 秒，不重新解析/embed）；
   - 或直接 `make index-full` 重建。
3. **向量格式（可选）**：想用 float16 省磁盘：
   - 停服务，运行 `./venv/bin/python scripts/migrate_embedding_cache_float16.py --apply`；
   - 把 `config.py` 的 `EMBED_VECTOR_STORAGE_FORMAT` 改为 `"blob_float16"`。
   - 不迁移就保持 `"blob_float32"`，功能不受影响。
4. **Chroma 目录**：默认不再创建 `data/chroma_db`；如果之前有，可在确认新索引正常后删除。切回 `DENSE_BACKEND="chroma"` 需要 `make index-full` 重建。
5. **首次启动**：服务会从 `sparse_chunks` + `embedding_cache` 构建本地精确索引，约 0.5–1 秒；`/api/health` 的 `document_count` 仍为 61,697。

### 兼容性与回滚

- 迁移脚本都会先备份（`*.bak`）、校验数量/抽样后再替换；失败可用备份回滚。
- 旧 `config.py` 可继续使用：`DENSE_BACKEND` / `EMBED_VECTOR_STORAGE_FORMAT` 缺省时分别回落到 `flat` / `blob_float32`；不迁移向量格式不影响功能。
- 回滚到 2.5.8 的代码需要同时恢复索引格式（旧代码不认新的稀疏索引和本地稠密索引），建议用迁移前的备份，或用旧代码执行 `make index-full` 重建。

### 验证

- 392 项自动化测试通过。
- 真实数据：5,935 个文件、61,697 个 chunk；索引 + 缓存 1,932 MiB → 278.8 MiB。
- 4 条真实查询 + source/date/path/exact/filename 过滤回归通过；`/api/health` 200。

## [2.5.8] - 2026-11-30

### 稳定性（2026-11-20 服务不可用事故整改）

- **启动自检**：launchd 启动入口在拉起 gunicorn 之前校验安装位置（不得位于 iCloud 同步 / TCC 保护目录）、解释器、关键源码可读、`data/` 无 dataless 文件、磁盘余量 ≥ 2GB；失败时以 `FATAL[74/75/78] + 处置建议` 写一行日志（此前只剩埋在 10MB 日志里的 traceback）。
- **索引留证**：增量索引 wrapper 不再 `exec`（旧写法会丢失退出码，launchd 永远看到 0），stdout/stderr 全部落到 `~/Library/Logs/EverythingSearch/index_*.log`，失败时弹桌面通知。
- **索引根目录漂移守卫**：`TARGET_DIR` 里的目录改名或消失时立刻告警，而不是安静地只索引剩下的目录（2026-11-30 的"个人/行业/技术 → me"就是这个形态）。
- **外部健康探针**：新增独立 launchd job（每 60 秒）请求 `/api/health`，健康状态翻转时桌面通知。它不依赖服务进程自身，进程根本没起来时也能发现。
- **`/api/health` 语义收紧**：降级时返回 503（此前恒 200）；新增 `storage` 分项（`free_bytes` / `dataless_files` / `sparse_readable`）；Chroma 客户端改为进程级复用，探针每分钟调用不再反复建客户端。
- **plist 加固**：`ThrottleInterval=30`（崩溃退避）、`ExitTimeOut=20`、日志集中到 `~/Library/Logs/EverythingSearch`；安装脚本自动清理入口已失效的僵尸实例与旧版固定 Label。
- **重启改为 bootout + bootstrap**：`launchctl kickstart -k` 同样受 `ThrottleInterval` 节流（实测刚启动后重启会让服务停机 26 秒），改为显式卸载再装载，停机约 2-4 秒；卸载超时自动退回 kickstart，不会把服务留在停止态。
- **重启检测区分故障类型**：服务已响应但自检不通过时报"服务已启动但健康检查未通过（storage=…）"，不再与"重启超时"混成一句。

### 索引范围

- **扫描器排除依赖/构建目录**：新增 `INDEX_EXCLUDE_DIRS`（默认 `node_modules`、`dist`、`build`、`target`、`vendor`、`__pycache__`、`.venv`、`venv`、`.next`、`.cache`），避免把机器生成内容整包向量化、既烧 token 又污染检索结果。

### 安装

- `install.sh` 的 launchd 安装改为转交 `scripts/install_launchd_wrappers.sh`（唯一事实来源），删除脚本内重复的 wrapper/plist 生成逻辑；新增 `--only app|index` 供交互式安装按需安装。

## [2.5.7] - 2026-08-17

### 模型与兼容

- **默认生成模型切换**：意图识别与结果解读默认由即将下线的 `qwen-turbo` 改为 `qwen3.7-flash`（应对百炼 2026-10-10 下线计划）。
- **多模态端点适配**：Qwen3.6/3.7 系列在 DashScope 原生 API 仅由多模态端点提供服务；NL / 解读（含流式）改为 `MultiModalConversation`，并统一处理分段 `[{"text": ...}]` 内容。
- **关闭思考模式**：生成调用统一传 `enable_thinking=False`，保证 JSON Mode 稳定并降低延迟与费用。
- **上游错误透传**：异常捕获改为 `DashScopeException`（当前 SDK 无 `DashScopeError`），避免业务异常被吞掉后只剩笼统 502。

### 文档与测试

- INSTALL / PROJECT_MANUAL（中英文）默认模型说明与代码对齐。
- 新增 `tests/test_llm_call_contract.py`，锁定端点、消息格式、思考开关与错误详情透传。

## [2.5.6] - 2026-07-08

### 搜索体验

- **搜索更不容易卡住**：整次搜索（含精排）统一受 `SEARCH_TIMEOUT_SECONDS` 约束；精排超时或失败时自动退回融合排序，不再长时间阻塞服务。
- **关键词精确搜索更快**：开启精确匹配时跳过远端精排，响应更稳定，也不额外消耗 DashScope 额度。
- **相似片段不再误合并**：精排前去重改为按完整内容判断，同一文件里开头相似但正文不同的段落不会被错误合并，结果更完整。

## [2.5.5] - 2026-06-01

### 维护

- **全量重建临时文件自动清理**：成功完成后物理删除 `rebuild_staging.db` 与 `rebuild_checkpoint.db`（含 `-wal`/`-shm`），释放磁盘空间；失败或中断时仍保留以供 `--resume` 续跑。

## [2.5.4] - 2026-05-29

### 维护

- **移除版本升级与历史兼容**：删除 `scripts/upgrade.sh` 及对应测试；安装/手册改为「拉代码 + 按需重装依赖 + `make index-full`」更新路径。
- **配置单一来源**：业务配置仅从 `config.py` 与代码默认值加载（`MY_API_KEY`、`TARGET_DIR`、`PORT` 等）；`gunicorn` / `run_app.sh` 端口展示与绑定均读 `config.py`；保留 `apply_sdk_environment()` 向 DashScope SDK 注入密钥。
- **索引与检索契约收紧**：`embedding_cache` 仅 `vector_blob` schema；稠密检索 metadata 必填、禁止 `source`/`type` 回退；增量删除仅按 `file_id`；文件聚合仅按 `file_id` 分组。
- **模块收口**：删除 `everythingsearch/indexer.py` 与 `build_index()`；扫描/建文档逻辑迁入 `everythingsearch/indexing/document_scan.py`。
- **脚本**：`run_app.sh` 的 launchd 元数据校验仅作用于常驻子命令；`dev` 无需 `.launchd_instance`；移除 `NL_SEARCH_ENABLED`、`EMBEDDING_TEXT_TYPE_ENABLED` 配置项。

### 文档

- README / INSTALL / PROJECT_MANUAL / OpenClaw / Agent Skill 同步上述契约；修正 `SEARCH_TOP_K` 为 NL 搜索默认条数说明。

## [2.5.3] - 2026-05-29

### 修复

- **`run_app.sh start`**：全量重建 `bootout` 后 launchd 任务未加载时，`start` 会先 `bootstrap` 再 `kickstart`，不再静默失败。

## [2.5.2] - 2026-05-29

### 修复

- **全量索引后自动启动搜索服务**：若本机已安装 launchd plist，索引完成（含重建前服务已停止）后也会 `bootstrap` + `kickstart` 拉起服务；全量成功路径补充 `_reload_app_service_after_indexing()` 兜底；无 plist 时输出明确的手动启动提示。

## [2.5.1] - 2026-05-29

### 索引与存储

- **索引互斥锁**：`index_run_lock`（`data/index_run.lock`）防止定时增量与手动/全量并发；增量冲突 skip（exit 0），全量冲突拒绝（exit 1）。
- **搜索服务生命周期**：全量重建自动暂停/恢复搜索服务；增量完成后自动 restart（`app_service_control`）。
- **Embedding API 重试修复**：新增 `dashscope_embed_client`，直连 DashScope SDK，修复 429/5xx 被 `KeyError: 'request'` 掩盖的问题；指数退避 + 抖动，耗尽后 `EmbeddingApiFatalError`。
- **Dense 批大小**：`INDEXER_BATCH_SIZE` 默认改为 **50**（Chroma upsert 外层批大小上限）；Embedding API 单批仍由 SDK 决定（v4 为 10）。
- **限速默认值**：`EMBED_RATE_RPS_LIMIT=28`、`EMBED_RATE_TPM_LIMIT=1_100_000`、`EMBED_BACKOFF_MAX_MS=60000`，对齐官方 `text-embedding-v4` 配额并留余量。

### 文档

- **技术方案**：`SEARCH_ACCURACY_TECHNICAL_DESIGN` §9.1 记录 DashScope 官方限速与客户端重试设计。
- **INSTALL / PROJECT_MANUAL（中英文）**：索引服务自动停启、Embedding 限速摘要、续跑与互斥锁说明。

## [2.5.0] - 2026-05-28

> **说明**：v2.5.0 起 `make index-full` 默认真·全量（删除 embedding / scan 缓存）；高阶参数 `--keep-*` / `--resume` / `--dry-run` 已随代码发布。

### 索引与存储

- **Sparse 写入加速**：`SPARSE_INDEX_BATCH_SIZE`（默认 5000）、并行 jieba 分词 + 单连接 bulk 写入、checkpoint 降频、`sparse_optimize` 默认执行（`--skip-sparse-optimize` 可跳过）。
- **真·全量默认**：`incremental --full` 默认删除 embedding / scan 缓存及派生索引；`--keep-embedding-cache`、`--keep-scan-cache`、`--keep-caches` 显式保留；`--resume` 强制保留两类缓存并续跑。
- **环境清理**：`full_rebuild_environment` 在全量开始前打印将删除/保留路径摘要；`--dry-run` 仅预览。
- **Embedding 缓存与限速（v2.4 延续）**：`embed_rate_limiter` RPS+TPM 双桶；v2.5.1 起远端调用改经 `dashscope_embed_client`（见 [2.5.1]）。

### 文档

- **全量重建语义**：INSTALL / PROJECT_MANUAL / README（中英文）统一为——`make index-full` **默认**删除 embedding cache、scan cache 及派生索引（真·全量）；高阶用户通过 `--keep-embedding-cache`、`--keep-scan-cache`、`--keep-caches` 显式保留；`--resume` 中断续跑且**强制保留**两类缓存。
- **技术手册**：补充 `SPARSE_INDEX_BATCH_SIZE`、`SPARSE_CHECKPOINT_INTERVAL` 等待生效配置项；PROJECT_MANUAL §4.5 与 §6 对齐 CLI 说明。
- **Agent Skill**：`skills/everythingsearch-local/SKILL.md` 增加 §9，明确索引构建不在 Skill 范围内、不擅自 wipe 缓存。
- **Makefile help**：`index-full` 与 `ARGS=` 高阶用法说明。

## [2.4.0] - 2026-05-28

### 索引与存储

- **嵌入模型升级**：配置模板默认 `text-embedding-v4`（1024 维），支持 `document`/`query` 双 `text_type`；`etc/config.example.py` 增加索引重建、限速与 checkpoint 路径示例。
- **稀疏/稠密分工**：正文与 `title_path` 以 `sparse_index.db` 为权威；Chroma 仅存最小 metadata，检索时经 `chunk_store` 回填正文。
- **共享切分逻辑**：新增 `chunk_conversion`，全量与增量共用 `docs_to_indexed_chunks()`，避免行为漂移。
- **全量重建可续跑**：`rebuild_checkpoint` / `rebuild_staging` 支持阶段断点；staging 使用 `sequence_no` 保证续跑偏移正确。
- **Embedding 缓存与限速**：缓存键纳入模型/维度/text_type/存储格式；向量以 `blob_float32` 存储；`embed_rate_limiter` 提供 RPS+TPM 双桶与 429 退避。
- **失败语义**：`build_pipeline_index()` 失败时 `incremental` 以退出码 1 终止（含 Dense 缺失触发全量重建失败），避免半完成状态被当作成功。

### 文档

- **README / PROJECT_MANUAL（中英文）**：补充 v2.4.0 全量重建流程、`text-embedding-v4` 与配置项说明。
- **开发过程文档**：索引优化方案、runbook 等移至仓库内 `dev_docs/`（已 gitignore，不随开源发布）。

## [2.3.8] - 2026-05-22

### 文档

- **OpenClaw Skill 避免 Unicode 显示误判**：更新 `everythingsearch-local`，要求 Agent 将搜索响应写入 `mktemp` 生成的 JSON 文件并用 Python 解析，避免把终端中文显示异常误判为数据损坏后重复搜索。
- **文件打开流程更稳**：明确后续文件操作必须复用已保存 API 响应中解析出的 `filepath`；OpenClaw 本机操作优先使用系统 `open`，EverythingSearch 可用时不得回退到文件系统搜索。

## [2.3.7] - 2026-05-15

### 文档

- **OpenClaw 安装补全 launchd 定时索引**：README Agent 非交互流程增加 `./scripts/install_launchd_wrappers.sh`，自动注册 Web 常驻服务与约每 30 分钟增量索引，并说明与「完全磁盘访问」的区别（常规 `TARGET_DIR` 一般无需手动授权）。
- **OpenClaw 接入指南对齐**：`OPENCLAW_INTEGRATION` 链至 README 无交互安装，环境自检改为先注册 launchd 再 `status` / `index-svc-status` 验证。

## [2.3.6] - 2026-05-15

### 文档

- **README 增加 Agent 非交互安装指南**：新增面向 OpenClaw/Agent 的无交互安装流程，明确不要依赖 `./scripts/install.sh` 的终端交互，改为虚拟环境创建、依赖安装、`config.py` 无交互写入与健康检查的可复制命令链。
- **降低 Agent 安装误判**：补充 Agent 执行约束（固定使用 `./venv/bin/python` 与 `./venv/bin/pip`、尽量使用绝对路径、预校验 `TARGET_DIR`），减少自动化安装时的路径歧义与“安装成功但索引无数据”问题。
- **接入路径建议**：在 README 中显式提示，具备 localhost HTTP 能力的 Agent 可优先参考 `skills/everythingsearch-local/SKILL.md` 并使用 `GET /api/search` 做稳定检索。

## [2.3.5] - 2026-05-15

### 检索修复

- **完整文件名搜索**：修复 Web/CLI 输入带扩展名的完整文件名（如 `茶饮行业解决方案.pptx`）时，FTS 查询会把 jieba 切出的纯标点 token（如 `.`）当作必须命中项，而 `unicode61` 分词器不会索引标点，导致反而搜不到。现已在 `QueryPlanner` 中跳过不含可检索字符的 token。
- **结果重复展示**：修复旧版 Chroma 数据缺少稳定 `file_id` 时，同一物理文件按不同 `file_id` 分组、在 CLI/Web 结果里重复出现的问题。`FileAggregator` 现优先按 `filepath` 归并。

### 文档

- **搜不到文件的排查**：在 `INSTALL` 常见问题中补充「索引未收录」与「磁盘路径不存在」的分步自检说明。

## [2.3.4] - 2026-05-11

跑 `make index` 偶尔会被一两个 PDF 卡死在七成进度——pypdf 从带数学符号的页面里抽出孤立的 UTF-16 代理项，写扫描缓存那一步 UTF-8 顶回来一个 `UnicodeEncodeError`，整条索引就这么停了。这版把这种"半合法"字符在读完文件那一刻就剥掉，下游再也碰不到；顺手补了另一类被 Chroma 默默跳过的 heading 块兜底。

### 索引稳定性

- **孤立 UTF-16 代理项**：PDF/Office 文本提取偶尔会输出未配对的 surrogate（U+D800–U+DFFF），后续无论是写 SQLite 还是发 Embedding HTTP 请求，都会因 UTF-8 编码失败而中断整条索引。读完文件第一时间剥掉，正常字符（含数学字母、emoji 等 SMP 平面字符）保持原样。
- **heading 块的 `title_path` 兜底**：当文档提取出的标题列表全空白或只含空字符串时，Chroma 会拒收并跳过整块；现在走与 content 块同一条兜底链，自动用文件名（笔记则取笔记标题）填上。

### 服务管理

- **应用重启等待**：`make app-restart` 改用至多 20s 的短间隔轮询新 PID，告别两段固定 `sleep` 在快机上多等、在慢机上误判失败的体验。

## [2.3.3] - 2026-05-07

### 修复与改进

- **Rerank 模型切换**：默认 `RERANK_MODEL` 从 `gte-rerank` 切换为 `qwen3-rerank`，以适配上游模型下线计划。
- **文档对齐**：同步更新 `INSTALL` 与 `PROJECT_MANUAL`（中英文）中的默认精排模型说明，避免文档与运行时默认值不一致。
- **测试校准**：更新 `test_retrieval_reranking` 的测试配置默认模型，确保测试语义与生产默认配置一致。

## [2.3.2] - 2026-05-01

### 单机多实例与运维

- **launchd 多实例**：按安装目录绝对路径 SHA-256 前 12 位区分实例；搜索与定时增量各自 Label/plist，wrapper 写入各克隆 `scripts/`，`run_app.sh` / `Makefile` 通过 `scripts/.launchd_instance*` 绑定本目录，同一 Mac 可多目录、多端口常驻。
- **增量定时日志**：`incremental_YYYY-MM-DD.log` 改为标准 logging 格式（与 `cli.log` 一致），安装脚本不再对 stdout 做 shell 重定向。

## [2.3.1] - 2026-05-01

### 修复与改进

- **安装体验**：默认安装目录改为当前目录，新增欢迎页、耗时预估、端口冲突处理和 macOS 完全磁盘访问引导；授权指南会自动复制真实 Python 路径。
- **服务管理**：`Makefile` 增加应用自启和定时索引的 launchd 管理命令。
- **索引稳定性**：修复扫描缓存并发访问导致的 `database locked` 问题，并为增量读取增加超时保护。
- **进度显示**：修复全量/增量索引多个阶段进度不准的问题；Dense 写入改为显示 chunk 进度，避免首次索引末尾反复显示 `100%`。
- **Pipeline 修复**：补齐全量 pipeline 缺失的 `Document` 导入。

## [2.3.0] - 2026-04-30

### 🚀 性能优化

- **全链路并行化**：扫描阶段自适应 CPU 核数并行处理（`max(4, cpu-1)`），增量索引读写分离（并行读取+切分，串行写入），Document→Chunk 转换并行化。12 核机器上全量构建提速约 2×，增量索引提速 3-5×。
- **办公文档内容上限**：PDF（50 页）、docx（500 段落/20 表格）、xlsx（2000 行）、pptx（50 幻灯片）各自设限，防止巨型文件阻塞整体进度。

### 🐞 问题修复

- **子进程管道死锁**：修复办公文档读取时的 `multiprocessing.Queue` 管道缓冲区死锁（先 `q.get()` 后 `p.join()`），超时降至 10s。
- **Ctrl+C 全入口保护**：所有索引入口（全量、增量、CLI 直接调用）均支持 KeyboardInterrupt 优雅退出，不再泄露 traceback。

### 📘 文档

- **技术方案**：新增 `dev_docs/parallel-indexing-plan.zh-CN.md` 并行化方案文档。
- **`PROJECT_MANUAL`**：修正办公文档超时机制的描述。

## [2.2.2] - 2026-04-29

### 修复与改进

- **索引进度与成本提示**：全量构建和增量更新开始前会输出文件规模、预计索引块、预计 Token 和预计耗时；运行中每 30 秒输出关键进度，完成后输出总结报告。
- **中文人名搜索**：修复 jieba 分词在上下文合并后丢弃未登录词二元组的问题（如「跟罗毅」被合并后「罗毅」无法被搜索），索引时补充 CJK 字符二元组兜底。
- **新近文件加权**：排序引入指数衰减时间加权，最近修改的文件在相关性相近时优先靠前。

## [2.2.1] - 2026-04-28

### 修复与改进

- **检索管线**：修正语义匹配「匹配度」百分比（原公式高低分颠倒）；聚合后按 `SCORE_THRESHOLD` 过滤低分结果（仅当重排返回分数时，避免 RRF 降级路径被误杀）；实现内容命中 `AGG_EXACT_BONUS`（查询长度 ≥ 2）；补充聚合单测。
- **健康检查**：`/health` 中向量库文档数改为读取 Chroma `local_files` 集合计数。

## [2.2.0] - 2026-04-27

因为项目一直在做版本更新，为了方便旧版本的用户可以优雅的升级到最新版本，我为项目增加了自动升级脚本，支持用户可以一键升级本地项目到最新版本，方便使用最新的功能。

### 🚀 一键升级

- **`scripts/upgrade.sh`**：面向 macOS，默认探测 `~/Documents/code/EverythingSearch`，也支持显式传入旧项目路径。脚本会按目录特征判断升级场景（旧 Chroma 布局、是否已有 FTS5 稀疏索引等），用 `rsync` 把新代码同步到旧安装路径（保留你的 `config.py` 与 `data/` 直到备份与合并完成）、把关键文件备份到 `upgrade_backups_时间戳/`、从新版 `etc/config.example.py` 生成 `config.py` 并写入已解析的 `MY_API_KEY`、`TARGET_DIR`、MWeb 相关项；再按场景清理不兼容的旧向量库或仅清扫描缓存、更新 `requirements/base.txt`、刷新 launchd wrapper，并在需要时引导你前台跑全量索引（`caffeinate` 防休眠）。

### 📘 文档

- **`INSTALL` / `INSTALL.en`**：新增「版本升级」整节（含准备工作、命令示例、过程拆解、升级后自检与常见问题），并在文件清单中标注 `upgrade.sh`。
- **`README` / `README.zh-CN`**：增加简短的版本升级步骤，并指向安装文档详解。
- **`PROJECT_MANUAL` / `PROJECT_MANUAL.en`**：在手册中补充与脚本一致的升级路径说明，方便已经读过技术文档的同学直接对齐操作。

## [2.1.2] - 2026-04-27

很多 macOS 用户会被「python 想访问其他 App 的数据」这类弹窗搞懵：不是程序坏了，而是后台任务没拿到「完全磁盘访问」时，系统每次定时跑索引都会拦一道。这个补丁把说明写进安装文档，并在安装脚本里当场把路径和操作步骤摆到眼前，尽量让大家少踩坑。功能代码一行没动，纯粹是体验与文档层面的补强。

### 📘 文档与安装引导

- **安装文档**：在 `INSTALL` 中新增「完全磁盘访问」必读小节——如何打印当前 venv 的真实 Python 路径、为何还要加入 `/bin/bash`、用终端直达隐私面板，以及 Homebrew 小版本升级后路径变化需重新授权的说明。
- `**scripts/install.sh`**：若本次安装选择了 launchd 后台服务，安装流程末尾会输出醒目的分步引导，并默认询问是否立即打开「完全磁盘访问」设置页；同时打印当前解释器路径，避免用户猜路径。
- `**scripts/install_launchd_wrappers.sh**`：脚本结束时增加简短提醒，指向 `INSTALL` 与系统设置，方便只跑 wrapper 安装的用户也能看到。

## [2.1.1] - 2026-04-27

前几天发布新架构后，在使用过程中还是发现了一些 BUG。这个小版本主要针对底层 Pipeline 检索管线的稳健性做了加固，同时也修补了几个隐藏得很深的边界 Bug。现在的整体体验更加“丝滑”了，建议大家都顺手升级一下。

### 🚀 核心优化

- **单路超时的“真·防挂死”设计 (BUG-004)**：原先基于 `ThreadPoolExecutor` 的 `with` 上下文虽然简洁，但如果大模型或检索接口由于网络原因彻底卡死，主线程在退出 `with` 块时依然会被死死拖住。这次我抛弃了隐式的上下文管理，改为更直接的手动清理 (`shutdown(wait=False)` + 强制取消挂起任务)，真正做到了“到点强制返回”，再也不用担心单路异常拖垮整个查询了。
- **Markdown 结构化语义切块 (BUG-007)**：之前处理 `.md` 或是导出的 MWeb 笔记时，机械的按字数切块会导致一段文字被无差别地塞进整篇文档的所有标题。这次我引入了 LangChain 的 `MarkdownHeaderTextSplitter`，现在的文本切块能精准带上它自己原本所属的 H1-H6 标题层级，向量搜索时的上下文理解直接提升了一个段位。

### 🐞 回归修复

- **修复了 SQLite 的事务遗漏**：在重写双写架构时，漏掉了 `cursor.executemany` 操作的事务包裹，导致批量操作未能享受到原生的原子性与性能优化。现在全部被包裹在了严格的 `with conn:` 上下文内。
- **修复了意图识别的“套话”清洗失效**：为了防范注入风险，之前草率地用了全量 `html.escape`，结果直接把用于正则匹配的连接符给转义了，导致智能搜索时无法剥离“请帮我找找...”这种套话。现在改成了只过滤 `<` 和 `>`，既安全又不伤业务。
- **修复了增量索引的幽灵条目**：之前增量扫描检测到文件被修改时，旧的 SQLite FTS 记录没有被随手清掉，导致搜索结果可能会出现重复的残留片段。现已确保更新文件时也会连带斩草除根。

## [2.1.0] - 2026-04-25

最近我一直在玩 OpenClaw 这类的大模型智能体，发现如果能让它们直接搜索我电脑里的文件，那简直就是如虎添翼！所以这个版本我专门为主程序加上了命令行的支持，把它变成了一个强大的本地文件搜索插件。

### 🚀 新功能

- **大模型 Agent 的超级外脑 (CLI)**：现在你可以通过 `python -m everythingsearch search "查询词" --json` 命令，让程序直接在终端返回干净清爽的 JSON 格式搜索结果。
- **开箱即用的 OpenClaw 接入指南**：为了方便小白用户，我把怎么给 OpenClaw 配置“系统提示词”的教程也写好了。照着贴进去，你的 Agent 立刻就能长出“本地眼睛”！
- **向后兼容的命令分发**：重构了 `__main__.py` 的命令入口，完全不影响以前的 `make app` 和后台服务，大家可以放心升级。

## [2.0.0] - 2026-04-25

这是 EverythingSearch 诞生以来最大的一次进化。自己在日常高频使用中发现，早期单纯依赖向量的搜索在找“特定文件名”时不够精准，且旧版界面操作起来还不够顺手。因此，我下决心对底层的搜索架构和前端界面进行了一次彻底的重写。对于想拿去二次开发的兄弟们，这次的代码结构会舒服很多。

### 🚀 体验升级

- **全新对话式交互界面**：我把 Web 界面重做成了类似 DeepSeek 的对话交互风格。现在的搜索框支持多行输入了，底部还加上了快捷工具栏。你可以非常直观地开关“AI 模式”，搜索反馈和阅读体验都变得更加现代和沉浸。
- **脱胎换骨的搜索准确率**：之前偶尔会遇到搜索结果排不对的问题。这次我引入了“多路召回 + RRF 融合 + 大模型重排 (Rerank)”的成熟架构。配合新增的 SQLite FTS5 稀疏索引，现在不管是精准搜索文件名，还是模糊搜索文档正文，命中率和排序效果都得到了质的飞跃。

### 🛠 架构与技术演进

- **检索内核彻底重构**：删掉了以前那个臃肿单体文件，将核心检索拆解为了标准的检索管道 (`retrieval.pipeline`)。里面包含了查询规划、多路检索、分数融合、文件级聚合以及接入 Rerank 模型的完整链路，可玩性和扩展性极强。
- **代码整洁与债务清理**：清理了早期留下的临时测试脚本和冗余日志。进一步剥离了 `app.py` 的路由职责和请求拦截边界，修复了重构过程中的依赖断层，现在整个工程结构非常清晰，非常适合大家 fork 过去魔改。

## [1.5.2] - 2026-04-23

这个版本主要解决了我自己在使用中遇到的一个小痛点：“明明文件已经建好索引了，但页面上怎么还是搜不到？”

### 🐞 问题修复

- **缓存能够正确失效了**：之前搜索结果的缓存没有跟着索引更新一起刷新。现在只要索引数据一有变化（不管是手动执行 `make index` 还是后台定时任务），搜索缓存就会立刻失效，保证你马上就能搜出最新的文件。
- **精确模式更听话了**：修复了在 Web 页面的“精确模式”下，后端没有正确接收和处理该模式的 Bug。现在直接敲回车发起的普通搜索，会老老实实地优先去找文件名和路径里的字面匹配词了。

## [1.5.1] - 2026-04-13

为了让单纯找文件的速度更快，我对界面的功能入口做了点拆分。

### 🚀 新功能

- **搜索模式终于分开了**：我在搜索框里加了一个独立的「AI 模式」开关。默认敲回车就是极速的关键字精确搜索；当你真遇到了只记得大概意思的模糊场景，再点「AI 模式」让大模型来帮你找。
- **本地化快速统计提示**：在普通关键字搜索时，不再傻等云端大模型去生成什么“智能解读”了，而是直接由前端快速提示“为您找到 X 条相关结果”，普通搜索的响应速度立马提上来了。

## [1.5.0] - 2026-04-08

这个版本我把大模型的“意图理解”正式引入了搜索主链路。只要配置了 DashScope 的 Key，系统就会自动去猜你想搜什么，越来越有“智能助理”的感觉了。

### 🚀 新功能

- **自然语言搜文件**：现在你可以直接对它说大白话。系统会把你的大白话转成结构化的查询条件。如果模型发现你其实是在找特定的文件，它还会自动触发 `exact_focus` 走精确查找的捷径。同时我也优化了缓存键值，把不同模式的缓存隔离开了。

### 🐞 问题修复

- 修了“猜你想找”徽章乱标的问题，现在只会在排第一的最相关结果上显示。
- 修了连续搜索时，上一轮的“智能解读”结果串门跑到新搜索里的问题。
- 给后端的接口加了容错，收到奇奇怪怪的 JSON 数据时会温和地返回 400，不会直接把服务搞崩 (500) 了。

## [1.4.0] - 2026-04-01

这是一次底层基建的大修。我把代码好好梳理了一遍，顺便把我一直在用的 MWeb 笔记也给原生接进来了。

### 🚀 新功能

- **MWeb 零配置接入**：终于不用再折腾那些繁琐的导出脚本了。现在只要在配置里把 `ENABLE_MWEB=True` 打开，程序就会自动接管 MWeb 库的扫描和索引，做到真正的一键开箱即用。
- **配置与基建标准化**：引入了强类型的 `settings.py`，把以前散落在各处的环境变量和配置全收拢到了一起，带上了容错处理。
- **核心模块解耦**：把以前全挤在路由文件里的逻辑全抽成了单独的服务 (`services/`)。现在文件管理、搜索并发、健康检查各司其职，看着清爽多了。

### 🛡 安全与稳定性

- **严密的请求校验**：上线了 `request_validation.py`，再也不用担心非法的搜索请求把后台搞崩溃了。
- **防止路径穿越**：在底层 `file_access.py` 加了死规定，任何企图读取索引目录之外文件的行为都会被无情拦截，保证本地主机的安全。

## [1.3.3] - 2026-03-31

### 🛠 改进

- **Makefile 补充**：加了个 `make help` 目标，方便大家忘了命令的时候随时查。
- **文档整理**：增加了英文版的 UI 设计文档说明，把各种配套文档和表格里的变量说明都统一对齐了。

## [1.3.2] - 2026-03-31

### 🚀 界面体验

- **换了套新皮**：对搜索页的视觉和交互做了一次翻新。参考了 Apple 和 Google 的设计规范，优化了字体排版、胶囊搜索框、聚焦反馈、筛选卡片和按钮大小。支持了系统的减弱动态效果设置。整体看起来清爽、现代了不少，而且没有破坏原有的 API 行为。

## [1.3.1] - 2026-03-27

### 🐞 问题修复

- **修了个 ChromaDB 升级引发的血案**：把 `chromadb` 升级到了 1.5.5。之前在新的 Python 3.14 和 Pydantic 2 下，旧版 Chroma 会报一堆类型推断错误导致增量索引跑不起来。现在换成 Pydantic v2 校验器，一切恢复正常。

## [1.3.0] - 2026-03-26

### 🛠 改进

- **中英文文档全家桶**：把所有的核心文档（包括 README、安装指南、技术手册、更新日志）都补齐了中英文双语版，顶层加上了切换链接。对于习惯看英文文档的伙计们会更友好。
- **入口梳理**：统一用 `README.md` 做英文入口，`README.zh-CN.md` 做中文入口，干掉了冗余文件。

## [1.2.3] - 2026-03-26

### 🛠 改进

- **修了脚本启动报错**：把增量索引脚本里的相对导入全改成了绝对导入，解决了直接跑脚本时偶尔碰到的 `ImportError`。
- **加了 Makefile 快捷方式**：在根目录加了 Makefile，以后启动服务、看状态、跑索引直接 `make app`、`make index` 就行，不用每次敲那么长一串脚本路径了。

## [1.2.1] - 2026-03-23

### 🛠 改进

- **日志终于能按天滚动了**：原来那个一直变大的单文件日志太不优雅了。现在配置了 Gunicorn 的轮转策略，应用日志和错误日志都会按天切分（保留 90 天）。 Launchd 守护进程的输出也改成了按天写入。
- 开发模式下也同样加上了按天滚动的日志支持。
- **注意事项**：升级上来的朋友记得重新执行一下 `scripts/install_launchd_wrappers.sh` 更新后台常驻服务。

## [1.2.0] - 2026-03-23

### 🛠 架构调整

- **给代码搬了个家**：给项目重新分了区。文档丢进了 `docs/`，脚本丢进了 `scripts/`，业务代码全塞进了 `everythingsearch/`，缓存和数据统一收到了 `data/`。结构顺眼多了。
- **规范了启动入口**：把各种启动命令都统一成了 `python -m everythingsearch.app` 这种标准的模块启动方式。
- 修改了前台的图标引用方式，不再写死静态路径。

## [1.1.0] - 2025-03-23

### 🚀 新功能

- **健康状态探针**：加了个 `GET /api/health` 接口，方便随时看向量库跑得怎么样、有多少文档、内存缓存占了多少（注意千万别暴露给外网）。
- **手动清缓存接口**：加了 `POST /api/cache/clear`，索引刚跑完又不想重启服务的时候，点一下就能立刻清掉查询缓存。
- **给搜索加了超时保护**：利用系统的闹钟机制给单次搜索加了个约 30 秒的超时限制，防止某些死锁或者慢查询把进程卡死。
- **重构了 Embedding 缓存**：换上了 SQLite WAL 模式和连接池，大幅度提升了查询和写入的性能。

## [1.0.0] - 以前

初始发布的版本，实现了基于 ChromaDB 的本地文件语义搜索、增量索引和极简的 Web 界面，也是这个项目梦开始的地方。
