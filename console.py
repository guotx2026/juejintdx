# -*- coding: utf-8 -*-
"""多池策略控制台（本地桌面窗体，tkinter + 共享 SQLite）

功能
    1) 池参数：每个标的池的可交易股票数、单只买入金额、止盈%、止损%，可增删改，保存后策略 30 秒内自动生效
    2) 持仓与风控：持仓列表、可用量、成本、现价、浮盈与浮盈率、止盈价、止损价
    3) 成交与日志：策略写入的成交记录与事件日志（含池上限、T+1、订阅失败等提示）
    4) 账户概览：总资产、可用资金、持仓市值，以及策略心跳时间

用法
    python console.py                # 默认读 TRADER_STATE_DB，未设置时读同目录 trader_state.db
    python console.py --db 路径       # 指定 DB 文件
"""

import argparse
import os
import sys
from datetime import datetime

import tkinter as tk
import time

from tkinter import filedialog, messagebox, ttk

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from state_store import Store, db_path
from tdx_blocks import append_symbols, list_blk_files, resolve_blk_path

TDX_DIR_DEFAULT = r"D:\TradePrograms\new_tdx\T0002\blocknew"
REFRESH_MS = 2000
STALE_SECONDS = 180


def parse_percent(text):
    """把 8 / 8% / 0.08 统一转成 0.08；1 表示 100%。"""
    text = str(text).strip()
    if text.endswith("%"):
        return float(text[:-1]) / 100.0
    value = float(text)
    return value / 100.0 if value > 1 else value


def fmt_percent_optional(value):
    """0 视为未启用，显示成 -；否则按百分比显示。"""
    try:
        number = float(value or 0)
    except (TypeError, ValueError):
        return "-"
    return "-" if number <= 0 else "%.2f%%" % (number * 100)


def fmt_percent(value):
    try:
        return "%.2f%%" % (float(value) * 100)
    except (TypeError, ValueError):
        return "-"


def fmt_money(value):
    try:
        return "%.2f" % float(value)
    except (TypeError, ValueError):
        return "-"


def fmt_money_short(value):
    """坐标轴刻度用：亿/万缩写。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "-"
    if abs(number) >= 1e8:
        return "%.2f亿" % (number / 1e8)
    if abs(number) >= 1e4:
        return "%.1f万" % (number / 1e4)
    return "%.0f" % number


class ConsoleApp(object):
    def __init__(self, root, store):
        self.root = root
        self.store = store
        self._refreshing = False      # 刷新重建表格时抑制选中回填
        self._pool_cache = None       # 池参数快照：数据没变就不重建
        self._sizes_cache = None
        self._held_cache = None
        self._form_dirty = False      # 表单是否已改动但未保存
        self._form_baseline = None    # 回填时的表单快照，用于识别粘贴/输入法改动
        self._loaded_pool = None      # 表单里当前载入的是哪个池（同池不再回填）
        self.root.title("掘金量化 · 多池策略控制台")
        self.root.geometry("1180x720")
        self.root.minsize(980, 620)
        self._apply_style()

        self._build_header()
        self._build_notebook()
        self._build_statusbar()
        self.refresh_all()
        self.root.after(REFRESH_MS, self._tick)

    # ---------- 样式 ----------

    UI_FONT = ("Microsoft YaHei UI", 9)

    def _apply_style(self):
        """clam 主题 + 统一字体 + 表头/选中样式。"""
        self.root.configure(background="#f5f7fa")
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        font = self.UI_FONT
        self.root.option_add("*Font", font)
        for widget_class in ("TLabel", "TButton", "TEntry", "TNotebook",
                             "TNotebook.Tab", "TLabelframe", "TLabelframe.Label",
                             "TFrame", "TCheckbutton", "TCombobox"):
            style.configure(widget_class, font=font)

        style.configure("Treeview", font=font, rowheight=24,
                        background="#ffffff", fieldbackground="#ffffff",
                        bordercolor="#d8dee7", borderwidth=0)
        style.configure("Treeview.Heading", font=("Microsoft YaHei UI", 9, "bold"),
                        background="#eaf0f7", foreground="#23364a",
                        relief="flat", padding=(6, 5))
        style.map("Treeview",
                  background=[("selected", "#cfe3ff")],
                  foreground=[("selected", "#10233f")])
        style.map("Treeview.Heading", background=[("active", "#dde7f3")])
        style.configure("TNotebook", background="#f5f7fa", borderwidth=0)
        style.configure("TNotebook.Tab", padding=(14, 6))
        style.configure("TButton", padding=(10, 4))
        style.configure("TLabelframe", background="#f5f7fa", bordercolor="#d8dee7")
        style.configure("TLabelframe.Label", foreground="#33516e")

    def _setup_tree_tags(self, tree):
        """斑马纹背景；红涨绿跌只设前景色，两者不冲突。"""
        tree.tag_configure("zebra_odd", background="#ffffff")
        tree.tag_configure("zebra_even", background="#f4f7fb")

    @staticmethod
    def _zebra_tag(index):
        return "zebra_even" if index % 2 else "zebra_odd"

    # ---------- 界面搭建 ----------

    def _build_header(self):
        header = ttk.Frame(self.root, padding=(12, 8))
        header.pack(fill="x")

        ttk.Label(
            header,
            text="多池均线策略 · 参数与持仓控制台",
            font=("Microsoft YaHei UI", 12, "bold"),
        ).pack(side="left")
        self.heartbeat = ttk.Label(header, text="心跳: -", foreground="#888")
        self.heartbeat.pack(side="right")
        ttk.Label(header, text="DB: %s" % self.store.path, foreground="#888").pack(
            side="right", padx=12
        )

        account = ttk.Frame(self.root, padding=(12, 0, 12, 8))
        account.pack(fill="x")
        self.labels = {}
        for key, title in (
            ("nav", "总资产"),
            ("available", "可用资金"),
            ("market_value", "持仓市值"),
            ("count", "持仓只数"),
            ("fpnl", "合计浮盈"),
            ("updated", "状态时间"),
        ):
            frame = ttk.Frame(account)
            frame.pack(side="left", padx=(0, 24))
            ttk.Label(frame, text=title, foreground="#888").pack(anchor="w")
            label = ttk.Label(frame, text="-", font=("Microsoft YaHei UI", 11, "bold"))
            label.pack(anchor="w")
            self.labels[key] = label

    def _build_notebook(self):
        notebook = ttk.Notebook(self.root)
        notebook.pack(fill="both", expand=True, padx=12, pady=(0, 8))

        self.tab_params = ttk.Frame(notebook, padding=8)
        self.tab_positions = ttk.Frame(notebook, padding=8)
        self.tab_logs = ttk.Frame(notebook, padding=8)
        self.tab_equity = ttk.Frame(notebook, padding=8)
        notebook.add(self.tab_params, text="  池参数设置  ")
        notebook.add(self.tab_positions, text="  持仓与风控  ")
        notebook.add(self.tab_logs, text="  成交与日志  ")
        notebook.add(self.tab_equity, text="  资金曲线  ")

        self._build_params_tab()
        self._build_positions_tab()
        self._build_logs_tab()
        self._build_equity_tab()
        for tree in (self.pool_tree, self.position_tree,
                     self.trade_tree, self.event_tree):
            self._setup_tree_tags(tree)

    def _build_params_tab(self):
        frame = self.tab_params

        tdx_row = ttk.Frame(frame)
        tdx_row.pack(fill="x", pady=(0, 8))
        ttk.Label(tdx_row, text="通达信板块目录").pack(side="left")
        self.tdx_entry = ttk.Entry(tdx_row, width=54)
        self.tdx_entry.pack(side="left", padx=8)
        self.tdx_entry.insert(0, self.store.get_meta("tdx_dir") or TDX_DIR_DEFAULT)
        ttk.Button(tdx_row, text="选择目录", command=self._choose_tdx_dir).pack(side="left")
        ttk.Button(tdx_row, text="保存目录", command=self._save_tdx_dir).pack(side="left", padx=6)
        ttk.Button(tdx_row, text="立即同步标的池", command=self._request_tdx_sync).pack(side="left")
        self.tdx_hint = ttk.Label(tdx_row, text="", foreground="#666")
        self.tdx_hint.pack(side="left", padx=8)

        ttk.Label(
            frame,
            text="每个池独立设置：可交易股票个数、单只买入金额、止盈/止损百分比。"
            "保存后策略在 30 秒内自动生效，无需重启。",
            foreground="#666",
        ).pack(anchor="w", pady=(0, 6))

        columns = ("pool", "max", "amount", "tp", "sl", "size", "held", "tt", "td", "blk")
        titles = ("标的池", "可交易数", "单只买入金额", "止盈", "止损", "池内成分数",
                  "持仓数", "回落触发%", "回落幅度%", "板块文件")
        widths = (140, 75, 100, 65, 65, 90, 70, 85, 85, 130)
        self.pool_tree = ttk.Treeview(
            frame, columns=columns, show="headings", height=10
        )
        for col, title, width in zip(columns, titles, widths):
            self.pool_tree.heading(col, text=title)
            self.pool_tree.column(
                col, width=width, anchor="center" if col != "pool" else "w"
            )
        self.pool_tree.pack(fill="both", expand=True)
        self.pool_tree.bind("<<TreeviewSelect>>", self._on_pool_select)

        form = ttk.LabelFrame(frame, text="编辑 / 新增", padding=8)
        form.pack(fill="x", pady=(8, 0))

        self.entries = {}
        fields = (
            ("pool_name", "标的池名称", 18),
            ("max_symbols", "可交易股票数", 8),
            ("buy_amount", "单只买入金额", 12),
            ("take_profit", "止盈(%)", 8),
            ("stop_loss", "止损(%)", 8),
            ("trail_trigger", "回落触发(%)", 9),
            ("trail_drawdown", "回落幅度(%)", 9),
            ("blk_file", "板块文件", 16),
        )
        # 每行 4 组（标签 + 输入框），共两行，避免表单过宽
        for index, (key, title, width) in enumerate(fields):
            row, col = divmod(index, 4)
            ttk.Label(form, text=title).grid(
                row=row, column=col * 2, sticky="w", padx=(0, 4), pady=3
            )
            entry = ttk.Entry(form, width=width)
            entry.grid(row=row, column=col * 2 + 1, sticky="w", padx=(0, 20), pady=3)
            entry.bind("<KeyRelease>", self._mark_form_dirty)
            self.entries[key] = entry

        buttons = ttk.Frame(form)
        buttons.grid(row=2, column=0, columnspan=8, sticky="w", pady=(10, 0))
        ttk.Button(buttons, text="保存 / 更新", command=self._save_pool).pack(
            side="left"
        )
        ttk.Button(buttons, text="清空表单（新增）", command=self._clear_form).pack(
            side="left", padx=8
        )
        ttk.Button(buttons, text="删除选中池", command=self._delete_pool).pack(
            side="left"
        )
        ttk.Button(buttons, text="选择板块文件", command=self._choose_blk_file).pack(
            side="left", padx=8
        )
        ttk.Label(
            buttons,
            text="止盈/止损支持 8 、8% 、0.08 三种写法（1 表示 100%）",
            foreground="#888",
        ).pack(side="left", padx=12)

        self._clear_form()

    def _build_positions_tab(self):
        frame = self.tab_positions
        self.position_summary = ttk.Label(frame, text="持仓汇总: -")
        self.position_summary.pack(anchor="w", pady=(0, 6))

        toolbar = ttk.Frame(frame)
        toolbar.pack(fill="x", pady=(0, 6))
        ttk.Label(toolbar, text="加入标的池：目标池").pack(side="left")
        self.pool_choice = ttk.Combobox(toolbar, state="readonly", width=16)
        self.pool_choice.pack(side="left", padx=6)
        ttk.Button(toolbar, text="加入选中股票",
                   command=self._add_positions_to_pool).pack(side="left")
        ttk.Label(toolbar,
                  text="可按住 Ctrl / Shift 多选；会同步追加到该池的通达信 .blk，避免盘前被覆盖",
                  foreground="#666").pack(side="left", padx=8)

        columns = (
            "pool",
            "symbol",
            "volume",
            "sellable",
            "volume_today",
            "cost",
            "price",
            "fpnl",
            "fpnl_pct",
            "tp",
            "sl",
            "updated",
        )
        titles = (
            "池",
            "代码",
            "持仓",
            "可卖",
            "今仓",
            "成本",
            "现价",
            "浮盈",
            "浮盈%",
            "止盈价",
            "止损价",
            "更新时间",
        )
        widths = (90, 120, 80, 80, 80, 80, 80, 90, 80, 90, 90, 140)
        self.position_tree = ttk.Treeview(frame, columns=columns, show="headings",
                                          selectmode="extended")
        for col, title, width in zip(columns, titles, widths):
            self.position_tree.heading(col, text=title)
            self.position_tree.column(col, width=width, anchor="center")
        self.position_tree.pack(fill="both", expand=True)
        self.position_tree.tag_configure("profit", foreground="#c0392b")
        self.position_tree.tag_configure("loss", foreground="#1e8449")

        ttk.Label(
            frame,
            text="止盈价 = 成本 × (1 + 止盈%)；止损价 = 成本 × (1 - 止损%)。"
            "收盘价触价即按市价单卖出，同时叠加 5 分钟 MA5 死叉 MA20 的卖出信号。可卖 = 当日可卖股数（受 T+1 约束，今仓当天不可卖）；今仓 = 当日买入股数。",
            foreground="#666",
            wraplength=1000,
        ).pack(anchor="w", pady=(6, 0))

    def _build_logs_tab(self):
        frame = self.tab_logs
        panes = ttk.PanedWindow(frame, orient="vertical")
        panes.pack(fill="both", expand=True)

        top = ttk.LabelFrame(panes, text="成交记录", padding=4)
        columns = (
            "ts",
            "pool",
            "symbol",
            "side",
            "volume",
            "price",
            "amount",
            "reason",
        )
        titles = ("时间", "池", "代码", "方向", "数量", "价格", "金额", "原因")
        widths = (140, 90, 110, 60, 80, 80, 110, 220)
        self.trade_tree = ttk.Treeview(top, columns=columns, show="headings", height=8)
        for col, title, width in zip(columns, titles, widths):
            self.trade_tree.heading(col, text=title)
            self.trade_tree.column(col, width=width, anchor="center")
        self.trade_tree.pack(fill="both", expand=True)
        panes.add(top, weight=3)

        bottom = ttk.LabelFrame(
            panes, text="事件日志（池上限、T+1、订阅失败、参数变更等）", padding=4
        )
        columns = ("ts", "level", "pool", "symbol", "message")
        titles = ("时间", "级别", "池", "代码", "内容")
        widths = (140, 70, 90, 110, 620)
        self.event_tree = ttk.Treeview(
            bottom, columns=columns, show="headings", height=8
        )
        for col, title, width in zip(columns, titles, widths):
            self.event_tree.heading(col, text=title)
            self.event_tree.column(
                col, width=width, anchor="w" if col == "message" else "center"
            )
        self.event_tree.tag_configure("WARN", foreground="#b9770e")
        self.event_tree.tag_configure("ERROR", foreground="#c0392b")
        self.event_tree.pack(fill="both", expand=True)
        panes.add(bottom, weight=2)

    def _build_statusbar(self):
        bar = ttk.Frame(self.root, padding=(12, 0, 12, 8))
        bar.pack(fill="x")
        self.status = ttk.Label(bar, text="就绪", foreground="#666")
        self.status.pack(side="left")
        ttk.Button(bar, text="立即刷新", command=self.refresh_all).pack(side="right")

    # ---------- 刷新 ----------

    def _tick(self):
        self.refresh_all()
        self.root.after(REFRESH_MS, self._tick)

    def refresh_all(self):
        try:
            positions = self.store.read_positions()
            account = self.store.read_account()
            pool_sizes = self.store.get_meta("pool_sizes", {}) or {}
            held_counts = {}
            for row in positions:
                pool = row.get("pool") or ""
                if not pool or int(row.get("volume") or 0) <= 0:
                    continue
                held_counts[pool] = held_counts.get(pool, 0) + 1
            self._refresh_pool_choices([p["pool_name"] for p in self.store.load_pools()])
            self._refresh_pools(pool_sizes, held_counts)
            self._refresh_positions(positions)
            self._refresh_account(positions, account)
            self._refresh_logs()
            self._refresh_equity()
            self.status.configure(
                text="已刷新 %s" % datetime.now().strftime("%H:%M:%S")
            )
        except Exception as exc:  # DB 被占用等情况不让界面崩
            self.status.configure(text="刷新失败: %s" % exc, foreground="#c0392b")

    def _refresh_pools(self, pool_sizes, held_counts=None):
        # 表单已改动或焦点在输入框里时，不重建表格：重建会触发选中回填，把输入冲掉
        if self._is_form_dirty() or self._focus_in_form():
            return

        rows = self.store.load_pools()
        snapshot = tuple(
            (
                r["pool_name"],
                int(r["max_symbols"]),
                float(r["buy_amount"]),
                float(r["take_profit"]),
                float(r["stop_loss"]),
                float(r.get("trail_trigger") or 0),
                float(r.get("trail_drawdown") or 0),
                (r.get("blk_file") or "").strip(),
            )
            for r in rows
        )
        sizes = tuple(sorted((pool_sizes or {}).items()))
        held = tuple(sorted((held_counts or {}).items()))
        if (snapshot == self._pool_cache and sizes == self._sizes_cache
                and held == self._held_cache):
            return  # 数据没变化，保持原表格与选中状态，不产生选中事件

        self._pool_cache = snapshot
        self._sizes_cache = sizes
        self._held_cache = held

        selected = self.pool_tree.selection()
        keep = selected[0] if selected else None
        self._refreshing = True
        try:
            self.pool_tree.delete(*self.pool_tree.get_children())
            for idx, pool in enumerate(rows):
                name = pool["pool_name"]
                self.pool_tree.insert(
                    "",
                    "end",
                    iid=name,
                    values=(
                        name,
                        pool["max_symbols"],
                        fmt_money(pool["buy_amount"]),
                        fmt_percent(pool["take_profit"]),
                        fmt_percent(pool["stop_loss"]),
                        (pool_sizes or {}).get(name, " "),
                        (held_counts or {}).get(name, 0),
                        fmt_percent_optional(pool.get("trail_trigger")),
                        fmt_percent_optional(pool.get("trail_drawdown")),
                        pool.get("blk_file") or "",
                    ),
                    tags=(self._zebra_tag(idx),),
                )
            if keep and keep in self.pool_tree.get_children():
                self.pool_tree.selection_set(keep)
        finally:
            self._refreshing = False

    def _form_values(self):
        """当前表单的六个字段值。"""
        return tuple(self.entries[key].get() for key in
                     ("pool_name", "max_symbols", "buy_amount", "take_profit",
                      "stop_loss", "trail_trigger", "trail_drawdown", "blk_file"))

    def _is_form_dirty(self):
        """表单是否被改过：键盘标记或与回填快照不一致（覆盖粘贴、输入法输入）。"""
        if self._form_dirty:
            return True
        if self._form_baseline is None:
            return False
        return self._form_values() != self._form_baseline

    def _set_status(self, text, color="#666"):
        """安全更新状态栏：界面还没建完时不报错。"""
        status = getattr(self, "status", None)
        if status is not None:
            status.configure(text=text, foreground=color)

    def _focus_in_form(self):
        """焦点是否落在参数表单的输入框里。"""
        try:
            widget = self.root.focus_get()
        except Exception:
            return False
        return widget in self.entries.values()

    def _mark_form_dirty(self, _event=None):
        """用户开始改动表单：停掉表格自动重建，并提示未保存。"""
        if not self._form_dirty:
            self._form_dirty = True
            self._set_status("参数已修改，尚未保存（改完点“保存 / 更新”）", "#b9770e")

    def _refresh_pool_choices(self, names):
        """刷新目标池下拉，尽量保留用户已选的值。"""
        names = list(names or [])
        current = self.pool_choice.get()
        if tuple(names) != tuple(self.pool_choice.cget("values") or ()):
            self.pool_choice["values"] = names
        if current in names:
            self.pool_choice.set(current)
        elif names:
            self.pool_choice.set(names[0])
        else:
            self.pool_choice.set("")

    def _add_positions_to_pool(self):
        """把持仓表选中的股票加入目标池：追加 .blk + 请求策略合并写入。"""
        symbols = sorted(self.position_tree.selection())
        if not symbols:
            messagebox.showwarning("提示", "请先在持仓表里选中要加入的股票（可 Ctrl/Shift 多选）")
            return
        pool = (self.pool_choice.get() or "").strip()
        if not pool:
            messagebox.showwarning("提示", "请先选择目标标的池")
            return
        pools = {p["pool_name"]: p for p in self.store.load_pools()}
        if pool not in pools:
            messagebox.showwarning("提示", "目标池 %s 不存在，请先保存该池参数" % pool)
            return

        blk = (pools[pool].get("blk_file") or "").strip() or (pool + ".blk")
        tdx_dir = (self.store.get_meta("tdx_dir") or TDX_DIR_DEFAULT).strip()
        path = resolve_blk_path(tdx_dir, blk)
        note = ""
        added = existed = 0
        if path:
            try:
                added, existed = append_symbols(path, symbols)
            except Exception as exc:
                note = "；写入 .blk 失败: %s" % exc
        else:
            note = "；未找到 %s，明天盘前同步会被覆盖" % blk
        expected = pool + ".blk"
        if path and os.path.basename(path).lower() != expected.lower():
            note = ("；注意板块文件是 %s（与池名 %s 不一致）"
                    % (os.path.basename(path), expected))

        self.store.set_meta("pool_add_request",
                            {"ts": time.time(), "pool": pool, "symbols": symbols})
        self._set_status(
            "已提交 %d 只 -> 池 %s（.blk 新增 %d、跳过 %d）%s；策略 3 秒内生效"
            % (len(symbols), pool, added, existed, note)
        )

    def _refresh_positions(self, positions):
        kept = set(self.position_tree.selection())
        self.position_tree.delete(*self.position_tree.get_children())
        total_fpnl = 0.0
        for index, row in enumerate(positions):
            fpnl = float(row.get("fpnl") or 0)
            total_fpnl += fpnl
            tag = "profit" if fpnl >= 0 else "loss"
            self.position_tree.insert(
                "",
                "end",
                values=(
                    row.get("pool") or "-",
                    row.get("symbol"),
                    row.get("volume"),
                    row.get("sellable"),
                    row.get("volume_today"),
                    fmt_money(row.get("cost")),
                    fmt_money(row.get("price")),
                    fmt_money(fpnl),
                    fmt_percent(row.get("fpnl_pct")),
                    fmt_money(row.get("tp_price")),
                    fmt_money(row.get("sl_price")),
                    row.get("updated_at") or "-",
                ),
                iid=row.get("symbol"),
                tags=(self._zebra_tag(index), tag),
            )
        alive = set(self.position_tree.get_children())
        if kept:
            restore = [sym for sym in kept if sym in alive]
            if restore:
                self.position_tree.selection_set(restore)
        self.position_summary.configure(
            text="持仓汇总: %d 只 ｜ 合计浮盈 %s"
            % (len(positions), fmt_money(total_fpnl))
        )

    def _refresh_account(self, positions, account):
        if account:
            self.labels["nav"].configure(text=fmt_money(account.get("nav")))
            self.labels["available"].configure(text=fmt_money(account.get("available")))
            self.labels["market_value"].configure(
                text=fmt_money(account.get("market_value"))
            )
            self.labels["updated"].configure(text=account.get("updated_at") or "-")
        self.labels["count"].configure(text=str(len(positions)))
        self.labels["fpnl"].configure(
            text=fmt_money(sum(float(r.get("fpnl") or 0) for r in positions))
        )

        last = self.store.get_meta("last_snapshot")
        if not last:
            self.heartbeat.configure(text="心跳: 策略未写入状态", foreground="#c0392b")
            return
        try:
            age = (
                datetime.now() - datetime.strptime(last, "%Y-%m-%d %H:%M:%S")
            ).total_seconds()
        except ValueError:
            age = 0
        if age > STALE_SECONDS:
            self.heartbeat.configure(
                text="心跳: %s（%d 秒未更新，策略可能未运行）" % (last, age),
                foreground="#c0392b",
            )
        else:
            self.heartbeat.configure(text="心跳: %s" % last, foreground="#1e8449")

    # ---------- 资金曲线 ----------

    EQUITY_HINT = "暂无每日权益记录：策略运行后会每天自动写入，盘中反复刷新为最新值"
    EQUITY_EMPTY = "还没有数据。启动 main.py（或等盘前 09:15 / 收盘 15:05 的自动记录）后这里会自动出图。"

    def _build_equity_tab(self):
        frame = self.tab_equity

        head = ttk.Frame(frame)
        head.pack(fill="x", pady=(0, 8))
        self.equity_stat = ttk.Label(
            head, text="最新权益 -", font=("Microsoft YaHei UI", 11, "bold")
        )
        self.equity_stat.pack(side="left")
        self.equity_range = ttk.Label(head, text="", foreground="#888")
        self.equity_range.pack(side="left", padx=12)
        ttk.Button(head, text="刷新曲线", command=self._refresh_equity).pack(side="right")

        self.equity_canvas = tk.Canvas(
            frame,
            background="#ffffff",
            highlightthickness=1,
            highlightbackground="#d8dee7",
            height=380,
        )
        self.equity_canvas.pack(fill="both", expand=True)
        self.equity_canvas.bind("<Configure>", self._on_equity_resize)
        self.equity_canvas.bind("<Motion>", self._on_equity_hover)
        self.equity_canvas.bind("<Leave>", lambda _event: self._clear_equity_hover())

        self._equity_rows = []
        self._equity_points = []
        self._equity_fingerprint = None
        self._equity_resize_job = None

    def _on_equity_resize(self, _event=None):
        if self._equity_resize_job:
            try:
                self.root.after_cancel(self._equity_resize_job)
            except Exception:
                pass
        self._equity_resize_job = self.root.after(120, self._draw_equity_curve)

    def _refresh_equity(self, force=False):
        """数据没变就不重绘，避免 2 秒刷新导致曲线闪烁。"""
        try:
            rows = self.store.read_equity(365)
        except Exception as exc:
            self.equity_stat.configure(text="读取权益失败: %s" % exc)
            return
        fingerprint = (
            len(rows),
            (rows[-1].get("date"), rows[-1].get("nav")) if rows else None,
        )
        if not force and fingerprint == self._equity_fingerprint and self._equity_points:
            return
        self._equity_fingerprint = fingerprint
        self._equity_rows = rows
        self._draw_equity_curve()

    def _draw_equity_curve(self):
        canvas = self.equity_canvas
        canvas.delete("all")
        self._equity_points = []

        width = max(canvas.winfo_width(), 320)
        height = max(canvas.winfo_height(), 220)
        rows = self._equity_rows or []
        navs = [float(row.get("nav") or 0) for row in rows]

        if not rows:
            self.equity_stat.configure(text="最新权益 -")
            self.equity_range.configure(text="")
            canvas.create_text(
                width / 2,
                height / 2,
                text=self.EQUITY_EMPTY,
                fill="#8899aa",
                font=self.UI_FONT,
                width=width - 80,
            )
            return

        latest = navs[-1]
        change = latest - navs[0]
        pct = (change / navs[0] * 100) if navs[0] else 0.0
        self.equity_stat.configure(
            text="最新权益 %s（%s）" % (fmt_money(latest), rows[-1].get("date"))
        )
        self.equity_range.configure(
            text="记录 %d 天｜%s → %s｜累计 %+.2f（%+.2f%%）"
            % (len(rows), rows[0].get("date"), rows[-1].get("date"), change, pct)
        )

        left, right, top, bottom = 82, 28, 26, 36
        plot_w = max(width - left - right, 20)
        plot_h = max(height - top - bottom, 40)
        low, high = min(navs), max(navs)
        if high <= low:
            pad = max(abs(high) * 0.01, 1.0)
            low, high = low - pad, high + pad
        else:
            margin = (high - low) * 0.12
            low, high = low - margin, high + margin

        def y_of(value):
            return top + plot_h - (value - low) / (high - low) * plot_h

        def x_of(index):
            if len(navs) == 1:
                return left + plot_w / 2.0
            return left + plot_w * index / float(len(navs) - 1)

        for step in range(5):
            value = low + (high - low) * step / 4.0
            y = y_of(value)
            canvas.create_line(left, y, left + plot_w, y, fill="#eef2f7")
            canvas.create_text(
                left - 8,
                y,
                text=fmt_money_short(value),
                anchor="e",
                fill="#8899aa",
                font=("Microsoft YaHei UI", 8),
            )
        canvas.create_line(left, top, left, top + plot_h, fill="#d8dee7")
        canvas.create_line(left, top + plot_h, left + plot_w, top + plot_h, fill="#d8dee7")

        points = [(x_of(index), y_of(value)) for index, value in enumerate(navs)]
        self._equity_points = [
            (points[i][0], points[i][1], rows[i].get("date"), navs[i])
            for i in range(len(points))
        ]

        if len(points) >= 2:
            area = [points[0][0], top + plot_h]
            for x, y in points:
                area.extend([x, y])
            area.extend([points[-1][0], top + plot_h])
            canvas.create_polygon(area, fill="#eaf3ff", outline="")
            flat = []
            for x, y in points:
                flat.extend([x, y])
            canvas.create_line(*flat, fill="#1f6fd0", width=2)

        if len(points) <= 90:
            for x, y in points:
                canvas.create_oval(x - 2, y - 2, x + 2, y + 2, fill="#1f6fd0", outline="")

        x_last, y_last = points[-1]
        canvas.create_oval(
            x_last - 4, y_last - 4, x_last + 4, y_last + 4, outline="#c0392b", width=1
        )
        anchor = "e" if x_last > left + plot_w * 0.7 else "w"
        canvas.create_text(
            x_last - 8 if anchor == "e" else x_last + 8,
            max(y_last - 12, top + 8),
            text=fmt_money(latest),
            anchor=anchor,
            fill="#c0392b",
            font=("Microsoft YaHei UI", 8, "bold"),
        )

        count = len(rows)
        label_count = min(8, count)
        if count <= 1:
            indexes = [0]
        else:
            indexes = sorted(
                {
                    int(round(i * (count - 1) / float(max(label_count - 1, 1))))
                    for i in range(label_count)
                }
            )
        for index in indexes:
            canvas.create_text(
                x_of(index),
                top + plot_h + 16,
                text=str(rows[index].get("date") or "")[5:],
                fill="#8899aa",
                font=("Microsoft YaHei UI", 8),
            )

    def _clear_equity_hover(self):
        try:
            self.equity_canvas.delete("equity_hover")
        except Exception:
            pass

    def _on_equity_hover(self, event):
        self._clear_equity_hover()
        if not self._equity_points:
            return
        nearest = min(self._equity_points, key=lambda item: abs(item[0] - event.x))
        x, _y, date, nav = nearest
        canvas = self.equity_canvas
        canvas.create_line(
            x, 26, x, max(canvas.winfo_height() - 36, 40), fill="#c7d6e8", dash=(3, 3),
            tags="equity_hover",
        )
        canvas.create_text(
            min(max(x, 90), canvas.winfo_width() - 90),
            12,
            text="%s  %s" % (date, fmt_money(nav)),
            fill="#23364a",
            font=("Microsoft YaHei UI", 8),
            tags="equity_hover",
        )

    def _refresh_logs(self):
        self.trade_tree.delete(*self.trade_tree.get_children())
        for index, row in enumerate(self.store.read_trades(100)):
            self.trade_tree.insert(
                "",
                "end",
                values=(
                    row.get("ts"),
                    row.get("pool"),
                    row.get("symbol"),
                    row.get("side"),
                    row.get("volume"),
                    fmt_money(row.get("price")),
                    fmt_money(row.get("amount")),
                    row.get("reason") or "",
                ),
                tags=(self._zebra_tag(index),),
            )

        self.event_tree.delete(*self.event_tree.get_children())
        for index, row in enumerate(self.store.read_events(100)):
            level = row.get("level") or "INFO"
            self.event_tree.insert(
                "",
                "end",
                values=(
                    row.get("ts"),
                    level,
                    row.get("pool") or "",
                    row.get("symbol") or "",
                    row.get("message") or "",
                ),
                tags=(self._zebra_tag(index), level if level in ("WARN", "ERROR") else ""),
            )

    # ---------- 参数编辑 ----------

    def _choose_tdx_dir(self):
        current = self.tdx_entry.get().strip() or TDX_DIR_DEFAULT
        path = filedialog.askdirectory(title="选择通达信板块目录（T0002/blocknew）",
                                       initialdir=current)
        if path:
            self.tdx_entry.delete(0, "end")
            self.tdx_entry.insert(0, path)
            self._save_tdx_dir()

    def _save_tdx_dir(self):
        path = self.tdx_entry.get().strip()
        self.store.set_meta("tdx_dir", path)
        count = len(list_blk_files(path))
        self.tdx_hint.configure(
            text=("已保存，目录内 %d 个 .blk" % count) if count else "已保存，但没找到 .blk 文件"
        )
        self._set_status("通达信目录已保存: %s" % path)

    def _request_tdx_sync(self):
        self.store.set_meta("tdx_sync_request", time.time())
        self._set_status("已请求策略同步标的池，约 3 秒内生效（看策略事件日志）")

    def _choose_blk_file(self):
        tdx_dir = self.tdx_entry.get().strip() or TDX_DIR_DEFAULT
        path = filedialog.askopenfilename(
            title="选择该池对应的通达信板块文件",
            initialdir=tdx_dir,
            filetypes=[("通达信板块文件", "*.blk"), ("所有文件", "*.*")],
        )
        if path:
            self.entries["blk_file"].delete(0, "end")
            self.entries["blk_file"].insert(0, path.replace(chr(92), "/").split("/")[-1])
            self._mark_form_dirty()

    def _on_pool_select(self, _event=None):
        if self._refreshing:
            return  # 自动刷新重建表格触发的选中事件，不要覆盖用户正在输入的内容
        selection = self.pool_tree.selection()
        if not selection:
            return
        name = selection[0]
        if name == self._loaded_pool:
            return  # 选中的还是当前载入的池，不回填（避免刷新恢复选中时冲掉输入）
        for pool in self.store.load_pools():
            if pool["pool_name"] == name:
                self.entries["pool_name"].delete(0, "end")
                self.entries["pool_name"].insert(0, pool["pool_name"])
                self.entries["max_symbols"].delete(0, "end")
                self.entries["max_symbols"].insert(0, str(pool["max_symbols"]))
                self.entries["buy_amount"].delete(0, "end")
                self.entries["buy_amount"].insert(0, "%.0f" % float(pool["buy_amount"]))
                self.entries["take_profit"].delete(0, "end")
                self.entries["take_profit"].insert(
                    0, "%.2f" % (float(pool["take_profit"]) * 100)
                )
                self.entries["stop_loss"].delete(0, "end")
                self.entries["stop_loss"].insert(
                    0, "%.2f" % (float(pool["stop_loss"]) * 100)
                )
                self.entries["blk_file"].delete(0, "end")
                self.entries["blk_file"].insert(0, pool.get("blk_file") or "")
                self.entries["trail_trigger"].delete(0, "end")
                self.entries["trail_trigger"].insert(
                    0, "%.2f" % (float(pool.get("trail_trigger") or 0) * 100)
                )
                self.entries["trail_drawdown"].delete(0, "end")
                self.entries["trail_drawdown"].insert(
                    0, "%.2f" % (float(pool.get("trail_drawdown") or 0) * 100)
                )
                self._form_dirty = False
                self._form_baseline = self._form_values()
                self._loaded_pool = name
                self._set_status("已载入池 %s 的参数" % name)
                break

    def _clear_form(self):
        defaults = {
            "pool_name": "池A",
            "max_symbols": "3",
            "buy_amount": "10000",
            "take_profit": "8",
            "stop_loss": "4",
            "trail_trigger": "0",
            "trail_drawdown": "0",
            "blk_file": "",
        }
        for key, value in defaults.items():
            self.entries[key].delete(0, "end")
            self.entries[key].insert(0, value)
        self._form_dirty = False
        self._form_baseline = self._form_values()
        self._loaded_pool = None
        self._set_status("已清空表单，输入新池参数后点保存")

    def _save_pool(self):
        name = self.entries["pool_name"].get().strip()
        if not name:
            messagebox.showwarning("提示", "标的池名称不能为空")
            return
        try:
            max_symbols = int(float(self.entries["max_symbols"].get()))
            buy_amount = float(self.entries["buy_amount"].get())
            take_profit = parse_percent(self.entries["take_profit"].get())
            stop_loss = parse_percent(self.entries["stop_loss"].get())
            trail_trigger = parse_percent(self.entries["trail_trigger"].get() or "0")
            trail_drawdown = parse_percent(self.entries["trail_drawdown"].get() or "0")
        except ValueError:
            messagebox.showwarning(
                "提示", "数字格式不对，请检查可交易数、金额、止盈止损"
            )
            return
        if max_symbols < 1 or buy_amount <= 0:
            messagebox.showwarning("提示", "可交易数需 ≥1，买入金额需 >0")
            return
        if not (0 < take_profit < 1) or not (0 < stop_loss < 1):
            messagebox.showwarning("提示", "止盈/止损需在 0~100% 之间")
            return
        if (trail_trigger > 0) != (trail_drawdown > 0):
            messagebox.showwarning(
                "提示", "回落止盈需同时填写「回落触发%」与「回落幅度%」；两者都为 0 表示不启用"
            )
            return
        if trail_trigger > 0 and trail_drawdown >= trail_trigger:
            messagebox.showwarning("提示", "回落幅度需小于回落触发（例如 5% / 4%）")
            return

        self.store.upsert_pool(
            {
                "pool_name": name,
                "max_symbols": max_symbols,
                "buy_amount": buy_amount,
                "take_profit": take_profit,
                "stop_loss": stop_loss,
                "trail_trigger": trail_trigger,
                "trail_drawdown": trail_drawdown,
                "blk_file": self.entries["blk_file"].get().strip(),
            }
        )
        self._pool_cache = None      # 失效快照，下一轮刷新重建表格
        self._form_dirty = False
        self._form_baseline = self._form_values()
        self._loaded_pool = name
        self.refresh_all()
        messagebox.showinfo(
            "已保存", "池 %s 参数已保存，策略将在 30 秒内自动生效" % name
        )

    def _delete_pool(self):
        selection = self.pool_tree.selection()
        if not selection:
            messagebox.showwarning("提示", "请先选中要删除的池")
            return
        name = selection[0]
        if not messagebox.askyesno(
            "确认删除",
            "删除池 %s 的参数？\n（只删策略侧参数，终端里的标的池不受影响）" % name,
        ):
            return
        self.store.delete_pool(name)
        if name == self._loaded_pool:
            self._loaded_pool = None
        self._pool_cache = None
        self.refresh_all()


def main():
    parser = argparse.ArgumentParser(description="多池策略控制台")
    parser.add_argument(
        "--db", default=None, help="状态库路径，默认 TRADER_STATE_DB 或同目录 trader_state.db"
    )
    args = parser.parse_args()

    store = Store(args.db or db_path(BASE_DIR))
    root = tk.Tk()
    try:
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
    except tk.TclError:
        pass
    ConsoleApp(root, store)
    root.mainloop()


if __name__ == "__main__":
    main()
