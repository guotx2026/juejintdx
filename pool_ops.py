# -*- coding: utf-8 -*-
"""池配置请求协议：CLI 只写 meta，策略是唯一执行者。

为什么不让脚本直接改 ``pools`` 表 / 终端标的池：

* 策略进程内存里有 ``pool_cfgs / pool_symbols / symbol_pool / holdings``，
  直接改表只是“下一轮重新加载”，容易与盘前 `.blk` 覆盖、手动加池、持仓
  接管互相踩踏；
* 终端标的池（universe）只能由策略进程通过 gm SDK 写入，脚本没有行情连接。

因此脚本/CLI 统一往 ``meta.pool_request`` 写一条请求，策略在
``ui_refresh``（约 3 秒）或下次启动时读取、校验、执行，并把结果写回
``meta.pool_request_result``。请求用 ``ts`` 单调去重，重复投递不会重复执行。

请求结构::

    {
      "ts": 1766020000.123,
      "action": "add" | "remove" | "update",
      "pool": "池A",
      "new_name": "池B",              # 仅 update 重命名
      "params": {"max_symbols": 3, "buy_amount": 10000.0,
                 "take_profit": 0.08, "stop_loss": 0.04,
                 "blk_file": "A.blk"},
      "symbols": ["SHSE.600000"],
      "allow_create": false,          # 仅 update：池不存在时按默认参数新建
      "source": "pool_cli"
    }

结果结构::

    {"ts": ..., "status": "ok" | "error", "action": ..., "pool": ...,
     "message": "...", "at": "YYYY-MM-DD HH:MM:SS"}
"""

import re

from tdx_blocks import parse_tdx_code

REQUEST_KEY = "pool_request"
RESULT_KEY = "pool_request_result"

ACTIONS = ("add", "remove", "update")

PARAM_KEYS = (
    "max_symbols",
    "buy_amount",
    "take_profit",
    "stop_loss",
    "trail_trigger",
    "trail_drawdown",
    "blk_file",
)

RATIO_KEYS = ("take_profit", "stop_loss", "trail_trigger", "trail_drawdown")

DEFAULT_PARAMS = {
    "max_symbols": 3,
    "buy_amount": 10000.0,
    "take_profit": 0.08,
    "stop_loss": 0.04,
    "trail_trigger": 0.0,
    "trail_drawdown": 0.0,
    "blk_file": "",
}

_BAD_POOL_NAME = re.compile(r'[\\/:*?"<>|]')
_CODE_FULL = re.compile(r"^(SHSE|SZSE)\.\d{6}$")


class PoolRequestError(ValueError):
    """请求不合法；调用方应提示用户修正后重新提交。"""


def clean_pool_name(value):
    """池名校验：不能为空、不能带路径字符（池名会用于默认 .blk 文件名）。"""
    name = str(value or "").strip()
    if not name:
        raise PoolRequestError("池名不能为空")
    if len(name) > 64:
        raise PoolRequestError("池名过长（最多 64 字符）: %s" % name)
    if _BAD_POOL_NAME.search(name):
        raise PoolRequestError("池名不能包含 \\ / : * ? \" < > | : %s" % name)
    return name


def normalize_symbol(raw):
    """把 600000 / shse.600000 / SHSE.600000 统一成 SHSE.600000。"""
    text = str(raw or "").strip().upper()
    if not text:
        return ""
    if _CODE_FULL.match(text):
        return text
    if "." in text:
        return ""
    return parse_tdx_code(text) or ""


def normalize_symbols(values):
    """返回 (合法代码列表, 无法识别的原始值列表)，保持输入顺序并去重。"""
    symbols, invalid, seen = [], [], set()
    for value in values or []:
        symbol = normalize_symbol(value)
        if not symbol:
            invalid.append(str(value))
            continue
        if symbol in seen:
            continue
        seen.add(symbol)
        symbols.append(symbol)
    return symbols, invalid


def _number(value, field):
    try:
        return float(value)
    except (TypeError, ValueError):
        raise PoolRequestError("%s 不是合法数字: %s" % (field, value))


def validate_params(params):
    """校验并规范化参数；只返回请求里出现的键（部分更新）。"""
    if not isinstance(params, dict):
        raise PoolRequestError("params 必须是对象")
    cleaned = {}
    for key, value in params.items():
        if key not in PARAM_KEYS:
            raise PoolRequestError("未知参数: %s" % key)
        if key == "max_symbols":
            number = _number(value, key)
            if number != int(number) or number <= 0:
                raise PoolRequestError("max_symbols 必须是正整数: %s" % value)
            cleaned[key] = int(number)
        elif key == "buy_amount":
            number = _number(value, key)
            if number <= 0:
                raise PoolRequestError("buy_amount 必须为正数: %s" % value)
            cleaned[key] = number
        elif key in RATIO_KEYS:
            number = _number(value, key)
            if number < 0 or number >= 1:
                raise PoolRequestError("%s 必须在 [0, 1) 之间（0.08 = 8%%）: %s" % (key, value))
            cleaned[key] = number
        else:  # blk_file
            text = str(value or "").strip()
            if "\\" in text or "/" in text:
                raise PoolRequestError("blk_file 只能写文件名，不能带路径: %s" % text)
            cleaned[key] = text
    return cleaned


def merge_params(existing, overrides):
    """在默认值/现有参数上合并本次修改，返回 upsert_pool 需要的完整参数。"""
    row = dict(DEFAULT_PARAMS)
    if isinstance(existing, dict):
        for key in PARAM_KEYS:
            if key in existing and existing[key] is not None:
                row[key] = existing[key]
    row.update(overrides or {})
    row["max_symbols"] = int(row["max_symbols"])
    row["buy_amount"] = float(row["buy_amount"])
    for key in RATIO_KEYS:
        row[key] = float(row[key] or 0)
    row["blk_file"] = str(row.get("blk_file") or "").strip()
    return row


def validate_request(request):
    """校验并规范化请求；不合法抛 PoolRequestError。"""
    if not isinstance(request, dict):
        raise PoolRequestError("请求必须是 JSON 对象")

    action = str(request.get("action") or "").strip().lower()
    if action not in ACTIONS:
        raise PoolRequestError("action 必须是 %s: %s" % ("/".join(ACTIONS), action))

    pool = clean_pool_name(request.get("pool"))
    new_name = ""
    if request.get("new_name"):
        new_name = clean_pool_name(request.get("new_name"))
        if new_name == pool:
            new_name = ""

    params = validate_params(request.get("params") or {})
    symbols, invalid = normalize_symbols(request.get("symbols") or [])
    if invalid:
        raise PoolRequestError("无法识别的代码: %s" % ", ".join(invalid[:5]))

    allow_create = bool(request.get("allow_create"))
    if action == "update":
        if new_name and allow_create:
            raise PoolRequestError("新建池不能同时重命名")
        if not params and not new_name and not allow_create:
            raise PoolRequestError("update 没有要修改的字段")
    else:
        if not symbols:
            raise PoolRequestError("%s 至少需要一个代码" % action)
        if params or new_name:
            raise PoolRequestError("%s 只接受 pool/symbols，不接受 params/new_name" % action)

    return {
        "action": action,
        "pool": pool,
        "new_name": new_name,
        "params": params,
        "symbols": symbols,
        "allow_create": allow_create,
        "source": str(request.get("source") or "pool_cli")[:40],
    }
