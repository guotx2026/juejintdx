#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""金字塔行情接入 · 第二轮只读探测：回答「Python 通道怎么调、成分股名单在哪」。

第一轮（``scripts/probe_pyramid.py``）已经证明：内嵌 CPython 3.7 + 完整 site-packages +
``Document\\Python`` 里有 201 个文件 + ``Setting\\PythonOutlining`` 有 67 个文件；
但它扫到的「示例脚本」其实是 CPython 自带的 ``Tools/demo``（beer/hanoi/queens…），
不能作为调用依据。本轮只做四件第一轮没做的事：

1. **用户自己的金字塔策略**：``Document\\Python`` 的文件清单 + 最多 10 个文件头 60 行
   （脱敏），用来确认入口形式（模块级脚本 / ``def init/handle_bar`` / 类）与导入方式；
2. **import 统计**：从这些策略里抽出 ``import`` / ``from ... import`` 的顶层模块名，
   用 site-packages 清单把「标准库 / 第三方 / 未知（很可能是金字塔 API）」分开，
   未知模块就是待确认 API 的**候选名**，不是猜测；
3. **补全定义**：``Setting\\PythonOutlining`` 的文件名与内容片段（金字塔编辑器的补全库），
   可能直接列出 API 名字；
4. **主程序与数据布局**：根目录/``System32`` 的 exe/dll 全量名字（第一轮只筛过关键字，
   所以没看到主程序名）、site-packages 的 ``.dist-info`` 版本、``.pth`` 指向的额外路径、
   ``Data`` 下与板块/指数成分相关的文件名（回答成分股名单从哪来）。

只读、不执行任何金字塔代码（``--exec-python`` 除外，默认关闭）、不输出凭据。

用法::

    python scripts\\probe_pyramid_api.py
    python scripts\\probe_pyramid_api.py --root "D:\\Weisoft Stock(x64)XD" --out "D:\\juejintdx\\logs"

产出::

    <out>\\pyramid_api_probe.json
    <out>\\pyramid_api_probe.txt

退出码：0 正常；1 根目录不存在/不可读（仍写报告）；2 参数或输出目录不安全。
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

SCHEMA = "juejintdx.pyramid_api_probe/1"
DEFAULT_ROOT = r"D:\Weisoft Stock(x64)XD"
DEFAULT_OUT = r"D:\juejintdx\logs"
JSON_NAME = "pyramid_api_probe.json"
TEXT_NAME = "pyramid_api_probe.txt"

DOC_PYTHON = "Document/Python"
OUTLINING = "Setting/PythonOutlining"
HEAD_FILES = 10
HEAD_LINES = 60
MAX_LIST = 300
MAX_BYTES = 256 * 1024
MAX_LINE_CHARS = 200

STDLIB_NAMES = frozenset(
    """
    abc argparse array ast asyncio base64 binascii bisect builtins bz2 calendar cgi cmath cmd codecs
    collections colorsys compileall concurrent configparser contextlib copy csv ctypes curses datetime
    decimal difflib dis doctest email encodings enum errno faulthandler fcntl filecmp fileinput fnmatch
    fractions ftplib functools gc getopt getpass gettext glob grp gzip hashlib heapq hmac html http
    imaplib importlib inspect io ipaddress itertools json keyword linecache locale logging lzma mailbox
    math mimetypes mmap modulefinder multiprocessing netrc numbers operator optparse os pathlib pdb pickle
    pickletools pkgutil platform plistlib poplib posix pprint profile pstats pty pwd py_compile pyclbr
    pydoc queue quopri random re readline reprlib resource rlcompleter runpy sched secrets select selectors
    shelve shlex shutil signal site smtplib socket socketserver sqlite3 ssl stat statistics string struct
    subprocess sys sysconfig tabnanny tarfile tempfile termios textwrap threading time timeit token
    tokenize trace traceback tracemalloc tty turtle types typing unicodedata unittest urllib uu uuid
    venv warnings wave weakref webbrowser wsgiref xml xmlrpc zipapp zipfile zlib
    """.split()
)

IMPORT_RE = re.compile(r"^\s*(?:from\s+([A-Za-z_][\w.]*)\s+import\b|import\s+([A-Za-z_][\w.]*))")
DEF_RE = re.compile(r"^\s*(?:def|class)\s+([A-Za-z_]\w*)")
BLOCK_HINTS = ("block", "index", "zs", "板块", "成分", "idx")


def _load_helper():
    path = Path(__file__).with_name("probe_pyramid.py")
    spec = importlib.util.spec_from_file_location("probe_pyramid_helper", str(path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


helper = _load_helper()


# ---------------------------------------------------------------------------
# 读取小工具
# ---------------------------------------------------------------------------


def _walk_files(root, rel_dir, max_depth=6, limit=MAX_LIST):
    """列出某个子目录下的文件（相对 root 的路径），只 scandir 不读内容。"""
    base = os.path.join(root, rel_dir.replace("/", os.sep))
    out = []
    if not os.path.isdir(base):
        return out, False
    stack = [(base, 0)]
    while stack and len(out) < limit:
        current, depth = stack.pop()
        try:
            entries = sorted(os.scandir(current), key=lambda item: item.name.lower())
        except OSError:
            continue
        for entry in entries:
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
            except OSError:
                continue
            if is_dir:
                if depth + 1 <= max_depth and entry.name.lower() not in ("__pycache__", ".git"):
                    stack.append((entry.path, depth + 1))
                continue
            try:
                size = entry.stat(follow_symlinks=False).st_size
            except OSError:
                size = 0
            out.append({"rel": helper._rel(root, entry.path), "size": size})
            if len(out) >= limit:
                return out, True
    return out, False


def _read_head(path, lines=HEAD_LINES, max_bytes=MAX_BYTES):
    try:
        with open(path, "rb") as handle:
            blob = handle.read(max_bytes)
    except OSError as exc:
        return [], exc.strerror or str(exc)
    text = helper._decode(blob)
    out = []
    for raw in text.splitlines()[:lines]:
        cleaned = helper._redact(raw).replace("\t", "    ")
        if len(cleaned) > MAX_LINE_CHARS:
            cleaned = cleaned[:MAX_LINE_CHARS] + " …"
        out.append(cleaned)
    return out, ""


def _read_text(path, max_bytes=MAX_BYTES):
    try:
        with open(path, "rb") as handle:
            return helper._decode(handle.read(max_bytes)), ""
    except OSError as exc:
        return "", exc.strerror or str(exc)


# ---------------------------------------------------------------------------
# 1) 用户策略：清单 + 头 60 行 + import 统计
# ---------------------------------------------------------------------------


def probe_document_python(root):
    files, truncated = _walk_files(root, DOC_PYTHON, max_depth=4)
    scripts = [item for item in files if item["rel"].lower().endswith((".py", ".pyw"))]
    others = [item for item in files if item not in scripts]
    heads = []
    for item in sorted(scripts, key=lambda entry: (-entry["size"], entry["rel"].lower()))[:HEAD_FILES]:
        path = os.path.join(root, item["rel"].replace("/", os.sep))
        lines, error = _read_head(path)
        heads.append({"rel": item["rel"], "size": item["size"], "lines": lines, "error": error})

    histogram = {}
    examples = []
    for item in scripts:
        path = os.path.join(root, item["rel"].replace("/", os.sep))
        text, _error = _read_text(path)
        for number, line in enumerate(text.splitlines(), 1):
            match = IMPORT_RE.match(line)
            if not match:
                continue
            dotted = match.group(1) or match.group(2) or ""
            top = dotted.split(".")[0]
            if not top:
                continue
            entry = histogram.setdefault(top, {"count": 0, "examples": []})
            entry["count"] += 1
            if len(entry["examples"]) < 3:
                entry["examples"].append("%s:%d" % (item["rel"], number))
    return {
        "dir": DOC_PYTHON,
        "exists": os.path.isdir(os.path.join(root, DOC_PYTHON.replace("/", os.sep))),
        "truncated": truncated,
        "files": len(files),
        "scripts": len(scripts),
        "others": len(others),
        "items": sorted(files, key=lambda item: item["rel"].lower()),
        "heads": heads,
        "imports": histogram,
    }


def classify_imports(histogram, site_packages_names):
    rows = []
    for name in sorted(histogram):
        count = histogram[name]["count"]
        if name in STDLIB_NAMES:
            kind = "stdlib"
        elif name in site_packages_names:
            kind = "thirdparty"
        elif name in ("__future__",):
            kind = "stdlib"
        else:
            kind = "unknown"
        rows.append(
            {
                "module": name,
                "kind": kind,
                "count": count,
                "examples": histogram[name]["examples"],
            }
        )
    return rows


# ---------------------------------------------------------------------------
# 2) 补全定义
# ---------------------------------------------------------------------------


def probe_outlining(root):
    files, truncated = _walk_files(root, OUTLINING, max_depth=2, limit=MAX_LIST)
    out = {"dir": OUTLINING, "exists": os.path.isdir(os.path.join(root, OUTLINING.replace("/", os.sep))),
           "truncated": truncated, "items": files, "heads": [], "symbols": []}
    symbols = set()
    for item in sorted(files, key=lambda entry: (-entry["size"], entry["rel"].lower()))[:3]:
        path = os.path.join(root, item["rel"].replace("/", os.sep))
        lines, error = _read_head(path, lines=HEAD_LINES)
        out["heads"].append({"rel": item["rel"], "size": item["size"], "lines": lines, "error": error})
        for line in lines:
            match = DEF_RE.match(line)
            if match:
                symbols.add(match.group(1))
    for item in files:
        path = os.path.join(root, item["rel"].replace("/", os.sep))
        text, _error = _read_text(path, max_bytes=64 * 1024)
        for line in text.splitlines():
            match = DEF_RE.match(line)
            if match:
                symbols.add(match.group(1))
    out["symbols"] = sorted(symbols)[:MAX_LIST]
    return out


# ---------------------------------------------------------------------------
# 3) 主程序 / site-packages / .pth
# ---------------------------------------------------------------------------


def probe_program_files(root):
    def scan(rel_dir, exts, limit=80):
        base = os.path.join(root, rel_dir.replace("/", os.sep))
        out = []
        if not os.path.isdir(base):
            return out
        try:
            entries = sorted(os.scandir(base), key=lambda item: item.name.lower())
        except OSError:
            return out
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                continue
            ext = os.path.splitext(entry.name)[1].lower()
            if ext not in exts:
                continue
            try:
                size = entry.stat(follow_symlinks=False).st_size
            except OSError:
                size = 0
            out.append({"rel": helper._rel(root, entry.path), "size": size})
            if len(out) >= limit:
                break
        return out

    return {
        "exe": scan("", (".exe",)),
        "dll": scan("", (".dll",)),
        "system32": scan("System32", (".dll", ".exe")),
    }


def probe_site_packages(root):
    base = os.path.join(root, "Python", "Lib", "site-packages")
    out = {"dir": "Python/Lib/site-packages", "exists": os.path.isdir(base), "distributions": [], "pth": [], "error": ""}
    if not out["exists"]:
        return out
    try:
        entries = sorted(os.scandir(base), key=lambda item: item.name.lower())
    except OSError as exc:
        out["error"] = exc.strerror or str(exc)
        return out
    for entry in entries:
        low = entry.name.lower()
        if low.endswith((".dist-info", ".egg-info")):
            out["distributions"].append(entry.name[:80])
        elif low.endswith(".pth"):
            text, error = _read_text(entry.path, max_bytes=32 * 1024)
            out["pth"].append(
                {
                    "name": entry.name,
                    "lines": [line.strip()[:160] for line in text.splitlines()[:5]],
                    "error": error,
                }
            )
    out["distributions"] = sorted(set(out["distributions"]))[:MAX_LIST]
    out["pth"] = out["pth"][:20]
    return out


# ---------------------------------------------------------------------------
# 4) 数据布局 / 板块文件
# ---------------------------------------------------------------------------


def probe_data_layout(root):
    data_dir = os.path.join(root, "Data")
    out = {"exists": os.path.isdir(data_dir), "markets": [], "ext_histogram": {}, "block_files": [], "notes": []}
    if not out["exists"]:
        return out
    try:
        entries = sorted(os.scandir(data_dir), key=lambda item: item.name.lower())
    except OSError as exc:
        out["notes"].append("Data 读取失败：%s" % (exc.strerror or exc))
        return out
    for entry in entries:
        if entry.is_dir(follow_symlinks=False):
            out["markets"].append(entry.name)

    for market in ("SH", "SZ"):
        base = os.path.join(data_dir, market)
        if not os.path.isdir(base):
            continue
        stack = [(base, 0)]
        while stack:
            current, depth = stack.pop()
            try:
                children = sorted(os.scandir(current), key=lambda item: item.name.lower())
            except OSError:
                continue
            for entry in children:
                if entry.is_dir(follow_symlinks=False):
                    if depth < 2:
                        stack.append((entry.path, depth + 1))
                    continue
                ext = os.path.splitext(entry.name)[1].lower() or "(无扩展名)"
                out["ext_histogram"][ext] = out["ext_histogram"].get(ext, 0) + 1

    for rel_dir, max_depth in (("Data", 3), ("temp", 2)):
        base = os.path.join(root, rel_dir)
        if not os.path.isdir(base):
            continue
        stack = [(base, 0)]
        while stack and len(out["block_files"]) < 60:
            current, depth = stack.pop()
            try:
                children = sorted(os.scandir(current), key=lambda item: item.name.lower())
            except OSError:
                continue
            for entry in children:
                if entry.is_dir(follow_symlinks=False):
                    if depth < max_depth:
                        stack.append((entry.path, depth + 1))
                    continue
                low = entry.name.lower()
                if any(hint in low for hint in BLOCK_HINTS):
                    try:
                        size = entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        size = 0
                    out["block_files"].append({"rel": helper._rel(root, entry.path), "size": size})
    out["block_files"] = sorted(out["block_files"], key=lambda item: item["rel"].lower())[:60]
    out["ext_histogram"] = dict(sorted(out["ext_histogram"].items(), key=lambda item: -item[1]))

    blockupdate = os.path.join(root, "temp", "BlockUpdate")
    if os.path.isdir(blockupdate):
        try:
            out["notes"].append("temp/BlockUpdate 文件数：%d" % len(list(os.scandir(blockupdate))))
        except OSError:
            pass
    return out


# ---------------------------------------------------------------------------
# 5) 可选：用金字塔自带的 python.exe 打印版本与 sys.path
# ---------------------------------------------------------------------------


def probe_embedded_python_exec(root):
    exe = os.path.join(root, "Python", "python.exe")
    out = {"attempted": False, "ok": False, "version": None, "sys_path": [], "error": ""}
    if not os.path.isfile(exe):
        out["error"] = "未找到 Python/python.exe"
        return out
    out["attempted"] = True
    code = "import sys,json;print(json.dumps({'version':sys.version.split()[0],'path':sys.path[:12]},ensure_ascii=False))"
    try:
        proc = subprocess.run([exe, "-B", "-c", code], capture_output=True, timeout=20)
    except (OSError, subprocess.SubprocessError) as exc:
        out["error"] = "执行失败：%s" % exc
        return out
    text = (proc.stdout or b"").decode("utf-8", "replace").strip()
    if proc.returncode != 0:
        out["error"] = "退出码 %s：%s" % (proc.returncode, (proc.stderr or b"").decode("gb18030", "replace")[:300])
        return out
    try:
        payload = json.loads(text)
    except ValueError:
        out["error"] = "输出不是 JSON：%s" % text[:200]
        return out
    out["ok"] = True
    out["version"] = payload.get("version")
    out["sys_path"] = payload.get("path") or []
    return out


# ---------------------------------------------------------------------------
# 结论
# ---------------------------------------------------------------------------


def build_verdict(report):
    doc = report["document_python"]
    imports = report["imports"]
    unknown = [row for row in imports if row["kind"] == "unknown"]
    entry = []
    for head in doc["heads"]:
        for line in head["lines"]:
            match = DEF_RE.match(line)
            if match and match.group(1) not in entry:
                entry.append(match.group(1))
    outlining = report["outlining"]
    return {
        "document_python_files": doc["files"],
        "document_python_scripts": doc["scripts"],
        "entry_candidates": entry[:20],
        "unknown_modules": [row["module"] for row in unknown][:20],
        "api_module_candidates": [row["module"] for row in unknown if row["count"] >= 2][:10],
        "thirdparty_modules": [row["module"] for row in imports if row["kind"] == "thirdparty"][:40],
        "outlining_symbols": len(outlining["symbols"]),
        "site_packages_distributions": len(report["site_packages"]["distributions"]),
        "block_file_hits": len(report["data_layout"]["block_files"]),
    }


def build_findings(report):
    verdict = report["verdict"]
    doc = report["document_python"]
    out = []
    if not report["root"]["exists"]:
        out.append({"level": "error", "id": "root_missing", "text": "根目录不存在：%s" % report["root"]["path"]})
        return out
    if not doc["exists"]:
        out.append({"level": "warn", "id": "no_document_python", "text": "没有 Document\\Python 目录，无法从用户策略反推 API"})
    elif not doc["scripts"]:
        out.append({"level": "warn", "id": "no_user_scripts", "text": "Document\\Python 里没有 .py，可能策略都存在别处"})
    else:
        out.append({"level": "info", "id": "user_scripts", "text": "Document\\Python 有 %d 个 .py/.pyw，已取 %d 个头 %d 行" % (doc["scripts"], len(doc["heads"]), HEAD_LINES)})
    if verdict["api_module_candidates"]:
        out.append({"level": "info", "id": "api_candidates", "text": "策略里反复出现的非标准库、非 site-packages 模块：%s —— 这些是 API 模块的候选名（还需确认函数）" % "、".join(verdict["api_module_candidates"])})
    elif doc["scripts"]:
        out.append({"level": "warn", "id": "no_api_candidate", "text": "策略文件里没发现未知模块导入，API 可能由金字塔注入（内建模块）或经隐藏路径加载"})
    if verdict["entry_candidates"]:
        out.append({"level": "info", "id": "entry_candidates", "text": "策略里出现的 def/class：%s（大概率是入口回调名）" % "、".join(verdict["entry_candidates"][:8])})
    if verdict["outlining_symbols"]:
        out.append({"level": "info", "id": "outlining_symbols", "text": "PythonOutlining 里解析到 %d 个 def/class 名" % verdict["outlining_symbols"]})
    if report["site_packages"]["pth"]:
        out.append({"level": "info", "id": "pth", "text": "site-packages 有 %d 个 .pth（可能指向金字塔自己的 API 目录），内容见报告" % len(report["site_packages"]["pth"])})
    if verdict["block_file_hits"]:
        out.append({"level": "info", "id": "block_files", "text": "Data/temp 下命中 %d 个板块/指数相关文件名，可用于确认成分股名单来源" % verdict["block_file_hits"]})
    else:
        out.append({"level": "warn", "id": "no_block_files", "text": "Data/temp 下没有板块/指数相关文件名，成分股名单可能仍需本地维护"})
    return out


def build_next_steps(report):
    verdict = report["verdict"]
    steps = []
    if verdict["api_module_candidates"]:
        steps.append(
            "候选 API 模块：%s。下一步只需在金字塔里跑一行："
            "`import %s; print([n for n in dir(%s) if not n.startswith('_')])`，把输出贴回来。"
            % ("、".join(verdict["api_module_candidates"]), verdict["api_module_candidates"][0], verdict["api_module_candidates"][0])
        )
    else:
        steps.append(
            "没有候选模块名：请从 Document\\Python 里挑一个能正常运行的自己的策略，把**文件头 40 行**发回来"
            "（或运行 --exec-python 看 sys.path 里有没有金字塔自有目录）。"
        )
    steps.append("确认入口：从报告的 `entry_candidates` 里指认哪个函数是金字塔调用的入口（init/handle_bar/main/其它）。")
    steps.append("确认成分股：报告 `data_layout.block_files` 里若出现指数/板块文件名，说明金字塔有本地名单；否则继续用 config/breadth_constituents.json。")
    return steps


def build_report(root, args, clock):
    started = time.monotonic()
    root_abs = os.path.abspath(os.path.expanduser(str(root)))
    exists = os.path.isdir(root_abs)
    readable = False
    if exists:
        try:
            with os.scandir(root_abs):
                readable = True
        except OSError:
            readable = False

    report = {
        "schema": SCHEMA,
        "generated_at": helper._fmt_dt(clock),
        "root": {"input": str(root), "path": root_abs, "exists": exists, "readable": readable},
        "document_python": {"dir": DOC_PYTHON, "exists": False, "truncated": False, "files": 0, "scripts": 0,
                            "others": 0, "items": [], "heads": [], "imports": {}},
        "outlining": {"dir": OUTLINING, "exists": False, "truncated": False, "items": [], "heads": [], "symbols": []},
        "program_files": {"exe": [], "dll": [], "system32": []},
        "site_packages": {"dir": "Python/Lib/site-packages", "exists": False, "distributions": [], "pth": [], "error": ""},
        "data_layout": {"exists": False, "markets": [], "ext_histogram": {}, "block_files": [], "notes": []},
        "embedded_python_exec": {"attempted": False, "ok": False, "version": None, "sys_path": [], "error": ""},
        "imports": [],
        "verdict": {},
        "findings": [],
        "next_steps": [],
        "fingerprint": "",
        "duration_ms": 0,
        "limits": {"head_files": HEAD_FILES, "head_lines": HEAD_LINES, "max_list": MAX_LIST},
    }
    if exists and readable:
        report["document_python"] = probe_document_python(root_abs)
        report["outlining"] = probe_outlining(root_abs)
        report["program_files"] = probe_program_files(root_abs)
        report["site_packages"] = probe_site_packages(root_abs)
        report["data_layout"] = probe_data_layout(root_abs)
        if args.exec_python:
            report["embedded_python_exec"] = probe_embedded_python_exec(root_abs)
        dist_names = {
            name.split("-")[0].lower()
            for name in report["site_packages"]["distributions"]
        }
        report["imports"] = classify_imports(report["document_python"]["imports"], dist_names)

    report["verdict"] = build_verdict(report)
    report["findings"] = build_findings(report)
    report["next_steps"] = build_next_steps(report)
    report["duration_ms"] = int((time.monotonic() - started) * 1000)
    report["fingerprint"] = helper._fingerprint(report)
    return report


# ---------------------------------------------------------------------------
# 渲染
# ---------------------------------------------------------------------------


def render_text(report):
    root = report["root"]
    doc = report["document_python"]
    verdict = report["verdict"]
    sp = report["site_packages"]
    data = report["data_layout"]
    lines = []

    lines.append("金字塔行情接入 · 第二轮只读探测（API / 入口 / 成分股）")
    lines.append("=" * 72)
    lines.append("schema：%s" % report["schema"])
    lines.append("生成时间：%s" % report["generated_at"])
    lines.append("根目录：%s" % root["path"])
    lines.append("内容指纹：%s" % report["fingerprint"])
    lines.append("说明：只读；凭据脱敏；不执行金字塔代码（除非显式 --exec-python）。")
    lines.append("")

    lines.append("一、结论速览")
    lines.append("-" * 72)
    lines.append("  - Document\\Python 文件：%d（含脚本 %d）" % (doc["files"], doc["scripts"]))
    lines.append("  - API 模块候选：%s" % ("、".join(verdict["api_module_candidates"]) or "（无，见第三节）"))
    lines.append("  - 入口候选：%s" % ("、".join(verdict["entry_candidates"][:10]) or "（未解析到）"))
    lines.append("  - PythonOutlining 符号：%d 个" % verdict["outlining_symbols"])
    lines.append("  - site-packages 发行包：%d 个" % verdict["site_packages_distributions"])
    lines.append("  - 板块/指数相关文件：%d 个" % verdict["block_file_hits"])
    lines.append("")
    for item in report["findings"]:
        mark = {"info": "[信息]", "warn": "[注意]", "error": "[错误]"}.get(item["level"], "[信息]")
        lines.append("%s %s" % (mark, item["text"]))
    lines.append("")

    lines.append("二、用户策略（Document\\Python）")
    lines.append("-" * 72)
    if not doc["items"]:
        lines.append("  （目录不存在或为空）")
    else:
        for item in doc["items"][:MAX_LIST]:
            lines.append("  %10s  %s" % (helper._fmt_bytes(item["size"]), item["rel"]))
        if len(doc["items"]) >= MAX_LIST:
            lines.append("  … 其余省略")
    lines.append("")
    for head in doc["heads"]:
        lines.append("  --- %s（%s）---" % (head["rel"], helper._fmt_bytes(head["size"])))
        if head["error"]:
            lines.append("    ! %s" % head["error"])
            continue
        for line in head["lines"] or ["（空文件）"]:
            lines.append("    | " + line)
        lines.append("")

    lines.append("三、import 统计（判断 API 模块的关键）")
    lines.append("-" * 72)
    if not report["imports"]:
        lines.append("  （没有解析到 import）")
    for row in report["imports"]:
        kind = {"stdlib": "标准库", "thirdparty": "第三方", "unknown": "未知(疑 API)"}.get(row["kind"], row["kind"])
        lines.append("  %-22s %-10s %3d 次  %s" % (row["module"], kind, row["count"], "、".join(row["examples"][:2])))
    lines.append("")

    lines.append("四、PythonOutlining（编辑器补全定义）")
    lines.append("-" * 72)
    outlining = report["outlining"]
    if not outlining["items"]:
        lines.append("  （目录不存在或为空）")
    for item in outlining["items"][:60]:
        lines.append("  %10s  %s" % (helper._fmt_bytes(item["size"]), item["rel"]))
    if outlining["symbols"]:
        lines.append("")
        lines.append("  解析到的 def/class 名（前 60）：")
        for start in range(0, min(len(outlining["symbols"]), 60), 6):
            lines.append("    " + "  ".join("%-20s" % name for name in outlining["symbols"][start:start + 6]))
    for head in outlining["heads"]:
        lines.append("")
        lines.append("  --- %s ---" % head["rel"])
        for line in head["lines"][:20]:
            lines.append("    | " + line)
    lines.append("")

    lines.append("五、主程序与运行库（未按关键字过滤，全部列出）")
    lines.append("-" * 72)
    for key, label in (("exe", "根目录 exe"), ("dll", "根目录 dll"), ("system32", "System32")):
        items = report["program_files"].get(key) or []
        lines.append("  %s：%d 个" % (label, len(items)))
        for item in items:
            lines.append("    %10s  %s" % (helper._fmt_bytes(item["size"]), item["rel"]))
    lines.append("  site-packages 发行包：")
    for name in sp["distributions"][:80]:
        lines.append("    - " + name)
    if sp["pth"]:
        lines.append("  .pth（可能指向金字塔自有 API 目录）：")
        for item in sp["pth"]:
            lines.append("    - %s：%s" % (item["name"], " | ".join(item["lines"])))
    lines.append("")

    lines.append("六、数据布局与板块文件（成分股名单从哪来）")
    lines.append("-" * 72)
    lines.append("  Data 子目录：%s" % ("、".join(data["markets"]) or "（无）"))
    lines.append("  Data/SH|SZ 扩展名分布：%s" % (
        "、".join("%s=%d" % (key, value) for key, value in list(data["ext_histogram"].items())[:8]) or "（无）"
    ))
    if data["block_files"]:
        for item in data["block_files"]:
            lines.append("  %10s  %s" % (helper._fmt_bytes(item["size"]), item["rel"]))
    else:
        lines.append("  （没有命中 block/index/zs/板块/成分 的文件名）")
    for note in data["notes"]:
        lines.append("  · %s" % note)
    lines.append("")

    lines.append("七、下一步只需要做什么")
    lines.append("-" * 72)
    for index, step in enumerate(report["next_steps"], 1):
        lines.append("  %d. %s" % (index, step))
    lines.append("")
    exec_info = report["embedded_python_exec"]
    if exec_info.get("attempted"):
        lines.append("附：金字塔自带 python.exe 执行结果：%s" % ("成功" if exec_info["ok"] else exec_info["error"]))
        if exec_info["ok"]:
            lines.append("  版本 %s" % exec_info["version"])
            for path in exec_info["sys_path"]:
                lines.append("  sys.path: %s" % path)
        lines.append("")
    lines.append("提示：本报告只提供证据与候选名，不代表 API 已确认；不要据此直接写调用。")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser():
    parser = argparse.ArgumentParser(
        description="金字塔行情接入第二轮探测：API 模块 / 入口 / 成分股名单",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--root", default=DEFAULT_ROOT, help="金字塔安装目录")
    parser.add_argument("--out", default=DEFAULT_OUT, help="报告目录（不能位于 --root 内）")
    parser.add_argument("--exec-python", action="store_true", help="用金字塔自带 python.exe -B 打印版本与 sys.path（默认关闭）")
    parser.add_argument("--json-name", default=JSON_NAME)
    parser.add_argument("--text-name", default=TEXT_NAME)
    return parser


def main(argv=None):
    try:
        sys.stdout.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass
    args = build_parser().parse_args(argv)
    root_abs = os.path.abspath(os.path.expanduser(args.root))
    out_abs = os.path.abspath(os.path.expanduser(args.out))

    if helper._is_drive_root(root_abs):
        print("[拒绝] --root 不能是盘符根目录：%s" % root_abs, file=sys.stderr)
        return 2
    if helper._is_within(out_abs, root_abs):
        print("[拒绝] 报告目录不能位于被探测目录内：%s" % out_abs, file=sys.stderr)
        return 2

    report = build_report(root_abs, args, helper._now())
    json_path = Path(out_abs) / args.json_name
    text_path = Path(out_abs) / args.text_name
    try:
        helper._atomic_write(json_path, json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n", "utf-8")
        helper._atomic_write(text_path, render_text(report), "utf-8-sig")
    except OSError as exc:
        print("[错误] 报告写入失败：%s" % exc, file=sys.stderr)
        return 2

    print("探测完成：%s" % root_abs)
    print("  JSON: %s" % json_path)
    print("  TXT : %s" % text_path)
    print("  指纹: %s" % report["fingerprint"])
    print("  API 模块候选：%s" % ("、".join(report["verdict"]["api_module_candidates"]) or "（无）"))
    if not report["root"]["exists"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
