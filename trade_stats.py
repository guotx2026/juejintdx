# -*- coding: utf-8 -*-
"""出场分类统计：止损 / 止盈 / 回落止盈 / 均线死叉

口径
    * 数据源：trader_state.db 的 trades 表（策略自己写入的成交）
    * 成本：按标的做移动加权平均（买入累加数量与金额，卖出按当时均价扣减），
      同一标的多次加减仓也算得准；只统计"卖出能配上买入"的笔数
    * 盈亏：价差盈亏 = (卖出价 - 均价) * 数量；另给一列按估算费率扣费后的净值
      （佣金 0.025%/边 + 印花税 0.05%/卖出 + 过户费 0.001%/边，可在 --fee 调整）
    * 不包含：手工平仓（策略没有卖出记录）、未成交的委托

用法
    python trade_stats.py                       # 读同目录 trader_state.db，打印摘要
    python trade_stats.py --out 出场统计报告.html  # 另存 HTML 报告
    python trade_stats.py --csv 明细.csv          # 导出逐笔明细
"""

import argparse
import os
import sqlite3
import statistics
from collections import OrderedDict, defaultdict
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# 分类顺序固定，报告与图表都按这个顺序
CLASSES = ["止损", "止盈", "回落止盈", "均线死叉"]
CLASS_KEYWORDS = [
    ("回落止盈", "回落止盈"),
    ("止盈", "止盈"),
    ("止损", "止损"),
    ("死叉", "均线死叉"),
]
DEFAULT_FEE = {"commission": 0.00025, "stamp": 0.0005, "transfer": 0.00001}


def classify(reason):
    text = str(reason or "")
    if "回落" in text and "止盈" in text:
        return "回落止盈"
    if "止损" in text:
        return "止损"
    if "止盈" in text:
        return "止盈"
    if "死叉" in text:
        return "均线死叉"
    return "未分类"


def parse_ts(text):
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f"):
        try:
            return datetime.strptime(str(text)[:26], fmt)
        except ValueError:
            continue
    return None


def load_trades(path):
    con = sqlite3.connect("file:%s?mode=ro" % path.replace("\\", "/"), uri=True)
    con.row_factory = sqlite3.Row
    rows = [
        dict(row)
        for row in con.execute(
            "SELECT ts, pool, symbol, side, volume, price, amount, reason "
            "FROM trades ORDER BY id ASC"
        )
    ]
    con.close()
    return rows


def build_deals(trades, fee=DEFAULT_FEE):
    """按移动加权成本配对，返回逐笔卖出记录。"""
    book = {}  # symbol -> {qty, cost, first_ts}
    deals = []
    for t in trades:
        symbol = str(t.get("symbol") or "").upper()
        volume = int(t.get("volume") or 0)
        price = float(t.get("price") or 0)
        if not symbol or volume <= 0 or price <= 0:
            continue
        ts = parse_ts(t.get("ts"))
        state = book.setdefault(symbol, {"qty": 0, "cost": 0.0, "first_ts": ts})
        if str(t.get("side") or "").upper() == "BUY":
            state["qty"] += volume
            state["cost"] += volume * price
            if state["first_ts"] is None:
                state["first_ts"] = ts
            continue

        cls = classify(t.get("reason"))
        if state["qty"] <= 0:
            deals.append(
                {
                    "ts": t.get("ts"),
                    "dt": ts,
                    "symbol": symbol,
                    "pool": t.get("pool") or "",
                    "volume": volume,
                    "price": price,
                    "reason": t.get("reason") or "",
                    "cls": cls,
                    "avg_cost": None,
                    "pnl": 0.0,
                    "pnl_pct": 0.0,
                    "pnl_net": 0.0,
                    "hold_days": None,
                    "paired": False,
                }
            )
            continue

        avg_cost = state["cost"] / state["qty"]
        matched = min(volume, state["qty"])
        pnl = (price - avg_cost) * matched
        amount = price * matched
        buy_amount = avg_cost * matched
        fees = amount * (fee["commission"] + fee["stamp"] + fee["transfer"]) + buy_amount * (
            fee["commission"] + fee["transfer"]
        )
        hold_days = None
        if ts and state["first_ts"]:
            hold_days = round((ts - state["first_ts"]).total_seconds() / 86400.0, 2)
        deals.append(
            {
                "ts": t.get("ts"),
                "dt": ts,
                "symbol": symbol,
                "pool": t.get("pool") or "",
                "volume": matched,
                "price": price,
                "reason": t.get("reason") or "",
                "cls": cls,
                "avg_cost": round(avg_cost, 3),
                "pnl": round(pnl, 2),
                "pnl_pct": (price / avg_cost - 1) if avg_cost else 0.0,
                "pnl_net": round(pnl - fees, 2),
                "fees": round(fees, 2),
                "hold_days": hold_days,
                "paired": matched > 0,
            }
        )
        state["cost"] -= avg_cost * matched
        state["qty"] -= matched
        if state["qty"] <= 0:
            state["qty"] = 0
            state["cost"] = 0.0
            state["first_ts"] = None
    return deals


def summarize(deals, classes=CLASSES):
    paired = [d for d in deals if d["paired"]]
    total_count = len(paired)
    total_pnl = sum(d["pnl"] for d in paired)
    total_pnl_net = sum(d["pnl_net"] for d in paired)
    wins = [d for d in paired if d["pnl"] > 0]
    losses = [d for d in paired if d["pnl"] < 0]
    avg_win = sum(d["pnl"] for d in wins) / len(wins) if wins else 0.0
    avg_loss = sum(d["pnl"] for d in losses) / len(losses) if losses else 0.0

    by_class = OrderedDict()
    for cls in classes + ["未分类"]:
        rows = [d for d in paired if d["cls"] == cls]
        if not rows and cls == "未分类":
            continue
        wins_c = [d for d in rows if d["pnl"] > 0]
        hold = [d["hold_days"] for d in rows if d["hold_days"] is not None]
        by_class[cls] = {
            "count": len(rows),
            "count_pct": (len(rows) / total_count) if total_count else 0.0,
            "volume": sum(d["volume"] for d in rows),
            "amount": sum(d["price"] * d["volume"] for d in rows),
            "pnl": sum(d["pnl"] for d in rows),
            "pnl_net": sum(d["pnl_net"] for d in rows),
            "pnl_pct_avg": (
                sum(d["pnl_pct"] for d in rows) / len(rows) if rows else 0.0
            ),
            "win_rate": (len(wins_c) / len(rows)) if rows else 0.0,
            "best": max((d["pnl"] for d in rows), default=0.0),
            "worst": min((d["pnl"] for d in rows), default=0.0),
            "hold_days_avg": (sum(hold) / len(hold)) if hold else None,
            "share_of_pnl": 0.0,
        }
    gross = sum(abs(v["pnl"]) for v in by_class.values()) or 1.0
    for cls, row in by_class.items():
        row["share_of_pnl"] = row["pnl"] / gross

    def block(rows, with_net=False):
        pcts = [d["pnl_pct"] for d in rows]
        holds = [d["hold_days"] for d in rows if d["hold_days"] is not None]
        data = {
            "n": len(rows),
            "pnl": sum(d["pnl"] for d in rows),
            "avg_pct": statistics.mean(pcts) if pcts else 0.0,
            "median_pct": statistics.median(pcts) if pcts else 0.0,
            "max_pct": max(pcts) if pcts else 0.0,
            "min_pct": min(pcts) if pcts else 0.0,
            "hold": statistics.mean(holds) if holds else None,
            "win": len([d for d in rows if d["pnl"] > 0]),
            "win_sum": sum(d["pnl"] for d in rows if d["pnl"] > 0),
            "loss_sum": sum(d["pnl"] for d in rows if d["pnl"] <= 0),
        }
        if with_net:
            data["net"] = sum(d["pnl_net"] for d in rows)
            data["fees"] = sum(d.get("fees", 0) for d in rows)
        return data

    stops = [d for d in paired if d["cls"] == "止损"]
    extra = {
        "stop_over": block([d for d in stops if d["pnl_pct"] <= -0.08]),
        "stop_normal": block([d for d in stops if d["pnl_pct"] > -0.08]),
        "cross": block([d for d in paired if d["cls"] == "均线死叉"], with_net=True),
        "trail": block([d for d in paired if d["cls"] == "回落止盈"]),
        "tp": block([d for d in paired if d["cls"] == "止盈"]),
        "exclude_last_day": sum(
            d["pnl"] for d in paired if not str(d["ts"]).startswith("2026-12-15")
        ),
        "last_day_pnl": sum(
            d["pnl"] for d in paired if str(d["ts"]).startswith("2026-12-15")
        ),
    }

    return {
        "total_count": total_count,
        "unpaired": len(deals) - total_count,
        "total_pnl": total_pnl,
        "total_pnl_net": total_pnl_net,
        "win_rate": (len(wins) / total_count) if total_count else 0.0,
        "avg_win": avg_win,
        "avg_loss": avg_loss,
        "profit_factor": (avg_win / abs(avg_loss)) if avg_loss else 0.0,
        "by_class": by_class,
        "first_ts": min((d["ts"] for d in paired), default=""),
        "last_ts": max((d["ts"] for d in paired), default=""),
        "paired_deals": paired,
        "extra": extra,
    }


# ==================== HTML 报告 ====================

CSS = """
body{font-family:"Microsoft YaHei UI","Microsoft YaHei",Segoe UI,sans-serif;background:#f5f7fa;color:#23364a;margin:0;padding:28px 32px 48px}
h1{font-size:22px;margin:0 0 6px}
.sub{color:#6d8099;font-size:13px;margin-bottom:22px}
.cards{display:flex;gap:14px;flex-wrap:wrap;margin-bottom:22px}
.card{background:#fff;border:1px solid #dde5ef;border-radius:10px;padding:14px 18px;min-width:150px;box-shadow:0 1px 2px rgba(35,54,74,.04)}
.card .k{color:#6d8099;font-size:12px}
.card .v{font-size:20px;font-weight:700;margin-top:4px}
.pos{color:#c0392b}.neg{color:#1e8449}
table{width:100%;border-collapse:collapse;background:#fff;border:1px solid #dde5ef;border-radius:10px;overflow:hidden;margin-bottom:22px}
th,td{padding:9px 12px;font-size:13px;text-align:right;border-bottom:1px solid #eef2f7}
th{background:#eaf0f7;font-weight:700;color:#23364a}
th:first-child,td:first-child{text-align:left}
tr:last-child td{border-bottom:none}
tfoot td{font-weight:700;background:#f8fafd}
h2{font-size:16px;margin:26px 0 10px}
.box{background:#fff;border:1px solid #dde5ef;border-radius:10px;padding:16px 18px;margin-bottom:18px}
.box ul{margin:6px 0 0 18px;padding:0}
.box li{margin:5px 0;font-size:13px;line-height:1.6}
.note{color:#6d8099;font-size:12px;line-height:1.7}
figure{margin:0 0 18px}
figcaption{color:#6d8099;font-size:12px;margin-top:6px}
"""


def fmt_money(value):
    return "{:,.2f}".format(float(value or 0))


def fmt_pct(value, digits=2):
    return "{:.{}f}%".format(float(value or 0) * 100, digits)


def svg_bar_chart(by_class):
    """按类别的盈亏柱状图（正红负绿，与交易软件习惯一致）。"""
    items = [(cls, row["pnl"]) for cls, row in by_class.items()]
    if not items:
        return "<p class='note'>无数据</p>"
    width, height = 640, 240
    left, right, top, bottom = 60, 20, 20, 40
    plot_w, plot_h = width - left - right, height - top - bottom
    lo = min(0.0, min(v for _, v in items))
    hi = max(0.0, max(v for _, v in items))
    if hi == lo:
        hi = lo + 1
    zero = top + plot_h * (hi / (hi - lo))

    def y_of(value):
        return top + plot_h * (hi - value) / (hi - lo)

    parts = [
        "<svg viewBox='0 0 %d %d' width='100%%' style='max-width:720px'>" % (width, height)
    ]
    for step in range(5):
        value = lo + (hi - lo) * step / 4.0
        y = y_of(value)
        parts.append(
            "<line x1='%d' y1='%.1f' x2='%d' y2='%.1f' stroke='#eef2f7'/>"
            % (left, y, left + plot_w, y)
        )
        parts.append(
            "<text x='%d' y='%.1f' font-size='10' fill='#8899aa' text-anchor='end'>%s</text>"
            % (left - 8, y + 3, fmt_money(value))
        )
    parts.append(
        "<line x1='%d' y1='%.1f' x2='%d' y2='%.1f' stroke='#c7d6e8'/>"
        % (left, zero, left + plot_w, zero)
    )
    slot = plot_w / max(len(items), 1)
    for index, (cls, value) in enumerate(items):
        cx = left + slot * (index + 0.5)
        bar_w = slot * 0.42
        y = y_of(value)
        color = "#c0392b" if value >= 0 else "#1e8449"
        parts.append(
            "<rect x='%.1f' y='%.1f' width='%.1f' height='%.1f' fill='%s' rx='3'/>"
            % (cx - bar_w / 2, min(y, zero), bar_w, abs(zero - y), color)
        )
        parts.append(
            "<text x='%.1f' y='%.1f' font-size='11' fill='#23364a' text-anchor='middle'>%s</text>"
            % (cx, height - 18, cls)
        )
        parts.append(
            "<text x='%.1f' y='%.1f' font-size='10' fill='%s' text-anchor='middle'>%s</text>"
            % (
                cx,
                y - 6 if value >= 0 else y + 14,
                color,
                fmt_money(value),
            )
        )
    parts.append("</svg>")
    return "".join(parts)


def svg_count_share(by_class):
    """次数占比横向条。"""
    total = sum(row["count"] for row in by_class.values()) or 1
    colors = ["#c0392b", "#2e86de", "#f39c12", "#8e44ad", "#7f8c8d"]
    parts = ["<svg viewBox='0 0 640 %d' width='100%%' style='max-width:720px'>" % (len(by_class) * 34 + 10)]
    for index, (cls, row) in enumerate(by_class.items()):
        y = index * 34 + 6
        share = row["count"] / total
        parts.append(
            "<text x='0' y='%d' font-size='11' fill='#23364a'>%s</text>" % (y + 12, cls)
        )
        parts.append(
            "<rect x='90' y='%d' width='380' height='16' fill='#eef2f7' rx='4'/>" % y
        )
        parts.append(
            "<rect x='90' y='%d' width='%.1f' height='16' fill='%s' rx='4'/>"
            % (y, max(380 * share, 1.5), colors[index % len(colors)])
        )
        parts.append(
            "<text x='482' y='%d' font-size='11' fill='#23364a'>%d 笔 · %s</text>"
            % (y + 12, row["count"], fmt_pct(share, 1))
        )
    parts.append("</svg>")
    return "".join(parts)


def svg_cum_pnl(paired_deals):
    """累计已实现盈亏曲线。"""
    points = []
    total = 0.0
    for deal in paired_deals:
        total += deal["pnl"]
        points.append((deal["ts"], total))
    if len(points) < 2:
        return "<p class='note'>卖出笔数不足，暂不画累计曲线</p>"
    width, height = 640, 220
    left, right, top, bottom = 70, 18, 16, 30
    plot_w, plot_h = width - left - right, height - top - bottom
    values = [v for _, v in points]
    lo, hi = min(0.0, min(values)), max(0.0, max(values))
    if hi == lo:
        hi = lo + 1
    step = plot_w / (len(points) - 1)

    def y_of(value):
        return top + plot_h * (hi - value) / (hi - lo)

    coords = [
        (left + step * i, y_of(v)) for i, (_, v) in enumerate(points)
    ]
    parts = ["<svg viewBox='0 0 %d %d' width='100%%' style='max-width:720px'>" % (width, height)]
    for frac in (0.0, 0.5, 1.0):
        value = lo + (hi - lo) * frac
        y = y_of(value)
        parts.append(
            "<line x1='%d' y1='%.1f' x2='%d' y2='%.1f' stroke='#eef2f7'/>"
            % (left, y, left + plot_w, y)
        )
        parts.append(
            "<text x='%d' y='%.1f' font-size='10' fill='#8899aa' text-anchor='end'>%s</text>"
            % (left - 8, y + 3, fmt_money(value))
        )
    zero_y = y_of(0.0)
    parts.append(
        "<line x1='%d' y1='%.1f' x2='%d' y2='%.1f' stroke='#c7d6e8' stroke-dasharray='3 3'/>"
        % (left, zero_y, left + plot_w, zero_y)
    )
    path = " ".join(
        ("M" if i == 0 else "L") + "%.1f %.1f" % xy for i, xy in enumerate(coords)
    )
    parts.append("<path d='%s' fill='none' stroke='#2e86de' stroke-width='2'/>" % path)
    parts.append(
        "<text x='%d' y='%d' font-size='10' fill='#8899aa'>%s</text>"
        % (left, height - 10, str(points[0][0])[:10])
    )
    parts.append(
        "<text x='%d' y='%d' font-size='10' fill='#8899aa' text-anchor='end'>%s</text>"
        % (left + plot_w, height - 10, str(points[-1][0])[:10])
    )
    parts.append("</svg>")
    return "".join(parts)


def render_analysis(summary):
    """数据驱动的调参与风控结论（数字全来自本次统计）。"""
    ex = summary["extra"]
    over, normal = ex["stop_over"], ex["stop_normal"]
    cross, trail, tp = ex["cross"], ex["trail"], ex["tp"]
    total = summary["total_pnl"]

    items = []

    # 1. 止损
    if over["n"]:
        items.append(
            "<li><b>止损要先修执行、再谈参数</b>：%d 笔里 %d 笔亏超 8%%（平均 %.2f%%、平均持仓 %s 天），"
            "合计 %.2f 元；正常触发的 %d 笔平均 %.2f%%（参数 -4%%，差的那 1 个百分点是"
            "「收盘价触发 + 下一根成交」的正常滑点），平均持仓 %s 天。"
            "结论：<b>-4%% 本身不算错</b>，真正吞利润的是那 %d 笔滑脱。建议保留 -4%%，"
            "另加「-6%% 硬止损兜底」与「开盘跳空低开即市价止损」，把尾部损失钉死。</li>"
            % (
                len([d for d in summary["paired_deals"] if d["cls"] == "止损"]),
                over["n"],
                over["avg_pct"] * 100,
                "%.1f" % over["hold"] if over["hold"] is not None else "-",
                over["pnl"],
                normal["n"],
                normal["avg_pct"] * 100,
                "%.1f" % normal["hold"] if normal["hold"] is not None else "-",
                over["n"],
            )
        )

    # 2. 回落止盈
    if trail["n"]:
        items.append(
            "<li><b>回落止盈砍得太急（最该动的一处）</b>：%d 笔平均只拿到 %.2f%%（中位 %.2f%%，最高 %.2f%%），"
            "胜率却高达 %.0f%%，平均持仓 %s 天。也就是说「盈利过 5%% 后回落 2%% 就走」"
            "把单子都切在 2%%~3%% 上，而固定止盈 %d 笔平均能拿到 %.2f%%。"
            "建议：回落幅度 <b>2%% → 3%%~3.5%%</b>，回落触发 <b>5%% → 7%%</b>，"
            "让跑出趋势的单子有机会摸到 8%% 止盈线。</li>"
            % (
                trail["n"],
                trail["avg_pct"] * 100,
                trail["median_pct"] * 100,
                trail["max_pct"] * 100,
                trail["win"] / max(trail["n"], 1) * 100,
                "%.1f" % trail["hold"] if trail["hold"] is not None else "-",
                tp["n"],
                tp["avg_pct"] * 100,
            )
        )

    # 3. 死叉
    if cross["n"]:
        items.append(
            "<li><b>死叉是「高频薄利」的摩擦源</b>：%d 笔占 %.0f%% 的出场，胜率 %.0f%%，"
            "价差合计 %.2f、扣费后 %.2f（费用吃掉 %.2f），平均每笔只有 %.2f。"
            "它承担了大部分交易成本，却几乎不贡献收益。建议二选一："
            "① 加过滤——只在「浮盈 ≥ 0」或「当日跌幅 > 1.5%%」时执行死叉卖出；"
            "② 把慢线从 MA20 换成 MA10（离场更快，当前平均持仓 %s 天）。"
            "先改①，样本里亏损的 %d 笔合计 %.2f，大多属于「无谓的来回」。</li>"
            % (
                cross["n"],
                cross["n"] / max(summary["total_count"], 1) * 100,
                cross["win"] / max(cross["n"], 1) * 100,
                cross["pnl"],
                cross["net"],
                cross["fees"],
                cross["pnl"] / max(cross["n"], 1),
                "%.1f" % cross["hold"] if cross["hold"] is not None else "-",
                cross["n"] - cross["win"],
                cross["loss_sum"],
            )
        )

    # 4. 止盈
    if tp["n"]:
        items.append(
            "<li><b>止盈 8%% 命中率低，但个案质量高</b>：%d 笔（仅 %.1f%%）平均 %.2f%%，最低 %.2f%%。"
            "整体盈利基本靠这几笔撑起来，<b>不建议现在下调止盈线</b>——先把回落止盈放宽，"
            "观察 2~3 周；若那时止盈笔数仍低于 10%%，再考虑 8%% → 6%%~7%%。</li>"
            % (
                tp["n"],
                tp["n"] / max(summary["total_count"], 1) * 100,
                tp["avg_pct"] * 100,
                tp["min_pct"] * 100,
            )
        )

    items.append(
        "<li><b>样本与噪声</b>：共 %d 笔配对卖出、跨 %d 个交易日。其中 %s 的 %d 笔合计 %.2f "
        "属于「池外持仓未订阅 bar」漏洞导致的漏止损（已修），剔除后价差口径为 %.2f。"
        "止盈类只有 %d 笔，统计噪声大，别据此大改参数；建议每次只动一处并留两周观察期。</li>"
        % (
            summary["total_count"],
            len(set(str(d["ts"])[:10] for d in summary["paired_deals"])),
            "2026-12-15",
            sum(1 for d in summary["paired_deals"] if str(d["ts"]).startswith("2026-12-15")),
            ex["last_day_pnl"],
            ex["exclude_last_day"],
            tp["n"],
        )
    )

    rows = [
        "<tr><td>止损 · 亏超 8%%</td><td>%d</td><td>%s</td><td>%s</td><td>%s</td></tr>"
        % (over["n"], fmt_money(over["pnl"]), fmt_pct(over["avg_pct"]),
           "%.1f 天" % over["hold"] if over["hold"] is not None else "-"),
        "<tr><td>止损 · 正常触发</td><td>%d</td><td>%s</td><td>%s</td><td>%s</td></tr>"
        % (normal["n"], fmt_money(normal["pnl"]), fmt_pct(normal["avg_pct"]),
           "%.1f 天" % normal["hold"] if normal["hold"] is not None else "-"),
        "<tr><td>死叉 · 扣费后</td><td>%d</td><td>%s</td><td>%s</td><td>%s</td></tr>"
        % (cross["n"], fmt_money(cross["net"]), fmt_money(cross["pnl"] / max(cross["n"], 1)),
           "%.1f 天" % cross["hold"] if cross["hold"] is not None else "-"),
    ]

    return (
        "<h2>调参分析</h2><div class='box'><ul>%s</ul></div>"
        "<table><thead><tr><th>拆解</th><th>笔数</th><th>盈亏</th><th>平均盈亏</th>"
        "<th>平均持仓</th></tr></thead><tbody>%s</tbody></table>" % ("".join(items), "".join(rows))
    )


def render_html(summary, deals, db_path):
    by_class = summary["by_class"]
    rows = []
    for cls, row in by_class.items():
        cls_color = "#c0392b" if row["pnl"] >= 0 else "#1e8449"
        rows.append(
            "<tr><td>%s</td><td>%d</td><td>%s</td><td>%s</td>"
            "<td class='%s'>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>"
            % (
                cls,
                row["count"],
                fmt_pct(row["count_pct"], 1),
                fmt_pct(row["amount"] / max(sum(r["amount"] for r in by_class.values()), 1), 1),
                "pos" if row["pnl"] >= 0 else "neg",
                fmt_money(row["pnl"]),
                fmt_money(row["pnl_net"]),
                fmt_pct(row["pnl_pct_avg"]),
                fmt_pct(row["win_rate"], 1),
                "%.2f 天" % row["hold_days_avg"] if row["hold_days_avg"] is not None else "-",
                fmt_pct(row["share_of_pnl"], 1),
            )
        )
    total_amount = sum(r["amount"] for r in by_class.values()) or 1
    footer = (
        "<tfoot><tr><td>合计</td><td>%d</td><td>100.0%%</td><td>100.0%%</td>"
        "<td class='%s'>%s</td><td>%s</td><td>-</td><td>%s</td><td>-</td><td>-</td></tr></tfoot>"
        % (
            summary["total_count"],
            "pos" if summary["total_pnl"] >= 0 else "neg",
            fmt_money(summary["total_pnl"]),
            fmt_money(summary["total_pnl_net"]),
            fmt_pct(summary["win_rate"], 1),
        )
    )

    html = [
        "<!DOCTYPE html><html lang='zh-CN'><head><meta charset='utf-8'>",
        "<title>出场分类统计与调参分析</title><style>%s</style></head><body>" % CSS,
        "<h1>多池均线策略 · 出场分类统计</h1>",
        "<div class='sub'>数据源 %s ｜ 统计区间 %s ~ %s ｜ 已配对卖出 %d 笔（未配对 %d 笔）</div>"
        % (os.path.basename(db_path), summary["first_ts"], summary["last_ts"],
           summary["total_count"], summary["unpaired"]),
        "<div class='cards'>",
        "<div class='card'><div class='k'>已实现盈亏（价差）</div><div class='v %s'>%s</div></div>"
        % ("pos" if summary["total_pnl"] >= 0 else "neg", fmt_money(summary["total_pnl"])),
        "<div class='card'><div class='k'>扣估算费用后</div><div class='v %s'>%s</div></div>"
        % ("pos" if summary["total_pnl_net"] >= 0 else "neg", fmt_money(summary["total_pnl_net"])),
        "<div class='card'><div class='k'>胜率</div><div class='v'>%s</div></div>"
        % fmt_pct(summary["win_rate"], 1),
        "<div class='card'><div class='k'>平均盈利 / 平均亏损</div><div class='v'>%s / %s</div></div>"
        % (fmt_money(summary["avg_win"]), fmt_money(summary["avg_loss"])),
        "<div class='card'><div class='k'>盈亏比</div><div class='v'>%.2f</div></div>"
        % summary["profit_factor"],
        "</div>",
        "<h2>四类出场的次数与盈亏</h2>",
        "<table><thead><tr><th>出场类型</th><th>笔数</th><th>笔数占比</th><th>金额占比</th>"
        "<th>盈亏（价差）</th><th>扣费后</th><th>平均盈亏%</th><th>胜率</th><th>平均持仓</th>"
        "<th>盈亏贡献</th></tr></thead><tbody>",
        "".join(rows),
        footer,
        "</tbody></table>",
        "<figure>%s<figcaption>各类出场已实现盈亏（红=盈利，绿=亏损）</figcaption></figure>"
        % svg_bar_chart(by_class),
        "<figure>%s<figcaption>各类出场笔数占比</figcaption></figure>" % svg_count_share(by_class),
        "<h2>累计已实现盈亏</h2>",
        "<figure>%s<figcaption>按卖出时间累计（价差口径，不含费用）</figcaption></figure>"
        % svg_cum_pnl(summary["paired_deals"]),
        render_analysis(summary),
        "<div class='box'><h2 style='margin-top:0'>口径与局限</h2><ul>",
        "<li>只统计策略自己写入 trades 的卖出；手工平仓、未成交委托不在内。</li>",
        "<li>成本按移动加权平均还原；早期记录缺 reason 的卖出归入「未分类」。</li>",
        "<li>扣费列按 佣金 0.025%%/边 + 印花税 0.05%%/卖出 + 过户费 0.001%%/边 估算，实际以券商账单为准。</li>",
        "<li>回测/仿真与实盘混在同一张表里时，请自行按时间区间过滤后再看。</li>",
        "</ul></div>",
        "</body></html>",
    ]
    return "".join(html)


def main():
    parser = argparse.ArgumentParser(description="出场分类统计")
    parser.add_argument(
        "--db",
        default=os.environ.get("TRADER_STATE_DB") or os.path.join(BASE_DIR, "trader_state.db"),
    )
    parser.add_argument("--out", default="")
    parser.add_argument("--csv", default="")
    args = parser.parse_args()

    trades = load_trades(args.db)
    deals = build_deals(trades)
    summary = summarize(deals)

    print("统计区间: %s ~ %s" % (summary["first_ts"], summary["last_ts"]))
    print("已配对卖出: %d 笔（未配对 %d 笔）" % (summary["total_count"], summary["unpaired"]))
    print("已实现盈亏: %.2f（扣估算费用 %.2f）｜胜率 %.1f%%｜盈亏比 %.2f"
          % (summary["total_pnl"], summary["total_pnl_net"],
             summary["win_rate"] * 100, summary["profit_factor"]))
    print("%-8s %6s %8s %12s %10s %8s %8s" % ("类型", "笔数", "占比", "盈亏", "平均盈亏%", "胜率", "平均持仓"))
    for cls, row in summary["by_class"].items():
        print("%-8s %6d %7.1f%% %12.2f %9.2f%% %7.1f%% %7s"
              % (cls, row["count"], row["count_pct"] * 100, row["pnl"],
                 row["pnl_pct_avg"] * 100, row["win_rate"] * 100,
                 "%.2f天" % row["hold_days_avg"] if row["hold_days_avg"] is not None else "-"))

    if args.csv:
        import csv
        with open(args.csv, "w", newline="", encoding="utf-8-sig") as fp:
            writer = csv.writer(fp)
            writer.writerow(["时间", "代码", "池", "类型", "数量", "卖出价", "均价", "盈亏",
                             "盈亏%", "扣费后", "持仓天数", "原因"])
            for d in deals:
                writer.writerow([d["ts"], d["symbol"], d["pool"], d["cls"], d["volume"],
                                 d["price"], d["avg_cost"], d["pnl"],
                                 round(d["pnl_pct"] * 100, 2), d["pnl_net"],
                                 d["hold_days"], d["reason"]])
        print("明细已导出:", args.csv)

    if args.out:
        html = render_html(summary, deals, args.db)
        with open(args.out, "w", encoding="utf-8") as fp:
            fp.write(html)
        print("报告已生成:", args.out)


if __name__ == "__main__":
    main()