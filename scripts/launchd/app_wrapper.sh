#!/usr/bin/env bash
# EverythingSearch 应用启动入口（launchd 调起，也可手工执行）。
#
# 为什么先自检再启动：2026-11-20 服务连续 10 天不可用的根因是索引数据位于 iCloud
# 同步目录，文件被标记 dataless，读取时返回 EDEADLK；当时没有任何前置校验，
# 失败只剩一条埋在 10MB 日志里的 traceback。这里把"能明确诊断的失败"提前到启动前，
# 并用固定退出码 + 一行 FATAL 日志表达，便于 launchd 退避与人工排查。
#
# 退出码约定：
#   74 磁盘余量不足 / 75 数据不可读（dataless、权限） / 78 配置或环境错误
set -uo pipefail

APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
# 兼容只有 .venv 的安装（install.sh 两种目录名都支持）
PY="$APP_DIR/venv/bin/python"
[ -x "$PY" ] || PY="$APP_DIR/.venv/bin/python"
LOG_DIR="${HOME}/Library/Logs/EverythingSearch"
mkdir -p "$LOG_DIR" || exit 78
exec >>"$LOG_DIR/app_launcher_$(date +%Y-%m-%d).log" 2>&1

log() { printf '%s [%s] %s\n' "$(date '+%F %T')" "$$" "$*"; }
notify() {
    /usr/bin/osascript -e "display notification \"$1\" with title \"EverythingSearch\"" \
        >/dev/null 2>&1 || true
}

STATE_DIR="${HOME}/.cache/everythingsearch"
FAIL_FILE="$STATE_DIR/boot_failures"
ALERT_FILE="$STATE_DIR/boot_alerted"

# S8：启动失败计数（30 分钟窗口）。只做"计数 + 一次通知"，不做真熔断。
record_failure() {
    mkdir -p "$STATE_DIR" 2>/dev/null || return 0
    local now cutoff count
    now="$(date +%s)"
    cutoff=$((now - 1800))
    {
        cat "$FAIL_FILE" 2>/dev/null || true
        echo "$now"
    } | awk -v cut="$cutoff" '$1 ~ /^[0-9]+$/ && $1 >= cut' >"$FAIL_FILE.tmp" 2>/dev/null || true
    mv "$FAIL_FILE.tmp" "$FAIL_FILE" 2>/dev/null || true
    count="$(wc -l <"$FAIL_FILE" 2>/dev/null | tr -d ' ')"
    log "近 30 分钟启动失败计数: ${count:-0}"
    if [ "${count:-0}" -ge 5 ] && [ ! -f "$ALERT_FILE" ]; then
        : >"$ALERT_FILE" 2>/dev/null || true
        notify "搜索服务连续启动失败 ${count} 次，请查看 ~/Library/Logs/EverythingSearch"
    fi
    if [ "${count:-0}" -ge 5 ]; then
        # 连续失败退避：launchd 会在本进程退出后按 ThrottleInterval 再拉起，
        # 这里额外睡 180s，把"配置错误导致的无意义重试"压到每 3 分钟一次，避免刷日志。
        log "连续失败 ${count} 次，退避 180s 后退出"
        sleep 180
    fi
}

clear_failures() {
    rm -f "$FAIL_FILE" "$ALERT_FILE" 2>/dev/null || true
}

# die <退出码> <说明...>
die() {
    local code="$1"
    shift
    log "FATAL[$code] $*"
    record_failure
    exit "$code"
}

log "启动入口: APP_DIR=$APP_DIR PY=$PY"

# 0) 位置守卫：绝不允许落在 iCloud 同步 / TCC 保护目录
case "$APP_DIR" in
    "$HOME/Documents/"*|"$HOME/Desktop/"*|"$HOME/Downloads/"*|"$HOME/Library/Mobile Documents/"*)
        die 78 "安装目录在 iCloud 同步/TCC 保护范围: $APP_DIR" \
            "该目录下文件可能被标记 dataless，读取返回 EDEADLK；请把仓库迁到 ~/code"
        ;;
esac

# 1) 解释器
[ -x "$PY" ] || die 78 "解释器不可用: $PY（venv 缺失或解释器被删）"

# 2) 关键源码可读（dataless / 权限问题会在这里暴露，而不是运行中途）
for f in everythingsearch/app.py everythingsearch/services/nl_search_service.py; do
    "$PY" -c "open('$APP_DIR/$f','rb').read(4096)" 2>/dev/null \
        || die 75 "关键文件不可读: $f（疑似 dataless/权限问题）"
done

# 3) data/ 不得有 dataless 文件（本次事故的直接形态）
dataless=$(
    "$PY" - "$APP_DIR/data" <<'PY' 2>/dev/null
import os
import sys

root = sys.argv[1]
SF_DATALESS = 0x80000000
limit, checked, found = 600, 0, 0
for dirpath, _dirnames, filenames in os.walk(root):
    for name in filenames:
        checked += 1
        try:
            if os.stat(os.path.join(dirpath, name)).st_flags & SF_DATALESS:
                found += 1
        except OSError:
            pass
    if checked >= limit:
        break
print(found)
PY
)
if [ "${dataless:-0}" -gt 0 ]; then
    die 75 "data/ 有 ${dataless} 个 dataless 文件（未落地本地）" \
        "处置: brctl download \"$APP_DIR/data\"，或把仓库迁出 iCloud 目录"
fi

# 4) 磁盘余量（索引与 embedding 缓存会持续写入）
avail="$(df -k "$APP_DIR" 2>/dev/null | awk 'NR==2{print $4}')"
[ -n "${avail:-}" ] || die 74 "无法读取磁盘余量: $APP_DIR"
[ "$avail" -lt 2097152 ] && die 74 "磁盘余量 $((avail / 1024))MB < 2048MB"

clear_failures
log "preflight OK"

cd "$APP_DIR" || die 78 "无法进入 APP_DIR: $APP_DIR"
exec "$PY" -m gunicorn \
    -c "$APP_DIR/gunicorn.conf.py" \
    -w 1 --timeout 120 \
    everythingsearch.app:app
