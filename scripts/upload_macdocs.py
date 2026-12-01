#!/usr/bin/env python3
"""macdocs 上传端：变化判定 → 导出 → 上传 → 写状态；对外暴露 after_index_build()。

契约：dev_docs/macdocs-v1.6/final/02-本机Agent规格-v1.6.pdf（§4.1、§4.7–§4.9、§7）

用法：
    python scripts/upload_macdocs.py --status      # 看配置/状态/ack，不联网
    python scripts/upload_macdocs.py --dry-run     # 导出到缓存目录并打印，不上传
    python scripts/upload_macdocs.py --force       # 忽略开关与 hash 判定，强制推一次（联调用）

安全：MACDOCS_ENABLED 默认关闭。云端 P2 未就绪时开上传只会往 inbox 里堆没人消费的包，
     并在 8 小时宽限后触发重传。联调前把 etc/macdocs.env 里的 MACDOCS_ENABLED 改成 1。
"""

from __future__ import annotations

import errno
import fcntl
import json
import logging
import os
import sys
import time
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

try:
    from scripts import export_macdocs as ex
except ImportError:  # 直接 python scripts/upload_macdocs.py
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import export_macdocs as ex

LOG = logging.getLogger("macdocs.upload")
logging.getLogger("oss2").setLevel(logging.WARNING)   # oss2 会把每次 404 打成 INFO

ENV_PATH = os.path.join(ROOT, "etc", "macdocs.env")
STATE_PATH = os.path.join(ROOT, "etc", "macdocs_state.json")
FAIL_LOG = os.path.join(ROOT, "etc", "macdocs_failures.log")
LOCK_PATH = os.path.join(ROOT, "data", "macdocs.lock")

ACK_TTL_SECONDS = 8 * 3600            # 云端 6 小时轮询 + 2 小时余量
TOTAL_TIMEOUT_SECONDS = 600
DEFAULT_BACKOFF = (5, 30, 120)
ACK_PREFIX = "archive/macdocs/mweb/ack"
MAX_UPLOADED_MD5 = 5000

REQUIRED_ENV = ("OSS_ENDPOINT", "OSS_BUCKET", "OSS_PREFIX",
                "OSS_ACCESS_KEY_ID", "OSS_ACCESS_KEY_SECRET")


# --------------------------------------------------------------------------- 配置与状态
def load_env(path: str | None = None) -> dict[str, str]:
    path = path or ENV_PATH
    if not os.path.isfile(path):
        return {}
    env: dict[str, str] = {}
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            env[key.strip()] = value.strip().strip('"').strip("'")
    return env


def is_enabled(env: dict[str, str]) -> bool:
    return str(env.get("MACDOCS_ENABLED", "0")).strip().lower() in ("1", "true", "yes", "on")


def is_configured(env: dict[str, str]) -> bool:
    return all(env.get(k) for k in REQUIRED_ENV)


def retry_backoff(env: dict[str, str]) -> tuple[int, ...]:
    raw = env.get("MACDOCS_RETRY_BACKOFF", "")
    if raw:
        try:
            return tuple(max(0, int(x)) for x in raw.split(",") if x.strip())
        except ValueError:
            LOG.warning("MACDOCS_RETRY_BACKOFF 解析失败，使用默认值")
    return DEFAULT_BACKOFF


def load_state(path: str | None = None) -> dict:
    path = path or STATE_PATH
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(state: dict, path: str | None = None) -> None:
    path = path or STATE_PATH
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=1)
        fh.write("\n")
    os.replace(tmp, path)


def log_failure(message: str, path: str | None = None) -> None:
    path = path or FAIL_LOG
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("%s %s\n" % (ex.now_iso(), message))
    except OSError:
        pass


class UploadLock:
    def __init__(self, path: str = LOCK_PATH):
        self.path = path
        self.fh = None

    def __enter__(self) -> bool:
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            self.fh = open(self.path, "a+")
            fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except (OSError, IOError) as exc:
            if getattr(exc, "errno", None) in (errno.EAGAIN, errno.EACCES):
                return False
            raise

    def __exit__(self, *exc_info) -> None:
        if self.fh is not None:
            try:
                fcntl.flock(self.fh.fileno(), fcntl.LOCK_UN)
            finally:
                self.fh.close()
                self.fh = None


# --------------------------------------------------------------------------- OSS
def make_bucket(env: dict[str, str]):
    import oss2  # 延迟导入：没装 oss2 时按"未配置"处理
    auth = oss2.Auth(env["OSS_ACCESS_KEY_ID"], env["OSS_ACCESS_KEY_SECRET"])
    return oss2.Bucket(auth, env["OSS_ENDPOINT"], env["OSS_BUCKET"]), oss2


def ack_exists(bucket, oss2, env: dict[str, str], seq: str) -> bool:
    if not seq:
        return False
    key = "%s/%s" % (ACK_PREFIX, seq)
    try:
        bucket.head_object(key)
        return True
    except oss2.exceptions.NotFound:
        return False
    except oss2.exceptions.AccessDenied:
        LOG.warning("ack 不可读（检查 RAM 策略是否给了 %s 的 oss:GetObject），按未确认处理", ACK_PREFIX)
        return False


def need_retransmit(state: dict, bucket, oss2, env: dict[str, str]) -> bool:
    last_at = state.get("last_upload_at")
    if not last_at:
        return False
    try:
        last = datetime.fromisoformat(last_at)
    except ValueError:
        return True
    if last.tzinfo is None:
        last = last.astimezone()
    age = (datetime.now().astimezone() - last).total_seconds()
    if age < ACK_TTL_SECONDS:
        return False            # 云端还没轮到消费，别重传
    return not ack_exists(bucket, oss2, env, state.get("last_seq", ""))


def put_file(bucket, key: str, path: str, deadline: float, backoff: tuple[int, ...]) -> None:
    with open(path, "rb") as fh:
        data = fh.read()
    last_exc: Exception | None = None
    for attempt in range(len(backoff) + 1):
        if time.time() > deadline:
            raise TimeoutError("上传超时（%d 秒）" % TOTAL_TIMEOUT_SECONDS)
        try:
            bucket.put_object(key, data)
            return
        except Exception as exc:            # noqa: BLE001 - 网络/鉴权都按可重试处理
            last_exc = exc
            if attempt >= len(backoff):
                break
            LOG.warning("上传失败 %s（第 %d 次）：%s", key, attempt + 1, exc)
            time.sleep(backoff[attempt])
    raise RuntimeError("上传失败 %s: %r" % (key, last_exc))


def upload_package(bucket, env: dict[str, str], pkg, files: dict,
                   backoff: tuple[int, ...]) -> int:
    deadline = time.time() + TOTAL_TIMEOUT_SECONDS
    prefix = (env.get("OSS_PREFIX") or "inbox/macdocs").strip("/")
    seq = pkg.seq
    uploaded = 0
    # 1) 图片先传，云端才不会有悬空引用
    for md5, src, ext in pkg.assets_new:
        key = "%s/%s/assets/%s%s" % (prefix, seq, md5, ext)
        put_file(bucket, key, src, deadline, backoff)
        uploaded += 1
    # 2) 包后传，sha256 最后落地 = 三个对象齐全才算一次完整上传
    for name in ("jsonl", "manifest", "sha256"):
        path = files[name]
        key = "%s/%s/%s" % (prefix, seq, os.path.basename(path))
        put_file(bucket, key, path, deadline, backoff)
        uploaded += 1
    return uploaded


# --------------------------------------------------------------------------- 主流程
def fingerprint(pkg) -> list:
    mtimes = [r["mtime"] for r in pkg.rows if r.get("mtime")]
    return [len(pkg.rows), round(max(mtimes), 3) if mtimes else 0,
            sum(pkg.chars.values())]


def _run(force: bool = False, dry_run: bool = False, cache_dir: str = ex.CACHE_DIR) -> int:
    env = load_env()
    if not env:
        LOG.info("macdocs: 未配置，跳过上传")
        return 0
    if not is_configured(env):
        LOG.warning("macdocs: etc/macdocs.env 缺少 %s，跳过上传", "/".join(REQUIRED_ENV))
        return 0
    if not force and not dry_run and not is_enabled(env):
        LOG.info("macdocs: 未启用（MACDOCS_ENABLED=0），跳过上传（--dry-run 可绕过）")
        return 0

    try:
        import oss2  # noqa: F401
    except ImportError:
        LOG.warning("macdocs: 未安装 oss2，跳过上传（pip install oss2）")
        return 0

    with UploadLock() as locked:
        if not locked:
            LOG.info("macdocs: 另一个上传在进行，跳过")
            return 0

        state = load_state()
        uploaded_md5 = state.get("uploaded_md5") or []
        pkg = ex.build_package(already_uploaded=uploaded_md5)

        if not force:
            bucket, oss2_mod = make_bucket(env)
            same = pkg.content_hash == state.get("last_hash")
            if same and not need_retransmit(state, bucket, oss2_mod, env):
                LOG.info("macdocs: 无变化，跳过上传（%d 行 / %d 字符）",
                         len(pkg.rows), sum(pkg.chars.values()))
                return 0
            if same and need_retransmit(state, bucket, oss2_mod, env):
                LOG.warning("macdocs: 超过 %d 小时未收到 ack（seq=%s），重传同一份快照",
                            ACK_TTL_SECONDS // 3600, state.get("last_seq"))

        files = ex.write_package(pkg, cache_dir)
        manifest = pkg.manifest()
        LOG.info("macdocs: 包已生成 seq=%s rows=%d chars=%d sections=%d assets=%d gz=%d bytes",
                 pkg.seq, len(pkg.rows), sum(pkg.chars.values()),
                 sum(pkg.sections.values()), len(pkg.assets), files["bytes"])

        if dry_run:
            LOG.info("macdocs: --dry-run，不联网。包在 %s", cache_dir)
            return 0

        bucket, oss2_mod = make_bucket(env)
        try:
            count = upload_package(bucket, env, pkg, files, retry_backoff(env))
        except Exception as exc:  # noqa: BLE001 - 失败只落日志，绝不外抛
            LOG.error("macdocs: 上传失败，未写 state：%r", exc)
            log_failure("上传失败 seq=%s: %r" % (pkg.seq, exc))
            return 0

        seq = pkg.seq
        merged = list(dict.fromkeys(list(uploaded_md5) + [m for m, _p, _e in pkg.assets_new]))
        state = {
            "last_seq": seq,
            "last_hash": pkg.content_hash,
            "last_upload_at": ex.now_iso(),
            "fingerprint": fingerprint(pkg),
            "uploaded_md5": merged[-MAX_UPLOADED_MD5:],
            "assets_bytes": pkg.assets_bytes,
            "updated_at": ex.now_iso(),
        }
        save_state(state)
        ex.sweep_old_packages(cache_dir, keep_seq=seq)
        LOG.info("macdocs: 上传完成 seq=%s objects=%d manifest=%s",
                 seq, count, json.dumps(manifest["counts"], ensure_ascii=False))
        return 0


def after_index_build() -> int:
    """索引构建的尾巴。任何情况下都不抛异常，也不让索引失败。"""
    try:
        return _run()
    except Exception as exc:  # noqa: BLE001 - 兜底
        LOG.error("macdocs: after_index_build 异常（已忽略）: %r", exc)
        log_failure("after_index_build 异常: %r" % (exc,))
        return 0


# --------------------------------------------------------------------------- CLI
def _status() -> int:
    env = load_env()
    state = load_state()
    print("env file   : %s (%s)" % (ENV_PATH, "存在" if env else "不存在"))
    if env:
        print("enabled    : %s" % ("yes" if is_enabled(env) else "no"))
        print("configured : %s" % ("yes" if is_configured(env) else "no"))
        print("bucket     : %s @ %s" % (env.get("OSS_BUCKET", "?"), env.get("OSS_ENDPOINT", "?")))
        print("prefix     : %s" % env.get("OSS_PREFIX", "?"))
        key_id = env.get("OSS_ACCESS_KEY_ID", "")
        print("access key : %s%s" % (key_id[:6], "***" if key_id else ""))
    print("last_seq   : %s" % state.get("last_seq", "-"))
    print("last_hash  : %s" % (state.get("last_hash", "-")[:24] + "…" if state.get("last_hash") else "-"))
    print("last_upload: %s" % state.get("last_upload_at", "-"))
    print("assets     : %d md5 recorded" % len(state.get("uploaded_md5") or []))
    if env and is_configured(env):
        try:
            bucket, oss2_mod = make_bucket(env)
            seq = state.get("last_seq", "")
            if seq:
                print("ack(%s): %s" % (seq, "存在" if ack_exists(bucket, oss2_mod, env, seq)
                                       else "不存在"))
            else:
                print("ack        : -（还没上传过）")
        except Exception as exc:  # noqa: BLE001
            print("oss probe  : 失败 %r" % (exc,))
    return 0


def main(argv: list[str]) -> int:
    import argparse
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    parser = argparse.ArgumentParser(description="macdocs 上传")
    parser.add_argument("--status", action="store_true", help="看配置与状态")
    parser.add_argument("--dry-run", action="store_true", help="导出到缓存，不上传")
    parser.add_argument("--force", action="store_true", help="忽略开关与 hash 判定，强制推一次")
    parser.add_argument("--cache-dir", default=ex.CACHE_DIR)
    args = parser.parse_args(argv)

    if args.status:
        return _status()
    if args.dry_run:
        return _run(force=False, dry_run=True, cache_dir=args.cache_dir)
    return _run(force=args.force, dry_run=False, cache_dir=args.cache_dir)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
