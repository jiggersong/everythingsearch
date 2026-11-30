#!/usr/bin/env bash
# EverythingSearch 外部健康探针（独立 launchd job，每 60 秒一次）。
#
# 为什么必须独立成 job：2026-11-20 故障是"进程根本没起来"，进程内自检不可能发现；
# 只有外部探针能在服务挂掉后主动告警。探针只在健康状态**发生变化**时写日志和发通知，
# 避免每 60 秒一条造成通知风暴。
#
# 顺带承担 S6 日志保留：清理 ~/Library/Logs 与仓库 logs/ 下的过期日志。
set -uo pipefail

APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
# 兼容只有 .venv 的安装（install.sh 两种目录名都支持）
PY="$APP_DIR/venv/bin/python"
[ -x "$PY" ] || PY="$APP_DIR/.venv/bin/python"
LOG_DIR="${HOME}/Library/Logs/EverythingSearch"
mkdir -p "$LOG_DIR" 2>/dev/null || exit 78
STATE="$LOG_DIR/probe.state"
LOG="$LOG_DIR/probe_$(date +%Y-%m-%d).log"

notify() {
    /usr/bin/osascript -e "display notification \"$1\" with title \"EverythingSearch 告警\"" \
        >/dev/null 2>&1 || true
}

PORT="$("$PY" -c 'import config; print(getattr(config, "PORT", 8000))' 2>/dev/null || echo 8000)"
URL="http://127.0.0.1:${PORT}/api/health"

# 用 Python 而不是 curl：需要同时拿到状态码和 JSON，并正确解析 503 的降级快照。
probe="$(
    "$PY" - "$URL" <<'PY' 2>/dev/null
import json
import sys
import urllib.error
import urllib.request

url = sys.argv[1]
try:
    with urllib.request.urlopen(url, timeout=5) as response:
        code = response.status
        payload = response.read().decode("utf-8", "replace")
except urllib.error.HTTPError as exc:
    code = exc.code
    payload = exc.read().decode("utf-8", "replace")
except Exception as exc:  # 连接被拒绝、超时等
    print("fail 000 " + str(exc).replace("\n", " "))
    raise SystemExit(0)

try:
    ok = json.loads(payload).get("ok") is True
except Exception:
    ok = False
verdict = "ok" if (code == 200 and ok) else "fail"
detail = payload[:800].replace("\n", " ")
print(f"{verdict} {code} {detail}")
PY
)"

verdict="fail"
code="000"
detail="探针未返回结果"
if [ -n "$probe" ]; then
    verdict="${probe%% *}"
    rest="${probe#* }"
    code="${rest%% *}"
    detail="${rest#* }"
fi

prev="$(cat "$STATE" 2>/dev/null || echo unknown)"
if [ "$verdict" != "$prev" ]; then
    {
        printf '%s %s -> %s (http=%s)\n' "$(date '+%F %T')" "$prev" "$verdict" "$code"
        printf '%s\n' "$detail"
    } >>"$LOG"
    case "$verdict" in
        fail)
            notify "搜索服务不可用（http=$code，详见 probe_$(date +%Y-%m-%d).log）"
            ;;
        ok)
            if [ "$prev" = "fail" ]; then
                notify "搜索服务已恢复"
            fi
            ;;
    esac
    printf '%s' "$verdict" >"$STATE" 2>/dev/null || true
fi

# S6：日志保留（探针日志 14 天、仓库日志 30 天；仅删"不再写入"的旧文件）
find "$LOG_DIR" -maxdepth 1 -type f -name '*.log' -mtime +14 -delete 2>/dev/null || true
find "$APP_DIR/logs" -maxdepth 1 -type f \( -name '*.log' -o -name '*.log.*' \) -mtime +30 \
    -delete 2>/dev/null || true

exit 0
