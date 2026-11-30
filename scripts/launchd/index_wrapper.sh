#!/usr/bin/env bash
# EverythingSearch 增量索引入口（launchd 定时任务）。
#
# 与旧版的两点关键差异：
#   1) 不再用 exec：旧版 exec 之后丢失退出码，launchd 永远看到 0，失败无人知；
#   2) stdout/stderr 全部落盘到 ~/Library/Logs/EverythingSearch：旧版 import 阶段崩溃的
#      traceback 直接进 /dev/null，2026-11-30 的目录改名问题就是这样被"静默"的。
#
# 另含 S9：索引根目录漂移守卫——TARGET_DIR 里某个目录改名/消失时立刻桌面通知，
# 而不是安静地只索引剩下的目录（2026-11-30 的实际故障形态）。
set -uo pipefail

APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
# 兼容只有 .venv 的安装（install.sh 两种目录名都支持）
PY="$APP_DIR/venv/bin/python"
[ -x "$PY" ] || PY="$APP_DIR/.venv/bin/python"
LOG_DIR="${HOME}/Library/Logs/EverythingSearch"
mkdir -p "$LOG_DIR" 2>/dev/null || exit 78
LOG="$LOG_DIR/index_$(date +%Y-%m-%d).log"

notify() {
    /usr/bin/osascript -e "display notification \"$1\" with title \"EverythingSearch\"" \
        >/dev/null 2>&1 || true
}

cd "$APP_DIR" || {
    echo "$(date '+%F %T') APP_DIR 不可进入: $APP_DIR" >>"$LOG"
    exit 78
}

# S9：索引根目录漂移守卫
missing="$(
    "$PY" - <<'PY' 2>/dev/null
import os

try:
    import config
except Exception:
    raise SystemExit(0)

dirs = getattr(config, "TARGET_DIR", [])
if isinstance(dirs, (str, bytes)):
    dirs = [dirs]
print("\n".join(str(d) for d in dirs if not os.path.isdir(str(d))))
PY
)"
if [ -n "$missing" ]; then
    {
        echo "$(date '+%F %T') [WARN] TARGET_DIR 中以下目录不存在，其内容不会被索引："
        printf '%s\n' "$missing"
    } >>"$LOG"
    notify "索引根目录缺失：$(printf '%s' "$missing" | head -1) 等，请检查 config.py TARGET_DIR"
fi

echo "===== $(date '+%F %T') 开始 =====" >>"$LOG"
"$PY" -u -m everythingsearch.incremental >>"$LOG" 2>&1
rc=$?
echo "===== $(date '+%F %T') 结束 rc=$rc =====" >>"$LOG"

if [ "$rc" -ne 0 ]; then
    reason="$(grep -E '(Error|Exception):' "$LOG" 2>/dev/null | tail -1)"
    notify "增量索引失败 rc=$rc ${reason:-（无摘要）}；详见 index_$(date +%Y-%m-%d).log"
fi
exit "$rc"
