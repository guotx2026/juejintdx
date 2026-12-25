# -*- coding: utf-8 -*-
"""事件归类规则单测（读侧，不依赖 Web 依赖）。"""

from __future__ import annotations

import unittest

from readside import event_rules


class EventRulesTest(unittest.TestCase):
    def test_trade_lifecycle_keywords_are_trade(self):
        for message in (
            "买入 600000 x100 @10.40",
            "卖出委托失败：柜台返回超时，已重试成功",
            "下单失败：可用资金不足",
            "撤单成功：订单 20260622001",
            "拒单：超出单笔限额",
            "order 12345 filled",
        ):
            with self.subTest(message=message):
                result = event_rules.classify(message)
                self.assertEqual(result["category"], event_rules.CATEGORY_TRADE)
                self.assertIn("rule", result)
                self.assertNotEqual(result["rule_id"], "fallback")

    def test_signal_and_noise_fall_back_to_system(self):
        for message in (
            "买入信号出现，等待确认",
            "成交统计：今日 12 笔",
            "参数已加载：止盈 8.00% / 止损 4.00%",
            "行情订阅 48 / 50，剩余 2 个名额",
            "盘中权益快照 1,198,420.00",
            "",
        ):
            with self.subTest(message=message):
                self.assertEqual(
                    event_rules.classify(message)["category"],
                    event_rules.CATEGORY_SYSTEM,
                )

    def test_unknown_or_missing_message_defaults_to_system(self):
        self.assertEqual(event_rules.classify("策略启动")["rule_id"], "fallback")
        self.assertEqual(event_rules.classify(None)["category"], event_rules.CATEGORY_SYSTEM)

    def test_ascii_keyword_requires_word_boundary(self):
        # “orderbook / trades” 这类长单词不应被英文关键词误伤。
        self.assertEqual(
            event_rules.classify("orderbook 已更新")["category"],
            event_rules.CATEGORY_SYSTEM,
        )

    def test_describe_rules_matches_rule_source(self):
        rules = event_rules.describe_rules()
        self.assertEqual(rules["version"], event_rules.RULE_VERSION)
        self.assertEqual(rules["basis"], "events.message")
        keywords = [k for group in rules["trade_groups"] for k in group["keywords"]]
        self.assertIn("撤单", keywords)
        self.assertIn("成交", keywords)
        self.assertTrue(rules["exclude_keywords"])


if __name__ == "__main__":
    unittest.main()
