# 需求 v0.1 开发落地范围判断（v3 · 产品三点已拍板）

> 基线：`master@743777f` 之后的 `0ed1a2a`，需求 [requirements.md](./requirements.md)，原型 [prototype.html](./prototype.html)。
> v3 变更：按产品 2026-12-17 三点拍板更新——① 允许 `main.py` 最小补丁；②「已核对」落为登记脚本的核对标记；③ `equity` 三列改为接口提供、读侧计算。

## 0. 结论摘要

| 问题 | 结论 |
| --- | --- |
| **P0 是否闭合** | **闭合**。14 条 P0 全部有数据出处，无一条需要降级验收 |
| 代价 | 必须实施 §4 的策略侧最小补丁（7 个字段 + 状态键），并接受"首日无昨收""曲线需 2 个交易日"两个**数据就绪**前置（不是范围缺口） |
| 关键路径 | M7 补丁 ∥ M1 数据接入 → M2 口径 → M3 接口/SSE → M4 前端接线 → M9 验收 |
| 工作量 | **总量不变（中）**；内部结构 ±2 个百分点，补丁与核对标记各 +1~2pp，读侧与接口各 −1pp |
| 阻塞项 | 无外部审批阻塞；只剩两个实施细节（名称来源、上线基准日），不阻塞开工 |

### 0.1 三条拍板的落地含义

| 拍板 | 落地含义 |
| --- | --- |
| ① 允许 `main.py` 最小补丁 | 只加落库字段与状态上报；下单、卖出判定、订阅、名额、T+1、冷却**一律不碰**。清单见 §4 |
| ②「已核对」用可执行信号 | 登记脚本/CSV 导入成功后写当日核对标记；页面只读。推荐复用 `meta` 键，零建表（§3.2） |
| ③ `equity` 三列读侧算 | `net_flow / cum_net_flow / adjusted_nav` 不进表，接口返回；FR-B1 ⑤ 措辞改为"接口提供"（§5.2） |

## 1. 需求全景（P0 / P1 与原文一致）

| 场景 | P0 | P1 | 原型专用 |
| --- | --- | --- | --- |
| A 实时持仓/盈亏 | A1、A2、A3、A4、**A7** | A5、A6 | — |
| B 资金曲线 | B1、B2、B5、**B7** | B3、B4、B6 | — |
| C 策略状态 | C1、C2 | C3、C4、C5 | — |
| 非功能 | NFR-01、NFR-04 | NFR-02、NFR-03 | PT-01、PT-02 |

P0 共 14 条（含原型 PT 两条，不进入产品）。

## 2. FR-A7 双口径核对

### 2.1 账户口径

```
adjusted_nav   = nav − cum_net_flow
今日盈亏(账户) = 当前 adjusted_nav − 上一交易日 adjusted_nav
               ≡ nav_t − nav_{t−1} − net_flow_t
```

- `cum_net_flow` 从**基准日**起算（首个 equity 记录日的前一交易日），之前的历史出入金不追溯。
- 盘中 `nav` 取 `account.nav`，不得用"可用 + 市值"估算（FR-A1 ④）。
- 上一交易日取 `equity` 表中今天之前最近一条，**不能按日历推**（节假日会错）。
- 无上一交易日或当日未核对 → `—` / `待核对`，不得按 0。

### 2.2 持仓口径

```
今日盈亏(持仓) = (price − prev_close) × (volume − volume_today)     ← 昨仓
              + (price − cost)       × volume_today                ← 今仓
今日已实现盈亏与费用：不进入该列，只在账户口径体现（原文 ④）
```

补丁新增的 `pnl_basis` 用于声明该行实际用的基准，避免页面"看起来有数、其实降级"：

| `pnl_basis` | 含义 |
| --- | --- |
| `prev_close` | 正常，昨收可用 |
| `cost` | 全为今仓，用买入成本替昨收 |
| `mixed` | 昨仓 + 今仓并存，两段分别计算（原型未覆盖的场景） |
| `missing` | 昨收缺失，该行今日盈亏显示 `—` |

### 2.3 原文未覆盖、已在实现口径中补齐的 5 点

| # | 问题 | 处理 |
| --- | --- | --- |
| F1 | 混合持仓（昨仓 + 今仓）原型会算错 | 按 `volume_today` 拆两段，`pnl_basis=mixed` |
| F2 | 顶部总权益原型用 `可用+市值` 估算 | 接口直接返回 `account.nav` |
| F3 | 原型"上一交易日"只跳周末 | 一律查 `equity` 前一条 |
| F4 | "已核对"无判定信号 | 已拍板：登记脚本写核对标记（§3.2） |
| F5 | 历史 equity 会让基准日过前 | 上线首日固定 `flow_base_date`，并补录最近 N 天 |

## 3. FR-B7 净入金与核对标记

### 3.1 登记口径（不变）

| 要点 | 约定 |
| --- | --- |
| 方向 | `direction = DEPOSIT / WITHDRAW`，`amount` 恒为正 |
| 归属 | `trade_date`（交易日期），不引入到账日，避免口径分叉 |
| 来源 | `source`（`script` / `csv:<文件名>`）+ `note` |
| 汇总 | `net_flow = ΣDEPOSIT − ΣWITHDRAW`；`cum_net_flow` 为基准日后累计 |
| 写入 | **脚本 / CSV 导入；页面零写入口** |
| 纠错 | `deleted_at` 软删除，不物理删 |

### 3.2 「已核对」的可执行实现（推荐：零建表）

登记脚本每次运行成功后，写一个 `meta` 键：

```
meta["cash_flow_check:<trade_date>"] = {
  "checked_at":   "2026-12-17 15:06:12",
  "source":       "script" | "csv:flows_20261217.csv",
  "rows":         2,              // 当日登记笔数，0 也是有效结果
  "net_flow":     20000.00,
  "cum_net_flow": 20000.00,       // 核对时按当前 cash_flows 计算的累计
  "base_date":    "2026-06-17",
  "rows_added":   1,
  "rows_skipped": 1               // 幂等跳过的重复笔数
}
```

页面判定（只读）：

| 条件 | 展示 |
| --- | --- |
| 当日键存在，且 `cum_net_flow` 与当前实时计算值一致（差 ≤ 0.01） | 已核对 |
| 当日键存在，但实时 `cum_net_flow` 与记录值不一致 | **待核对**（核对后有人改过 `cash_flows`，附图/表可下钻） |
| 当日键不存在 | **待核对**（脚本当日未跑） |

这样能明确区分"当天确实没有出入金"（`rows=0` 且有键）与"还没登记"（无键），正好满足 FR-A7 ⑥、FR-B7 ④。

**更简方案对比**（都在可执行范围内）：

| 方案 | 成本 | 取舍 |
| --- | --- | --- |
| **A. `meta` 键（推荐）** | ~30 行脚本 + 1 次读 | 零建表、零迁移；按日期保留历史；已能满足判定与对账 |
| B. 独立 `cash_flow_check` 表 | 多一张表 + DDL | 便于 SQL 直接查历史核对记录；当前无此需求 |
| C. 只记"最后导入时间"单键 | 最少 | 无法按日判定，跨日会误报，**不可靠** |

### 3.3 脚本必备能力

1. CSV 列固定 `trade_date,direction,amount,note,source`，金额 > 0、方向枚举校验。
2. **幂等**：同 `(trade_date, direction, amount, note)` 视为重复，默认跳过并计数（写进 `rows_skipped`）。
3. `--dry-run`：输出将写入笔数、对 `cum_net_flow` 的影响。
4. 成功后才写核对键；失败不写，页面保持"待核对"。
5. `--gen-name-map`：顺带生成 `symbol_name.json`（见 §4.5），与出入金无关但同一脚本入口。

## 4. 策略侧最小补丁范围清单

### 4.1 允许改动的文件（仅这两个）

| 文件 | 改动 | 边界 |
| --- | --- | --- |
| `state_store.py` | `positions` 加两列 `prev_close REAL`、`pnl_basis TEXT`；`SCHEMA` 加 `cash_flows` 建表；沿用现有 `ALTER TABLE ADD COLUMN` 迁移 | 只加不删；不改现有函数签名与语义 |
| `main.py` | 常量区开关、`init()` 状态上报、`_snapshot()` 字段落库、收盘/盘前写昨收映射、`on_bar()` 只记录内存时间戳 | 见 4.3 禁止清单 |

`console.py` **零改动**：新键与 `last_snapshot` 并存，旧控制台继续可读。

### 4.2 新增列与 meta 键（完整清单）

| 位置 | 字段 / 键 | 类型 | 写入时机 | 语义 |
| --- | --- | --- | --- | --- |
| `positions` | `prev_close` | REAL | 每轮 `_snapshot` | 上一交易日收盘价；缺失为 NULL |
| `positions` | `pnl_basis` | TEXT | 每轮 `_snapshot` | `prev_close` / `cost` / `mixed` / `missing` |
| `meta` | `prev_close_map` | JSON | 收盘定格 + 盘前补齐 | `{symbol: {date, close}}`，重启可恢复 |
| `meta` | `heartbeat_at` | TEXT | 每轮 `ui_refresh`（3s） | 心跳；与快照是否成功无关 |
| `meta` | `snapshot_ok` | JSON `0/1` | 每轮 `_snapshot` | 本轮持仓与资金是否都取到 |
| `meta` | `snapshot_ok_at` | TEXT | 成功轮次 | 最后一次成功快照时间 |
| `meta` | `last_bar_at` | TEXT | timer 从 `context.last_bar_ts` 落库 | 最后一根 bar 时间，**不新增行情请求** |
| `meta` | `mode` | TEXT | `init` | `live` / `sim` / `backtest` |
| `meta` | `strategy_status` | JSON | `init` + 变化时 | `strategy_id / account_masked / started_at / version / mode` |
| `meta` | `last_snapshot` | TEXT | 保留 | 与 `heartbeat_at` 同值，供旧控制台 |
| 新表 | `cash_flows` | — | 脚本写，策略只建不写 | `trade_date, direction, amount, note, source, created_at, deleted_at` |

> `mode` 单独成键便于页面直接展示；`strategy_status` 只放不常变的静态信息，避免每 3 秒重写整块 JSON。

### 4.3 禁止改动的路径（评审逐条对照）

| 类别 | 禁止内容 |
| --- | --- |
| 交易分支 | `_entry_signal`、`_try_buy`、`_try_exit`、`_sell`、`_trail_exit`、`_buy_pool_and_prices`、`_exit_prices` |
| 下单与账户 | `_order_volume`、`_account_obj`、`run()` 参数、`OrderType_Market`、保护价、手续费/滑点设置 |
| 持仓与名额 | `_pool_held_symbols`、`_rebuild_holdings_from_positions`、名额判定、T+1、`exit_cooldown`、`POSITION_SYNC_GRACE_SECONDS` 逻辑 |
| 订阅与标的池 | `_subscribe_symbols`、`_load_universe`、`_sync_universe_from_tdx`、`_maybe_handle_*` |
| 执行模型 | 禁止新增线程、禁止网络/HTTP 调用、禁止 import 界面代码、禁止在 `on_bar` 内新增任何 DB 写入 |
| 参数 | 不改 `PARAM_RELOAD_SECONDS / SNAPSHOT_SECONDS / UI_REFRESH_MS` 的默认值 |

### 4.4 实施约束

1. **总开关**：`UI_EXPORT = True`，可用环境变量 `UI_EXPORT=0` 一键关闭全部新增写入，出问题立即回退且不影响策略。
2. **失败隔离**：新增写入全部包在现有 `try/except` 内，失败只写 event，不重试、不阻塞。
3. **不加查询**：`prev_close` 来自收盘时已缓存的 `holding.last_price`；`last_bar_at` 来自 `on_bar` 写入的上下文变量。整条补丁**不新增任何行情/资金请求**。
4. **昨收取数**：收盘 15:05 把各持仓 `last_price` 落 `prev_close_map`（带交易日）；次日 09:15 对缺失项用日线补齐（分片限速），仍缺失则 `pnl_basis=missing`。
5. **写放大**：每轮只多写 2 个列 + 1 个心跳键，`_snapshot` 仍是 O(持仓数) 的一次 `executemany`。

### 4.5 不进补丁的补数项

| 项 | 来源 | 原因 |
| --- | --- | --- |
| `name`（名称） | 离线 `symbol_name.json`，登记脚本生成 | 不占策略订阅、不改策略；A 股约 5 千条、约 150KB |
| `cash_flows` 数据 | 登记脚本 / CSV | 产品已明确界面只读 |
| 净入金三列 | 读侧计算 | 拍板③ |

## 5. 数据落地

### 5.1 缺口已全部有出处

| 文档要求 | 现库 | 补齐方式 | 状态 |
| --- | --- | --- | --- |
| `positions`：名称 / 昨收 / 今日盈亏 | 缺 | 名称离线映射；昨收补丁；今日盈亏读侧算 | ✅ |
| `account`：nav / available / mv | 已有 | — | ✅ |
| `equity`：net_flow / cum / adjusted_nav | 缺列 | 接口计算（拍板③） | ✅ |
| `cash_flows` | 不存在 | 建表 + 登记脚本 | ✅ |
| `meta.heartbeat` | 实际为 `last_snapshot` | 补丁写 `heartbeat_at`，保留旧键 | ✅ |
| 策略 ID / 模式 / 账户 / 启动时间 / 最后 bar | 无 | `strategy_status` + `mode` + `last_bar_at` | ✅ |
| 订阅余量 / 检查项（P1） | 仅内存 | 暂不补，C3/C5 仍后放 | — |

### 5.2 `equity` 读侧计算（拍板③）

- 物理表**不加列**：`equity` 仍为 `date, nav, available, market_value, updated_at`。
- 接口返回时按 `cash_flows` 现算 `net_flow / cum_net_flow / adjusted_nav`；FR-B1 ⑤/⑥ 措辞改为"接口提供"。
- 收益：补录或作废出入金后，**历史曲线自动重算**，不会出现"表里存的和流水对不上"。
- 对账：`cum_net_flow` 与 `cash_flows` 同源，天然一致；不一致只可能来自核对标记与实际流水的时间差，由 §3.2 处理。
- 成本：每次曲线查询多一次小表聚合，毫秒级。

## 6. 接口清单（全只读）

**没有任何 POST/PUT/DELETE**；参数编辑与出入金录入都不在界面。

| 接口 | 对应 FR | 返回要点 | 通道 | 频率 |
| --- | --- | --- | --- | --- |
| `GET /api/v1/overview` | A1、A4、A7 | nav / available / mv / 浮盈 / 持仓数 / 账户今日盈亏（金额+%）/ 数据时间 / 新鲜度 | SSE | 3s |
| `GET /api/v1/positions` | A2、A3、A7 | 名称、prev_close、today_pnl、pnl_basis、风控状态、池外标记、合计 | SSE | 3s |
| `GET /api/v1/equity?range=30\|90\|365\|all` | B2、B3、B4、B5、B6 | adjusted_nav 点集、▲▼、区间收益/回撤/天数、最近 8 日、核对状态 | 轮询 | 30~60s |
| `GET /api/v1/cash-flows` | B7 | 流水只读列表 + 累计净入金 + 核对标记 | 轮询 | 60s |
| `GET /api/v1/status` | C1、C2、C3、C5 | 四态、心跳年龄、策略 ID/模式/账户/启动/最后 bar、snapshot_ok、池与订阅 | SSE | 3s |
| `GET /api/v1/events?level=` | C4 | 倒序事件 + 级别筛选 | 轮询 | 5s |
| `GET /api/v1/pools` | C3 | 池参数（只读）、成分数、持仓数、满员 | 轮询 | 30s |
| `GET /api/v1/stream` | 全局 | SSE：`snapshot` / `patch` / `heartbeat` | — | 变化即推 |
| `GET /api/v1/health` | 部署 | 存活、库可读、数据年龄、snapshot_ok | 轮询 | 30s |

实时策略：SSE 优先（单向、自动重连、实现轻），推送频率以策略 3 秒快照为上限；日频数据轮询；前端渲染节流 1 秒，保留 2 秒轮询兜底。

## 7. NFR-01：不影响交易效率

### 7.1 只读可从连接层硬保证（已实测）

| 方式 | 结果 |
| --- | --- |
| `file:...?mode=ro` | 可读；写入报 `attempt to write a readonly database`（写进程在线时同样成立） |
| `PRAGMA query_only=1` | 同样阻断写入 |
| `immutable=1` | **不可用**，会忽略 WAL 未检查点数据，读到旧结构 |

建议 `mode=ro` + `query_only=1` 双保险；库不要放只读网络盘（WAL 只读依赖 `-shm` 可映射）。

### 7.2 补丁对交易路径的影响评估

| 项 | 结论 |
| --- | --- |
| 新增请求 | 0（不调 `get_cash` / `get_history` / 行情接口） |
| `on_bar` 新增 I/O | 0（只写内存时间戳，落库在 timer） |
| `_snapshot` 增量 | +2 列 +1 键，仍是一次 `executemany`，预计 P99 增量 < 5ms |
| 新增线程 | 无（SDK 单线程约束不变） |
| 开关 | `UI_EXPORT=0` 可整体关闭 |

验收指标：`_snapshot` P99 < 50ms；开/关页面对 bar 处理与信号到下单的延迟差异 < 5ms；首屏 ≤ 2s；排序 ≤ 200ms；365 点重绘无卡顿。

## 8. 工作量重算

### 8.1 模块占比（v3）

| # | 模块 | 对应 FR | 规模 | 占比 |
| --- | --- | --- | --- | --- |
| M1 | 只读数据接入（`mode=ro`、视图、字段映射、脱敏、时区） | NFR-01/04 | M | 14% |
| M2 | 口径计算（基准日、cum、adjusted、双口径、`pnl_basis`、核对、新鲜度/心跳四态） | A1/A3/A4/A7、B1/B2/B4/B5/B7 | M~L | 24% |
| M3 | API + SSE（快照组装、变化检测、推送节流、重连、兜底轮询） | A1/A2/B2/C1、NFR-02 | M | 17% |
| M4 | 前端接线（mock→真实、删模拟时钟/断线、静默更新、四态、闪烁、空态） | A1/A2/A4/C1/C2 | M | 15% |
| M5 | 前端交互回归（原型已实现，接数据后回归） | A5/A6/B3/B6/C4 | S | 7% |
| M6 | 出入金脚本 + CSV 导入 + 核对标记 + 对账报告 | B7 | S~M | 7% |
| **M7** | **策略最小补丁**（2 列 + 7 键 + 昨收映射 + 开关） | A2/A7/C1/C2 | S~M | **9%** |
| M8 | 部署守护（bat、端口、只读账号、开机自启、回滚） | NFR-03 | S | 3% |
| M9 | 验收联调（逐条 FR、200 行/3s、首屏 2s、1366 复测） | 全部 | M | 4% |

### 8.2 与 v2 对比

| 模块 | v2 | v3 | 变化原因 |
| --- | --- | --- | --- |
| M1 数据接入 | 15% | 14% | `pnl_basis` / `snapshot_ok` 减少读侧兜底推断 |
| M2 口径 | 25% | 24% | 同上，降级分支改为读显式字段 |
| M3 API/SSE | 18% | 17% | 字段语义确定，聚合逻辑变直接 |
| M4 前端 | 15% | 15% | 不变 |
| M5 交互回归 | 7% | 7% | 不变 |
| M6 脚本 | 6% | 7% | +核对标记写入、幂等计数、对账报告 |
| M7 补丁 | 7% | **9%** | 字段由 2 个扩到 7 个键 + 状态 JSON + 昨收映射 |
| M8 部署 | 3% | 3% | 不变 |
| M9 验收 | 4% | 4% | 不变 |

**总量：不变，仍为「中」。** 结构上是把 ~4 个百分点从"读侧猜"搬到"策略侧写 + 脚本写"，换来 P0 完全闭合、页面无需猜测数据是否降级。

### 8.3 关键路径变化

| | v2 | v3 |
| --- | --- | --- |
| 起点 | 卡在"是否允许改策略文件"审批 | **无审批阻塞** |
| 序列 | M7 → M2 → M3 → M4 | **M7 ∥ M1 → M2 → M3 → M4 → M9** |
| 并行度 | 低（M7 未定，M2 无法定稿） | 高：M7 与 M1/M6 可三人并行 |
| 新增约束 | — | **日历依赖**：补丁上线后需 1 个交易日产生 `prev_close`，2 个交易日才有可画曲线 |

关键路径上少了一个外部等待、多了一个日历窗口；后者是观察期，不是工作量。

## 9. P0 闭合判断（逐条）

| P0 | 数据出处 | 结论 |
| --- | --- | --- |
| A1 账户概览 | `account.nav` + `equity` 前一条 + `cash_flows` | ✅ |
| A2 持仓表 | `positions` + `name` 映射 + `prev_close`/`pnl_basis` | ✅ |
| A3 浮盈与风控价位 | `fpnl` / `tp_price` / `sl_price` | ✅ |
| A4 数据新鲜度 | `updated_at` + `snapshot_ok_at` | ✅ |
| A7 今日盈亏双口径 | 补丁字段 + `cash_flows` + 核对标记 | ✅（首日无昨收时显示 `—`，属设计内） |
| B1 收盘权益记录 | 现有 15:05 定格 + 接口计算三列 | ✅（按拍板③改口径） |
| B2 曲线绘制 | `equity` + `cash_flows` | ✅（需 ≥2 个交易日才有曲线） |
| B5 空数据/异常提示 | 前端 + 核对状态 | ✅ |
| B7 出入金登记 | 脚本/CSV + `cash_flow_check` 键 | ✅ |
| C1 运行状态总览 | `strategy_status` + `mode` + `last_bar_at` | ✅ |
| C2 心跳判定 | `heartbeat_at` + 60/180s 阈值 | ✅ |
| NFR-01 | 独立进程 + `mode=ro` + `query_only` | ✅ |
| NFR-04 | 零写接口 + 接口层脱敏 | ✅ |

**结论：闭合。** 残余只有两个数据就绪前置，不是范围缺口：

1. 上线首日 `prev_close_map` 为空 → 持仓今日盈亏显示 `—`，次日自动恢复。
2. 曲线至少需要 2 个交易日；首日只显示单点与提示（FR-B5 ② 已定义）。

## 10. 风险与前置验证

| # | 风险 | 状态 | 处理 |
| --- | --- | --- | --- |
| R1 | "不改策略文件"与 P0 冲突 | **已关闭** | 拍板①；按 §4 边界实施，`UI_EXPORT=0` 可回退 |
| R3 | "已核对"无判定信号 | **已关闭** | 拍板②；§3.2 用 `meta` 键 |
| R4 | 混合持仓未覆盖 | 待补验收 | 增加"昨仓 + 今仓并存"用例，校验 `pnl_basis=mixed` |
| R5 | 历史 equity 基准日过前 | 待处理 | 上线首日固定 `flow_base_date`，补录最近 N 天 |
| R2 | `prev_close` 取数方式 | 待验证 | 收盘 `last_price` 为主、盘前日线补齐；先仿真 dump 一次字段 |
| R6 | Windows 上只读打开 WAL | 待复测 | Linux 已验 `mode=ro` 可用；目标机复测 |
| R7 | 名称映射覆盖率 | 待验证 | 用真实持仓跑一次，缺失显示代码 |
| R8 | 除权除息日 `prev_close` 未复权 | 接受 | 低频；页面口径说明，后续按柜台校准 |

## 11. 落地顺序

1. **M1' 补丁**（可与数据接入并行）：`state_store` 加列建表 → `main.py` 写 7 个键 → 仿真跑一个交易日，核对 `snapshot_ok` / `heartbeat_at` / `prev_close_map`。
2. **M2' 数据与口径**：只读连接 + 视图 + 双口径 + 核对判定；命令行先验证数字对不对。
3. **M3' 接口与 SSE**：overview/positions/equity/status/events；先轮询后 SSE。
4. **M4' 前端接线**：mock→真实，删模拟时钟与断线按钮，接四态。
5. **M5' 脚本与部署**：出入金脚本、名称映射、bat 守护、逐条验收。
6. **M6' 观察**：连续 2 个交易日，核对今日盈亏双口径差异、曲线连续性与核对标记。

## 12. 遗留实施细节（不阻塞开工）

| # | 事项 | 建议 |
| --- | --- | --- |
| 1 | 名称来源未定 | 用登记脚本生成 `symbol_name.json`，Web 启动加载；缺失回退代码 |
| 2 | 上线基准日 | 首日设为首个 equity 记录日，写入 `meta.flow_base_date` 并锁定；后续变更需人工确认 |
| 3 | 盘中 `snapshot_ok=0` 的展示 | 建议在 A4 新鲜度旁加"取数失败"细分，避免把"没数据"误判为"策略没跑" |
