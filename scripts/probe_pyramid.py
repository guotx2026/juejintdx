#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""金字塔（信达证券券商版）行情接入**只读**探测，产出 JSON + TXT 两份报告。

用途：在**不猜 API** 的前提下，把「金字塔装在 `D:\\Weisoft Stock(x64)XD`」这句话变成
可核对的证据，供「市场温度」换代实时行情时做方案取舍。脚本只读，不 import 金字塔的
任何模块，不写被探测目录，不输出任何凭据。

用法::

    python scripts\\probe_pyramid.py
    python scripts\\probe_pyramid.py --root "D:\\Weisoft Stock(x64)XD" --out "D:\\juejintdx\\logs"

默认输出（固定文件名，重复执行覆盖，便于二次对照）::

    <out>\\pyramid_probe.json     机器可读，含指纹
    <out>\\pyramid_probe.txt      人类可读

探测项（与 ``docs/integration/pyramid-quote-probe.md`` §3 一一对应）：

1. 目录结构：默认两层，逐目录标注体积 / 文件数 / 子目录数；
2. 可疑文件：``.py`` / ``.pyw`` / ``.dll`` / ``.pyd`` 中文件名含
   weisoft / pyramid / wstock / pyd / api 的条目（``.pyd`` 全部列出，它是 Python 扩展）；
3. 内嵌 Python：``python*.dll``、``Lib``、``Lib\\site-packages``、``Scripts``、``DLLs``，
   并静态列出各自顶层可 import 的包名（只按文件名判定，**不 import**）；
4. 示例 / 文档：``demo`` / ``example`` / ``sample`` / ``doc`` / ``help`` 目录下的脚本，
   打印文件头 40 行（脱敏后），用于确认调用方式；
5. 行情相关配置：``*.ini`` / ``*.cfg`` / ``*.xml`` 中键名命中 quote / market / export /
   数据 / 行情 的条目，**只打印键名与开关状态，绝不打印值**；
6. 注册表痕迹（仅 Windows）：HKCR 里名字含 weisoft / pyramid / wstock 的 ProgID，
   以及卸载项里的产品名，用于判断有没有 COM 通道。

安全边界：

* 只读线程：不创建、不修改、不删除被探测目录里的任何东西，也不在其中写临时文件；
* 报告目录若落在被探测目录内，直接拒绝执行（退出码 2）；
* 拒绝把盘符根目录当作 ``--root``；
* 只读 ``.ini/.cfg/.xml/.py/.pyw/.txt/.md``，且配置项的值一律不落盘；
* 凭据类键名（account / password / token / key / license / 账号 / 密码 / 密钥 …）整条跳过，
  只在 JSON 里记一个「跳过条数」。

确定性：遍历时每层按名字排序，截断只按文件计数（不看耗时），时间戳与耗时不计入
``fingerprint``，所以同一台机器上重复执行，``fingerprint`` 应保持一致；金字塔自己改了
文件才会变。

退出码：0 正常；1 根目录不存在 / 不可读（仍会写出报告）；2 参数不合法或输出目录不安全。

只用标准库，Python 3.9+ 可跑（目标环境 3.12）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCHEMA = "juejintdx.pyramid_probe/1"

DEFAULT_ROOT = r"D:\Weisoft Stock(x64)XD"
DEFAULT_OUT = r"D:\juejintdx\logs"
DEFAULT_JSON_NAME = "pyramid_probe.json"
DEFAULT_TEXT_NAME = "pyramid_probe.txt"

# 可疑文件名关键字：核心词优先，用于排序与统计
KEYWORDS = ("weisoft", "pyramid", "wstock", "pyd", "api")
SUSPICIOUS_EXTS = (".py", ".pyw", ".dll", ".pyd")

DOC_DIR_NAMES = ("demo", "demos", "example", "examples", "sample", "samples", "doc", "docs", "help")
DOC_EXTS = (".py", ".pyw", ".txt", ".md")
CONFIG_EXTS = (".ini", ".cfg", ".xml")
CONFIG_KEYWORDS = ("quote", "market", "export", "数据", "行情")

# 整条跳过、连键名都不打印的凭据类词
SENSITIVE_WORDS = (
    "pass", "pwd", "secret", "token", "apikey", "api_key", "access_key", "private_key",
    "license", "account", "username", "user_name", "auth", "cookie", "session",
    "密码", "账号", "帐号", "密钥", "授权", "口令",
)

# 体积大且与本任务无关的目录，遍历时剪枝（不影响体积统计中的父目录）
PRUNE_DIRS = ("vipdoc", "$recycle.bin", "system volume information", "__pycache__", ".git", "node_modules")

# 限制：保证在真机上几分钟内跑完，且截断行为可复现
MAX_FILES = 300000
MAX_LIST = 200
MAX_DOC_FILES = 40
MAX_CONFIG_FILES = 200
MAX_CONFIG_BYTES = 1024 * 1024
MAX_HEAD_BYTES = 256 * 1024
HEAD_LINES = 40
MAX_LINE_CHARS = 160
MAX_TREE_CHILDREN = 80
MAX_CONFIG_KEYS_PER_FILE = 40
MAX_XML_ELEMENTS = 20000
MAX_REGISTRY_KEYS = 60000

ON_VALUES = {"1", "on", "true", "yes", "y", "enable", "enabled", "open", "是", "开启", "启用", "打开"}
OFF_VALUES = {"0", "off", "false", "no", "n", "disable", "disabled", "close", "closed", "否", "关闭", "禁用"}

_SENSITIVE_RE = re.compile(
    r"(?i)(pass(word|wd)?|pwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key"
    r"|license|auth|cookie|account|user(name)?|密码|账号|帐号|密钥|授权|口令)"
)
_INI_LINE_RE = re.compile(r"^\s*([^=:#;\[\]]{1,80}?)\s*[=:]\s*(.*)$")


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


def _tz():
    return timezone(timedelta(hours=8))


def _now() -> datetime:
    return datetime.now(_tz())


def _fmt_dt(value: datetime) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S %z")


def _rel(root: str, path: str) -> str:
    """相对路径统一用 ``/``，报告跨平台可读。"""
    try:
        text = os.path.relpath(path, root)
    except ValueError:
        text = path
    return text.replace("\\", "/")


def _norm(path: str) -> str:
    return os.path.normcase(os.path.realpath(os.path.abspath(path)))


def _is_within(child: str, parent: str) -> bool:
    child_n, parent_n = _norm(child), _norm(parent)
    return child_n == parent_n or child_n.startswith(parent_n.rstrip(os.sep) + os.sep)


def _is_drive_root(path: str) -> bool:
    drive, tail = os.path.splitdrive(os.path.abspath(path))
    return bool(drive) and tail.strip("\\/") == ""


def _fmt_bytes(size) -> str:
    try:
        number = float(size)
    except (TypeError, ValueError):
        return "—"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if number < 1024 or unit == "TB":
            return ("%d %s" % (number, unit)) if unit == "B" else ("%.1f %s" % (number, unit))
        number /= 1024.0
    return "—"


def _decode(blob: bytes) -> str:
    # 先看 BOM，再按 UTF-8 → GB18030（GBK 超集）→ latin-1 兜底，避免把 GBK 当成 UTF-16
    if blob.startswith(b"\xef\xbb\xbf"):
        return blob.decode("utf-8-sig", "replace")
    if blob.startswith((b"\xff\xfe", b"\xfe\xff")):
        return blob.decode("utf-16", "replace")
    for encoding in ("utf-8", "gb18030"):
        try:
            return blob.decode(encoding)
        except UnicodeDecodeError:
            continue
    return blob.decode("latin-1", "replace")


def _redact(line: str) -> str:
    """凭据行只保留键，值替换成占位符。"""
    text = line.rstrip()
    match = re.match(r"^(?P<left>[^=:]{0,80})(?P<sep>[=:])(?P<right>.*)$", text)
    if match and _SENSITIVE_RE.search(match.group("left")):
        return match.group("left") + match.group("sep") + " ***（已省略）"
    return text


def _read_head(path: str, lines: int = HEAD_LINES, max_bytes: int = MAX_HEAD_BYTES):
    """读文件头若干行；无法读取时返回 (lines, error)。"""
    try:
        with open(path, "rb") as handle:
            blob = handle.read(max_bytes)
    except OSError as exc:
        return [], exc.strerror or str(exc)
    text = _decode(blob)
    out = []
    for raw in text.splitlines()[:lines]:
        cleaned = _redact(raw).replace("\t", "    ")
        if len(cleaned) > MAX_LINE_CHARS:
            cleaned = cleaned[:MAX_LINE_CHARS] + " …"
        out.append(cleaned)
    return out, ""


def _atomic_write(path: Path, text: str, encoding: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(str(tmp), "w", encoding=encoding, newline="\n") as handle:
        handle.write(text)
    os.replace(str(tmp), str(path))


def _key_hit(text: str) -> bool:
    low = str(text or "").lower()
    return any(word in low for word in CONFIG_KEYWORDS)


def _is_sensitive_key(text: str) -> bool:
    low = str(text or "").lower()
    return any(word in low for word in SENSITIVE_WORDS)


def _state_of(value) -> str:
    """把配置值收敛成 on / off / unset / numeric / configured，永不回传原值。"""
    text = str(value if value is not None else "").strip().strip("\"'")
    if not text:
        return "unset"
    low = text.lower()
    if low in ON_VALUES:
        return "on"
    if low in OFF_VALUES:
        return "off"
    if re.fullmatch(r"-?\d+(?:\.\d+)?", text):
        return "numeric"
    return "configured"


# ---------------------------------------------------------------------------
# 目录遍历（一次走盘，同时产出体积、可疑项、文档、配置候选）
# ---------------------------------------------------------------------------


class _Walk:
    def __init__(self, root: str, tree_depth: int, max_files: int):
        self.root = root
        self.tree_depth = max(1, int(tree_depth))
        self.max_files = max(1000, int(max_files))
        self.dir_stats = {root: {"bytes": 0, "files": 0, "dirs": 0, "depth": 0}}
        self.hits = []
        self.docs = []
        self.configs = []
        self.errors = []
        self.files_seen = 0
        self.truncated = False
        self.python_dlls = []
        self.python_dirs = {"lib": [], "site_packages": [], "scripts": [], "dlls": []}
        self.python_exe = []

    # -- 体积累计：只落到被跟踪的祖先（深度 ≤ tree_depth） --------------------
    def _accumulate(self, current: str, size: int) -> None:
        path = current
        while True:
            stat = self.dir_stats.get(path)
            if stat is not None:
                stat["bytes"] += size
                stat["files"] += 1
            parent = os.path.dirname(path)
            if parent == path or len(parent) < len(self.root):
                break
            path = parent

    def run(self) -> None:
        visited = set()
        stack = [(self.root, 0)]
        while stack:
            current, depth = stack.pop()
            real = os.path.normcase(os.path.realpath(current))
            if real in visited:
                continue
            visited.add(real)
            try:
                entries = sorted(os.scandir(current), key=lambda item: item.name.lower())
            except OSError as exc:
                self.errors.append({"path": _rel(self.root, current), "error": exc.strerror or str(exc)})
                continue
            children = []
            for entry in entries:
                try:
                    is_dir = entry.is_dir(follow_symlinks=False)
                except OSError:
                    continue
                if is_dir:
                    if entry.name.lower() in PRUNE_DIRS:
                        continue
                    self._notice_dir(_rel(self.root, entry.path))
                    children.append(entry.path)
                    continue
                self.files_seen += 1
                if self.files_seen > self.max_files:
                    self.truncated = True
                    break
                try:
                    size = entry.stat(follow_symlinks=False).st_size
                except OSError:
                    size = 0
                self._accumulate(current, size)
                self._inspect_file(entry, depth, size)
            stat = self.dir_stats.get(current)
            if stat is not None:
                stat["dirs"] = len(children)
            if self.truncated:
                break
            for child in reversed(children):
                child_depth = depth + 1
                if child_depth <= self.tree_depth:
                    self.dir_stats.setdefault(child, {"bytes": 0, "files": 0, "dirs": 0, "depth": child_depth})
                stack.append((child, child_depth))

    # -- 单个目录：只记录内嵌 Python 的关键目录 --------------------------------
    def _notice_dir(self, rel: str) -> None:
        low = rel.lower()
        buckets = (
            ("site_packages", "lib/site-packages"),
            ("lib", "lib"),
            ("scripts", "scripts"),
            ("dlls", "dlls"),
        )
        for kind, suffix in buckets:
            if low == suffix or low.endswith("/" + suffix):
                if rel not in self.python_dirs[kind]:
                    self.python_dirs[kind].append(rel)

    # -- 单个文件的分类 ------------------------------------------------------
    def _inspect_file(self, entry, depth: int, size: int) -> None:
        name = entry.name
        low = name.lower()
        stem, ext = os.path.splitext(low)
        rel = _rel(self.root, entry.path)
        rel_low = rel.lower()

        if ext in SUSPICIOUS_EXTS:
            keywords = [word for word in KEYWORDS if word in low]
            if keywords:
                self.hits.append(
                    {
                        "rel": rel,
                        "ext": ext,
                        "size": size,
                        "keywords": keywords,
                        "reasons": (["ext:pyd（Python 扩展）"] if ext == ".pyd" else [])
                        + (["keyword:" + word for word in keywords if not (ext == ".pyd" and word == "pyd")]),
                    }
                )

        if ext == ".dll" and low.startswith("python") and depth <= 2:
            self.python_dlls.append({"rel": rel, "size": size})
        if ext == ".exe" and stem in ("python", "pythonw") and depth <= 2:
            self.python_exe.append({"rel": rel, "size": size})

        parts = rel_low.split("/")[:-1]
        in_doc_dir = any(part in DOC_DIR_NAMES for part in parts[:4])
        if in_doc_dir and ext in DOC_EXTS and len(self.docs) < MAX_DOC_FILES:
            lines, error = _read_head(entry.path)
            self.docs.append(
                {
                    "rel": rel,
                    "dir": "/".join(parts),
                    "size": size,
                    "kind": "script" if ext in (".py", ".pyw") else "doc",
                    "lines": lines,
                    "error": error,
                }
            )

        if ext in CONFIG_EXTS and size <= MAX_CONFIG_BYTES and len(self.configs) < MAX_CONFIG_FILES:
            item = self._scan_config(entry.path, rel, ext)
            if item and item["keys"]:
                self.configs.append(item)

    # -- 配置文件：只留键名与开关 -------------------------------------------
    def _scan_config(self, path: str, rel: str, ext: str):
        try:
            with open(path, "rb") as handle:
                blob = handle.read(MAX_CONFIG_BYTES + 1)
        except OSError as exc:
            return {"rel": rel, "format": ext.lstrip("."), "keys": [], "error": exc.strerror or str(exc)}
        text = _decode(blob)
        keys = []
        skipped = 0

        def add(key: str, value, _keys=keys):
            nonlocal skipped
            if not key or not _key_hit(key):
                return
            if _is_sensitive_key(key):
                skipped += 1
                return
            entry_key = str(key).strip()[:120]
            for item in _keys:
                if item["key"] == entry_key:
                    return
            if len(_keys) < MAX_CONFIG_KEYS_PER_FILE:
                _keys.append({"key": entry_key, "state": _state_of(value)})

        error = ""
        if ext == ".xml":
            try:
                try:
                    # 传 bytes：带 encoding 声明的 XML 直接交给 ET，避免 GBK/UTF-8 误判
                    tree = ET.fromstring(blob)
                except (ET.ParseError, ValueError):
                    tree = ET.fromstring(re.sub(r"^\s*<\?xml[^>]*\?>", "", text))
                parents = {child: parent for parent in tree.iter() for child in parent}
                for index, element in enumerate(tree.iter()):
                    if index > MAX_XML_ELEMENTS:
                        error = "XML 元素超过 %d 个，后面的已跳过" % MAX_XML_ELEMENTS
                        break
                    tag = element.tag if isinstance(element.tag, str) else ""
                    chain = [tag]
                    cursor = parents.get(element)
                    while cursor is not None:
                        chain.append(cursor.tag if isinstance(cursor.tag, str) else "")
                        cursor = parents.get(cursor)
                    path_key = "/".join(reversed([item for item in chain if item]))
                    key_attr = element.attrib.get("key") or element.attrib.get("name")
                    if key_attr:
                        add(str(key_attr), element.attrib.get("value", element.text or ""))
                    if _key_hit(tag):
                        add(path_key, element.text or "")
                    for attr, value in element.attrib.items():
                        if _key_hit(attr):
                            add(path_key + "@" + attr, value)
            except (ET.ParseError, ValueError, OSError) as exc:
                error = "XML 解析失败：%s" % exc
        else:
            section = ""
            for raw in text.splitlines():
                line = raw.strip()
                if not line or line[0] in "#;":
                    continue
                if line.startswith("[") and line.endswith("]"):
                    section = line[1:-1].strip()
                    continue
                match = _INI_LINE_RE.match(line)
                if not match:
                    continue
                key = match.group(1).strip()
                if section:
                    key = "%s.%s" % (section, key)
                add(key, match.group(2).strip())

        return {"rel": rel, "format": ext.lstrip("."), "keys": keys, "error": error, "skipped_sensitive": skipped}

    # -- 输出视图 ------------------------------------------------------------
    def tree(self) -> list:
        by_parent = {}
        for path, stat in self.dir_stats.items():
            if path == self.root:
                continue
            by_parent.setdefault(os.path.dirname(path), []).append(path)

        def build(path: str, depth: int) -> dict:
            stat = self.dir_stats.get(path) or {"bytes": 0, "files": 0, "dirs": 0, "depth": depth}
            node = {
                "name": os.path.basename(path) or path,
                "rel": _rel(self.root, path),
                "depth": depth,
                "bytes": stat["bytes"],
                "files": stat["files"],
                "dirs": stat["dirs"],
                "children": [],
            }
            if depth < self.tree_depth:
                kids = sorted(by_parent.get(path) or [], key=lambda item: (-self.dir_stats[item]["bytes"], item.lower()))
                node["children"] = [build(kid, depth + 1) for kid in kids[:MAX_TREE_CHILDREN]]
                node["children_omitted"] = max(0, len(kids) - MAX_TREE_CHILDREN)
            return node

        root_stat = self.dir_stats.get(self.root) or {"bytes": 0, "files": 0, "dirs": 0}
        kids = sorted(by_parent.get(self.root) or [], key=lambda item: (-self.dir_stats[item]["bytes"], item.lower()))
        root_node = {
            "name": os.path.basename(self.root) or self.root,
            "rel": ".",
            "depth": 0,
            "bytes": root_stat["bytes"],
            "files": root_stat["files"],
            "dirs": root_stat["dirs"],
            "children": [build(kid, 1) for kid in kids[:MAX_TREE_CHILDREN]],
            "children_omitted": max(0, len(kids) - MAX_TREE_CHILDREN),
        }
        return [root_node]

    def suspicious(self, max_list: int) -> dict:
        def priority(item):
            return (min(KEYWORDS.index(word) for word in item["keywords"]), item["rel"].lower())

        ordered = sorted(self.hits, key=priority)
        by_keyword = {}
        by_ext = {}
        for item in self.hits:
            for word in item["keywords"]:
                by_keyword[word] = by_keyword.get(word, 0) + 1
            by_ext[item["ext"]] = by_ext.get(item["ext"], 0) + 1
        return {
            "total": len(self.hits),
            "shown": min(len(ordered), max_list),
            "truncated": len(ordered) > max_list,
            "by_keyword": dict(sorted(by_keyword.items())),
            "by_ext": dict(sorted(by_ext.items())),
            "items": ordered[:max_list],
        }


def _safe_isdir(entry) -> bool:
    try:
        return entry.is_dir(follow_symlinks=False)
    except OSError:
        return False


# ---------------------------------------------------------------------------
# 内嵌 Python / 模块清单
# ---------------------------------------------------------------------------


def _list_top_level(directory: str, limit: int):
    """静态列出目录下可 import 的顶层名，**不 import**、不执行任何代码。"""
    names = set()
    try:
        entries = sorted(os.scandir(directory), key=lambda item: item.name.lower())
    except OSError as exc:
        return [], False, exc.strerror or str(exc)
    for entry in entries:
        low = entry.name.lower()
        if low == "__pycache__" or low.endswith((".dist-info", ".egg-info", ".egg-link")):
            continue
        if _safe_isdir(entry):
            if os.path.isfile(os.path.join(entry.path, "__init__.py")):
                names.add(entry.name)
            continue
        stem, ext = os.path.splitext(entry.name)
        if ext.lower() in (".py", ".pyd", ".so"):
            stem = stem.split(".")[0]
            if stem and stem != "__init__":
                names.add(stem)
    ordered = sorted(names, key=str.lower)
    return ordered[:limit], len(ordered) > limit, ""


def _probe_python(walk: _Walk, max_list: int) -> dict:
    def closest(rel_list):
        return sorted(set(rel_list), key=lambda item: (item.count("/"), item.lower()))

    site_packages = closest(walk.python_dirs["site_packages"])
    libs = closest(walk.python_dirs["lib"])
    scripts = closest(walk.python_dirs["scripts"])
    dlls_dir = closest(walk.python_dirs["dlls"])

    def resolve(rel_list):
        if not rel_list:
            return None
        return os.path.join(walk.root, rel_list[0].replace("/", os.sep))

    dirs = {"lib": resolve(libs), "site_packages": resolve(site_packages), "scripts": resolve(scripts), "dlls": resolve(dlls_dir)}
    top = {}
    for kind, path in dirs.items():
        if path and os.path.isdir(path):
            names, truncated, error = _list_top_level(path, max_list)
            top[kind] = {"dir": _rel(walk.root, path), "modules": names, "truncated": truncated, "error": error}
        else:
            top[kind] = {"dir": None, "modules": [], "truncated": False, "error": ""}

    sqlite_pyd = [
        item["rel"]
        for item in walk.hits
        if item["ext"] == ".pyd" and "sqlite" in item["rel"].lower()
    ]
    sqlite_pkg = os.path.isfile(os.path.join(dirs["lib"] or "", "sqlite3", "__init__.py"))

    modules = set()
    for value in top.values():
        modules.update(value["modules"])
    probes = {}
    for name in ("sqlite3", "ctypes", "json", "numpy", "pandas", "win32com", "comtypes"):
        probes[name] = {
            "host": _find_spec(name),
            "embedded": bool({name, "_" + name} & modules),
        }

    return {
        "embedded": bool(walk.python_dlls or site_packages or walk.python_exe),
        "dlls": sorted(walk.python_dlls, key=lambda item: item["rel"].lower()),
        "exe": sorted(walk.python_exe, key=lambda item: item["rel"].lower()),
        "dirs": {kind: (path and _rel(walk.root, path)) for kind, path in dirs.items()},
        "top_level": top,
        "sqlite3": {"pyd": sorted(set(sqlite_pyd)), "package": sqlite_pkg},
        "import_probe": probes,
        "host": {
            "version": sys.version.split()[0],
            "executable": sys.executable,
            "prefix": sys.prefix,
            "platform": sys.platform,
        },
    }


def _find_spec(name: str) -> str:
    """仅用 find_spec 判断是否存在，不 import 目标模块。"""
    try:
        from importlib.util import find_spec

        return "present" if find_spec(name) is not None else "absent"
    except (ImportError, ValueError, ModuleNotFoundError):
        return "unknown"


# ---------------------------------------------------------------------------
# 注册表痕迹（仅 Windows，只读）
# ---------------------------------------------------------------------------


def _registry_facts() -> dict:
    out = {
        "available": False,
        "com_progids": [],
        "products": [],
        "errors": [],
        "note": "",
    }
    try:
        import winreg  # noqa: PLC0415 - 仅 Windows 存在
    except ImportError:
        out["note"] = "非 Windows 或缺少 winreg，跳过注册表探测"
        return out
    out["available"] = True

    try:
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, "") as key:
            total = winreg.QueryInfoKey(key)[0]
            found = []
            for index in range(min(total, MAX_REGISTRY_KEYS)):
                try:
                    name = winreg.EnumKey(key, index)
                except OSError:
                    break
                low = name.lower()
                if any(word in low for word in ("weisoft", "pyramid", "wstock")):
                    found.append(name)
            out["com_progids"] = sorted(found, key=str.lower)[:50]
    except OSError as exc:
        out["errors"].append("HKCR 枚举失败：%s" % exc)

    for hive_path in (
        r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
        r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall",
    ):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, hive_path) as key:
                total = winreg.QueryInfoKey(key)[0]
                for index in range(min(total, 2000)):
                    try:
                        sub_name = winreg.EnumKey(key, index)
                        with winreg.OpenKey(key, sub_name) as sub:
                            display = ""
                            try:
                                display, _ = winreg.QueryValueEx(sub, "DisplayName")
                            except OSError:
                                continue
                            low = str(display).lower()
                            if any(word in low for word in ("金字塔", "weisoft", "wstock", "pyramid", "信达")):
                                out["products"].append(str(display)[:80])
                    except OSError:
                        continue
        except OSError:
            continue
    out["products"] = sorted(set(out["products"]), key=str.lower)
    return out


# ---------------------------------------------------------------------------
# 结论 / 待确认
# ---------------------------------------------------------------------------


def _verdict(report: dict) -> dict:
    python = report.get("python") or {}
    registry = report.get("registry") or {}
    config_scan = report.get("config_scan") or {}
    docs = report.get("demo_docs") or []
    on_keys = sum(
        1 for item in config_scan.get("files") or [] for key in item.get("keys") or [] if key["state"] == "on"
    )
    return {
        "sidecar_python": "possible" if python.get("embedded") else "unknown",
        "sqlite_channel": "possible" if (python.get("sqlite3", {}).get("pyd") or python.get("sqlite3", {}).get("package")) else "unknown",
        "com_channel": "traces_found" if (registry.get("com_progids") or registry.get("products")) else "unknown",
        "file_export_channel": "traces_found" if on_keys else "unknown",
        "demo_scripts": len([item for item in docs if item.get("kind") == "script"]),
        "config_on_keys": on_keys,
    }


def _findings(report: dict) -> list:
    root = report["root"]
    walk = report["walk"]
    python = report["python"]
    verdict = report["verdict"]
    out = []

    if not root["exists"]:
        out.append({"level": "error", "id": "root_missing", "text": "根目录不存在：%s（用 --root 指到实际安装目录）" % root["path"]})
        return out
    if not root["readable"]:
        out.append({"level": "error", "id": "root_unreadable", "text": "根目录不可读（权限不足或盘未挂载）：%s" % root["path"]})
        return out
    if walk.get("truncated"):
        out.append({"level": "warn", "id": "walk_truncated", "text": "文件数超过上限 %d，遍历被截断，结论可能不完整" % walk["max_files"]})

    if python["embedded"]:
        detail = []
        if python["dlls"]:
            detail.append("python dll：%s" % "、".join(item["rel"] for item in python["dlls"][:3]))
        if python["dirs"].get("site_packages"):
            detail.append("site-packages：%s" % python["dirs"]["site_packages"])
        out.append({"level": "info", "id": "embedded_python", "text": "发现内嵌 Python（%s）→ 方案A「金字塔侧脚本外发」具备前置条件" % "；".join(detail)})
    else:
        out.append({"level": "warn", "id": "no_embedded_python", "text": "未发现 python*.dll / Lib\\site-packages / python.exe → 方案A 需要机器上另装 Python，或用方案B/C"})

    if python["sqlite3"]["pyd"] or python["sqlite3"]["package"]:
        out.append({"level": "info", "id": "sqlite_available", "text": "内嵌 Python 带 sqlite3（%s）→ SQLite 作为发布通道可行" % ("、".join(python["sqlite3"]["pyd"][:2]) or "Lib\\sqlite3")})

    if verdict["com_channel"] == "traces_found":
        names = (report["registry"].get("com_progids") or [])[:5] + (report["registry"].get("products") or [])[:5]
        out.append({"level": "info", "id": "com_traces", "text": "注册表里有金字塔相关痕迹（%s），需要人工确认是否对外开放 COM/加载项接口" % "、".join(names)})

    scripts = [item for item in report["demo_docs"] if item.get("kind") == "script"]
    if scripts:
        out.append({"level": "info", "id": "demo_scripts", "text": "发现 %d 个示例脚本：%s（调用方式以这些为准，不要按猜测写）" % (len(scripts), "、".join(item["rel"] for item in scripts[:3]))})
    elif report["root"]["exists"]:
        out.append({"level": "warn", "id": "no_demo", "text": "demo/example/doc/help 目录下没有脚本，调用方式仍需官方文档或人工确认"})

    files = report["config_scan"]["files"]
    on_keys = verdict["config_on_keys"]
    if files:
        out.append({"level": "info", "id": "config_found", "text": "命中 %d 个配置文件、%d 个行情相关键，其中 %d 个为开启状态（值一律未输出）" % (len(files), sum(len(item["keys"]) for item in files), on_keys)})
    elif report["root"]["exists"]:
        out.append({"level": "info", "id": "no_config_hit", "text": "没有命中 quote/market/export/数据/行情 的配置键 → 内置行情导出功能是否存在，需要人工确认"})

    suspicious = report["suspicious"]
    if not suspicious["total"]:
        out.append({"level": "warn", "id": "no_suspicious", "text": "没有 .py/.pyw/.dll/.pyd 文件名命中 weisoft/pyramid/wstock/pyd/api → 该目录可能不是完整安装目录"})
    return out


def _open_questions(report: dict) -> list:
    python = report["python"]
    verdict = report["verdict"]
    questions = [
        {
            "id": "Q1",
            "text": "金字塔券商版是否提供官方 Python/COM 行情接口？接口名、函数签名、返回值字段以哪份文档为准？",
            "why": "脚本只能看到文件名与注册表痕迹，不能确认可调用的符号；不猜 API。",
        },
        {
            "id": "Q2",
            "text": "实时行情推送的频率与字段：最新价、昨收、涨跌幅、成交量是否有？一次能推多少只？",
            "why": "决定「市场温度」能不能按 3~5 秒刷新，以及成分股涨跌家数是否要按快照批量拉。",
        },
        {
            "id": "Q3",
            "text": "在金字塔里挂自定义 Python 策略/脚本，是否会占用策略槽位、与现有策略抢资源或互相阻塞？",
            "why": "侧车发布器如果必须寄生在金字塔策略进程里，就要先确认不会影响用户自己的策略运行。",
        },
    ]
    if python["embedded"] and not python["top_level"]["site_packages"]["modules"]:
        questions.append(
            {
                "id": "Q4",
                "text": "内嵌 Python 的 site-packages 为空，金字塔侧脚本只能用标准库；能否安装第三方库？",
                "why": "侧车发布器若需要 pandas / numpy 做批量计算，要先确认依赖边界。",
            }
        )
    if verdict["file_export_channel"] == "unknown":
        questions.append(
            {
                "id": "Q5",
                "text": "金字塔自带的行情导出（导出到 txt/csv/自定义格式）是否可用？导出目录、刷新间隔、字段顺序是什么？",
                "why": "配置里没找到开启痕迹，若该功能存在，方案C 的改造成本最低。",
            }
        )
    if verdict["com_channel"] == "unknown":
        questions.append(
            {
                "id": "Q6",
                "text": "金字塔是否有对外 COM/加载项（Add-in）机制？注册表里没看到 ProgID 是否意味着不开放？",
                "why": "方案B 完全依赖这一条，看不到痕迹不等于没有，需要人工确认。",
            }
        )
    questions.append(
        {
            "id": "Q7",
            "text": "6 个指数（000016/000300/000688/000905/399006/399330）的成分股名单，金字塔里从哪个板块/文件取？",
            "why": "现有实现卡在 block_zs.dat 解析不出板块，成分股名单是涨跌家数的前置条件。",
        }
    )
    return questions


# ---------------------------------------------------------------------------
# 组装报告
# ---------------------------------------------------------------------------


def build_report(
    root: str,
    *,
    tree_depth: int = 2,
    max_files: int = MAX_FILES,
    max_list: int = MAX_LIST,
    clock: datetime | None = None,
) -> dict:
    started = time.monotonic()
    clock = clock or _now()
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
        "generated_at": _fmt_dt(clock),
        "root": {"input": str(root), "path": root_abs, "exists": exists, "readable": readable},
        "walk": {"bytes": 0, "files": 0, "dirs": 0, "files_seen": 0, "max_files": int(max_files), "truncated": False, "errors": []},
        "tree": [],
        "suspicious": {"total": 0, "shown": 0, "truncated": False, "by_keyword": {}, "by_ext": {}, "items": []},
        "python": {
            "embedded": False,
            "dlls": [],
            "exe": [],
            "dirs": {},
            "top_level": {},
            "sqlite3": {"pyd": [], "package": False},
            "import_probe": {},
            "host": {"version": sys.version.split()[0], "executable": sys.executable, "prefix": sys.prefix, "platform": sys.platform},
        },
        "registry": {"available": False, "com_progids": [], "products": [], "errors": [], "note": "未探测"},
        "demo_docs": [],
        "config_scan": {"files": [], "scanned": 0, "skipped_sensitive_keys": 0},
        "verdict": {},
        "findings": [],
        "open_questions": [],
        "limits": {
            "tree_depth": int(tree_depth),
            "max_files": int(max_files),
            "max_list": int(max_list),
            "max_doc_files": MAX_DOC_FILES,
            "max_config_files": MAX_CONFIG_FILES,
            "head_lines": HEAD_LINES,
        },
        "fingerprint": "",
        "duration_ms": 0,
    }

    if exists and readable:
        walk = _Walk(root_abs, tree_depth, max_files)
        walk.run()
        report["walk"] = {
            "bytes": walk.dir_stats.get(root_abs, {}).get("bytes", 0),
            "files": walk.dir_stats.get(root_abs, {}).get("files", 0),
            "dirs": walk.dir_stats.get(root_abs, {}).get("dirs", 0),
            "files_seen": walk.files_seen,
            "max_files": int(max_files),
            "truncated": walk.truncated,
            "errors": walk.errors[:20],
        }
        report["tree"] = walk.tree()
        report["suspicious"] = walk.suspicious(max_list)
        report["python"] = _probe_python(walk, max_list)
        report["demo_docs"] = walk.docs
        report["config_scan"] = {
            "files": walk.configs,
            "scanned": len(walk.configs),
            "skipped_sensitive_keys": sum(item.get("skipped_sensitive", 0) for item in walk.configs),
        }
        report["registry"] = _registry_facts()

    report["verdict"] = _verdict(report)
    report["findings"] = _findings(report)
    report["open_questions"] = _open_questions(report)
    report["duration_ms"] = int((time.monotonic() - started) * 1000)
    report["fingerprint"] = _fingerprint(report)
    return report


def _fingerprint(report: dict) -> str:
    """对报告做内容指纹：剔除时间戳与耗时，同机重复执行应一致。"""
    volatile = {"generated_at", "duration_ms", "fingerprint"}
    payload = {key: value for key, value in report.items() if key not in volatile}
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return "sha256:" + hashlib.sha256(blob).hexdigest()


# ---------------------------------------------------------------------------
# 渲染 TXT
# ---------------------------------------------------------------------------


def _render_tree(nodes: list, lines: list) -> None:
    def walk(node: dict, prefix: str) -> None:
        lines.append(
            "%s%s/  %s · %d 文件 · %d 子目录"
            % (prefix, node["name"], _fmt_bytes(node["bytes"]), node["files"], node["dirs"])
        )
        children = node.get("children") or []
        for child in children:
            walk(child, prefix + "  ")
        omitted = node.get("children_omitted") or 0
        if omitted:
            lines.append("%s… 其余 %d 个子目录省略（见 JSON）" % (prefix + "  ", omitted))

    for node in nodes:
        walk(node, "")


def render_text(report: dict) -> str:
    root = report["root"]
    walk = report["walk"]
    python = report["python"]
    verdict = report["verdict"]
    registry = report["registry"]
    lines = []

    lines.append("金字塔（信达证券券商版）行情接入 · 只读探测报告")
    lines.append("=" * 72)
    lines.append("schema：%s" % report["schema"])
    lines.append("生成时间：%s" % report["generated_at"])
    lines.append("根目录：%s" % root["path"])
    lines.append("存在 / 可读：%s / %s" % ("是" if root["exists"] else "否", "是" if root["readable"] else "否"))
    lines.append("总体积：%s（%d 个文件 / %d 个一级目录）" % (_fmt_bytes(walk["bytes"]), walk["files"], walk["dirs"]))
    lines.append("内容指纹：%s" % report["fingerprint"])
    lines.append("说明：指纹不含时间戳，同一台机器重复执行应一致；本脚本只读，不写被探测目录。")
    lines.append("")

    lines.append("一、自动判定结论（只写脚本能证明的，其余进第七节）")
    lines.append("-" * 72)
    labels = {
        "sidecar_python": "方案A 金字塔侧 Python 外发",
        "sqlite_channel": "方案A 的 SQLite 发布通道",
        "com_channel": "方案B COM / 加载项通道",
        "file_export_channel": "方案C 内置行情导出",
    }
    state_text = {"possible": "具备前置条件", "traces_found": "发现痕迹，需人工确认", "unknown": "无证据 / 待确认"}
    for key, label in labels.items():
        lines.append("  - %s：%s" % (label, state_text.get(verdict.get(key), "待确认")))
    lines.append("  - 发现的示例脚本：%d 个" % verdict.get("demo_scripts", 0))
    lines.append("  - 行情相关配置键（开启）：%d 个" % verdict.get("config_on_keys", 0))
    lines.append("")
    for item in report["findings"]:
        mark = {"info": "[信息]", "warn": "[注意]", "error": "[错误]"}.get(item["level"], "[信息]")
        lines.append("%s %s" % (mark, item["text"]))
    lines.append("")

    lines.append("二、目录结构（%d 层，按体积排序）" % report["limits"]["tree_depth"])
    lines.append("-" * 72)
    if report["tree"]:
        _render_tree(report["tree"], lines)
    else:
        lines.append("  （无：目录不存在或不可读）")
    lines.append("")

    lines.append("三、可疑文件（.py/.pyw/.dll/.pyd 文件名命中 weisoft/pyramid/wstock/pyd/api）")
    lines.append("-" * 72)
    suspicious = report["suspicious"]
    lines.append("  命中 %d 个，列出 %d 个%s" % (suspicious["total"], suspicious["shown"], "（已截断）" if suspicious["truncated"] else ""))
    if suspicious["by_keyword"]:
        lines.append("  按关键字：%s" % "、".join("%s=%d" % (k, v) for k, v in suspicious["by_keyword"].items()))
    if suspicious["by_ext"]:
        lines.append("  按扩展名：%s" % "、".join("%s=%d" % (k, v) for k, v in suspicious["by_ext"].items()))
    for item in suspicious["items"]:
        lines.append("  %-10s %10s  %s" % (item["ext"], _fmt_bytes(item["size"]), item["rel"]))
    lines.append("")

    lines.append("四、内嵌 Python")
    lines.append("-" * 72)
    lines.append("  - 是否内嵌：%s" % ("是" if python["embedded"] else "否"))
    lines.append("  - 运行本脚本的：Python %s（%s）" % (python["host"]["version"], python["host"]["executable"]))
    for item in python["dlls"]:
        lines.append("  - python dll：%s（%s）" % (item["rel"], _fmt_bytes(item["size"])))
    for item in python["exe"]:
        lines.append("  - python exe：%s（%s）" % (item["rel"], _fmt_bytes(item["size"])))
    for kind, label in (("lib", "Lib"), ("site_packages", "Lib\\site-packages"), ("scripts", "Scripts"), ("dlls", "DLLs")):
        value = python["dirs"].get(kind)
        lines.append("  - %s：%s" % (label, value or "未找到"))
    lines.append("  - sqlite3：%s" % (
        "、".join(python["sqlite3"]["pyd"]) or ("Lib\\sqlite3" if python["sqlite3"]["package"] else "未找到")
    ))
    for kind, label in (("site_packages", "site-packages"), ("lib", "Lib"), ("dlls", "DLLs"), ("scripts", "Scripts")):
        block = (python["top_level"] or {}).get(kind) or {}
        modules = block.get("modules") or []
        if not modules:
            continue
        lines.append("  顶层可 import（%s，%d 个%s）：" % (label, len(modules), "，已截断" if block.get("truncated") else ""))
        for start in range(0, len(modules), 6):
            lines.append("    " + "  ".join("%-14s" % name for name in modules[start:start + 6]))
    lines.append("")

    lines.append("五、示例 / 文档脚本（文件头 %d 行，凭据已脱敏）" % HEAD_LINES)
    lines.append("-" * 72)
    if not report["demo_docs"]:
        lines.append("  （未找到 demo / example / sample / doc / help 目录下的脚本或说明）")
    for item in report["demo_docs"]:
        lines.append("  [%s] %s（%s）" % (item["kind"], item["rel"], _fmt_bytes(item["size"])))
        if item["error"]:
            lines.append("    ! 读取失败：%s" % item["error"])
            continue
        for line in item["lines"] or ["    （空文件）"]:
            lines.append("    | " + line)
        lines.append("")

    lines.append("六、行情相关配置（只列键名与开关，值不落盘）")
    lines.append("-" * 72)
    files = report["config_scan"]["files"]
    if not files:
        lines.append("  （没有命中 quote / market / export / 数据 / 行情的键）")
    for item in files:
        lines.append("  %s" % item["rel"])
        if item["error"]:
            lines.append("    ! %s" % item["error"])
        for key in item["keys"]:
            lines.append("    - %s = %s" % (key["key"], key["state"]))
    skipped = report["config_scan"].get("skipped_sensitive_keys") or 0
    if skipped:
        lines.append("  （另有 %d 个凭据类键被整条跳过，未写入报告）" % skipped)
    lines.append("")

    lines.append("七、待确认（脚本无法证明，需要人工/官方文档确认）")
    lines.append("-" * 72)
    for item in report["open_questions"]:
        lines.append("  %s %s" % (item["id"], item["text"]))
        lines.append("     为什么：%s" % item["why"])
    lines.append("")

    lines.append("八、运行信息")
    lines.append("-" * 72)
    lines.append("  - 注册表探测：%s%s" % (
        "已执行" if registry.get("available") else "跳过",
        ("（%s）" % registry.get("note")) if registry.get("note") else "",
    ))
    if registry.get("com_progids"):
        lines.append("  - HKCR ProgID：%s" % "、".join(registry["com_progids"]))
    if registry.get("products"):
        lines.append("  - 已安装产品：%s" % "、".join(registry["products"]))
    for error in registry.get("errors") or []:
        lines.append("  - 注册表错误：%s" % error)
    lines.append("  - 遍历文件数：%d / 上限 %d%s" % (
        walk["files_seen"], walk["max_files"], "（已截断）" if walk["truncated"] else "",
    ))
    for error in walk.get("errors") or []:
        lines.append("  - 读取失败：%s（%s）" % (error["path"], error["error"]))
    lines.append("  - 耗时：%d ms" % report["duration_ms"])
    lines.append("")
    lines.append("提示：本报告只用于确定接入方案，不代表接口已经可用；不要把 JSON/TXT 里的路径当成 API。")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="金字塔（信达证券券商版）行情接入只读探测：产出 JSON + TXT 报告",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--root", default=DEFAULT_ROOT, help="金字塔安装目录")
    parser.add_argument("--out", default=DEFAULT_OUT, help="报告输出目录（不能位于 --root 内）")
    parser.add_argument("--depth", type=int, default=2, help="目录结构展示层数（至少 2）")
    parser.add_argument("--max-files", type=int, default=MAX_FILES, help="遍历文件数上限，超过即截断")
    parser.add_argument("--max-list", type=int, default=MAX_LIST, help="列表类字段的最大条数")
    parser.add_argument("--json-name", default=DEFAULT_JSON_NAME, help="JSON 文件名")
    parser.add_argument("--text-name", default=DEFAULT_TEXT_NAME, help="TXT 文件名")
    return parser


def main(argv=None) -> int:
    try:
        sys.stdout.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass

    args = build_parser().parse_args(argv)
    root_abs = os.path.abspath(os.path.expanduser(args.root))
    out_abs = os.path.abspath(os.path.expanduser(args.out))

    if _is_drive_root(root_abs):
        print("[拒绝] --root 不能是盘符根目录：%s" % root_abs, file=sys.stderr)
        return 2
    if _is_within(out_abs, root_abs):
        print("[拒绝] 报告目录不能位于被探测目录内：%s" % out_abs, file=sys.stderr)
        print("       请改用 --out，例如 --out \"D:\\juejintdx\\logs\"", file=sys.stderr)
        return 2

    report = build_report(
        root_abs,
        tree_depth=max(2, args.depth),
        max_files=max(1000, args.max_files),
        max_list=max(20, args.max_list),
    )

    json_path = Path(out_abs) / args.json_name
    text_path = Path(out_abs) / args.text_name
    try:
        _atomic_write(json_path, json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n", "utf-8")
        _atomic_write(text_path, render_text(report), "utf-8-sig")
    except OSError as exc:
        print("[错误] 报告写入失败：%s" % exc, file=sys.stderr)
        return 2

    print("探测完成：%s" % root_abs)
    print("  JSON: %s" % json_path)
    print("  TXT : %s" % text_path)
    print("  指纹: %s" % report["fingerprint"])
    for item in report["findings"]:
        if item["level"] in ("warn", "error"):
            print("  [%s] %s" % ("错误" if item["level"] == "error" else "注意", item["text"]))
    if not report["root"]["exists"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
