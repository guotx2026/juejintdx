# -*- coding: utf-8 -*-
"""start_strategy.bat 的检查与日志包装（Windows，Python 3.8+，只用标准库）。

子命令：
    preflight   启动前检查：解释器能否 import gm、心跳互斥、main.py 一致性、token/账户
    run         带日志运行 main.py：输出同时写窗口和 logs/strategy-YYYYMMDD-HHMMSS.log

退出码：
    0  通过
    2  拒绝启动（已有实例在运行 / 环境不满足）
    3  main.py 与终端项目副本不一致（未加 --sync）
    4  解释器或依赖不可用

约定：
    * 心跳来自 meta.heartbeat，由 main.py 的 ui_refresh 定时器每 3 秒写一次；
      180 秒内出现过即认为「已有实例在运行」，拒绝再起第二个进程。
    * 状态库候选路径不止一个：TRADER_STATE_DB、脚本所在部署目录、
      终端 .emgm3 项目目录（未设环境变量时终端会各自落库）、C 盘旧目录。
      任何一个库心跳新鲜都算已有实例，避免「库不同 → 查不到 → 双实例」。
    * 心跳检查不因 --force 放行；--force 只放行进程扫描和读库失败这两类间接证据。
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

HEARTBEAT_FRESH_SECONDS = 180
STATE_DB_NAME = "trader_state.db"
TERMINAL_PROJECTS = Path.home() / ".emgm3" / "projects"
OLD_DEPLOY_DIR = Path.home() / "Documents" / "DuMate" / "掘金量化" / "multi_pool_trader"
TERMINAL_MARKERS = (".emgm3", "juejintdx", "multi_pool_trader")
TIMESTAMP_FORMATS = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f")


LOG_FILE = None


def say(level, message):
    """同时写窗口和 --log 指定的文件（计划任务下没有 window 时留证据）。"""
    line = ("[%s] %s" % (level, message)) if level else message
    print(line, flush=True)
    if LOG_FILE is not None:
        try:
            LOG_FILE.write(line + "\n")
            LOG_FILE.flush()
        except (OSError, ValueError):
            pass


def base_dir():
    """部署目录：本文件在 <部署目录>/scripts/ 下。"""
    return Path(__file__).resolve().parents[1]


def parse_ts(value):
    if not isinstance(value, str):
        return None
    text = value.strip()
    for fmt in TIMESTAMP_FORMATS:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            pass
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def read_local_value(path):
    """读取 token.local / account.local：跳过注释与空行，兼容 key=value 与引号。"""
    try:
        raw = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return ""
    value = ""
    for line in raw.splitlines():
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        if "=" in text:
            text = text.split("=", 1)[1].strip()
        text = text.strip().strip('"').strip("'")
        if text:
            value = text
    return value


def state_db_paths(base):
    """所有可能被实例写入的状态库；只返回已存在的文件，按优先级去重。"""
    candidates = []
    env_path = (os.environ.get("TRADER_STATE_DB") or "").strip()
    if env_path:
        candidates.append(Path(os.path.abspath(os.path.expanduser(env_path))))
    candidates.append(base / STATE_DB_NAME)
    if TERMINAL_PROJECTS.is_dir():
        candidates.extend(sorted(TERMINAL_PROJECTS.glob("*/" + STATE_DB_NAME)))
    candidates.append(OLD_DEPLOY_DIR / STATE_DB_NAME)

    result = []
    seen = set()
    for path in candidates:
        if not path.is_file():
            continue
        key = os.path.normcase(str(path.resolve()))
        if key in seen:
            continue
        seen.add(key)
        result.append(path)
    return result


def read_meta(path):
    """只读读取 meta 表；返回 (字典, 错误信息)。读不到不猜，交给调用方处理。"""
    conn = None
    try:
        posix = path.resolve().as_posix()
        if not posix.startswith("/"):
            posix = "/" + posix
        uri = "file://%s?mode=ro" % quote(posix, safe="/:")
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=3)
        except sqlite3.Error:
            # 只读 WAL 库偶发需要 -shm，退回普通连接；下面只执行 SELECT。
            conn = sqlite3.connect(str(path), timeout=3)
        conn.row_factory = sqlite3.Row
        values = {}
        try:
            rows = conn.execute("SELECT key, value FROM meta").fetchall()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return {}, None
            raise
        for row in rows:
            raw = row["value"]
            try:
                values[row["key"]] = json.loads(raw)
            except (TypeError, ValueError):
                values[row["key"]] = raw
        return values, None
    except sqlite3.Error as exc:
        return None, str(exc)
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass


def scan_state_dbs(base):
    """逐个库判断心跳新鲜度。"""
    now = datetime.now()
    reports = []
    for path in state_db_paths(base):
        meta, error = read_meta(path)
        item = {
            "path": str(path),
            "heartbeat": None,
            "age": None,
            "status": None,
            "error": error,
        }
        if meta is not None:
            heartbeat = parse_ts(meta.get("heartbeat"))
            item["heartbeat"] = heartbeat
            if heartbeat is not None:
                item["age"] = int((now - heartbeat).total_seconds())
            item["status"] = meta.get("strategy_status")
        reports.append(item)
    return reports


def describe_status(status):
    if not isinstance(status, dict):
        return ""
    parts = []
    for key, label in (("strategy_id", "策略"), ("mode", "模式"), ("started_at", "启动于")):
        value = status.get(key)
        if value:
            parts.append("%s=%s" % (label, value))
    return "，".join(parts)


def sha256_of(path):
    digest = hashlib.sha256()
    with open(path, "rb") as fp:
        for chunk in iter(lambda: fp.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def find_strategy_id(base):
    """从 main.py 读 STRATEGY_ID，用来定位终端项目目录，避免脚本里再抄一份。"""
    try:
        text = (base / "main.py").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    match = re.search(r'^STRATEGY_ID\s*=\s*["\']([^"\']+)["\']', text, re.M)
    return match.group(1) if match else None


def running_strategy_processes(base):
    """尽力枚举正在跑 main.py 的进程（终端内嵌解释器可能看不到，只作补充证据）。"""
    if os.name != "nt":
        return None
    command = (
        "Get-CimInstance Win32_Process -Filter \"Name='python.exe' or Name='pythonw.exe'\" "
        "| Select-Object ProcessId,CommandLine | ConvertTo-Json -Compress"
    )
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", command],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=25,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    text = (result.stdout or "").strip()
    if not text:
        return []
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if isinstance(data, dict):
        data = [data]
    markers = [str(base).lower()] + list(TERMINAL_MARKERS)
    found = []
    for item in data:
        command_line = (item.get("CommandLine") or "").lower()
        if "main.py" not in command_line:
            continue
        if not any(marker and marker in command_line for marker in markers):
            continue
        pid = item.get("ProcessId")
        if pid == os.getpid():
            continue
        found.append((pid, item.get("CommandLine")))
    return found


def check_runtime(base):
    """用目标解释器验证 gm/protobuf 可导入，并做一次语法编译检查。"""
    py = sys.executable
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    vendor = base / "vendor"
    if vendor.is_dir():
        env["PYTHONPATH"] = str(vendor) + (
            os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
        )
    # 只把「import 失败」当不可用：gm 包没有 __version__，版本号一律走 importlib.metadata，
    # 取不到就写 unknown，绝不因为版本号取不到而判失败。
    code = "\n".join(
        [
            "import sys",
            "import importlib.metadata as md",
            "import gm",
            "import gm.api",
            "import google.protobuf",
            "",
            "def _ver(name):",
            "    try:",
            "        return md.version(name)",
            "    except Exception:",
            "        return 'unknown'",
            "",
            "print('VERSION|%s|%s|%s' % (sys.version.split()[0], _ver('gm'), _ver('protobuf')))",
        ]
    )
    try:
        result = subprocess.run(
            [py, "-c", code],
            cwd=str(base),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        say("BLOCK", "无法调用解释器 %s：%s" % (py, exc))
        return 4
    if result.returncode != 0:
        say("BLOCK", "当前解释器无法 import gm / gm.api / google.protobuf：%s" % py)
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        for line in detail[-6:]:
            say("", "        " + line)
        say("INFO", "确认该 Python 已装 gm、protobuf 为 3.20.x；见 docs/ops/deploy-v0.1.md 0.5")
        return 4
    lines = [line for line in (result.stdout or "").splitlines() if line.startswith("VERSION|")]
    if lines:
        version, gm_version, pb_version = lines[-1][len("VERSION|"):].split("|", 2)
        say("OK", "解释器 %s" % py)
        say("OK", "Python %s / gm %s / protobuf %s" % (version, gm_version, pb_version))
    else:
        say("WARN", "解释器 %s 可用，但版本信息未解析（不影响启动）" % py)

    compile_result = subprocess.run(
        [py, "-m", "py_compile", str(base / "main.py")],
        cwd=str(base),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    if compile_result.returncode != 0:
        say("BLOCK", "main.py 语法检查失败：")
        for line in (compile_result.stderr or "").strip().splitlines()[-6:]:
            say("", "        " + line)
        return 4
    say("OK", "main.py 语法检查通过")
    return 0


def check_mode(base):
    """本脚本只用于仿真/实盘启动；MODE='backtest' 时 run() 不写心跳、也不下单。"""
    try:
        text = (base / "main.py").read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        say("BLOCK", "读不到 main.py：%s" % exc)
        return 4
    match = re.search(r'^MODE\s*=\s*["\']([^"\']+)["\']', text, re.M)
    if not match:
        say("WARN", "main.py 里没解析到 MODE，按 live 处理")
        return 0
    if match.group(1).strip().lower() != "live":
        say("BLOCK", "main.py 的 MODE=%s：本脚本只用于 live 启动" % match.group(1))
        say("BLOCK", "回测请在终端里跑，不要在交易机上常驻")
        return 2
    say("OK", "MODE=live")
    return 0


def check_heartbeats(base, force):
    reports = scan_state_dbs(base)
    if not reports:
        say("WARN", "没找到 %s：首次启动会新建，跳过心跳互斥检查" % STATE_DB_NAME)
        return 0
    fresh = [item for item in reports if item["age"] is not None and item["age"] <= HEARTBEAT_FRESH_SECONDS]
    unreadable = [item for item in reports if item["error"]]
    for item in reports:
        if item["heartbeat"] is None and not item["error"]:
            say("WARN", "%s 没有 heartbeat（UI_EXPORT=0 或从未跑过策略）" % item["path"])
    if fresh:
        for item in fresh:
            say(
                "BLOCK",
                "已有实例在运行：%s 心跳 %d 秒前（阈值 %d 秒）%s"
                % (
                    item["path"],
                    item["age"],
                    HEARTBEAT_FRESH_SECONDS,
                    ("，" + describe_status(item["status"])) if describe_status(item["status"]) else "",
                ),
            )
        say("BLOCK", "拒绝启动第二个实例，避免同时写库、同时下单。")
        return 2
    if unreadable:
        for item in unreadable:
            say("WARN", "读不到 %s 的心跳：%s" % (item["path"], item["error"]))
        if not force:
            say("BLOCK", "无法排除已有实例；确认没有策略在跑后用 -Force 跳过这一项。")
            return 2
        say("WARN", "-Force：忽略读库失败，继续")
    say("OK", "心跳互斥通过（检查 %d 个库，无 180 秒内心跳）" % len(reports))
    return 0


def check_processes(base, force):
    found = running_strategy_processes(base)
    if found is None:
        say("WARN", "进程扫描不可用（PowerShell/WMI 不可调用），只依赖心跳")
        return 0
    if not found:
        say("OK", "进程扫描未发现其它 main.py 实例")
        return 0
    for pid, command_line in found:
        say("WARN", "疑似运行中的策略进程 pid=%s：%s" % (pid, command_line))
    if not force:
        say("BLOCK", "进程扫描发现疑似实例；确认不是策略进程后加 -Force 跳过。")
        return 2
    say("WARN", "-Force：忽略进程扫描结果，继续")
    return 0


def check_file_consistency(base, project_main, sync):
    strategy_id = find_strategy_id(base)
    if not strategy_id:
        say("WARN", "main.py 里没解析到 STRATEGY_ID，跳过终端副本一致性检查")
        return 0
    if strategy_id.startswith("REPLACE_WITH"):
        say("BLOCK", "main.py 的 STRATEGY_ID 还是占位符，先在终端建策略并填入真实 ID")
        return 2
    if not project_main:
        project_main = TERMINAL_PROJECTS / strategy_id / "main.py"
    project_main = Path(os.path.expanduser(str(project_main)))
    local_main = base / "main.py"
    if not project_main.is_file():
        say("WARN", "终端项目副本不存在：%s" % project_main)
        say("WARN", "（还没在终端里打开/启动过该策略，本次跳过一致性检查）")
        return 0

    local_hash = sha256_of(local_main)
    project_hash = sha256_of(project_main)
    if local_hash == project_hash:
        say("OK", "main.py 与终端副本一致（SHA256 %s…）" % local_hash[:12])
        return 0

    say("WARN", "main.py 与终端副本不一致：")
    say("WARN", "  本地 %s  %s" % (local_hash[:12], local_main))
    say("WARN", "  终端 %s  %s" % (project_hash[:12], project_main))
    if not sync:
        say("BLOCK", "不静默用旧文件：先保存/关闭终端里的策略，再加 -Sync 自动复制。")
        return 3

    backup = project_main.with_name(
        project_main.name + ".bak-" + datetime.now().strftime("%Y%m%d-%H%M%S")
    )
    try:
        shutil.copy2(str(project_main), str(backup))
        shutil.copy2(str(local_main), str(project_main))
    except OSError as exc:
        say("BLOCK", "同步失败（文件被占用或无权限）：%s" % exc)
        return 2
    new_hash = sha256_of(project_main)
    if new_hash != local_hash:
        say("BLOCK", "同步后哈希仍不一致（文件被占用？）：%s" % project_main)
        return 2
    say("OK", "已同步 main.py 到终端项目目录（旧文件备份为 %s）" % backup.name)
    say("WARN", "终端里若已打开该策略，需要重新打开/启动才会加载新文件")
    return 0


def check_credentials(base):
    token = (os.environ.get("GM_TOKEN") or "").strip() or read_local_value(base / "token.local")
    if not token:
        say("BLOCK", "缺少 token：设置环境变量 GM_TOKEN 或在 %s 写一行 token" % (base / "token.local"))
        return 2
    if token == "PASTE_YOUR_TOKEN_HERE":
        say("BLOCK", "%s 里还是占位符，替换成真实 token" % (base / "token.local"))
        return 2
    source = "环境变量 GM_TOKEN" if (os.environ.get("GM_TOKEN") or "").strip() else "token.local"
    say("OK", "token 来自 %s" % source)

    account = (os.environ.get("GM_ACCOUNT_ID") or "").strip() or read_local_value(
        base / "account.local"
    )
    if not account:
        say("WARN", "未配置账户：下单使用终端【策略设置】关联的默认账户")
    elif account == "PASTE_YOUR_ACCOUNT_ID":
        say("WARN", "account.local 还是占位符，按未配置处理（用终端默认账户）")
    else:
        say("OK", "账户来自 %s；请确认与终端【策略设置】关联的账户一致" % (
            "环境变量 GM_ACCOUNT_ID" if (os.environ.get("GM_ACCOUNT_ID") or "").strip() else "account.local"
        ))
    return 0


def cmd_preflight(args):
    global LOG_FILE
    base = Path(args.base).expanduser().resolve() if args.base else base_dir()
    os.chdir(str(base))
    if args.log:
        log_path = Path(os.path.expanduser(args.log))
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            LOG_FILE = open(str(log_path), "w", encoding="utf-8", errors="replace")
        except OSError:
            LOG_FILE = None
    say("INFO", "启动前检查：%s" % base)

    if not (base / "main.py").is_file():
        say("BLOCK", "找不到 %s" % (base / "main.py"))
        return 4

    code = check_runtime(base)
    if code:
        return code

    code = check_mode(base)
    if code:
        return code

    ui_export = (os.environ.get("UI_EXPORT") or "").strip().lower()
    if ui_export in ("0", "false", "off", "no"):
        say("BLOCK", "UI_EXPORT=%s：策略不写 meta.heartbeat，互斥检查会失效" % ui_export)
        say("BLOCK", "先把 UI_EXPORT 恢复为 1 并重开命令行窗口，再启动策略")
        return 2

    code = check_heartbeats(base, args.force)
    if code:
        return code

    code = check_processes(base, args.force)
    if code:
        return code

    code = check_file_consistency(base, args.project_main, args.sync)
    if code:
        return code

    code = check_credentials(base)
    if code:
        return code

    say("OK", "全部检查通过")
    say("INFO", "提示：仿真/实盘仍需掘金终端在运行并已登录；本脚本只代替在终端里点『启动』")
    return 0


def cmd_run(args):
    base = Path(args.base).expanduser().resolve() if args.base else base_dir()
    log_dir = base / "logs"
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        say("BLOCK", "无法创建日志目录 %s：%s" % (log_dir, exc))
        return 4
    log_path = log_dir / datetime.now().strftime("strategy-%Y%m%d-%H%M%S.log")

    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"

    header = [
        "=" * 78,
        "启动时间: %s" % datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "部署目录: %s" % base,
        "解释器  : %s" % sys.executable,
        "状态库  : %s" % (env.get("TRADER_STATE_DB") or (base / STATE_DB_NAME)),
        "日志文件: %s" % log_path,
        "=" * 78,
    ]

    with open(str(log_path), "a", encoding="utf-8", errors="replace") as log:
        for line in header:
            print(line, flush=True)
            log.write(line + "\n")
        log.flush()

        try:
            proc = subprocess.Popen(
                [sys.executable, "-u", "main.py"],
                cwd=str(base),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                bufsize=1,
                universal_newlines=True,
                encoding="utf-8",
                errors="replace",
            )
        except OSError as exc:
            message = "[BLOCK] 无法启动 main.py：%s" % exc
            print(message, flush=True)
            log.write(message + "\n")
            return 4

        try:
            for line in iter(proc.stdout.readline, ""):
                sys.stdout.write(line)
                sys.stdout.flush()
                log.write(line)
                log.flush()
        except KeyboardInterrupt:
            message = "[WARN] 收到 Ctrl+C，等待策略进程退出（不要连按）"
            print("\n" + message, flush=True)
            log.write(message + "\n")
            log.flush()

        try:
            code = proc.wait(timeout=60)
        except subprocess.TimeoutExpired:
            proc.kill()
            code = proc.wait()
            message = "[WARN] 策略进程 60 秒内未退出，已强制结束"
            print(message, flush=True)
            log.write(message + "\n")

        tail = "[INFO] main.py 退出，代码 %s；日志 %s" % (code, log_path)
        print(tail, flush=True)
        log.write(tail + "\n")

    return code if 0 <= code <= 255 else 1


def build_parser():
    parser = argparse.ArgumentParser(description="juejintdx 策略启动检查与日志包装")
    subparsers = parser.add_subparsers(dest="command")

    preflight = subparsers.add_parser("preflight", help="启动前检查")
    preflight.add_argument("--base", default="", help="部署目录，默认取本文件上一级")
    preflight.add_argument("--sync", action="store_true", help="main.py 不一致时自动复制到终端项目目录")
    preflight.add_argument("--force", action="store_true", help="跳过进程扫描/读库失败（不跳过心跳）")
    preflight.add_argument("--project-main", default="", help="终端项目里的 main.py 路径")
    preflight.add_argument("--log", default="", help="把检查结果同时写进这个文件")

    run = subparsers.add_parser("run", help="带日志运行 main.py")
    run.add_argument("--base", default="", help="部署目录，默认取本文件上一级")
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "preflight":
        return cmd_preflight(args)
    if args.command == "run":
        return cmd_run(args)
    parser.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
