# 事故整改报告：搜索服务启动失败（2026-11-20 ~ 2026-11-30）

| 项目 | 内容 |
|---|---|
| 事故等级 | P1（服务完全不可用，持续 10 天 13 小时） |
| 影响面 | 本机搜索服务（`127.0.0.1:8000`）全部 API 与 Web UI 不可用；增量索引自 11-20 起停止更新 |
| 故障窗口 | 2026-11-20 00:26:24 → 2026-11-30 13:59（恢复于 14:00:07） |
| 发现方式 | 用户偶然询问"服务为什么起不来"，**非监控发现** |
| 直接原因 | launchd 拉起的 gunicorn worker 读文件返回 `OSError [Errno 11] Resource deadlock avoided`，无法 import，worker 退出 → master 退出 → 无限重启 |
| 根因 | 项目位于 iCloud「桌面与文稿」同步目录 `~/Documents`，约 782MB / 1130 个文件被标记为 `dataless`（本地无数据，需联网回迁），launchd 上下文无法完成回迁 |
| 触发器 | 2026-11-20 00:25:53 增量索引完成后自动重启服务，恰落在 iCloud 同步新写入的 GB 级索引文件的窗口内，重启超时失败，此后无人干预 |
| 代码是否变更 | **否**。最后一次提交为 2026-08-17 |

---

## 0. 整改落地状态（2026-11-30 18:30 收尾）

| 层面 | 措施 | 状态 |
|---|---|---|
| 触发条件 | 仓库迁出 iCloud 同步目录 `~/Documents` → `~/code`（三个项目批次全部完成） | ✅ |
| 可发现 | 新增外部健康探针（独立 launchd job，60 秒一轮，状态翻转弹通知）——已实测 `ok -> fail -> ok` | ✅ |
| 可诊断 | 启动自检（位置/解释器/源码/dataless/磁盘）+ 索引日志全量落盘 + 根目录漂移告警 | ✅ |
| 可自愈 | `KeepAlive` + 30 秒崩溃退避 + 失败退避；重启改为 bootout/bootstrap（停机 2-4 秒） | ✅ |
| 可预防 | `/api/health` 降级返回 503 且带 `storage` 分项；扫描器排除依赖/构建目录 | ✅ |

> 逐项实施位置与验收证据见 [执行方案 §7](PLAN_2026-11-30_code-migration-and-stability.md#7-落地记录与新发现2026-11-30-1830)。

---

## 1. 三条结论

1. **这是"环境漂移"型故障，不是代码缺陷。** 11-20 之前同一份代码、同一个解释器连续稳定运行近一个月（10-26~11-20 每天启动 3~10 次，**0 次失败**）。
2. **触发点是"索引完成后自动重启"这个动作。** 它把"刚被重写的大文件"与"iCloud 同步"叠在一起，重启时恰好读到未落地的文件，一败涂地，且之后再也起不来。
3. **真正的放大器是三层缺失：无退避的重启、无外部探针、无启动自检。** 故障本身只花了 30 秒（一次重启超时），但没有一层机制能把它变成"可被发现的告警"或"自动恢复"，于是 30 秒演变成 10 天。

---

## 2. 事故时间线

| 时间 | 事件 | 证据 |
|---|---|---|
| 2026-10-26 ~ 11-20 | 服务正常运行，每天因索引重启 3~10 次，**全部成功** | `app_err.log.2026-10-26 ~ 11-17` 中 `Worker failed to boot` 出现 0 次 |
| 11-17 15:55:35 → 11-20 00:25:53 | **最后一次成功启动并连续运行 2 天 8 小时**（worker pid 31507） | `app_err.log.2026-11-17` 末尾：`15:55:35 Booting worker with pid: 31507`，此后仅一条 `11-20 00:25:53 Worker exiting (pid: 31507)`；该文件 deadlock 计数 **0** |
| 11-20 00:25:41-53 | MWeb 导出 + 增量索引完成（新增 1 文件 / 45 个索引块），**重写 `embedding_cache.db`(605MB)、`sparse_index.db`(393MB)、`index_state.db`(3.9MB)** | `logs/incremental_2026-11-20.log` 末 3 行；三个 DB 的 mtime 均为 11-20 00:25~00:26 |
| 11-20 00:25:53 | 索引任务触发"重启搜索服务"，**运行中的 worker 31507 被正常退出** | `app_err.log.2026-11-17` 末行 `Worker exiting (pid: 31507)`；`incremental_2026-11-20.log`：`正在重启搜索服务...` |
| **11-20 00:26:05** | **重启后的新 master 启动即失败**：`OSError [Errno 11] Resource deadlock avoided`，worker 无法 boot | `logs/launchd_app_2026-11-20.log:1-2`（首次失败点，此后 10 天无一次成功） |
| 11-20 00:26:24 | 重启判定**超时失败**：`索引已完成，但重启搜索服务失败: 重启搜索服务超时，请手动重新启动搜索服务。` | `logs/incremental_2026-11-20.log` 末行（**唯一的显式报错，却写在一个没人看的日志里**） |
| 11-20 ~ 11-25 | 索引任务每 30 分钟重跑，均在 import 阶段即死，`logs/incremental_*.log` 自 11-20 后再无新文件 | `logs/` 最新增量日志停留在 `incremental_2026-11-20.log` |
| 11-26 ~ 11-29 | 每天 44~54 次启动尝试，**全部失败**（100%） | `app_err.log.2026-11-26~29` |
| 11-30 00:12 ~ 13:59 | 每 10~34 秒一轮重启，共 **1469 次启动 / 1467 次 EDEADLK**，无一次成功 | `app_err.log`（今日 5.6MB） |
| 11-30 13:59 | 排查者（交互式进程）读取了仓库内 `.py` 文件，触发文件回迁落地 | 本轮排查操作 |
| **11-30 14:00:07** | **服务首次启动成功**，`/api/health` 返回 `healthy` | `app_err.log`：`14:00:07 Starting gunicorn` |
| 11-30 14:07 | 健康检查仍显示 `degraded`，`vectordb.document_count=0`，错误为 `Error deserializing pickle file: Resource deadlock avoided (os error 11)` | `GET /api/health` 快照 |
| 11-30 14:09 | 读取 `data/chroma_db/*` 后，向量库恢复：`document_count=73211, status=ok` | `GET /api/health` 快照 |

> 注：11-24 23:54 有过一次开机，但与故障起点无关（故障早 4 天）。

---

## 3. 直接原因：故障链拆解

### 3.1 链路

```
[环境污染] iCloud「桌面与文稿」把 ~/Documents/code/EverythingSearch 下
           1130 个文件 / 781.8MB 标记为 dataless（compressed,dataless）
                    │
[触发]     11-20 00:25:53 增量索引完成 → 自动重启服务
                    │
[读取]     worker import everythingsearch.app
           → app.py 模块级构造 SearchService/HealthService
           → import nl_search_service → llm_content(.py/.pyc)
           → 读 data/ 下 Chroma 段文件、pickle
                    │
[失败]     文件无本地数据，需向 iCloud 回迁；
           launchd 非交互上下文中的回迁请求进入死锁保护分支
           → 内核返回 EDEADLK (Errno 11)
                    │
[放大]     gunicorn: worker exit code 3 → "Worker failed to boot" → master 退出
           → launchd KeepAlive 无条件拉起（无 ThrottleInterval，约 10s）
           → 再次失败 …… 无限循环 1467 次
                    │
[沉默]     报错只写进 app_err.log / launchd_app_*.log
           无人读取、无告警、无探针 → 持续 10 天
```

### 3.2 关键证据

**证据 A：文件确实"没有数据在本地"**

```
$ ls -lO data/*.db
-rw-r--r--  604975104  data/embedding_cache.db        # 已落地
-rw-r--r--  3907584    data/index_state.db    compressed,dataless
-rw-r--r--  419057664  data/scan_cache.db     compressed,dataless
-rw-r--r--  393293824  data/sparse_index.db   compressed,dataless
```

`stat` 显示表观大小 419MB / 实际占用 **0 个磁盘块**。

**证据 B：读取 dataless 文件是"联网回迁"，慢 3 个数量级**

| 文件 | 读取 1MB 耗时 | 速率 |
|---|---|---|
| `data/index_state.db`（dataless） | **3.694 秒** | 283 KB/s |
| `data/embedding_cache.db`（已落地） | 0.0016 秒 | 649 MB/s |

**证据 C：失败点随机漂移，证明不是某个文件坏了**

- 11-21：卡在解释器启动阶段读 `site` 模块（`Fatal Python error: init_import_site`）
- 11-30 00:12：卡在 `from flask import Flask` → werkzeug `datastructures.py`
- 11-30 13:59：卡在本项目 `services/llm_content.py`
- 14:07：连 Chroma 的 **Rust** 代码读 pickle 都报同一个 `os error 11`

跨语言、跨模块、跨启动阶段 → 问题在"文件读取通道"，不在代码。

**证据 D：读一次就恢复（可重复的因果对照）**

| 操作 | 之后的系统状态 |
|---|---|
| 13:59 读 `.py` 源码 | 14:00:07 启动成功（此前连续失败 1467 次） |
| 14:08 读 `chroma_db/*` | 14:09 向量库从 `error / 0 条` 变为 `ok / 73211 条` |

**证据 E：iCloud 同步处于开启状态**

```
$ defaults read com.apple.finder FXICloudDriveDesktop      → 1
$ defaults read com.apple.finder FXICloudDriveDocuments    → 1
```

> 补充：`com.apple.bird` 的 `optimize-storage = 0`（"优化 Mac 存储"关闭）。因此本次驱逐**不是**该开关直接造成的，而是「桌面与文稿」把文档移入云容器后"本地副本按需保留"的机制所致。这一点对整改很关键：**关掉"优化存储"并不能防复发，只有把项目移出该目录才能根治。**

### 3.3 待确认项（保持严谨）

`EDEADLK` 为何**不是** `EAGAIN`/`ETIMEDOUT`，其确切内核路径（`fileproviderd` 与调用进程之间的锁环）需要 macOS 统一日志佐证。本轮排查中 `log show` 被运行沙箱拦截，未能取证。但这不影响结论：**"读到 dataless 文件"这一环有 `compressed,dataless` 标志 + 283KB/s 回迁速度两个硬证据**。

---

## 4. 触发原因：为什么"突然"坏在 11-20 00:26

### 4.1 触发链

> 最关键的一条因果：**服务此前连续运行了 2 天 8 小时（11-17 15:55:35 → 11-20 00:25:53），故障恰好发生在"索引完成后的第一次重启"上，而不是发生在运行期间。** 也就是说：**索引触发的重启动作本身就是触发器**，运行中的服务是被这个动作"杀掉"的。

1. **索引在 00:25:53 结束，重写了约 1GB 的 `data/*.db`。**
2. **iCloud 检测到约 1GB 变更，开始上传/同步这批文件。**
3. **索引逻辑紧接着触发"重启搜索服务"**（`infra/app_service_control`），正常退出了运行良好的 worker 31507；重启需要重新 import 并打开刚被重写的 Chroma/稀疏库。
4. 此时这些文件正处于"本地副本被回收、数据在云上"的中间态，worker 读到它们 → EDEADLK。
5. 重启等待 30 秒后判定超时（00:26:24），**索引进程正常退出**，只在日志里留一行 ERROR。
6. 服务进入 KeepAlive 死循环，**再没有被成功拉起过**，iCloud 也始终没有稳定的静止期完成落盘 → 自锁。

**"为什么之前每次重启都成功、这次不行"** 的差别只在于：这次重启前刚落盘了约 1GB 的新索引文件（`embedding_cache.db` 605MB 的 mtime 正是 00:26）。重启时刻与云同步窗口重叠，此前几个月的重启都没有这个重叠。

### 4.2 已排除的其他触发因素

| 假设 | 结论 | 依据 |
|---|---|---|
| 代码变更 | 排除 | 最后提交 2026-08-17；工作树仅 `.workbuddy/` 未跟踪 |
| Python/依赖升级导致 TCC 授权失效 | 排除 | `python@3.11` 3.11.15 自 2026-03-04 未变（这是文档明确警示的故障模式，但本次不是） |
| 磁盘写满 | 排除 | 全部日志中 `No space left / ENOSPC / Errno 28` 命中 0 次；当前剩余 51GB |
| 杀毒/EDR 拦截 | 排除 | `systemextensionsctl list` = 0；无相关 launchd 服务 |
| 开机/重启导致 | 排除 | 本次开机 11-24 23:54，故障早 4 天开始 |
| 端口被占 | 排除 | 两个监听进程是同一 master 的 master+worker（fd 继承），非端口冲突 |

### 4.3 故障特征：延迟生效（deferred failure）

这类故障的处置难度在于**因果在时间上被拉开**：

- 让人误以为"好好的突然坏了"：没有代码上线、没有配置改动、没有重启。
- 实际是"几天前置动作（写入 1GB 索引）+ 后台异步机制（云同步）+ 一个不足 1 秒的竞态窗口（重启瞬间读到未落地文件）"三者叠加。
- 因此**不可能靠"回滚代码"恢复**，只能靠"识别环境状态 + 恢复文件落地"。

---

## 5. 为什么 10 天没人发现（可观测性失效分析）

事故不是"没能力恢复"，而是"没人知道要恢复"。逐层看：

| 层 | 应有机制 | 实际状态 |
|---|---|---|
| 进程层 | launchd 重启失败后告警 | `KeepAlive` 只负责无限重启，**无 `ThrottleInterval`、无失败计数熔断**，日志从 00:26 起每 10 秒刷一屏 |
| 应用层 | `/api/health` 供外部探针 | 该接口**恒返回 HTTP 200**（即使 `ok:false`）；且服务根本没起来时接口不可达——**健康检查长在被监控对象身体里** |
| 外部层 | 独立探针 + 通知 | 仓库内**没有任何消费者**（scripts/Makefile 0 处引用），文档仅假设"通常会被外部脚本消费" |
| 任务层 | 索引失败通知 | 重启失败的 ERROR **只写进 `logs/incremental_2026-11-20.log`**；索引 wrapper 不重定向 stdout/stderr，import 阶段崩溃的 traceback 直接丢弃到 `/dev/null` |
| 运维层 | 周期性巡检 | 只有手动 `./scripts/run_app.sh status` |

**一句话：故障在 30 秒内就被系统"知道"了（00:26:24 那行 ERROR），但那条信息被写进了一个没有读者的文件。**

---

## 6. 设计复盘：当初为什么没考虑到

### 6.1 设计中隐含的五个前提

| # | 隐含前提 | 现实 | 后果 |
|---|---|---|---|
| 1 | 安装目录是"普通本地目录"，读写与 CPU 内存一样可靠 | 目录位于 iCloud「桌面与文稿」容器内 | 一次目录级事件同时打掉代码、venv、索引 |
| 2 | 代码、依赖、数据、日志可以同处一棵树 | 同上，且仓库膨胀到约 2.6GB（`data/` 1.4GB） | 无隔离面，无降级可能 |
| 3 | `data/` 是"可丢弃缓存"，坏了重建即可 | 重建需重跑 embedding（Token 成本 + 数小时），且 `sparse_index.db` 同时是**正文权威来源** | 实际不敢删，只能硬扛 |
| 4 | 启动失败是偶发，重启几次就好 | `KeepAlive` 无退避 → 启动失败变永久 | 一次竞态变成 10 天停机 |
| 5 | 用户会看日志 / 会跑 status | 无人 24h 值守 | 故障无限期潜伏 |

### 6.2 三个"看起来已经考虑过"的伪防护（本次最值得复盘的认知偏差）

**① TCC 的"绕过"只绕过了路径字段，没绕过读权限**

`docs/PROJECT_MANUAL.md:455-459 / 620-621` 明确写了：

> LaunchAgent 进程**无法直接访问** `~/Documents` 下的脚本、`WorkingDirectory` 和日志文件。因此 plist 通过调用 `~/.local/bin/` 下的 wrapper 脚本来绕过限制。

问题在于：这份认知把 TCC 当成**"plist 字段限制"**，而 TCC 管的是**进程的读权限**。所以：
- 设计上 wrapper 应放 `~/.local/bin/`（不受 TCC 管），
- 但 `install_launchd_wrappers.sh` 实际把 wrapper 写进了**仓库内** `scripts/launchd_app_wrapper.sh`（第 62-81 行），plist 直接指向 `~/Documents/...`（现网即为如此），
- 结果 wrapper 自己就先被拦在读不到脚本的位置，所谓"绕过"在实现层不成立。

而且更根本的是：**即使 wrapper 放对了地方，它 `cd` 进 `~/Documents` 之后的所有读取仍然受同一套约束**。这个"绕过"从第一天起就只是把问题推后了一层。

**② `KeepAlive` 被当成可用性保证，实际是故障放大器**

`PROJECT_MANUAL.md:463`、`INSTALL.md:163` 把"崩溃自动重启/无需干预"当作可用性特性。但没有 `ThrottleInterval`、没有"连续失败 N 次停止重试并告警"的熔断，`KeepAlive` 在**启动即失败**的场景下会把故障放大为：
- 每 10 秒一次的重启风暴（今日 1469 次），
- 把真正的一次性错误淹没在 5.6MB 日志里，
- 且每次重启都去碰那些 dataless 文件，使回迁更难完成。

**③ `/api/health` 存在，但设计上没有"能否被发现"这一环**

`app.py:79-83` 恒返回 200；`health_service.py:95-106` 每次调用**新建一个 Chroma `PersistentClient`** 只查 `count()`；不含稀疏库、磁盘、文件可读性。设计文档写"便于脚本和监控直接判断"，但仓库里没有任何脚本或监控消费它——**接口有了，闭环没有**。

### 6.3 缺陷清单（与本次事故直接相关的 8 条）

| # | 缺陷 | 本次事故中的作用 |
|---|---|---|
| 1 | 无"禁止部署在云同步目录"的约束，安装文档反而主动示例 `~/Documents/code` | 根因 |
| 2 | 代码/venv/data/logs 同处一棵树，无资产分离 | 放大 |
| 3 | 无启动自检（不检查文件可读性、dataless、磁盘） | 故障不可诊断 |
| 4 | 启动路径强依赖大文件可读（`app.py` 模块级构造 pipeline + Chroma client） | 一个文件读不到 = 整服务不可用 |
| 5 | plist 无 `ThrottleInterval`，`KeepAlive` 无条件 | 10 天 1467 次无效重启 |
| 6 | 索引 wrapper 不重定向输出，失败 ERROR 落在无人读的日志 | 唯一线索被埋没 |
| 7 | `/api/health` 恒 200、覆盖窄、无消费者 | 无告警 |
| 8 | 多实例残留不清理（实例 ID = 路径 hash，搬家即新增） | 现网 2 个僵尸 job（exit 127，指向已删除的 `tmpSearch`），增加排障噪声 |

---

## 7. 整改方案 · 整体设计

### 7.1 设计原则

1. **目录即边界**：代码、数据、日志各自落在"本地、非同步、非 TCC 敏感"的位置，任何单点故障不得同时打掉三者。
2. **启动可自检、失败可解释**：进程在真正拉起前先验证"我能不能读我自己"，失败要给出**人话原因 + 处置命令**并以稳定退出码退出。
3. **健康检查必须外置**：监控者不能与被监控者同生共死。
4. **失败必须可见**：任何自动动作（重启、索引、回迁）失败，必须在 1 分钟内触达人类。
5. **不假设目录可靠**：把"文件读不到"当作一等公民错误类型来设计，而不是 `except Exception` 吞掉。

### 7.2 分层架构（L0–L4）

```
┌─ L4 流程层 ── install.sh / migrate.sh / uninstall.sh / runbook / 文档纠偏
├─ L3 可观测层 ─ 外部探针(probe) + 通知(osascript) + 日志轮转 + 失败计数
├─ L2 存储层 ─── 启动自检(dataless/可读性/磁盘) + 缓存自愈 + health 分项
├─ L1 编排层 ─── launchd(ThrottleInterval/日志重定向/单实例/卸载) + wrapper(preflight)
└─ L0 位置层 ─── 目录布局：代码 / 数据 / 日志 三分离，全部位于非同步本地盘
```

**L0 是唯一能根治本次事故的一层**；L1–L3 保证"下一次任何原因导致的启动失败，都能在 1 分钟内被发现并自我说明"。

### 7.3 目标目录布局

| 资产 | 现状 | 目标 | 理由 |
|---|---|---|---|
| 代码 + venv | `~/Documents/code/EverythingSearch`（iCloud 同步、TCC 管辖） | `~/code/EverythingSearch` | 移出 iCloud/TCC |
| 索引数据 | 同上 `data/`（1.4GB） | `~/Library/Application Support/EverythingSearch/data` | 数据与代码解耦，可单独备份 |
| 日志 | 同上 `logs/`（135MB 且持续增长） | `~/Library/Logs/EverythingSearch` | 避免日志进云同步；便于统一清理 |
| launchd | `~/Library/LaunchAgents/*.bff7d037f939.plist` + 2 个僵尸 | 仅保留 1 套，含退避与日志路径 | 消除多实例残留 |

> `~/Library/Application Support` 与 `~/Library/Logs` 均不在 iCloud 同步范围、不受「桌面与文稿」TCC 影响，且是 macOS 应用数据的规范位置。

### 7.4 改动清单总表

| 优先级 | 编号 | 改动 | 影响面 | 预估 |
|---|---|---|---|---|
| P0 | R1 | 迁移项目到 `~/code`，重建 venv，重装 launchd，清理僵尸实例 | 停机约 2 分钟 | 1h |
| P0 | R2 | 三个 dataless 大文件先 `brctl download` 落地（迁移前置） | 无 | 30min（受网速） |
| P0 | R3 | plist 加固：`ThrottleInterval`、`StandardOutPath/ErrorPath`、`ExitTimeOut` | 无 | 15min |
| P1 | R4 | wrapper 增加 preflight 自检（python 可读 / 关键文件可读 / dataless / 磁盘） | 无 | 1h |
| P1 | R5 | 索引任务：日志重定向 + 退出码上报 + 失败通知 | 无 | 1h |
| P1 | R6 | 外部探针 + 告警（1 分钟周期，状态变化才通知） | 无 | 1h |
| P2 | R7 | `/api/health` 改造：degraded 返回 503 + 分项 storage 检查 + 复用 Chroma client | 接口语义变化 | 2h |
| P2 | R8 | 日志轮转与保留（14 天 / 单文件上限） | 无 | 30min |
| P2 | R9 | `install.sh` 前置校验（路径在 iCloud 目录则拒绝安装）+ 新增 `migrate.sh`/`uninstall.sh` | 安装流程 | 4h |
| P3 | R10 | 文档纠偏（PROJECT_MANUAL §4.7/§8、INSTALL、磁盘需求 500MB→5GB） | 文档 | 2h |

---

## 8. 详细设计

### 8.1 L0 位置层：迁移（P0，根治）

**步骤（可回滚，全程不动 `data/` 内容）**

```bash
# 0) 前置：把 dataless 文件落地（避免 mv 过程再触发回迁死锁）
brctl download ~/Documents/code/EverythingSearch

# 1) 记录现场，便于回滚
launchctl print gui/$(id -u)/com.jigger.everythingsearch.app.bff7d037f939 > /tmp/before_app.txt 2>&1

# 2) 停掉本实例（含索引实例）
launchctl bootout gui/$(id -u)/com.jigger.everythingsearch.app.bff7d037f939
launchctl bootout gui/$(id -u)/com.jigger.everythingsearch.index.bff7d037f939

# 3) 清理僵尸实例（指向已删除的 /Users/jigger/Documents/code/tmpSearch，exit 127）
launchctl bootout gui/$(id -u)/com.jigger.everythingsearch.app.13f704a1d63b
launchctl bootout gui/$(id -u)/com.jigger.everythingsearch.index.13f704a1d63b
rm -f ~/Library/LaunchAgents/com.jigger.everythingsearch.*.13f704a1d63b.plist

# 4) 迁移（同一卷内 mv 是元数据操作，不复制 2.6GB）
mkdir -p ~/code && mv ~/Documents/code/EverythingSearch ~/code/EverythingSearch
cd ~/code/EverythingSearch

# 5) venv 不可搬迁，重建（原 venv 的 bin/* shebang 写死旧路径）
rm -rf venv && /opt/homebrew/bin/python3.11 -m venv venv
./venv/bin/pip install -r requirements/base.txt

# 6) 重装 launchd（会重新计算实例后缀、重写 wrapper 与 plist）
./scripts/install_launchd_wrappers.sh

# 7) TCC 需重新授权（venv 重建后解释器路径不变，但 bash/wrapper 变化）
#    系统设置 → 隐私与安全性 → 完全磁盘访问 → 添加：
#      /opt/homebrew/opt/python@3.11/bin/python3.11
#      /bin/bash
```

**迁移后必须验证的 6 件事**

| 检查 | 命令 | 期望 |
|---|---|---|
| 无 dataless | `ls -lO data/ \| grep -c dataless` | `0` |
| 端口监听 | `lsof -nP -iTCP:8000 -sTCP:LISTEN` | 有 master+worker |
| 健康 | `curl -s 127.0.0.1:8000/api/health` | `"ok":true`，`document_count>0` |
| 搜索 | `curl -s '127.0.0.1:8000/api/search?q=测试'` | 返回结果非空 |
| 索引 | `launchctl kickstart gui/$(id -u)/com.jigger.everythingsearch.index.<新后缀>` | 生成当日 `incremental_*.log` 且无 traceback |
| 实例唯一 | `launchctl print gui/$(id -u) \| grep -c everythingsearch` | `2`（app + index 各一） |

**回滚**：`mv ~/code/EverythingSearch ~/Documents/code/`，重建 venv，用备份的旧 plist `bootstrap`。

> ⚠️ 注意实例后缀由路径 hash 生成，迁移后**必然**产生新 Label。旧 Label 若不清除，会留下指向旧路径的僵尸 job——这正是现网 2 个 `exit 127` 的来历。`install.sh` 目前只打印一句提示，需升级为自动清理（见 R9）。

### 8.2 L1 编排层：launchd 与 wrapper

**① 新的 app plist（加固版）**

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.jigger.everythingsearch.app.<ID></string>

    <key>ProgramArguments</key>
    <array>
        <string>/bin/bash</string>
        <string>/Users/jigger/code/EverythingSearch/scripts/launchd_app_wrapper.sh</string>
    </array>

    <key>RunAtLoad</key>
    <true/>

    <!-- 仅异常退出才重启：正常退出（如运维 stop）不再被拉起 -->
    <key>KeepAlive</key>
    <dict>
        <key>SuccessfulExit</key>
        <false/>
    </dict>

    <!-- 关键：崩溃退避 30s，替代默认 10s 风暴 -->
    <key>ThrottleInterval</key>
    <integer>30</integer>

    <key>ExitTimeOut</key>
    <integer>20</integer>
    <key>ProcessType</key>
    <string>Interactive</string>

    <!-- launchd 自己的 stdout/stderr 也要落盘，否则 preflight 的报错会进 /dev/null -->
    <key>StandardOutPath</key>
    <string>/Users/jigger/Library/Logs/EverythingSearch/launchd_app.out.log</string>
    <key>StandardErrorPath</key>
    <string>/Users/jigger/Library/Logs/EverythingSearch/launchd_app.err.log</string>
</dict>
</plist>
```

**② 新的 app wrapper（带 preflight，全文）**

```bash
#!/usr/bin/env bash
# launchd 入口：先自检，再拉 gunicorn；失败给稳定退出码 + 人话原因
set -uo pipefail

APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
PY="$APP_DIR/venv/bin/python"
LOG_DIR="$HOME/Library/Logs/EverythingSearch"
mkdir -p "$LOG_DIR"
exec >>"$LOG_DIR/app_launcher_$(date +%Y-%m-%d).log" 2>&1

log() { printf '%s [%s] %s\n' "$(date '+%F %T')" "$$" "$*"; }

# --- P1: 解释器可用 ---
if ! "$PY" -c 'pass' 2>/dev/null; then
    log "FATAL[78] 解释器无法启动（venv 损坏或不可读）: $PY"
    log "        处置: cd $APP_DIR && rm -rf venv && python3.11 -m venv venv && ./venv/bin/pip install -r requirements/base.txt"
    exit 78
fi

# --- P2: 关键代码文件可读（能抓出 dataless/权限问题） ---
for f in everythingsearch/app.py everythingsearch/services/nl_search_service.py; do
    if ! "$PY" -c "open('$APP_DIR/$f','rb').read(4096)" 2>/dev/null; then
        log "FATAL[75] 关键文件不可读: $f"
        log "        疑似 iCloud 占位(dataless)/权限不足。处置: brctl download \"$APP_DIR\""
        exit 75
    fi
done

# --- P3: data/ 不得存在 dataless 文件 ---
n=$(ls -lO "$APP_DIR/data" 2>/dev/null | grep -c 'dataless')
if [ "${n:-0}" -gt 0 ]; then
    log "FATAL[75] data/ 下 $n 个文件未落地(dataless)，索引不可读"
    log "        处置: brctl download \"$APP_DIR/data\"；长期方案见 R1 迁移"
    exit 75
fi

# --- P4: 磁盘余量（低于 2GB 直接拒绝启动，避免写坏索引） ---
avail_kb=$(df -k "$APP_DIR" | awk 'NR==2{print $4}')
if [ "${avail_kb:-0}" -lt 2097152 ]; then
    log "FATAL[74] 磁盘余量不足 2GB（当前 $((avail_kb/1024))MB）"
    exit 74
fi

log "preflight OK，启动 gunicorn"
cd "$APP_DIR" || exit 1
exec "$PY" -m gunicorn -c "$APP_DIR/gunicorn.conf.py" \
     --bind "127.0.0.1:$( "$PY" -c 'import config; print(getattr(config,"PORT",8000))' )" \
     -w 1 --timeout 120 everythingsearch.app:app
```

> 退出码采用 `sysexits.h` 语义（74=IOERR、75=TEMPFAIL、78=CONFIG），便于后续探针与日志做分类统计。

**③ 索引 wrapper：日志 + 退出码 + 通知（全文）**

```bash
#!/usr/bin/env bash
# 定时增量索引：必须留证、必须报警
set -uo pipefail
APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
PY="$APP_DIR/venv/bin/python"
LOG_DIR="$HOME/Library/Logs/EverythingSearch"
mkdir -p "$LOG_DIR"
LOG="$LOG_DIR/index_$(date +%Y-%m-%d).log"

notify() {
    /usr/bin/osascript -e "display notification \"$1\" with title \"EverythingSearch 索引\"" 2>/dev/null || true
    printf '%s [notify] %s\n' "$(date '+%F %T')" "$1" >>"$LOG"
}

cd "$APP_DIR" || { echo "APP_DIR 不可进入: $APP_DIR" >>"$LOG"; exit 1; }

# 失败分类：启动即崩（import/IO）往往是环境问题，直接告警
{
    echo "===== $(date '+%F %T') 增量索引开始 ====="
} >>"$LOG"

"$PY" -u -m everythingsearch.incremental >>"$LOG" 2>&1
rc=$?

echo "===== $(date '+%F %T') 增量索引结束 rc=$rc =====" >>"$LOG"

if [ $rc -ne 0 ]; then
    # 提取最后一段 traceback 的首行，作为通知摘要
    reason=$(grep -E '^[A-Za-z_.]*(Error|Exception):' "$LOG" | tail -1)
    notify "增量索引失败 rc=$rc ${reason:-（无异常摘要）}，详见 index_$(date +%Y-%m-%d).log"
fi
exit $rc
```

> 关键改动：**不再 `exec`**（`exec` 会丢失退出码），改为捕获 `rc` 并落日志 + 通知。这一条就能把 11-20 那次"只留一行 ERROR 在无人看的文件里"变成桌面通知。

### 8.3 L2 存储层：启动自检与自愈

**① `/api/health` 改造（P2）**

现状：恒定 200、只查 Chroma count、每次新建 client。改造要点：

```python
@dataclass(frozen=True)
class StorageHealth:
    dataless_files: int        # data/ 下 dataless 计数
    free_bytes: int            # 可用空间
    sparse_readable: bool      # sparse_index.db 能否 open + SELECT 1

# 1) 分项探测，任一失败即 degraded
ok = vectordb.status == "ok" and storage.ok

# 2) 复用长生命周期的 Chroma client（避免每次请求新建 PersistentClient）
# 3) 语义修正：degraded 时返回 503，使 curl -f / 探针 / 负载均衡能识别
return jsonify(asdict(snapshot)), (200 if snapshot.ok else 503)
```

**② 启动自检下沉到应用层（P2）**

`app.py` 目前模块级构造 `SearchService()`（其中打开 Chroma）。建议：

- 改为**惰性 + 可失败**：首次请求时初始化，初始化失败返回 503 并附诊断；
- 或在 `SearchPipeline.__init__` 捕获 `OSError`，把 `errno` 与"疑似 dataless/权限"的处置建议一起抛出，由 health 呈现。

**③ 缓存自愈（P2，需谨慎）**

`data/` 中真正不可重建的是"真相源"（`TARGET_DIR` 里的文件）；派生数据可重建，但成本高。建议按"三级降级"而非"自动删除"：

| 状态 | 动作 |
|---|---|
| `sparse_index.db` 可读、`chroma` 不可读 | 降级为纯关键词检索（FTS5），health 报 `degraded`，可选"仅重建 dense" |
| 两者都不可读 | health 报 `error` + 处置命令，**不自动删除**（避免 Token 成本失控） |
| 连续 N 次启动失败 | 熔断：写 `data/.boot_failures`，超过阈值后停止自动重启并告警（人工介入） |

### 8.4 L3 可观测层：外部探针（P1，本次事故的唯一"防复发保险"）

**独立 launchd job，每 60 秒探测一次，仅在状态变化时通知**（避免刷屏）：

```bash
#!/usr/bin/env bash
# probe.sh —— 与被监控服务不同进程、不同 plist，服务挂了它仍活着
set -uo pipefail
URL="http://127.0.0.1:8000/api/health"
STATE_DIR="$HOME/Library/Logs/EverythingSearch"
mkdir -p "$STATE_DIR"
STATE="$STATE_DIR/probe.state"      # 内容: ok | fail | unknown
LOG="$STATE_DIR/probe_$(date +%Y-%m-%d).log"

body=$(curl -sS -m 5 -w '\n%{http_code}' "$URL" 2>/dev/null) || body=$'\n000'
code=$(printf '%s' "$body" | tail -1)
cur=unknown
[ "$code" = "200" ] && printf '%s' "$body" | grep -q '"ok":[[:space:]]*true' && cur=ok
[ "$code" != "200" ] && cur=fail

prev=$(cat "$STATE" 2>/dev/null || echo unknown)

if [ "$cur" != "$prev" ]; then
    echo "$(date '+%F %T') $prev -> $cur (http=$code)" >>"$LOG"
    printf '%s' "$body" | head -c 800 >>"$LOG"; echo >>"$LOG"
    case "$cur" in
      fail)     /usr/bin/osascript -e 'display notification "搜索服务不可用（详见 probe 日志）" with title "EverythingSearch 告警"' ;;
      ok)       [ "$prev" = fail ] && /usr/bin/osascript -e 'display notification "搜索服务已恢复" with title "EverythingSearch"' ;;
    esac
    printf '%s' "$cur" >"$STATE"
fi

# 附带：日志保留 14 天
find "$STATE_DIR" -name '*.log' -mtime +14 -delete 2>/dev/null || true
```

对应 plist（新增，`StartInterval=60`，`RunAtLoad=true`）。

> 为什么必须是独立 job：本次事故中 `/api/health` 一直"存在"，但进程根本没起来 —— 任何"进程内自检"都不可能发现这种故障。**探针必须活在服务之外。**

### 8.5 L4 流程层：安装/迁移/卸载与文档纠偏

**① `install.sh` 前置校验（新增，P2）**

```bash
# 拒绝把项目装进云同步目录
if [ "$(defaults read com.apple.finder FXICloudDriveDocuments 2>/dev/null || echo 0)" = "1" ] \
   && [[ "$INSTALL_DIR" == "$HOME/Documents/"* || "$INSTALL_DIR" == "$HOME/Desktop/"* ]]; then
    echo "✗ 安装目录位于 iCloud「桌面与文稿」同步范围：$INSTALL_DIR"
    echo "  该目录下的文件可能被标记为 dataless，导致服务启动时读文件失败（EDEADLK）。"
    echo "  请改用非同步目录，例如：$HOME/code/EverythingSearch"
    exit 1
fi
```

同时增加磁盘余量（≥5GB）与卷类型检查。

**② 新增 `scripts/migrate.sh`（P2）**
封装 8.1 的迁移步骤：download → bootout → 清理僵尸 → mv → 重建 venv → 重装 launchd → 冒烟验证 → 失败自动回滚。

**③ 新增 `scripts/uninstall.sh`（P2）**
`bootout` 本实例 + 删除 plist + 删除 `~/.gunicorn/gunicorn.ctl` 残留 +（可选）保留 `data/`。本次两个 `exit 127` 的僵尸 job 就是因为没有卸载路径而产生的。

**④ 文档纠偏清单（P3）**

| 文档 | 位置 | 修改 |
|---|---|---|
| `docs/PROJECT_MANUAL.md` | §4.7 与 §8（TCC 段、零部署指南） | 删除 `mkdir -p ~/Documents/code` 的示例；改为 `~/code`；明确"**禁止**安装到 `~/Documents`/`~/Desktop`/任何云同步目录"，并解释 TCC 是**进程读权限**而非字段限制 |
| `docs/PROJECT_MANUAL.md` | 磁盘需求 | "约 500MB" → "约 3–5GB（含稀疏索引与向量库，实测 data/ 已 1.4GB）" |
| `docs/INSTALL.md` | §FDA 授权 | 补充"若首次启动失败且日志出现 `Errno 11`/`Operation not permitted`，优先检查目录是否在同步盘" |
| `docs/INSTALL.md` | 升级/迁移 | 补充 `migrate.sh`、`uninstall.sh` 用法；说明实例后缀随路径变化、旧 plist 必须清理 |
| `scripts/launchd/*.plist` | 旧单实例模板 | 加 `ThrottleInterval` 与日志路径，或标注"仅参考，勿直接使用" |
| 新增 | `docs/RUNBOOK.md` | 故障速查：`Errno 11` → 查 dataless → `brctl download` → 仍失败则迁移目录 |

---

## 9. 实施计划

| 阶段 | 内容 | 停机 | 完成判据 |
|---|---|---|---|
| **Phase 0（当天）** | `brctl download` 落地数据；清理 2 个僵尸 job；给现有 plist 临时加 `ThrottleInterval` | 无 | 服务 healthy；`launchctl print` 只剩 2 个 job |
| **Phase 1（+1h）** | R1 迁移到 `~/code` + 重建 venv + 重装 launchd + TCC 重授权 | ~2min | 8.1 的 6 项验证全绿；连续 `kickstart -k` 3 次均 10s 内起来 |
| **Phase 2（+半天）** | R4/R5/R6：wrapper preflight、索引日志+通知、外部探针 | 无 | 故障注入测试通过（见 §10） |
| **Phase 3（+1天）** | R7/R8：health 改造与日志轮转 | 重启 1 次 | `/api/health` degraded 返回 503；日志 14 天自动清理 |
| **Phase 4（+2天）** | R9/R10：install/migrate/uninstall 脚本 + 文档纠偏 | 无 | 在临时目录跑通一次全新安装与卸载 |

**回滚策略**：每一阶段独立可回滚。Phase 1 的回滚点是"mv 回原位 + 重建 venv + 用备份 plist bootstrap"；Phase 2/3 的回滚点是 git revert（脚本与 plist 都在版本控制内）。

---

## 10. 验收标准（故障注入测试）

| # | 场景 | 注入方式 | 期望 |
|---|---|---|---|
| 1 | 冷启动 | `launchctl kickstart -k <app>` ×3 | 每次 ≤10s 起来，`/api/health` ok |
| 2 | 代码不可读 | `chmod 000 everythingsearch/services/llm_content.py` | wrapper 退出 75，日志含"关键文件不可读"与处置命令 |
| 3 | 数据未落地 | 人为删除 `data/sparse_index.db` 后重建为稀疏/或直接 `mv` 走 | wrapper 退出 75 或 health 报 `sparse_readable=false` |
| 4 | 磁盘不足 | 用 `mkfile` 占满测试卷（谨慎） | wrapper 退出 74，不启动 |
| 5 | 进程被杀 | `kill -9 $(pgrep -f 'gunicorn.*everythingsearch')` | launchd 30s 后拉起；若失败，探针 60s 内通知 |
| 6 | 服务整体不可用 | `launchctl bootout <app>` | 探针 60s 内发通知（这是本次事故的最关键用例） |
| 7 | 索引失败 | 临时改 `MY_API_KEY` 为错误值 | 索引 wrapper 退出非 0 + 桌面通知 + 当日 `index_*.log` 有 traceback |
| 8 | 迁移后残留 | 迁移后检查 `launchctl print` | 只有 app + index 两个 job，无 `exit 127` |

---

## 11. 附录：证据与命令速查

```bash
# 是否处于 iCloud「桌面与文稿」管辖
defaults read com.apple.finder FXICloudDriveDocuments    # 1 = 开启
defaults read com.apple.finder FXICloudDriveDesktop

# 找出未落地(dataless)的文件（关键诊断命令）
find <DIR> -type f | while read -r p; do
  set -- $(stat -f "%z %b" "$p"); [ "${2:-1}" = 0 ] && [ "${1:-0}" -gt 0 ] && echo "$1 $p"
done | sort -rn | head

# 直接看标志位（最直观）
ls -lO <DIR> | grep dataless

# 强制回迁
brctl download <DIR>

# 本次事故的关键日志
grep -c "Resource deadlock avoided" logs/app_err.log            # 1467
tail -3 logs/incremental_2026-11-20.log                          # 重启超时那行
grep -n "Resource deadlock avoided" logs/launchd_app_2026-11-20.log | head -1

# 实例与僵尸任务
launchctl print gui/$(id -u) | grep -A2 "com.jigger.everythingsearch"
```

**本次排查中确认的"非原因"**（避免后续重复排查）：代码变更、Python 版本升级、磁盘写满、EDR 拦截、开机重启、端口冲突。

---

*报告生成时间：2026-11-30 14:48 ｜ 依据：运行日志、文件系统状态、iCloud 配置、代码与 55 份设计文档*
