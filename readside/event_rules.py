# -*- coding: utf-8 -*-
"""事件归类规则：只读 Web 侧唯一来源。

``events`` 表只有 ``id/ts/level/pool/symbol/message``，没有类型字段，读侧也不
允许加字段或回写，因此「交易事件 / 系统事件」完全由 ``message`` 关键词推断：

* 命中 :data:`TRADE_KEYWORD_GROUPS` 任一关键词 → 交易事件；
* 命中 :data:`EXCLUDE_KEYWORDS`（信号、计划、参数、订阅等）→ 系统事件；
* 都没命中 → 系统事件（拿不准的一律归系统，不猜成交易）。

``trades`` 表是另一个来源，只用于在交易块里补成交明细，不参与 events 归类，
避免同一笔成交被事件与成交明细重复计数。

规则只在本文件维护；``/api/events`` 的 ``rules`` 字段与页面提示共用
:func:`describe_rules`。改规则时同步升 :data:`RULE_VERSION`，页面会直接显示
当前生效的版本。
"""

from __future__ import annotations

import re

RULE_VERSION = "event-rules/v1"

CATEGORY_TRADE = "trade"
CATEGORY_SYSTEM = "system"

# 交易事件关键词：只放订单生命周期与成交回报用词，宁可漏判给系统事件。
TRADE_KEYWORD_GROUPS = (
    {
        "id": "order",
        "label": "委托 / 下单",
        "keywords": ("撤单", "拒单", "废单", "改单", "挂单", "委托", "报单", "下单", "订单"),
    },
    {
        "id": "fill",
        "label": "成交回报",
        "keywords": ("成交", "买入", "卖出", "买进", "开仓", "平仓", "清仓", "减仓", "加仓"),
    },
    {
        "id": "en",
        "label": "英文接口词",
        "keywords": ("order", "fill", "trade", "deal", "cancel", "reject", "buy", "sell"),
    },
)

# 排除词优先于交易关键词：命中即归系统事件，避免把“买入信号 / 成交统计”猜成交易。
EXCLUDE_KEYWORDS = (
    "信号",
    "计划",
    "预案",
    "候选",
    "观察",
    "参数",
    "订阅",
    "成交量",
    "成交额",
    "回测",
    "统计",
)


def _hit(text_lower: str, keyword: str) -> bool:
    """中文按子串匹配；英文/数字词按单词边界匹配，避免误伤长单词。"""
    keyword_lower = keyword.lower()
    if keyword_lower.isascii():
        pattern = r"(?<![a-z0-9])%s(?![a-z0-9])" % re.escape(keyword_lower)
        return re.search(pattern, text_lower) is not None
    return keyword_lower in text_lower


def classify(message: object) -> dict:
    """把一条事件的 message 归到 trade / system，并给出可展示的依据。"""
    text_lower = str(message or "").lower()
    for token in EXCLUDE_KEYWORDS:
        if _hit(text_lower, token):
            return {
                "category": CATEGORY_SYSTEM,
                "rule_id": "exclude",
                "rule": "排除词「%s」" % token,
            }
    for group in TRADE_KEYWORD_GROUPS:
        for keyword in group["keywords"]:
            if _hit(text_lower, keyword):
                return {
                    "category": CATEGORY_TRADE,
                    "rule_id": group["id"],
                    "rule": "%s「%s」" % (group["label"], keyword),
                }
    return {
        "category": CATEGORY_SYSTEM,
        "rule_id": "fallback",
        "rule": "未命中交易关键词",
    }


def describe_rules() -> dict:
    """给 /api/events 与页面提示用的规则说明（与归类逻辑同源）。"""
    return {
        "version": RULE_VERSION,
        "basis": "events.message",
        "summary": "交易事件按关键词匹配（下单 / 委托 / 成交 / 撤单 / 拒单等），"
        "其余归系统事件；成交明细来自 trades 表，单独展示、不计入事件计数",
        "trade_groups": [
            {
                "id": group["id"],
                "label": group["label"],
                "keywords": list(group["keywords"]),
            }
            for group in TRADE_KEYWORD_GROUPS
        ],
        "exclude_keywords": list(EXCLUDE_KEYWORDS),
    }
