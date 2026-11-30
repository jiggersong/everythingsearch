#!/usr/bin/env bash
#
# 将 launchd plist 与仓库内 wrapper 对齐到当前安装目录（多实例安全）。
# 用法:
#   ./scripts/install_launchd_wrappers.sh [--only app,index] [项目根目录]
#   PROJECT_ROOT 默认为本脚本所在仓库根目录。
#   --only 可选值 app / index / probe，默认三者全装；选择 app 时会自动带上 probe
#   （探针用于发现"进程没起来"，脱离 app 没有意义）。
#
# 实例 ID = sha256(安装目录绝对路径) 前 12 位，Label 为
#   com.jigger.everythingsearch.app.<id>    搜索服务（KeepAlive）
#   com.jigger.everythingsearch.index.<id>  定时增量索引（每 30 分钟）
#   com.jigger.everythingsearch.probe.<id>  外部健康探针（每 60 秒，独立于服务进程）
#
# 需已存在 venv（或 .venv）与 everythingsearch 包；会 bootout 本实例旧 job 再 bootstrap。
#
set -euo pipefail

ONLY="app,index,probe"
PROJECT_ROOT=""
while [[ $# -gt 0 ]]; do
    case "$1" in
        --only)
            ONLY="${2:-}"
            shift 2
            ;;
        --only=*)
            ONLY="${1#*=}"
            shift
            ;;
        -h|--help)
            sed -n '2,20p' "$0"
            exit 0
            ;;
        *)
            PROJECT_ROOT="$1"
            shift
            ;;
    esac
done
PROJECT_ROOT="${PROJECT_ROOT:-$(cd "$(dirname "$0")/.." && pwd)}"
PROJECT_ROOT="$(cd "$PROJECT_ROOT" && pwd)"

want() { [[ ",${ONLY}," == *",$1,"* ]]; }
WANT_APP=0
WANT_INDEX=0
WANT_PROBE=0
if want app; then WANT_APP=1; fi
if want index; then WANT_INDEX=1; fi
if want probe; then WANT_PROBE=1; fi
if [[ "$WANT_APP" -eq 1 ]]; then
    WANT_PROBE=1   # 探针只在有常驻服务时才有意义
fi
if [[ "$WANT_APP" -eq 0 && "$WANT_INDEX" -eq 0 && "$WANT_PROBE" -eq 0 ]]; then
    echo "未选择任何 launchd 任务（--only 可选 app / index / probe）" >&2
    exit 1
fi
LAUNCH_AGENTS="${HOME}/Library/LaunchAgents"
LOG_DIR="${HOME}/Library/Logs/EverythingSearch"
UID_GUI="$(id -u)"

INSTANCE_SUFFIX="$(printf '%s' "$PROJECT_ROOT" | shasum -a 256 | awk '{print substr($1,1,12)}')"
LABEL_APP="com.jigger.everythingsearch.app.${INSTANCE_SUFFIX}"
LABEL_INDEX="com.jigger.everythingsearch.index.${INSTANCE_SUFFIX}"
LABEL_PROBE="com.jigger.everythingsearch.probe.${INSTANCE_SUFFIX}"

find_python_bin() {
    if [[ -x "${PROJECT_ROOT}/venv/bin/python" ]]; then
        echo "${PROJECT_ROOT}/venv/bin/python"
        return 0
    fi
    if [[ -x "${PROJECT_ROOT}/.venv/bin/python" ]]; then
        echo "${PROJECT_ROOT}/.venv/bin/python"
        return 0
    fi
    return 1
}

if ! PYTHON_BIN="$(find_python_bin)"; then
    echo "未找到虚拟环境 Python：请先创建 venv 或 .venv 并安装 requirements/base.txt" >&2
    exit 1
fi

# 与仓库根目录 config.py 的 PORT 一致
read_default_port() {
    "${PYTHON_BIN}" -c "import sys; sys.path.insert(0, '${PROJECT_ROOT}'); import config; print(getattr(config, 'PORT', 8000))" 2>/dev/null || echo "8000"
}
APP_PORT="$(read_default_port)"

mkdir -p "$LAUNCH_AGENTS" "$LOG_DIR" "${PROJECT_ROOT}/scripts"

echo "项目目录: $PROJECT_ROOT"
echo "实例后缀: $INSTANCE_SUFFIX"
echo "Python: $PYTHON_BIN"
echo "默认端口(来自 config.py): $APP_PORT"
echo "日志目录: $LOG_DIR"

APP_WRAPPER="${PROJECT_ROOT}/scripts/launchd_app_wrapper.sh"
INDEX_WRAPPER="${PROJECT_ROOT}/scripts/launchd_index_wrapper.sh"
PROBE_WRAPPER="${PROJECT_ROOT}/scripts/launchd_probe_wrapper.sh"

# wrapper 以仓库内模板为唯一事实来源，安装时复制到固定入口路径（plist 引用该路径）。
# 模板自解析 APP_DIR，因此仓库整体搬迁后重新执行本脚本即可重新对齐。
TEMPLATE_DIR="${PROJECT_ROOT}/scripts/launchd"
if [[ ! -d "$TEMPLATE_DIR" ]]; then
    # 目标目录不是完整仓库时，回退到本脚本所在仓库的模板
    TEMPLATE_DIR="$(cd "$(dirname "$0")" && pwd)/launchd"
fi
for pair in \
    "app_wrapper.sh:${APP_WRAPPER}" \
    "index_wrapper.sh:${INDEX_WRAPPER}" \
    "probe_wrapper.sh:${PROBE_WRAPPER}"; do
    template="${TEMPLATE_DIR}/${pair%%:*}"
    target="${pair#*:}"
    if [[ ! -f "$template" ]]; then
        echo "缺少 wrapper 模板: $template" >&2
        exit 1
    fi
    cp "$template" "$target"
    chmod +x "$target"
done
echo "wrapper 已就位: launchd_app_wrapper.sh / launchd_index_wrapper.sh / launchd_probe_wrapper.sh"

cat > "${PROJECT_ROOT}/scripts/.launchd_instance" << EOF
INSTANCE_SUFFIX=${INSTANCE_SUFFIX}
LABEL_APP=${LABEL_APP}
LABEL_INDEX=${LABEL_INDEX}
LABEL_PROBE=${LABEL_PROBE}
APP_PORT=${APP_PORT}
EOF

cat > "${PROJECT_ROOT}/scripts/.launchd_instance.mk" << EOF
LABEL_APP := ${LABEL_APP}
LABEL_INDEX := ${LABEL_INDEX}
LABEL_PROBE := ${LABEL_PROBE}
APP_PLIST := ${HOME}/Library/LaunchAgents/${LABEL_APP}.plist
INDEX_PLIST := ${HOME}/Library/LaunchAgents/${LABEL_INDEX}.plist
PROBE_PLIST := ${HOME}/Library/LaunchAgents/${LABEL_PROBE}.plist
EOF

# ---------------------------------------------------------------------------
# S7：清理僵尸实例
# 搬到新目录后旧实例的 plist 仍指向已不存在的入口路径，launchd 会以 exit 127
# 无限重启（2026-11-30 前就存在 2 个这样的僵尸）。这里在安装时自动清掉：
#   - 旧版固定 Label（com.jigger.everythingsearch.app / com.jigger.everythingsearch）
#   - 入口路径已不存在的实例
# ---------------------------------------------------------------------------
cleanup_stale_instances() {
    local plist label wrapper stale
    for plist in "${LAUNCH_AGENTS}"/com.jigger.everythingsearch.*.plist; do
        [[ -e "$plist" ]] || continue
        label="$(basename "$plist" .plist)"
        if [[ "$label" == "$LABEL_APP" || "$label" == "$LABEL_INDEX" || "$label" == "$LABEL_PROBE" ]]; then
            continue
        fi
        wrapper="$(/usr/libexec/PlistBuddy -c "Print :ProgramArguments:1" "$plist" 2>/dev/null || true)"
        stale=0
        case "$label" in
            com.jigger.everythingsearch.app|com.jigger.everythingsearch) stale=1 ;;
        esac
        if [[ -z "$wrapper" || ! -e "$wrapper" ]]; then
            stale=1
        fi
        if [[ "$stale" -eq 1 ]]; then
            launchctl bootout "gui/${UID_GUI}/${label}" 2>/dev/null || true
            rm -f "$plist"
            echo "已清理僵尸实例: ${label}（入口: ${wrapper:-<无>}）"
        fi
    done
}

echo "清理旧实例..."
cleanup_stale_instances

echo "停止本实例 launchd 任务（若存在）..."
for label in "$LABEL_APP" "$LABEL_INDEX" "$LABEL_PROBE"; do
    launchctl bootout "gui/${UID_GUI}/${label}" 2>/dev/null || true
done
sleep 1

PLIST_APP="${LAUNCH_AGENTS}/${LABEL_APP}.plist"
PLIST_INDEX="${LAUNCH_AGENTS}/${LABEL_INDEX}.plist"
PLIST_PROBE="${LAUNCH_AGENTS}/${LABEL_PROBE}.plist"

# S1：plist 统一加固
#   ThrottleInterval 30  崩溃退避 30s（默认 10s，11-20 事故中 10s 一轮重启了 1467 次）
#   KeepAlive true       仍保持"永远拉起"：本次事故最坏的不是重启风暴，而是"停了没人知道"；
#                        配合 wrapper 的失败退避与独立探针，既能自愈也不会把日志刷爆
#   ExitTimeOut 20       停止时给进程 20s 收尾
#   StandardOutPath/ErrorPath  放到 ~/Library/Logs，避免日志进仓库/云同步
if [[ "$WANT_APP" -eq 1 ]]; then
cat > "$PLIST_APP" << PLIST_APP
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>${LABEL_APP}</string>
    <key>ProgramArguments</key>
    <array>
        <string>/bin/bash</string>
        <string>${APP_WRAPPER}</string>
    </array>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>ThrottleInterval</key>
    <integer>30</integer>
    <key>ExitTimeOut</key>
    <integer>20</integer>
    <key>StandardOutPath</key>
    <string>${LOG_DIR}/app_launchd.out.log</string>
    <key>StandardErrorPath</key>
    <string>${LOG_DIR}/app_launchd.err.log</string>
</dict>
</plist>
PLIST_APP
fi

if [[ "$WANT_INDEX" -eq 1 ]]; then
cat > "$PLIST_INDEX" << PLIST_INDEX
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>${LABEL_INDEX}</string>
    <key>ProgramArguments</key>
    <array>
        <string>/bin/bash</string>
        <string>${INDEX_WRAPPER}</string>
    </array>
    <key>RunAtLoad</key>
    <true/>
    <key>StartInterval</key>
    <integer>1800</integer>
    <key>ThrottleInterval</key>
    <integer>30</integer>
    <key>ExitTimeOut</key>
    <integer>20</integer>
    <key>StandardOutPath</key>
    <string>${LOG_DIR}/index_launchd.out.log</string>
    <key>StandardErrorPath</key>
    <string>${LOG_DIR}/index_launchd.err.log</string>
</dict>
</plist>
PLIST_INDEX
fi

if [[ "$WANT_PROBE" -eq 1 ]]; then
cat > "$PLIST_PROBE" << PLIST_PROBE
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>${LABEL_PROBE}</string>
    <key>ProgramArguments</key>
    <array>
        <string>/bin/bash</string>
        <string>${PROBE_WRAPPER}</string>
    </array>
    <key>RunAtLoad</key>
    <true/>
    <key>StartInterval</key>
    <integer>60</integer>
    <key>ThrottleInterval</key>
    <integer>30</integer>
    <key>ExitTimeOut</key>
    <integer>10</integer>
    <key>StandardOutPath</key>
    <string>${LOG_DIR}/probe_launchd.out.log</string>
    <key>StandardErrorPath</key>
    <string>${LOG_DIR}/probe_launchd.err.log</string>
</dict>
</plist>
PLIST_PROBE
fi

selected_plists=()
if [[ "$WANT_APP" -eq 1 ]]; then
    selected_plists+=("$PLIST_APP")
fi
if [[ "$WANT_INDEX" -eq 1 ]]; then
    selected_plists+=("$PLIST_INDEX")
fi
if [[ "$WANT_PROBE" -eq 1 ]]; then
    selected_plists+=("$PLIST_PROBE")
fi

for plist in "${selected_plists[@]}"; do
    plutil -lint "$plist" >/dev/null || {
        echo "plist 校验失败: $plist" >&2
        exit 1
    }
done

echo "注册 launchd..."
for plist in "${selected_plists[@]}"; do
    launchctl bootstrap "gui/${UID_GUI}" "$plist"
done

if [[ "$WANT_APP" -eq 1 ]]; then
    echo "搜索服务: ${LABEL_APP}（KeepAlive + 崩溃退避 30s + 失败退避）"
fi
if [[ "$WANT_INDEX" -eq 1 ]]; then
    echo "定时索引: ${LABEL_INDEX}（约每 30 分钟）"
fi
if [[ "$WANT_PROBE" -eq 1 ]]; then
    echo "健康探针: ${LABEL_PROBE}（每 60 秒，独立进程，异常时桌面通知）"
fi
echo "查看状态: ./scripts/run_app.sh status"
echo "日志目录: ${LOG_DIR}"
echo ""
echo "⚠️  请授予 Python 与 /bin/bash「完全磁盘访问」权限（见 docs/INSTALL.md）。"
echo "⚠️  探针通过桌面通知告警；首次安装后可在「系统设置 → 通知」里允许 osascript 通知。"
