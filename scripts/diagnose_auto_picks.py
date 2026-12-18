#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""自动选股只读诊断：为什么没有继续写 ZTHC.blk / 五级漏斗是否在更新。

只读：不修改文件、不写数据库、不创建/修改/注册计划任务、不启动原程序。
可在用户 Windows 机器上直接运行：

    python scripts/diagnose_auto_picks.py ^
      --picker-dir "C:\\Users\\guotx\\Documents\\deepseekharness\\自动选股" ^
      --tdx "D:\\TradePrograms\\new_tdx"

输出人读清单；加 ``--json`` 输出机器可读结果。
"""

from __future__ import annotations

import argparse
import datetime as dt
import glob
import json
import os
import sqlite3
import struct
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import auto_picks  # noqa: E402


def check(items, status, check_id, message, hint=None, **details):
    item = {"id": check_id, "status": status, "message": message}
    if hint:
        item["hint"] = hint
    if details:
        item["details"] = details
    items.append(item)
    return item


def last_day_date(path):
    try:
        with open(path, "rb") as handle:
            handle.seek(-32, os.SEEK_END)
            blob = handle.read(32)
        day = struct.unpack("<IIIIIfII", blob)[0]
        return str(day)
    except (OSError, struct.error):
        return ""


def last_lc5_date(path):
    try:
        with open(path, "rb") as handle:
            handle.seek(-32, os.SEEK_END)
            blob = handle.read(32)
        date_code = struct.unpack("<HHfffffii", blob)[0]
        year = date_code // 2048 + 2004
        month = (date_code % 2048) // 100
        day = (date_code % 2048) % 100
        return "%04d%02d%02d" % (year, month, day)
    except (OSError, struct.error):
        return ""


def scan_dates(root, folder, suffix, reader):
    base = os.path.join(root, "vipdoc", "*", folder, "*" + suffix)
    dates, files, unreadable = [], 0, 0
    for path in glob.glob(base):
        files += 1
        value = reader(path)
        if value:
            dates.append(value)
        else:
            unreadable += 1
    return {
        "files": files,
        "unreadable": unreadable,
        "latest": max(dates) if dates else "",
        "oldest": min(dates) if dates else "",
    }


def read_task_xml(path, items):
    try:
        raw = Path(path).read_bytes()
        text = ""
        for encoding in ("utf-16", "utf-16-le", "utf-8-sig", "gbk"):
            try:
                text = raw.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
        root = ET.fromstring(text)
    except (OSError, ET.ParseError, UnicodeDecodeError) as exc:
        check(items, "warn", "task_xml", "计划任务 XML 无法解析: %s" % exc, path=str(path))
        return
    values = {}
    for node in root.iter():
        tag = node.tag.split("}")[-1]
        if tag in ("Command", "Arguments", "WorkingDirectory", "StartBoundary"):
            values.setdefault(tag, (node.text or "").strip())
    command = values.get("Command", "")
    arguments = values.get("Arguments", "")
    working = values.get("WorkingDirectory", "")
    is_system_command = os.path.basename(command).lower() in (
        "powershell.exe", "pwsh.exe", "cmd.exe", "python.exe", "pythonw.exe",
    ) and not os.path.isabs(command)
    exists = bool(command) and (os.path.isfile(command) or is_system_command)
    if is_system_command:
        hint = "系统命令，需确认 PATH 中可用"
    elif exists:
        hint = None
    else:
        hint = "任务里的 Python 路径不存在，换机器/升级 Python 后会直接失败"
    check(
        items,
        "ok" if exists else "warn",
        "task_command",
        "任务 %s 的命令: %s" % (os.path.basename(path), command or "(空)"),
        hint=hint,
        path=str(path),
        arguments=arguments,
        working_directory=working,
        command_exists=exists,
    )
    if working and not os.path.isdir(working):
        check(
            items,
            "warn",
            "task_workdir",
            "任务工作目录不存在: %s" % working,
            hint="工作目录不存在时相对路径会解析失败；但 run_daily.py 使用绝对路径，通常不是主因",
            path=str(path),
        )


def read_blocknew_cfg(root, items):
    path = os.path.join(root, "T0002", "blocknew", "blocknew.cfg")
    if not os.path.isfile(path):
        check(
            items,
            "warn",
            "blocknew_cfg",
            "blocknew.cfg 不存在，通达信里可能看不到自定义板块",
            path=path,
        )
        return
    try:
        blob = Path(path).read_bytes()
    except OSError as exc:
        check(items, "warn", "blocknew_cfg", "blocknew.cfg 读取失败: %s" % exc, path=path)
        return
    registered = {}
    for index in range(0, len(blob) - 119, 120):
        record = blob[index : index + 120]
        name = record[:50].decode("gbk", errors="ignore").strip("\x00 ")
        code = record[50:54].decode("ascii", errors="ignore").strip("\x00 ")
        if name and code:
            registered[name] = code
    wanted = ("涨停回踩", "热门板块", "候选池", "回落池", "缩量池", "关注池", "前5板块")
    missing = [name for name in wanted if name not in registered]
    check(
        items,
        "ok" if "涨停回踩" in registered else "warn",
        "blocknew_cfg",
        "blocknew.cfg 已注册 %d 个板块，涨停回踩=%s" % (
            len(registered), registered.get("涨停回踩", "(未注册)")
        ),
        hint=None if not missing else "未注册: %s；板块文件存在但终端可能不显示" % "、".join(missing),
        registered={key: registered[key] for key in registered if key in wanted},
    )


def inspect_zthc(blocknew, latest_daily, items):
    path = os.path.join(blocknew, "ZTHC.blk")
    if not os.path.isfile(path):
        check(
            items,
            "fail",
            "zthc_file",
            "ZTHC.blk 不存在",
            hint="确认通达信 blocknew 路径，或原程序是否成功写出过",
            path=path,
        )
        return
    rows = auto_picks.parse_tdx_lines(path)
    mtime = dt.datetime.fromtimestamp(os.path.getmtime(path)).strftime("%Y-%m-%d %H:%M:%S")
    mdate = auto_picks.date_from_mtime(path)
    stale = bool(latest_daily and mdate and mdate < latest_daily)
    check(
        items,
        "warn" if stale else "ok",
        "zthc_file",
        "ZTHC.blk: %d 只，修改时间 %s" % (len(rows), mtime),
        hint="文件日期落后于最新日线 %s：原程序最近没有成功覆盖它" % latest_daily if stale else None,
        path=path,
        size=os.path.getsize(path),
        mtime_date=mdate,
        latest_daily=latest_daily,
        codes=["%d%d" % pair for pair in rows[:10]],
    )


def inspect_run_logs(picker, items):
    logs = sorted(Path(picker, "日志").glob("run_*.log")) if picker else []
    if not logs:
        check(items, "warn", "run_log", "没有找到 日志/run_*.log", hint="计划任务可能没有运行过")
        return None
    latest = logs[-1]
    lines = auto_picks.read_text(latest).splitlines()
    tail = lines[-30:]
    text = "\n".join(tail)
    status = "ok"
    hint = None
    root_cause = ""
    if "5分钟数据未同步" in text or "5 分钟数据未同步" in text:
        status = "fail"
        root_cause = "5min"
        hint = "通达信 5 分钟数据没有更新：检查盘后数据下载是否勾选 5 分钟、下载路径是否为本机 TDX 根目录"
    elif "未更新到今天收盘" in text:
        status = "fail"
        root_cause = "daily"
        hint = "通达信日线没有更新：检查盘后数据下载/网络；可临时用 --force 但会基于旧数据选股"
    elif "Traceback" in text or "运行失败" in text:
        status = "fail"
        root_cause = "crash"
        hint = "原程序异常退出：查看完整日志堆栈"
    elif "已写入通达信" in text:
        root_cause = "ok"
    check(
        items,
        status,
        "run_log",
        "最近一次运行日志: %s（共 %d 行）" % (latest.name, len(lines)),
        hint=hint,
        path=str(latest),
        tail=tail,
        root_cause=root_cause,
    )
    return {"path": str(latest), "tail": tail, "root_cause": root_cause}


def inspect_picker_artifacts(picker, items):
    if not picker:
        return
    base = Path(picker)
    reports = sorted((base / "报告").glob("*.md")) if (base / "报告").is_dir() else []
    history = sorted((base / "历史").glob("*_涨停回踩.blk")) if (base / "历史").is_dir() else []
    logs = sorted((base / "日志").glob("盘中信号_*.log")) if (base / "日志").is_dir() else []
    check(
        items,
        "ok" if reports else "warn",
        "reports",
        "报告 %d 个，最新 %s" % (len(reports), reports[-1].name if reports else "(无)"),
        hint=None if reports else "报告在 5 分钟复核失败/日线未更新时不会写出",
        latest=str(reports[-1]) if reports else None,
    )
    check(
        items,
        "ok" if history else "warn",
        "history",
        "历史归档 %d 个，最新 %s" % (len(history), history[-1].name if history else "(无)"),
        latest=str(history[-1]) if history else None,
    )
    check(
        items,
        "ok" if logs else "warn",
        "intraday_logs",
        "盘中信号日志 %d 个，最新 %s" % (len(logs), logs[-1].name if logs else "(无)"),
        latest=str(logs[-1]) if logs else None,
    )


def inspect_ebk(picker, items):
    if not picker:
        return
    folder = Path(picker) / "选股输出"
    if not folder.is_dir():
        check(items, "warn", "ebk", "选股输出目录不存在", path=str(folder))
        return
    files = sorted(folder.glob("*.ebk"))
    detail = []
    for path in files:
        detail.append(
            {
                "name": path.name,
                "rows": len(auto_picks.parse_tdx_lines(path)),
                "mtime": dt.datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M"),
            }
        )
    check(
        items,
        "ok" if files else "warn",
        "ebk",
        "选股输出 %d 个 ebk，最新 %s" % (len(files), files[-1].name if files else "(无)"),
        files=detail,
    )


def inspect_workbench(picker, items):
    if not picker:
        return
    path = Path(picker) / "data.db"
    if not path.is_file():
        check(items, "warn", "workbench_db", "工作台 data.db 不存在", path=str(path))
        return
    try:
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error as exc:
        check(items, "fail", "workbench_db", "data.db 打不开: %s" % exc, path=str(path))
        return
    try:
        tables = {
            row["name"] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        detail = {"tables": sorted(tables)}
        signal_table = "signals" if "signals" in tables else "signal" if "signal" in tables else ""
        if signal_table:
            row = conn.execute(
                "SELECT COUNT(*) n, MIN(date) a, MAX(date) b FROM %s" % signal_table
            ).fetchone()
            detail.update({"signals": row["n"], "signal_first": row["a"], "signal_last": row["b"]})
        if "param" in tables:
            detail["params"] = {
                row["key"]: row["value"] for row in conn.execute("SELECT key,value FROM param")
            }
        if "pool_snapshot" in tables:
            row = conn.execute(
                "SELECT COUNT(*) n, MAX(date) b FROM pool_snapshot"
            ).fetchone()
            detail.update({"snapshots": row["n"], "snapshot_last": row["b"]})
        check(
            items,
            "ok",
            "workbench_db",
            "工作台 data.db 可读，signals 最新 %s" % detail.get("signal_last", "(无)"),
            path=str(path),
            **detail,
        )
    except sqlite3.Error as exc:
        check(items, "warn", "workbench_db", "data.db 查询失败: %s" % exc, path=str(path))
    finally:
        conn.close()


def build_report(picker=None, tdx=None):
    tdx = auto_picks.resolve_tdx_root(tdx or os.environ.get("TDX_HOME") or auto_picks.DEFAULT_TDX_ROOT)
    picker = os.path.abspath(os.path.expanduser(picker)) if picker else ""
    blocknew = os.path.join(tdx, "T0002", "blocknew")
    items = []
    check(items, "ok", "paths", "TDX 根目录: %s" % tdx, picker_dir=picker, blocknew=blocknew)
    if not os.path.isdir(tdx):
        check(items, "fail", "tdx_path", "TDX 根目录不存在: %s" % tdx, hint="用 --tdx 指定实际安装目录")
    if picker and not os.path.isdir(picker):
        check(items, "fail", "picker_path", "选股目录不存在: %s" % picker)
    if not os.path.isdir(blocknew):
        check(items, "warn", "blocknew_path", "blocknew 目录不存在: %s" % blocknew)

    daily = scan_dates(tdx, "lday", ".day", last_day_date) if os.path.isdir(tdx) else {}
    lc5 = scan_dates(tdx, "fzline", ".lc5", last_lc5_date) if os.path.isdir(tdx) else {}
    if daily:
        check(
            items,
            "ok" if daily["files"] else "fail",
            "tdx_daily",
            "日线文件 %d 个，最新 %s" % (daily["files"], daily["latest"] or "(无)"),
            hint=None if daily["files"] else "vipdoc 下没有 .day，检查 TDX 根目录",
            **daily,
        )
    if lc5:
        check(
            items,
            "ok" if lc5["files"] else "fail",
            "tdx_lc5",
            "5分钟文件 %d 个，最新 %s" % (lc5["files"], lc5["latest"] or "(无)"),
            hint="5 分钟数据不更新时 run_daily.py 会返回 3，并保留旧 ZTHC.blk"
            if lc5["files"] else "vipdoc 下没有 .lc5，5 分钟复核必然失败",
            **lc5,
        )

    latest_daily = daily.get("latest", "")
    inspect_zthc(blocknew, latest_daily, items)
    read_blocknew_cfg(tdx, items)
    run_log = inspect_run_logs(picker, items)
    inspect_picker_artifacts(picker, items)
    inspect_ebk(picker, items)
    inspect_workbench(picker, items)

    for path in sorted(Path(picker).glob("*.xml")) if picker else []:
        read_task_xml(path, items)

    conclusions = []
    if run_log:
        cause = run_log.get("root_cause")
        if cause == "5min":
            conclusions.append(
                "最近一次运行因“5 分钟数据未同步”退出（退出码 3），按设计不覆盖 ZTHC.blk；"
                "所以板块停留在旧结果。重点检查通达信盘后下载是否勾选 5 分钟、vipdoc/fzline 是否更新。"
            )
        elif cause == "daily":
            conclusions.append(
                "最近一次运行因日线未更新到今天而退出（退出码 2）；先解决通达信日线下载。"
            )
        elif cause == "crash":
            conclusions.append("最近一次运行异常退出，查看日志堆栈。")
        elif cause == "ok":
            conclusions.append("最近一次运行正常写入过板块。")
    if lc5 and latest_daily and lc5.get("latest") and lc5["latest"] < latest_daily:
        conclusions.append(
            "5 分钟数据最新 %s，落后日线 %s；这是 12 月以来持续不写 ZTHC 的最可能原因。"
            % (lc5["latest"], latest_daily)
        )
    if not conclusions:
        conclusions.append("没有发现明确的退出原因，请结合日志尾部与文件时间人工判断。")

    return {
        "tdx_root": tdx,
        "picker_dir": picker or None,
        "blocknew_dir": blocknew,
        "checks": items,
        "conclusions": conclusions,
        "checked_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


def print_human(report):
    print("自动选股只读诊断 %s" % report["checked_at"])
    print("TDX: %s" % report["tdx_root"])
    print("选股目录: %s" % (report["picker_dir"] or "(未提供)"))
    print("-" * 72)
    for item in report["checks"]:
        print("[%s] %s" % (item["status"].upper(), item["message"]))
        if item.get("hint"):
            print("       -> %s" % item["hint"])
    print("-" * 72)
    print("结论：")
    for index, text in enumerate(report["conclusions"], 1):
        print("%d. %s" % (index, text))
    print("\n提示：本脚本只读，不会修改计划任务、板块文件或 data.db。")


def main(argv=None):
    parser = argparse.ArgumentParser(description="自动选股只读诊断（不写任何文件）")
    parser.add_argument("--picker-dir", default=None, help="自动选股程序目录")
    parser.add_argument("--tdx", default=None, help="通达信根目录")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args(argv)
    report = build_report(args.picker_dir, args.tdx)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print_human(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
