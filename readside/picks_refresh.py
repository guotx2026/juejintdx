# -*- coding: utf-8 -*-
"""选股页「打开即导入」：由只读 Web 进程拉起独立子进程写库。

约束（与 docs/integration/auto-picks.md、docs/ops/deploy-v0.1.md 对齐）：

* Web 进程自己的 SQLite 连接始终是 ``mode=ro`` + ``query_only``，本模块不碰数据库；
* 真正的写库只在 :mod:`scripts.pick_stats` 子进程里发生，参数用列表传递，不拼 shell；
* 60 秒节流：距上次成功且来源文件 mtime 未变时直接 ``cached``；
* 单飞：临时目录里的原子锁文件保证同一时刻只有一个导入进程，并发直接 ``busy``；
* 来源目录只来自环境变量 / 部署文档缺省值，不接受请求参数传入的任意路径。
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable, Optional

ROOT_DIR = Path(__file__).resolve().parents[1]
PICK_STATS_SCRIPT = ROOT_DIR / "scripts" / "pick_stats.py"

ENV_PICKER_DIR = "PICKER_DIR"
ENV_PICKER_TDX = "PICKER_TDX"
ENV_AUTO_IMPORT = "PICKER_AUTO_IMPORT"

# 缺省值取部署文档里的现网路径；可用环境变量覆盖，路径不存在时返回 skipped。
DEFAULT_PICKER_DIR = r"C:\Users\guotx\Documents\deepseekharness\自动选股"
DEFAULT_PICKER_TDX = r"D:\TradePrograms\new_tdx"

THROTTLE_SECONDS = 60
IMPORT_TIMEOUT_SECONDS = 120
LOCK_STALE_SECONDS = IMPORT_TIMEOUT_SECONDS + 30
MESSAGE_TAIL_CHARS = 800

# 相关来源文件：选股输出 / ZTHC 报告 / 历史 / 盘中日志 / 工作台库 / 四级 blk。
SOURCE_GLOBS = (
    ("选股输出", "*.ebk"),
    ("报告", "*.md"),
    ("历史", "*.blk"),
    ("日志", "盘中信号_*.log"),
)
BLOCK_FILES = ("HXCB", "HLCH", "SLCH", "GZCH", "RMBK")

# 每个状态库一份节流缓存；只在 Web 进程内，重启后首次打开会重新导入一次。
_STATE: dict = {}
_STATE_LOCK = threading.Lock()

Runner = Callable[[list, dict, int], "subprocess.CompletedProcess"]


def _env_value(env: dict, key: str) -> str:
    value = env.get(key)
    return str(value).strip() if value is not None else ""


def resolve_config(env: Optional[dict] = None) -> dict:
    """读取开关与目录配置；目录缺省回到部署文档路径。"""
    env = os.environ if env is None else env
    switch = _env_value(env, ENV_AUTO_IMPORT).lower()
    enabled = switch not in ("0", "false", "off", "no", "disabled")
    picker_dir = _env_value(env, ENV_PICKER_DIR) or DEFAULT_PICKER_DIR
    tdx_dir = _env_value(env, ENV_PICKER_TDX) or DEFAULT_PICKER_TDX
    return {
        "enabled": enabled,
        "picker_dir": picker_dir,
        "tdx_dir": tdx_dir,
    }


def source_paths(picker_dir: str, tdx_dir: str) -> list:
    """枚举参与导入的来源文件；不跟随目录外路径。"""
    picker = Path(picker_dir).expanduser()
    paths = []
    data_db = picker / "data.db"
    if data_db.is_file():
        paths.append(data_db)
    zthc = picker / "ZTHC.blk"
    if zthc.is_file():
        paths.append(zthc)
    for subdir, pattern in SOURCE_GLOBS:
        folder = picker / subdir
        if not folder.is_dir():
            continue
        try:
            paths.extend(sorted(p for p in folder.glob(pattern) if p.is_file()))
        except OSError:
            continue
    blocknew = Path(tdx_dir).expanduser() / "T0002" / "blocknew"
    for name in BLOCK_FILES:
        block = blocknew / (name + ".blk")
        if block.is_file():
            paths.append(block)
    return paths


def source_signature(picker_dir: str, tdx_dir: str) -> str:
    """来源文件指纹：相对路径 + mtime(ns) + size；用于判断“文件是否变过”。"""
    picker = Path(picker_dir).expanduser()
    tdx = Path(tdx_dir).expanduser()
    entries = []
    for path in source_paths(picker_dir, tdx_dir):
        try:
            stat = path.stat()
        except OSError:
            continue
        try:
            name = str(path.resolve().relative_to(picker.resolve()))
        except (OSError, ValueError):
            try:
                name = str(path.resolve().relative_to(tdx.resolve()))
            except (OSError, ValueError):
                name = path.name
        entries.append("%s|%d|%d" % (name, stat.st_mtime_ns, stat.st_size))
    digest = hashlib.sha1("\n".join(sorted(entries)).encode("utf-8")).hexdigest()
    return digest


def lock_path(db_path: str) -> Path:
    """单飞锁文件：放在系统临时目录，按状态库路径区分。"""
    digest = hashlib.sha1(str(Path(db_path).expanduser().resolve()).encode("utf-8")).hexdigest()
    return Path(tempfile.gettempdir()) / ("juejintdx-picks-%s.lock" % digest[:20])


class ImportLock:
    """基于 O_CREAT|O_EXCL 的原子锁；拿不到立即失败，不排队。"""

    def __init__(self, path: Path, stale_seconds: int = LOCK_STALE_SECONDS):
        self.path = Path(path)
        self.stale_seconds = stale_seconds
        self.owned = False

    def _stale(self) -> bool:
        try:
            age = time.time() - self.path.stat().st_mtime
        except OSError:
            return True
        return age > self.stale_seconds

    def acquire(self) -> bool:
        for _ in range(2):
            try:
                fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                if self._stale():
                    try:
                        self.path.unlink()
                    except OSError:
                        pass
                    continue
                return False
            except OSError:
                return False
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write("%d %s" % (os.getpid(), time.strftime("%Y-%m-%d %H:%M:%S")))
            self.owned = True
            return True
        return False

    def release(self) -> None:
        if not self.owned:
            return
        try:
            self.path.unlink()
        except OSError:
            pass
        self.owned = False


def _run_subprocess(cmd: list, env: dict, timeout: int) -> "subprocess.CompletedProcess":
    return subprocess.run(
        cmd,
        cwd=str(ROOT_DIR),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def _tail(text: str, limit: int = MESSAGE_TAIL_CHARS) -> str:
    value = (text or "").strip()
    return value[-limit:] if len(value) > limit else value


def _parse_output(stdout: str) -> Optional[dict]:
    text = (stdout or "").strip()
    if not text:
        return None
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else None
    except ValueError:
        pass
    decoder = json.JSONDecoder()
    fallback = None
    for index, char in enumerate(text):
        if char != "{":
            continue
        try:
            data, _ = decoder.raw_decode(text[index:])
        except ValueError:
            continue
        if not isinstance(data, dict):
            continue
        if "status" in data or "records_parsed" in data or "rows_added" in data:
            return data
        if fallback is None:
            fallback = data
    return fallback


def _state_for(db_path: str) -> dict:
    key = str(Path(db_path).expanduser().resolve())
    with _STATE_LOCK:
        return _STATE.setdefault(key, {"last_success": 0.0, "signature": ""})


def _result(status: str, imported: int, started: float, message: str) -> dict:
    return {
        "status": status,
        "imported": int(imported or 0),
        "duration_ms": int(round((time.monotonic() - started) * 1000)),
        "message": message,
    }


def refresh_picks(
    db_path: str,
    env: Optional[dict] = None,
    runner: Optional[Runner] = None,
    now: Optional[Callable[[], float]] = None,
) -> dict:
    """执行一次自动导入；任何失败都只返回状态，不影响已有数据读取。"""
    started = time.monotonic()
    clock = now or time.time
    config = resolve_config(env)

    if not config["enabled"]:
        return _result("skipped", 0, started, "自动导入已关闭（%s=0）" % ENV_AUTO_IMPORT)

    picker_dir = config["picker_dir"]
    tdx_dir = config["tdx_dir"]
    if not picker_dir or not Path(picker_dir).expanduser().is_dir():
        return _result(
            "skipped",
            0,
            started,
            "%s 未配置或目录不存在：%s；请设置环境变量 %s"
            % (ENV_PICKER_DIR, picker_dir or "(空)", ENV_PICKER_DIR),
        )
    if not tdx_dir or not Path(tdx_dir).expanduser().is_dir():
        return _result(
            "skipped",
            0,
            started,
            "%s 未配置或目录不存在：%s；请设置环境变量 %s"
            % (ENV_PICKER_TDX, tdx_dir or "(空)", ENV_PICKER_TDX),
        )

    signature = source_signature(picker_dir, tdx_dir)
    state = _state_for(db_path)
    with _STATE_LOCK:
        last_success = float(state.get("last_success") or 0)
        last_signature = state.get("signature") or ""
    if signature and signature == last_signature and (clock() - last_success) < THROTTLE_SECONDS:
        return _result(
            "cached",
            0,
            started,
            "距上次成功导入不足 %d 秒且来源文件未变化" % THROTTLE_SECONDS,
        )

    lock = ImportLock(lock_path(db_path))
    if not lock.acquire():
        return _result("busy", 0, started, "已有导入进程在运行，请稍后再试")

    try:
        cmd = [
            sys.executable,
            str(PICK_STATS_SCRIPT),
            "import",
            "--dir",
            str(Path(picker_dir).expanduser()),
            "--tdx",
            str(Path(tdx_dir).expanduser()),
            "--db",
            str(Path(db_path).expanduser()),
        ]
        child_env = dict(os.environ if env is None else env)
        child_env["TRADER_STATE_DB"] = str(Path(db_path).expanduser())
        child_env["PYTHONIOENCODING"] = "utf-8"
        run = runner or _run_subprocess
        try:
            completed = run(cmd, child_env, IMPORT_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            return _result(
                "error",
                0,
                started,
                "导入超时（>%d 秒），本次未完成" % IMPORT_TIMEOUT_SECONDS,
            )
        except OSError as exc:
            return _result("error", 0, started, "无法启动导入子进程：%s" % exc)

        stdout = getattr(completed, "stdout", "") or ""
        stderr = getattr(completed, "stderr", "") or ""
        payload = _parse_output(stdout)
        if getattr(completed, "returncode", 1) != 0 or not payload or payload.get("status") == "error":
            detail = ""
            if payload and payload.get("message"):
                detail = str(payload["message"])
            else:
                detail = _tail(stderr) or _tail(stdout) or "退出码 %s" % getattr(
                    completed, "returncode", "?"
                )
            return _result("error", 0, started, "导入失败：%s" % detail)

        added = int(payload.get("rows_added") or 0)
        updated = int(payload.get("rows_updated") or 0)
        imported = int(payload.get("records_parsed") or (added + updated))
        with _STATE_LOCK:
            state["last_success"] = clock()
            state["signature"] = signature
        return _result(
            "ok",
            imported,
            started,
            "导入 %d 条（新增 %d / 更新 %d）" % (imported, added, updated),
        )
    finally:
        lock.release()
