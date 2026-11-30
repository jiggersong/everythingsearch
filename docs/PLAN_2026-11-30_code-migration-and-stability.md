# 执行方案：`code` 目录整体搬迁 + 服务稳定性整改

> 生成时间：2026-11-30 ｜ 状态：**已全部执行完毕（搬迁 + S1–S11）**，落地记录见 §7
> 关联：[事故整改报告](INCIDENT_2026-11-30_SERVICE_OUTAGE.md)

---

## 0. 本轮已完成 & 当前状态

### 0.1 已修好：索引目录名（`TARGET_DIR`）

**事实（已于 2026-11-30 与你确认）**：磁盘上旧的 `个人`、`行业`、`技术` 三个顶层目录**已全部整合进 `me/`**；`work-all` 是**新增**目录（不是改名）；`heytea-code` 是代码目录。

此前 `config.py` 仍指向那三个已不存在的旧路径，导致 `me/` 下的全部内容**从未被索引**：

```diff
- TARGET_DIR = ["/Users/jigger/Documents/heytea","/Users/jigger/Documents/个人","/Users/jigger/Documents/行业","/Users/jigger/Documents/技术"]
+ TARGET_DIR = [
+     "/Users/jigger/Documents/heytea",
+     "/Users/jigger/Documents/me",        # 个人 + 行业 + 技术 整合后的目录
+     "/Users/jigger/Documents/work-all",  # 新增目录
+     "/Users/jigger/Documents/heytea-code",  # 代码目录（是否保留索引待确认）
+ ]
```

| 目录 | 来历 | 原始文件数 | 已索引条目 |
|---|---|---|---|
| `~/Documents/heytea` | 未变 | 7,900 | 7,021 |
| `~/Documents/me` | **个人 + 行业 + 技术 三者整合** | 625 | 525 |
| `~/Documents/work-all` | **新增目录** | 3,014 | 95 |
| `~/Documents/heytea-code` | 代码目录 | 567 | 44 |

> `work-all` 的 3,014 个原始文件里大部分是不可索引类型（png/xml/rels/无扩展名），实际入库仅 95 条。
> **待你确认**：`work-all`（新增）与 `heytea-code`（代码）是否要长期保留在索引范围内？不保留的话下轮增量会自动移除对应条目（139 条），一条命令即可恢复。

### 0.2 索引执行结果（你已手动跑完，已核验）

| 项 | 结果 |
|---|---|
| 运行时间 | 16:23:37 → 16:42:53（**19 分 15 秒**） |
| 扫描 | 7,685 个文件 + 1,142 篇 MWeb 笔记 |
| 新增 / 修改 / 删除 | **+666 / 0 / 0** |
| 成功 / 失败 | **666 / 0**（零失败） |
| 索引块 | Sparse 5,948 + Dense 5,948 |
| embedding 消耗 | 估算输入 **1,617,131 token**；缓存命中 4,238；远端文本 1,710；**326 批** |
| 服务侧生效 | `document_count` **73,318 → 79,266**（+5,948，与新增块数完全吻合）✅ |
| 后续增量 | 16:53、16:57 两轮均判定"索引已是最新，无需更新"✅ |

**结论：索引本身完全成功，内容已入库且可被检索。**

#### ⚠️ 但这次索引暴露了一个新问题（必须修）

日志里 **15:23:29** 和 **16:43:04** 两次出现：

```
ERROR [__main__] 索引已完成，但重启搜索服务失败: 停止搜索服务超时，请稍后手动重启搜索服务。
```

**根因已定位**（`infra/app_service_control.py:122-128`）：重启逻辑调用 `_wait_port_listeners_gone(port, timeout_sec=15)`，等端口 8000 **消失**。但服务由 launchd `KeepAlive` 托管 —— 进程一停就被立刻拉起并重新绑定端口，**端口永远不会"消失"**，于是必然等满 15 秒并抛错。

也就是说：**这两次"重启失败"是误报**，服务实际上已经重启成功（`document_count` 已更新、uptime 重置即为证据）。但它会：
- 让运维误以为索引没生效而重复操作；
- 在 11-20 那次真实故障里，把"启动失败"和"重启检测失败"混在同一句报错里，掩盖了真实原因。

**修复方向**（并入本文档 §2 的 S11）：改为 `launchctl kickstart -k <label>` 触发重启，然后**轮询 `/api/health` 直到 200**（而不是等端口消失），超时才报错。

---

### 0.3 本方案已执行完毕（2026-11-30 18:30 核对）

| 阶段 | 结果 |
|---|---|
| 批 1（7 个无服务项目） | ✅ 已搬到 `~/code` |
| 批 2（bookie、deepseek-harness） | ✅ 已搬到 `~/code`，plist 路径已改，服务正常（bookie :8765 / dsh-web :3080） |
| 批 3（EverythingSearch） | ✅ 已搬到 `~/code/EverythingSearch`，venv、launchd、`~/.bash_profile` 全部对齐；`~/Documents/code` 已删除（未建软链） |
| S1–S11 | ✅ 全部落地，详见 §7 |

---

## 1. 搬迁方案：`~/Documents/code` → `~/code`

### 1.1 可行性结论

| 判据 | 结论 |
|---|---|
| 是否同卷 | ✅ 是。`~/Documents` 与 `~/` 都在 `/dev/disk3s5`（`/System/Volumes/Data`） |
| 搬迁方式 | `mv` = 元数据改名，**瞬时完成、不复制数据、保留权限/xattr/mtime**，6.5GB 不需要几十分钟 |
| 数据风险 | 极低（同卷 rename 是原子操作，要么成功要么原样） |
| 主要风险 | **断链**：5 个 plist、venv 的 35 个脚本 shebang、shell 配置、DSH 会话目录命名 |

### 1.2 需要搬迁的项目清单（11 个，约 6.5GB）

| 项目 | 体积 | 类型 | 关键依赖 | 风险 | 搬迁后要处理 |
|---|---|---|---|---|---|
| `deepseek-harness` | 3.0G | Node（pnpm） | **launchd: `com.deepseek-harness.web`（:3080）** | 中 | 改 plist 绝对路径 |
| `EverythingSearch` | 2.6G | Python | **launchd: app + index 两个 job**、venv | **高** | 重建/修复 venv、重生成 plist、TCC 重授权 |
| `learn-claude-code` | 283M | Python | 无服务 | 低 | 无 |
| `WeKnora` | 252M | 未知/容器 | 无 launchd | 低 | 无 |
| `deer-flow` | 194M | 无 manifest | 无服务 | 低 | 无 |
| `bookie` | 149M | Node | **launchd: `com.bookie.library`**、自带 wrapper | 中 | 改 plist 绝对路径（wrapper 本身用相对路径 ✅） |
| `skills` | 14M | 数据 | 无 | 低 | 无 |
| `superpowers-zh` | 1.4M | Node | 无服务 | 低 | 无 |
| `pdf-normalization` | 876K | Python | 无服务 | 低 | 无 |
| `synology` | 580K | 无 | 无 | 低 | 无 |

> `deepseek-harness` 的 `node_modules` 是 pnpm 的**相对**符号链接（`-> .pnpm/...`），整体 `mv` 后照常工作，**不需要 `pnpm install`**。
> `bookie` 的服务 wrapper 用 `ROOT="$(cd "$(dirname "$0")/.." && pwd)"` 自解析路径，**脚本本身无需改**，只有 plist 要改。

### 1.3 依赖清单（精确到文件与行，已实测核对）

| # | 依赖 | 位置 | 现状 | 搬迁后动作 |
|---|---|---|---|---|
| 1 | app 服务 | `~/Library/LaunchAgents/com.jigger.everythingsearch.app.bff7d037f939.plist` | 指向 `Documents/code/EverythingSearch/scripts/launchd_app_wrapper.sh`，`KeepAlive` 无退避 | **删除后由 `install_launchd_wrappers.sh` 重新生成**（实例后缀会变） |
| 2 | index 服务 | `...com.jigger.everythingsearch.index.bff7d037f939.plist` | 同上 | 同上 |
| 3 | 僵尸 app | `...app.13f704a1d63b.plist` | 指向**已删除**的 `tmpSearch`，exit 127 | **直接删除**（bootout + rm） |
| 4 | 僵尸 index | `...index.13f704a1d63b.plist` | 同上 | **直接删除** |
| 5 | bookie 服务 | `~/Library/LaunchAgents/com.bookie.library.plist` | 硬编码 3 处：wrapper 路径、`WorkingDirectory`、`StandardOut/ErrorPath` | `sed` 批量替换前缀 |
| 6 | dsh web 服务 | `~/Library/LaunchAgents/com.deepseek-harness.web.plist` | 硬编码 `bin.ts` 绝对路径 + `WorkingDirectory` | 同上（注意：:3080，**不是**你当前界面） |
| 7 | shell 启动 | `~/.bash_profile:30-31` | `alias tocode='cd /Users/jigger/Documents/code'` + 登录时 `cd` 到该目录 | 改为 `~/code` |
| 8 | venv | `EverythingSearch/venv` | `venv/bin/` 下 **35 个脚本** shebang 硬编码 `#!/Users/jigger/Documents/code/EverythingSearch/venv/bin/python`；`pyvenv.cfg` 的 `command=` 行含旧路径（仅注释性质） | 见 §1.6 方案 A/B |
| 9 | 实例元数据 | `scripts/.launchd_instance`、`.launchd_instance.mk` | 记录旧后缀与旧 plist 路径 | 由 `install_launchd_wrappers.sh` 重生成 |
| 10 | DSH 会话目录 | `~/.dsh/sessions/--Users-jigger-Documents-code-EverythingSearch--/` | 会话按**工作目录路径**命名分桶 | 无需动作；搬家后新路径会产生新的会话目录，旧历史仍在原目录（可查） |

> ⚠️ 你当前正在使用的界面是 **DeepSeek Harness.app（pid 1609，:49278）**，它的 cwd 是 `~/.dsh/profiles/desktop`，**与 `com.deepseek-harness.web`（pid 99984，:3080）是两个进程**。搬迁 `deepseek-harness` 只会重启 :3080 那个服务，**不会中断本次会话**。

### 1.4 分三批执行（按风险递增，每批独立可回滚）

| 批次 | 内容 | 涉及服务 | 停机 | 预计耗时 | 状态 |
|---|---|---|---|---|---|
| 批 1 | 7 个无服务项目 | 无 | 无 | 2 分钟 | ✅ **已完成 2026-11-30 17:0x** |
| 批 2 | `bookie`、`deepseek-harness` | 2 个 launchd job | 各 ~10 秒 | 10 分钟 | ⏸ 待你确认后执行 |
| 批 3 | `EverythingSearch` | app + index | ~2 分钟 | 30 分钟 | ⏸ 待你确认后执行 |

#### 批 1：无服务项目 —— ✅ 已执行完毕

```bash
mkdir -p ~/code
for p in skills superpowers-zh pdf-normalization synology deer-flow WeKnora learn-claude-code; do
  mv ~/Documents/code/"$p" ~/code/"$p"
done
```

**执行结果（已核验）**：

| 检查 | 结果 |
|---|---|
| 7 个项目全部到位 | ✅ `~/code` 下 WeKnora、deer-flow、learn-claude-code、pdf-normalization、skills、superpowers-zh、synology |
| 源目录已清空 | ✅ `~/Documents/code` 仅剩 EverythingSearch、bookie、deepseek-harness |
| 总体积 | 1.1 GB（同卷 mv，瞬时完成） |
| git 仓库完好 | ✅ superpowers-zh / pdf-normalization / learn-claude-code 的 `git status` 正常 |
| 是否在 iCloud 管辖 | ✅ 不在 `Documents`/`Desktop` 下 |
| dataless 文件 | ✅ 0 |

#### 批 2：两个 node 服务

```bash
set -euo pipefail
UID_GUI=$(id -u)

# 1) 先停服务（必须先停：运行中的进程持有旧路径的打开句柄）
launchctl bootout "gui/$UID_GUI/com.bookie.library" 2>/dev/null || true
launchctl bootout "gui/$UID_GUI/com.deepseek-harness.web" 2>/dev/null || true

# 2) 搬迁
mv ~/Documents/code/bookie ~/code/
mv ~/Documents/code/deepseek-harness ~/code/

# 3) 改写 plist 中的绝对路径（只改前缀，保留其余结构）
for f in ~/Library/LaunchAgents/com.bookie.library.plist \
         ~/Library/LaunchAgents/com.deepseek-harness.web.plist; do
  cp "$f" "$f.bak.$(date +%Y%m%d%H%M)"
  sed -i '' 's#/Users/jigger/Documents/code/#/Users/jigger/code/#g' "$f"
  plutil -lint "$f"   # 必须 OK
done

# 4) 重新加载
launchctl bootstrap "gui/$UID_GUI" ~/Library/LaunchAgents/com.bookie.library.plist
launchctl bootstrap "gui/$UID_GUI" ~/Library/LaunchAgents/com.deepseek-harness.web.plist
```

**通过判据**：

```bash
launchctl print gui/$(id -u)/com.deepseek-harness.web | grep -E "state|pid"
curl -sS -o /dev/null -w "dsh-web :3080 -> %{http_code}\n" http://127.0.0.1:3080/
launchctl print gui/$(id -u)/com.bookie.library | grep -E "state|pid"
tail -5 ~/code/bookie/library/log/launchd-err.log
```

#### 批 3：`EverythingSearch`（本次事故主角，最后做）

```bash
set -euo pipefail
UID_GUI=$(id -u)

# 1) 停本实例（KeepAlive 会立刻拉起，所以先 bootout 卸载 job，而不是只 kill）
launchctl bootout "gui/$UID_GUI/com.jigger.everythingsearch.app.bff7d037f939" 2>/dev/null || true
launchctl bootout "gui/$UID_GUI/com.jigger.everythingsearch.index.bff7d037f939" 2>/dev/null || true

# 2) 清僵尸实例（指向已删除的 tmpSearch，exit 127）
launchctl bootout "gui/$UID_GUI/com.jigger.everythingsearch.app.13f704a1d63b" 2>/dev/null || true
launchctl bootout "gui/$UID_GUI/com.jigger.everythingsearch.index.13f704a1d63b" 2>/dev/null || true
rm -f ~/Library/LaunchAgents/com.jigger.everythingsearch.*.13f704a1d63b.plist
rm -f ~/Library/LaunchAgents/com.jigger.everythingsearch.app.bff7d037f939.plist \
      ~/Library/LaunchAgents/com.jigger.everythingsearch.index.bff7d037f939.plist

# 3) 搬迁（data/ 2.6G 同卷改名，瞬时）
mv ~/Documents/code/EverythingSearch ~/code/EverythingSearch
cd ~/code/EverythingSearch

# 4) 修 venv（见 §1.6，二选一；下面是"快速路径 A"，注意跳过符号链接！）
for f in venv/bin/*; do
  [ -L "$f" ] && continue                  # python / python3 / python3.11 是符号链接，绝不能碰
  [ -f "$f" ] || continue
  head -c 2 "$f" 2>/dev/null | grep -q '#!' || continue   # 只处理带 shebang 的脚本
  sed -i '' 's#/Users/jigger/Documents/code/EverythingSearch#/Users/jigger/code/EverythingSearch#g' "$f"
done
sed -i '' 's#/Users/jigger/Documents/code/EverythingSearch#/Users/jigger/code/EverythingSearch#g' venv/pyvenv.cfg

# 4.1) 自检：python 符号链接未被破坏 + 依赖可导入
ls -l venv/bin/python venv/bin/python3.11     # 必须仍是 -> 符号链接
./venv/bin/python -c "import flask, chromadb; print('deps OK')"

# 5) 重新生成 wrapper + plist（会自动计算新实例后缀、bootout 本实例旧 job）
./scripts/install_launchd_wrappers.sh

# 6) 冒烟
sleep 5
curl -sS http://127.0.0.1:8000/api/health; echo
```

**通过判据（全部必须满足）**：

| 检查 | 命令 | 期望 |
|---|---|---|
| 无 dataless | `ls -lO ~/code/EverythingSearch/data \| grep -c dataless` | `0` |
| 端口 | `lsof -nP -iTCP:8000 -sTCP:LISTEN` | master + worker 两个 PID |
| 健康 | `curl -s 127.0.0.1:8000/api/health` | `"ok":true` 且 `document_count>0` |
| 搜索 | `curl -s '127.0.0.1:8000/api/search?q=测试'` | 返回非空结果 |
| 实例唯一 | `launchctl print gui/$(id -u) \| grep -c "com.jigger.everythingsearch"` | `2`（app + index） |
| 无僵尸 | `launchctl print gui/$(id -u) \| grep -c "13f704a1d63b"` | `0` |
| 索引任务 | `ls -lt ~/code/EverythingSearch/logs/incremental_*.log \| head -1` | 当日文件，30 分钟内更新 |

### 1.5 TCC 重新授权（批 3 必做）

venv 重建或路径变化后，macOS 的"完全磁盘访问"授权需要重新确认：

```
系统设置 → 隐私与安全性 → 完全磁盘访问
  ① /opt/homebrew/opt/python@3.11/bin/python3.11
  ② /bin/bash
```

> 判据：`./scripts/run_app.sh status` 正常，且索引任务不再弹权限框。
> 注：移民后项目已不在 `~/Documents`，TCC 对它的约束大幅降低；但 `TARGET_DIR` 仍在 `~/Documents`（内容目录），**索引仍需要读 Documents，所以这个授权不能省**。

### 1.6 venv 的两种处理方式

| 方案 | 做法 | 用时 | 说明 |
|---|---|---|---|
| **A 快速修复（推荐先做）** | 只对 `venv/bin/` 下**带 shebang 的普通文件**做替换，再用 `sed` 改 `venv/pyvenv.cfg`；**必须跳过符号链接**（见下方脚本） | 秒级 | `venv/bin/python` 本身是指向 Homebrew 的符号链接，不受影响；launchd 用的是 `venv/bin/python -m gunicorn`，不依赖 shebang |
| **B 重建（更干净）** | `rm -rf venv && python3.11 -m venv venv && ./venv/bin/pip install -r requirements/base.txt` | 3–5 分钟 | 彻底消除旧路径；顺带把依赖对齐到锁定版本 |

**方案 A 的安全写法**（⚠️ 绝对不要 `sed -i` 直接铺 `venv/bin/*`）：

```bash
cd ~/code/EverythingSearch
for f in venv/bin/*; do
  [ -L "$f" ] && continue          # 跳过符号链接：python/python3/python3.11
  [ -f "$f" ] || continue
  head -c 2 "$f" | grep -q '#!' || continue
  sed -i '' 's#/Users/jigger/Documents/code/EverythingSearch#/Users/jigger/code/EverythingSearch#g' "$f"
done
sed -i '' 's#/Users/jigger/Documents/code/EverythingSearch#/Users/jigger/code/EverythingSearch#g' venv/pyvenv.cfg

# 自检
ls -l venv/bin/python venv/bin/python3.11      # 必须仍然是符号链接
./venv/bin/python -c "import flask, chromadb; print('deps OK')"
```

**为什么这条如此重要**：`sed -i` 会写入临时文件再 `rename` 覆盖原路径，作用在符号链接上会把链接本身替换成普通文件 —— 一旦碰了 `venv/bin/python3.11`，整个 venv 就废了，且报错信息会非常误导（看起来像"python 坏了"）。

**建议**：先 A，验证通过后择机做 B（换干净环境）。若走 B，别忘了 §1.5 的 TCC 重授权。

### 1.7 引用扫描（搬迁后自查，防止遗漏）

```bash
# 1) 系统层：谁还指向旧路径
grep -rIl "/Users/jigger/Documents/code/" ~/Library/LaunchAgents/ 2>/dev/null
grep -n "Documents/code" ~/.bash_profile ~/.zshrc ~/.zprofile ~/.profile 2>/dev/null

# 2) 项目层：源码/脚本里的硬编码（限定后缀，快）
for d in ~/code/*/; do
  n=$(grep -rIl --exclude-dir={node_modules,.git,venv,.venv,__pycache__,dist,build,.next,target} \
      --include="*.sh" --include="*.py" --include="*.json" --include="*.toml" \
      --include="*.yml" --include="*.yaml" --include="*.ts" --include="*.js" \
      "/Users/jigger/Documents/code/" "$d" 2>/dev/null | wc -l | tr -d ' ')
  [ "$n" != "0" ] && echo "$d : $n 个文件仍引用旧路径"
done

# 3) 修复 ~/.bash_profile
sed -i '' 's#/Users/jigger/Documents/code#/Users/jigger/code#g' ~/.bash_profile
```

### 1.8 回滚方案（每批独立）

| 批次 | 回滚动作 |
|---|---|
| 批 1 | `mv ~/code/<项目> ~/Documents/code/` |
| 批 2 | `bootout` 两个 job → `mv` 回 → `cp` 回 `.bak.*` 的 plist → `bootstrap` |
| 批 3 | `bootout` app/index → `mv ~/code/EverythingSearch ~/Documents/code/` → 用备份 plist `bootstrap`（若走了方案 B 重建 venv，回滚后需再修一次 shebang） |

> 每批搬迁前后各做一次 `ls -la ~/Documents/code` 与 `ls -la ~/code` 快照，便于比对。

### 1.9 搬迁后 `~/Documents/code` 怎么处理

三个选项，建议 **B**：

| 方案 | 做法 | 评价 |
|---|---|---|
| A 直接删空目录 | `rmdir ~/Documents/code` | 最干净；但旧脚本会报错 |
| **B 保留软链（推荐）** | `ln -s ~/code ~/Documents/code` | 兼容老路径；**不会重新引入 dataless 问题**，因为真实文件在 `~/code`。缺点：容易让人以为项目还在 Documents |
| C 完全不动 | 留空目录 | 无害，但下次误操作可能又建项目进去 |

> 若选 B，注意别让新项目再落在 `~/Documents` 下。

---

## 2. 稳定性整改（B 类问题，S1–S9）

> 与搬迁解耦：搬迁解决"会不会坏"，本节解决"坏了多久被发现、能不能自愈"。

### 2.1 缺陷 → 措施映射

| # | 缺陷（本次事故中的作用） | 措施 | 优先级 |
|---|---|---|---|
| 1 | plist 无 `ThrottleInterval`，`KeepAlive` 无条件 → 10s 一轮重启 1467 次 | S1 | P0 |
| 2 | 无启动自检，失败原因不可读 | S2 | P0 |
| 3 | 索引任务不落 stdout/stderr，唯一报错写在无人看的文件里 | S3 | P0 |
| 4 | 无外部探针，挂了 10 天没人知道 | S4 | P0 |
| 5 | `/api/health` 恒 200、只查 Chroma、每次新建 client | S5 | P1 |
| 6 | 日志（`launchd_app_*.log`、`incremental_*.log`）无轮转无上限 | S6 | P1 |
| 7 | 多实例残留（2 个 exit 127 僵尸） | S7 | P0（批 3 已含） |
| 8 | 启动反复失败无熔断 | S8 | P2 |
| 9 | **索引根目录改名后无人发现**（今天的问题） | S9 | P0 |
| 10 | **扫描器不排除 `node_modules`**（新发现） | S10 | P1 |
| 11 | **重启检测等"端口消失"，在 KeepAlive 下必然误报**（新发现，见 §0.2） | S11 | P0 |

> S10、S11 是核验 11-30 这次索引时新发现的，均已实测确认。

### 2.2 S1：plist 统一加固

适用于 `everythingsearch.app`、`bookie.library`、`deepseek-harness.web`（index 任务只有 `StartInterval`，不需要 `KeepAlive`）。

```xml
<key>ThrottleInterval</key><integer>30</integer>     <!-- 崩溃退避 30s，替代默认 10s -->
<key>ExitTimeOut</key><integer>20</integer>
<key>KeepAlive</key>
<dict><key>SuccessfulExit</key><false/></dict>       <!-- 仅异常退出才拉起 -->
<key>StandardOutPath</key><string>/Users/jigger/Library/Logs/EverythingSearch/<name>.out.log</string>
<key>StandardErrorPath</key><string>/Users/jigger/Library/Logs/EverythingSearch/<name>.err.log</string>
```

> 为什么必须加 `StandardOutPath/ErrorPath`：本次 `preflight` 类报错若只写 stdout，会进 `/dev/null`。**日志目录放到 `~/Library/Logs`**，不要放仓库内（避免日志进云同步）。

### 2.3 S2：app wrapper 加 preflight

替换 `scripts/launchd_app_wrapper.sh`（由 `install_launchd_wrappers.sh` 生成，需同步改模板）：

```bash
#!/usr/bin/env bash
set -uo pipefail
APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
PY="$APP_DIR/venv/bin/python"
LOG_DIR="$HOME/Library/Logs/EverythingSearch"
mkdir -p "$LOG_DIR"
exec >>"$LOG_DIR/app_launcher_$(date +%Y-%m-%d).log" 2>&1
log() { printf '%s [%s] %s\n' "$(date '+%F %T')" "$$" "$*"; }

# 0) 位置守卫：绝不允许落在 iCloud 同步 / TCC 保护目录
case "$APP_DIR" in
  "$HOME/Documents/"*|"$HOME/Desktop/"*|"$HOME/Downloads/"*|"$HOME/Library/Mobile Documents/"*)
    log "FATAL[78] 安装目录在 iCloud 同步/TCC 保护范围: $APP_DIR"
    log "        该目录下文件可能被标记 dataless，启动读文件会返回 EDEADLK；请迁到 ~/code"; exit 78 ;;
esac

# 1) 解释器
"$PY" -c 'pass' 2>/dev/null || { log "FATAL[78] 解释器不可用: $PY"; exit 78; }

# 2) 关键源码可读
for f in everythingsearch/app.py everythingsearch/services/nl_search_service.py; do
  "$PY" -c "open('$APP_DIR/$f','rb').read(4096)" 2>/dev/null \
    || { log "FATAL[75] 关键文件不可读: $f（疑似 dataless/权限）"; exit 75; }
done

# 3) data/ 不得有 dataless
n=$(ls -lO "$APP_DIR/data" 2>/dev/null | grep -c 'dataless')
[ "${n:-0}" -gt 0 ] && { log "FATAL[75] data/ 有 $n 个 dataless 文件；处置: brctl download \"$APP_DIR/data\""; exit 75; }

# 4) 磁盘余量
avail=$(df -k "$APP_DIR" | awk 'NR==2{print $4}')
[ "${avail:-0}" -lt 2097152 ] && { log "FATAL[74] 磁盘余量 ${avail}KB < 2GB"; exit 74; }

log "preflight OK"
cd "$APP_DIR" || exit 1
exec "$PY" -m gunicorn -c "$APP_DIR/gunicorn.conf.py" \
     --bind "127.0.0.1:$("$PY" -c 'import config; print(getattr(config,"PORT",8000))')" \
     -w 1 --timeout 120 everythingsearch.app:app
```

### 2.4 S3：索引 wrapper 留证 + 告警 + 目录漂移校验

替换 `scripts/launchd_index_wrapper.sh` 模板：

```bash
#!/usr/bin/env bash
set -uo pipefail
APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
PY="$APP_DIR/venv/bin/python"
LOG_DIR="$HOME/Library/Logs/EverythingSearch"
mkdir -p "$LOG_DIR"; LOG="$LOG_DIR/index_$(date +%Y-%m-%d).log"

notify() { /usr/bin/osascript -e "display notification \"$1\" with title \"EverythingSearch\"" 2>/dev/null || true; }

cd "$APP_DIR" || { echo "$(date '+%F %T') APP_DIR 不可进入" >>"$LOG"; exit 1; }

# S9：索引根目录漂移守卫（本次"改名"问题的直接对策）
missing=$("$PY" - <<'EOF'
import config, os
print("\n".join(d for d in config.get_target_dirs() if not os.path.isdir(d)))
EOF
)
if [ -n "$missing" ]; then
  echo "$(date '+%F %T') [WARN] TARGET_DIR 中以下目录不存在，其内容不会被索引：" >>"$LOG"
  echo "$missing" >>"$LOG"
  notify "索引根目录缺失：$(echo "$missing" | head -1) 等，请检查 config.py TARGET_DIR"
fi

echo "===== $(date '+%F %T') 开始 =====" >>"$LOG"
"$PY" -u -m everythingsearch.incremental >>"$LOG" 2>&1
rc=$?
echo "===== $(date '+%F %T') 结束 rc=$rc =====" >>"$LOG"

if [ $rc -ne 0 ]; then
  reason=$(grep -E '^[A-Za-z_.]*(Error|Exception):' "$LOG" | tail -1)
  notify "增量索引失败 rc=$rc ${reason:-（无摘要）}；详见 index_$(date +%Y-%m-%d).log"
fi
exit $rc
```

> 与现状的两点差异：**不再用 `exec`**（会丢失退出码）；**stdout/stderr 全部落盘**（当前 import 阶段崩溃的 traceback 直接丢失）。

### 2.5 S4：外部探针（本次事故唯一"能救命"的机制）

新增 `~/.local/bin/everythingsearch_probe.sh` + 独立 launchd job（`StartInterval=60`）：

```bash
#!/usr/bin/env bash
set -uo pipefail
URL="http://127.0.0.1:8000/api/health"
DIR="$HOME/Library/Logs/EverythingSearch"; mkdir -p "$DIR"
STATE="$DIR/probe.state"; LOG="$DIR/probe_$(date +%Y-%m-%d).log"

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
    fail) /usr/bin/osascript -e 'display notification "搜索服务不可用（详见 probe 日志）" with title "EverythingSearch 告警"' ;;
    ok)   [ "$prev" = fail ] && /usr/bin/osascript -e 'display notification "搜索服务已恢复" with title "EverythingSearch"' ;;
  esac
  printf '%s' "$cur" >"$STATE"
fi

find "$DIR" -name '*.log' -mtime +14 -delete 2>/dev/null || true
```

plist 要点：`StartInterval=60`、`RunAtLoad=true`、`StandardOutPath/ErrorPath` 指向 `~/Library/Logs/EverythingSearch/`。
**必须独立成 job** —— 进程内自检发现不了"进程根本没起来"。

### 2.6 S5：`/api/health` 改造

现状：`app.py:79-83` 恒返回 200；`health_service.py:95-106` 只查 Chroma `count()`，且**每次请求新建 `PersistentClient`**。

改动清单：

1. 返回值语义：`return jsonify(asdict(snapshot)), (200 if snapshot.ok else 503)`；
2. 增加 `storage` 分项：`dataless_files`、`free_bytes`、`sparse_readable`；
3. Chroma client 改进程级单例复用；
4. `ok = vectordb.ok and storage.ok`。

### 2.7 S6：日志保留

- `~/Library/Logs/EverythingSearch/*.log`：探针 job 里已带 `find -mtime +14 -delete`；
- 仓库内 `logs/` 只保留应用自身日志（`app.log/app_err.log/cli.log/incremental_*.log`），并在 `probe.sh` 里加一条对仓库 `logs/` 的 `+30 天` 清理；
- 迁移后 `logs/` 已随项目移出 `~Documents`。

### 2.8 S7：僵尸实例清理

已并入 §1.4 批 3 步骤 2。额外建议：`uninstall.sh`（见报告 §8.5）避免下次搬家再产生僵尸。

### 2.9 S8：启动失败熔断（P2，可选）

在 wrapper 里维护 `~/.cache/everythingsearch/boot_failures`：30 分钟内累计 ≥5 次 preflight 失败 → 写出 `boot_blocked` 标记并 `notify` 一次，之后仍退出（但日志不再刷屏）。人工清除标记后恢复。
> 权衡：熔断会让服务更久不可用，但能停止日志爆炸并强制人介入。建议先只做"计数 + 一条通知"，不做真熔断。

### 2.10 S9：索引根目录漂移守卫

见 §2.4 中 `missing` 段。**这是今天"目录改名"问题的直接对策**：目录不存在时立刻桌面通知，而不是静默只索引剩下的。

### 2.11 S10：扫描器排除 `node_modules` 等目录（新发现）

**现状**：全包 `grep node_modules` **零命中**，扫描器只跳过隐藏目录（`document_scan.py:638`），**不跳过 `node_modules` / `dist` / `build` / `target` / `vendor`**。

**风险**：一旦某个被索引目录里出现 `node_modules`（例如 `work-all` 下某个项目 `npm install`），几千上万个 `.js/.json/.md` 文件会被全量解析 + 向量化 —— 既烧 token，又用噪声污染搜索结果。今天 `work-all` 恰好没有 `node_modules` 才没事。

**改法**（`document_scan.py:638` 附近，两处 `os.walk` 都要改）：

```python
_SKIP_DIRS = {'.git', '.svn', '.hg', 'node_modules', 'dist', 'build', 'target',
              'vendor', '__pycache__', '.venv', 'venv', '.next', '.cache'}

# 原: dirs[:] = [d for d in dirs if not d.startswith('.')]
dirs[:] = [d for d in dirs if not d.startswith('.') and d not in _SKIP_DIRS]
```

**同时建议**在 `config.py` 增加可配置项，便于按需扩展：

```python
INDEX_EXCLUDE_DIRS = ["node_modules", "dist", "build", "target", "vendor"]
```

**验收**：在 `work-all` 下造一个 `node_modules/x/1.js`，跑一次索引，确认扫描文件数不增加。

### 2.12 S11：重启检测改为"轮询健康"而非"等端口消失"（新发现，P0）

**现状**（`infra/app_service_control.py:122-128`）：

```python
def _wait_port_listeners_gone(port, timeout_sec=15.0):
    ...
    raise RuntimeError("停止搜索服务超时，请稍后手动重启搜索服务。")
```

**为什么必然误报**：服务由 launchd `KeepAlive` 托管。停掉进程后 launchd 立刻拉起新的 master 并重新 bind 端口 —— **端口不存在"消失"的窗口**，"停止"检测必然等满 15 秒并抛错。11-30 的 15:23 与 16:43 两次报错都是这个原因（服务其实已经重启成功）。

**改法**：

```python
def restart_app_service(service: LaunchdAppService, port: int, timeout_sec: float = 30.0) -> None:
    """用 launchctl kickstart 原地重启，再轮询健康接口确认真的起来了。"""
    subprocess.run(["launchctl", "kickstart", "-k", service.job_target], check=False)

    deadline = time.time() + timeout_sec
    last_err = ""
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=2) as r:
                if r.status == 200 and b'"ok":true' in r.read():
                    return
                last_err = f"health={r.status}"
        except Exception as exc:
            last_err = str(exc)
        time.sleep(0.5)
    raise RuntimeError(
        f"重启搜索服务超时（{timeout_sec}s）：{last_err}；"
        f"请查看 ~/Library/Logs/EverythingSearch/app_launcher_*.log 与 app_err.log"
    )
```

**配套**：报错文案必须区分"启动失败"与"重启检测失败"，绝不能像 11-20 那样把两者混成一句
`索引已完成，但重启搜索服务失败: 重启搜索服务超时`——那句话掩盖了真正的 EDEADLK 根因。

**验收**：手动跑一次增量索引，日志应出现"重启完成"，且 `/api/health` uptime 归零。

---

## 3. 执行顺序与时间窗

| 阶段 | 内容 | 停机 | 前置 | 状态 |
|---|---|---|---|---|
| **P0-1** | 清僵尸 plist + `ThrottleInterval` | 无 | 无 | ✅ 已完成（随批 3 + 安装脚本自动清理） |
| **P0-2** | 批 1（7 个无服务项目） | 无 | 无 | ✅ 已完成 |
| **P0-3** | 批 2（bookie、deepseek-harness） | 各 ~10s | 无 | ✅ 已完成 |
| **P1-1** | 批 3（EverythingSearch 搬家 + venv + 重装 launchd） | ~2min | 建议在你不使用搜索服务时 | ✅ 已完成 |
| **P1-2** | S2/S3/S4 + **S11** | 无（重启一次） | 批 3 完成 | ✅ 已完成 |
| ~~P1-3~~ | ~~触发一次增量索引~~ | — | — | ✅ 你已手动完成 + 搬迁后自动跑完一轮 |
| **P1-4** | S10 + 按 §5.2-A 调整 `TARGET_DIR`（只索引 `heytea` + `me`） | 重启 1 次 | 无 | ✅ 已完成 |
| **P2** | S5（health 503）+ S6（日志保留）+ S8（计数告警/退避） | 重启 1 次 | 无 | ✅ 已完成 |

**建议时间窗**：批 3 放在你连续 40 分钟不使用搜索服务的时间段。其余步骤随时可做。
> 注意：批 3 之后会再做一次增量索引（因为服务与路径变了），但**没有大块新增内容**，预计 1 分钟内完成。

---

## 4. 验收清单（可逐条打勾）

```bash
SUF=$(awk -F= '/^INSTANCE_SUFFIX=/{print $2}' ~/code/EverythingSearch/scripts/.launchd_instance)

# A. 位置与残留引用
ls -lO ~/code/EverythingSearch/data | grep -c dataless                  # 期望 0
grep -rIl "/Users/jigger/Documents/code/" ~/Library/LaunchAgents/*.plist  # 期望无输出（.bak 不算）
grep -n "Documents/code" ~/.bash_profile                                 # 期望无输出

# B. 服务与实例（3 个 job：app / index / probe）
ls ~/Library/LaunchAgents/com.jigger.everythingsearch.*.plist | grep -vc '\.bak'   # 期望 3
launchctl list | grep -c everythingsearch                               # 期望 3（探针/索引空闲时也列出）
launchctl print "gui/$(id -u)/com.jigger.everythingsearch.app.$SUF" | grep state    # 期望 running
curl -s 127.0.0.1:8000/api/health                                       # ok:true + storage.status=ok
lsof -nP -iTCP:3080 -sTCP:LISTEN                                        # dsh web 正常

# C. 冷启动（模拟本次故障场景）
launchctl kickstart -k "gui/$(id -u)/com.jigger.everythingsearch.app.$SUF"
sleep 3 && curl -s -o /dev/null -w "%{http_code}\n" 127.0.0.1:8000/api/health   # 期望 200（实测 ~2s）

# D. 告警（验证"能发现故障"）
launchctl bootout "gui/$(id -u)/com.jigger.everythingsearch.app.$SUF"
sleep 70 && tail -3 ~/Library/Logs/EverythingSearch/probe_$(date +%F).log   # 期望 ok -> fail
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/com.jigger.everythingsearch.app.$SUF.plist
sleep 70 && tail -2 ~/Library/Logs/EverythingSearch/probe_$(date +%F).log   # 期望 fail -> ok

# E. 索引（验证 TARGET_DIR 生效 + 目录漂移守卫）
launchctl kickstart -k "gui/$(id -u)/com.jigger.everythingsearch.index.$SUF"
tail -20 ~/Library/Logs/EverythingSearch/index_$(date +%F).log
# 期望：正常结束 rc=0；把 TARGET_DIR 里某个目录临时改名后重跑，应出现 WARN + 桌面通知
```

---

## 5. 决策记录（已确认 / 待确认）

### 5.1 已确认（2026-11-30）

| # | 决策点 | 你的决定 | 落地状态 |
|---|---|---|---|
| 1 | 目录名映射 | `me` = 个人 + 行业 + 技术（三者已整合）；`work-all` 是**新增**目录；`heytea-code` 是代码目录 | ✅ 已按此更正 `config.py` 注释与文档 |
| 2 | 搬迁目标 | `~/code` | ✅ 已生效（批 1 已搬完） |
| 3 | 谁来执行 | 全部由我操作；**批 2 / 批 3 执行前必须跟你确认** | ✅ 执行中 |
| 4 | `~/Documents/code` 收尾 | **不做软链，做干净**；老脚本引用的直接改脚本 | ⏳ 批 3 完成后删除目录 + 改 `~/.bash_profile` |
| 5 | 索引策略 | 你已手动跑完增量索引 | ✅ 已核验：+666 文件 / 0 失败 / document_count 79,266 |

### 5.2 追加决策（2026-11-30 你已拍板）

| # | 决策点 | 你的决定 | 落地状态 |
|---|---|---|---|
| A | `work-all`、`heytea-code`、搬迁后的 `~/code` 是否纳入索引 | **都不索引** | ✅ `TARGET_DIR` 只保留 `~/Documents/heytea` + `~/Documents/me`；下轮增量已移除 139 条 |
| B | S10 排除范围 | 按建议一起排除 `dist/build/target/vendor` | ✅ 新增 `INDEX_EXCLUDE_DIRS`（含 `node_modules`、`__pycache__`、`.venv` 等） |
| C | 旧路径是否留软链 | **不留**，老脚本直接改 | ✅ `~/Documents/code` 已删除；`~/.bash_profile` 的 `tocode` 与登录 `cd` 已改到 `~/code` |

> 关于"做干净"：批 3 完成后我会
> ① 删除空的 `~/Documents/code`（不建软链）；
> ② 把 `~/.bash_profile:30-31` 的 `tocode` 别名与登录 `cd` 改到 `~/code`；
> ③ 全盘再扫一遍是否还有脚本引用旧路径，逐个改掉而不是留兜底。

---

## 6. 附：本次核对过的关键事实（防重复排查）

| 事实 | 值 | 来源 |
|---|---|---|
| `~/Documents` 与 `~/` 同卷 | `/dev/disk3s5` | `df` |
| iCloud「桌面与文稿」 | 开启（`FXICloudDriveDesktop/Documents=1`） | `defaults read com.apple.finder` |
| 第三方 File Provider 域 | 无（`~/Library/CloudStorage` 空） | `ls` |
| venv 旧路径痕迹 | 35 个 `venv/bin/*` shebang + `pyvenv.cfg` 的 `command=` 行 | `grep` |
| 引用了 `Documents/code` 的 plist | 6 个（含 2 个僵尸） | `grep ~/Library/LaunchAgents` |
| shell 配置引用 | `~/.bash_profile:30-31` | `grep` |
| bookie wrapper | 用 `$(dirname "$0")` 自解析，**无需改** | 读文件 |
| deepseek-harness node_modules | pnpm 相对符号链接，**无需重装** | `find -type l` |
| 当前界面进程 | DeepSeek Harness.app pid 1609 @ :49278，**与 dsh web(:3080) 无关** | `lsof` |
| 索引执行结果 | 16:23→16:42 共 19m15s，+666 文件 / 0 失败 / 1,617,131 token / 326 批 | `incremental_2026-11-30.log` |
| 索引后服务状态 | `document_count` 73,318 → **79,266**（+5,948 = 新增块数） | `/api/health` |
| 扫描器排除规则 | **只跳过隐藏目录，不排除 `node_modules`**（全包 grep 零命中） | `document_scan.py:638` |
| 重启检测实现 | `_wait_port_listeners_gone(port, 15s)` — KeepAlive 下必然超时误报 | `app_service_control.py:122-128` |


---

## 7. 落地记录与新发现（2026-11-30 18:30）

### 7.1 S1–S11 实施对照

| 项 | 实施位置 | 验收证据 |
|---|---|---|
| S1 plist 加固 | `scripts/install_launchd_wrappers.sh` 生成三个 plist；bookie / dsh-web 也补了 `ThrottleInterval=30`、`ExitTimeOut=20` | `plutil -p` 可见；`tests/test_launchd_wrappers.py` 断言 |
| S2 启动自检 | `scripts/launchd/app_wrapper.sh`（位置/TCC 守卫、解释器、关键源码、`data/` dataless、磁盘余量） | `~/Library/Logs/EverythingSearch/app_launcher_*.log` 每次启动一行 `preflight OK`；冷启动实测 2 秒 200 |
| S3 索引留证 | `scripts/launchd/index_wrapper.sh`（去 `exec`、全量落盘、失败通知） | `index_2026-11-30.log` 有 `开始 / 结束 rc=0` 分界 |
| S4 外部探针 | `scripts/launchd/probe_wrapper.sh` + `com.jigger.everythingsearch.probe.<后缀>` | 主动 `bootout` 后 22 秒探针记录 `ok -> fail` 并弹通知；恢复后 `fail -> ok` |
| S5 health 503 | `everythingsearch/app.py`、`services/health_service.py` | 新增 `storage` 分项；降级返回 503；`tests/test_health_service.py`、`tests/test_app.py` |
| S6 日志保留 | 探针 wrapper 内 `find -mtime +14/+30 -delete` | 首次安装后日志目录已就绪 |
| S7 僵尸实例 | 安装脚本 `cleanup_stale_instances()`（含旧版固定 Label） | 安装输出"清理旧实例"；当前 3 个实例、无僵尸 |
| S8 失败计数/退避 | `app_wrapper.sh` 的 `record_failure()`（30 分钟窗口、5 次告警一次、之后退避 180s） | 逻辑随 wrapper 安装；单测覆盖启动路径不便，靠日志核对 |
| S9 漂移守卫 | `index_wrapper.sh` 中 `config.get_target_dirs()` 存在性检查 | 目录缺失时 `WARN` + 桌面通知 |
| S10 目录排除 | `config.INDEX_EXCLUDE_DIRS` → `infra/settings.py` → `indexing/scan_filters.py`，4 处 `os.walk` 全部接入 | `tests/test_indexing_file_scanner.py` 新增 2 例 |
| S11 重启检测 | `infra/app_service_control.py`（`_fetch_health_snapshot` 兼容 503、`_wait_service_healthy` 区分故障类型） | 索引后重启实测：`正在重启搜索服务...` → 2.8 秒后 `搜索服务已就绪。`，`uptime` 归零 |

### 7.2 新增发现（实施时才暴露出来的）

1. **`launchctl kickstart -k` 也会被 `ThrottleInterval` 节流。**
   给 plist 设了 `ThrottleInterval=30` 之后，索引结束触发的 `kickstart -k` 如果紧跟在上一次启动的 30 秒内，launchd 会等到节流窗口过去才重新拉起——实测服务停机 **26 秒**。
   因此重启实现改为 **`bootout` + `bootstrap`**（显式卸载再装载，不受节流影响，停机 2-4 秒），并加上"等待 job 真正卸载"与"卸载超时退回 kickstart"两道保险，保证不会把服务留在停止态。

2. **搬迁后第一轮增量索引会重建全部 MWeb 笔记（1142 条）。**
   `data/mweb_export` 随仓库搬家，笔记的绝对路径变了，增量比对把它们判成"删除 + 新增"，于是 17:16 那轮跑了 9 分 38 秒。但 embedding 缓存全部命中（5660 块、0 次远端调用），**没有额外费用**，`document_count` 也从 77,359 收敛到 77,578 后稳定。以后再搬家会重复这一轮，属可接受的一次性成本。

3. **`KeepAlive{SuccessfulExit:false}` 的风险大于收益。**
   实测中一次正常退出（SIGTERM，exit 0）会让服务一直停着，直到人去处理——这正是本次事故最糟糕的形态（"停了没人知道"）。最终保留 `KeepAlive=true` + `ThrottleInterval=30` + wrapper 失败退避（连续 5 次失败后每次多睡 180 秒），既保留自愈能力，又不会重现"10 秒一轮重启 1467 次"的日志风暴。

4. **旧实例在 launchd 的 `disabled services` 表里留有 `=> enabled` 记录。**
   这是 override 数据库的残留（不是已加载的 job），`launchctl list` 里看不到、也不占资源；清它需要改系统受保护文件，收益为零，**保留不动**。验收以"plist 文件数 = 3 且 `launchctl print` 里 `state = running`"为准，不要再用 `grep -c com.jigger.everythingsearch`（会把残留记录算进去，得出 4 这种误导性数字）。

### 7.3 当前运行态（2026-11-30 18:40，已核对）

> 核对方式：`launchctl list | grep -c everythingsearch` = **3**；`launchctl print gui/$(id -u)/com.jigger.everythingsearch.probe.<后缀>` 显示 `runs = 13`、`last exit code = 0`。
> 注意：在 AI 代理的受限沙箱里 `launchctl list` 会返回空（`launchctl print` 正常），验证时需在真实终端执行。


| 组件 | 状态 |
|---|---|
| 搜索服务 `:8000` | running，`/api/health` 200，`document_count` 77,578 |
| 定时索引 | `StartInterval=1800`；18:09 那轮判定"索引已是最新"，未触发重启 |
| 健康探针 | 每 60 秒；本轮已实测 `ok -> fail -> ok` 全链路告警 |
| bookie `:8765` | running，200 |
| dsh-web `:3080` | running，401（鉴权正常） |
| 其它 | `~/Documents/code` 已删除；`~/.bash_profile` 指向 `~/code`；`data/` 0 dataless |
