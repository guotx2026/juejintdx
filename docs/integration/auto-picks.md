# 自动选股接入说明（五级漏斗 + ZTHC 旧链路）

> 接入对象：用户现有的「自动选股」程序。以工作台 `app.py` + `pool_engine.py` 的五级漏斗为真实口径；
> 旧 `run_daily.py` / `ZTHC.blk` 保留为独立批次，不与漏斗混算。
> 代码：`auto_picks.py`、`scripts/pick_stats.py`、`scripts/diagnose_auto_picks.py`、
> `readside/picks_refresh.py`（Web 触发导入）
> 测试：`tests/test_auto_picks.py`、`tests/test_picks_refresh.py`

---

## 0. 一句话

工作台每天把股票依次推进「HXCB 候选 → HLCH 回落 → SLCH 缩量 → GZCH 关注」五级漏斗，
四个个股池是**累计口径**；本项目把“某票某天处在第几层”落库，并提供收益、漏斗转化率和
可选进池开关（默认关闭）。旧 `run_daily.py` 的 ZTHC 结果单独存，不混算。

---

## 1. 两条链路

| 链路 | `batch` | 来源 | 用途 |
|---|---|---|---|
| 工作台五级漏斗 | `funnel` | `T0002\blocknew\{HXCB,HLCH,SLCH,GZCH}.blk`、`选股输出\2~5_*.ebk`、`data.db` | 真实工作台口径，进池开关默认取这一条 |
| 旧盘后选股 | `zthc` | `报告\YYYYMMDD.md`、`历史\YYYYMMDD_涨停回踩.blk`、`ZTHC.blk` | 保留历史，不与漏斗混算 |
| 盘中信号 | `intraday` | `日志\盘中信号_*.log`、工作台 `signals/signal` | 盘中触发记录，独立统计 |

`RMBK` / `1_热门板块.ebk` 是**板块指数**（881xxx），不是个股，单独存 `board_snapshots`，
不进入个股漏斗和进池。

---

## 2. 五级漏斗口径（现状）

### 2.1 层级与累计关系

`pool_engine.pools()` 用 `level` 表示“当天走到最深一层”：

| 层级 | `level` | `level_rank` | 对应文件 |
|---|---|---|---|
| 候选池 | `candidate` | 0 | `HXCB.blk` / `2_候选池.ebk` |
| 回落池 | `pullback` | 1 | `HLCH.blk` / `3_回落池.ebk` |
| 缩量池 | `shrink` | 2 | `SLCH.blk` / `4_缩量池.ebk` |
| 关注池 | `focus` | 3 | `GZCH.blk` / `5_关注池.ebk` |

四个池是累计的：进缩量池的票也在候选、回落池里；进关注池的票在四层里都有。
因此同一只票同一天只存**一条**最深层级记录，需要浅层名单时按 `level_rank >= N` 反推。
例：`level=shrink` 表示它同时在候选、回落、缩量三层。

`funnel_snapshots` 另存每日各层的**累计数量**（含 0），用于算转化率，避免“没有记录”
被误当成“当天 0 只”。

### 2.2 工作台参数（`data.db` 的 `param` 表）

当前压缩包实测：

| 参数 | 值 | 来源 |
|---|---:|---|
| `win` | 5 | `param` |
| `vol_avg` | 0.85 | `param` |
| `board_filter` | 1 | `param` |
| `vol_last` | 0.60 | `db.DEFAULTS` 默认 |
| `top_n` | 5 | `db.DEFAULTS` 默认 |
| `max_days` | 5 | `db.DEFAULTS` 默认 |
| `near_pct` | 1.5 | `db.DEFAULTS` 默认 |

`pick_params` 表按快照日保存**生效值**并标注 `source=param/default`，以后参数变了也能回溯。

### 2.3 数据文件与编码

| 文件 | 位置 | 格式 |
|---|---|---|
| 五个板块 | `D:\TradePrograms\new_tdx\T0002\blocknew\{RMBK,HXCB,HLCH,SLCH,GZCH}.blk` | ASCII、CRLF，每行「市场码+6 位代码」 |
| 选股输出 | `<自动选股目录>\选股输出\*.ebk` | 首行 `1|0|0|`，之后同样 7 位代码；`1_热门板块` 是 881xxx |
| 工作台库 | `<自动选股目录>\data.db` | SQLite，`signals`（或旧 `signal`）与 `param`，UTF-8 |
| 板块注册 | `T0002\blocknew\blocknew.cfg` | 120 字节定长记录、GBK，写板块名前会备份 |

市场码规则（按用户确认）：

- `60/68/11/13/50/51/56/58/90` 开头 → `1`（上海）
- `43/83/87/88/92` 开头 → `2`（北京）
- 其余 → `0`（深圳）

实际文件是 7 位「市场码+代码」时以首位市场码为准（`881xxx` 指数固定是 `1` 前缀）；
6 位裸代码按上面的规则推断。本项目解析 `.blk/.ebk` 时两种写法都接受。北交所（`2` 前缀）
会入库并计入漏斗，但 `tdx_blocks` 不支持映射为 `SHSE./SZSE.`，进池时会跳过并列出。

### 2.4 幂等与快照日

- `stock_picks` 唯一键 `(pick_date, code, batch)`，重复导入只更新、不重复。
- 同一票同一天在多个来源出现时，层级**只升不降**；`.ebk` 比 `.blk` 更深时以 `.ebk` 为准。
- 漏斗快照日默认取来源文件 **mtime 日期**（工作台写文件的时间），同一目录内日期不一致时
  取最新日期并跳过旧文件，同时在结果里告警。
- 需要回补/覆盖时显式传 `--date YYYYMMDD`；同一天重复导入幂等。
- 工作台 `signals` 按行内 `date` 入库，不跟快照日混。

---

## 3. 数据表

建在 `trader_state.db`（或 `TRADER_STATE_DB` 指向的库），首次 `import` 时自动建表/加列。

### 3.1 `stock_picks`

| 字段 | 含义 |
|---|---|
| `pick_date` | 快照日/信号日 `YYYYMMDD` |
| `code` / `symbol` | 6 位代码 / `SHSE.600000`、`SZSE.000001`（北交所为 NULL） |
| `name` / `market` | 名称 / 0 深、1 沪、2 北 |
| `entry_price` | 入选价：漏斗默认用当日收盘（`refresh` 从日线补）；盘中信号用触发价 |
| `board` | 板块（能从 `data.db`/TDX 名称缓存补到就填） |
| `trigger` | 如“漏斗/关注池(GZCH)”“ZTHC/全市场备选”“盘中信号/关注池命中” |
| `batch` | `funnel` / `zthc` / `intraday` |
| `level` / `level_rank` | 漏斗层级与 0~3 排序；ZTHC 为空 |
| `source` | `blocknew_blk` / `ebk` / `workbench_db` / `report` / `history_blk` / `intraday_log` |
| `raw_path` | 原始文件路径（漏斗取最深层的来源文件） |
| `payload` | 原始指标 JSON；漏斗含 `levels`（累计层级列表）与全部来源文件 |

### 3.2 其他表

| 表 | 内容 |
|---|---|
| `funnel_snapshots` | 每日 `candidate/pullback/shrink/focus` 累计数量、来源 JSON |
| `board_snapshots` | 每日 881xxx 热门板块指数（RMBK / 1_热门板块.ebk） |
| `pick_params` | 每日生效参数与来源（param/default） |
| `stock_pick_returns` | `(pick_id, horizon)` 的 1/3/5/10 日前向收益、浮盈、回撤 |
| `meta.auto_pick_feed` | 自动进池开关（默认不存在 = 关闭） |

---

## 4. 导入

```powershell
# 默认：五级 blk + 选股输出 ebk + ZTHC 报告/历史 + 盘中日志 + data.db signals/param
python scripts\pick_stats.py import `
  --dir "C:\Users\guotx\Documents\deepseekharness\自动选股" `
  --tdx "D:\TradePrograms\new_tdx"

# 只导漏斗，指定快照日（回补/重跑）
python scripts\pick_stats.py import `
  --blocknew-dir "D:\TradePrograms\new_tdx\T0002\blocknew" `
  --ebk-dir "C:\Users\guotx\Documents\deepseekharness\自动选股\选股输出" `
  --date 20261217 --no-feed

# 只解析不写库
python scripts\pick_stats.py import --dir ... --dry-run
```

行为：

- `--dir` 不存在/为空时跳过旧链路，但仍可只导 `--blocknew-dir`。
- `--picker-db` 不传时自动找 `<dir>\data.db`；`--ebk-dir` 不传时自动找 `<dir>\选股输出`。
- `--tdx` 用于补股票名称、板块名称；不传时按 `TDX_HOME`、`meta.tdx_dir`、默认路径依次找。
- `--no-feed` 保证即使开关打开也不投递（回补历史时建议加）。
- 导入只读原程序文件，不改 `ZTHC.blk`、`data.db`、计划任务。
- 失败/缺失来源会在 `warnings` 里列出，不会静默跳过。

> 注意：五级 `.blk` / `.ebk` 没有日期字段，默认依赖文件 mtime。复制/解压后 mtime 可能变化，
> 历史回补请显式 `--date`。

---

## 5. 自动进池开关（默认关闭）

### 5.1 默认值与来源

`meta.auto_pick_feed`：

| 键 | 默认 | 说明 |
|---|---|---|
| `enabled` | `false` | 总开关；不存在也视为关闭 |
| `pool` | `""` | 目标池名，必须已存在 |
| `source` | `focus` | `focus`=GZCH（默认），`shrink`=SLCH |
| `max_age_days` | `3` | 快照日距最新交易日超过该值不投递 |

关闭时：`import` 只落库，不写 `meta.pool_request`，不改池、不触发买入。

### 5.2 命令

```powershell
python scripts\pick_stats.py feed status
python scripts\pick_stats.py feed enable --pool 池C                 # 默认 focus(GZCH)
python scripts\pick_stats.py feed enable --pool 池C --source shrink # 改 SLCH
python scripts\pick_stats.py feed apply --dry-run
python scripts\pick_stats.py feed apply --wait 5
python scripts\pick_stats.py feed disable
```

### 5.3 行为与影响

1. `import` 成功后（未加 `--no-feed`）自动 `feed_apply`。
2. 取**最新漏斗快照日**的代码：
   - `focus`：只取 `level_rank>=3`（GZCH）
   - `shrink`：取 `level_rank>=2`（SLCH+GZCH，累计口径）
   - 最新快照日该层为 0 时返回 `no_picks`，**不回退旧日期**，避免把昨天的票再买一次。
3. 转成 `SHSE./SZSE.` 后写一条 `meta.pool_request`（`action=add`, `source=auto_picks`）。
4. 策略运行中约 3 秒内消费：合并进终端标的池，并通过现有 `tdx_blocks.append_symbols`
   追加到该池 `.blk`；事件日志记「池 X 新增 N 只」。
5. **只追加、不删除**；旧票不会自动移出，建议用专用池。
6. **过期保护**：有日线按交易日算，无日线按自然日算；超过 `max_age_days` 返回 `stale`，不写。
7. 北交所代码跳过并在 `skipped_codes` 列出。
8. 不会读取/投递 `zthc` 或 `intraday` 批次，旧链路与漏斗完全分开。

> 默认关闭是硬约束：选股进池会直接扩大可买范围，属于资金相关取舍。必须显式 `feed enable`。

---

## 6. 收益与漏斗转化率统计

### 6.1 收益口径

以 `stock_picks.entry_price` 为基准，取入选日后第 1/3/5/10 个交易日（以 `600000` 日线为日历）：

| 指标 | 定义 |
|---|---|
| 区间涨跌 | 第 N 日收盘 / 入选价 − 1 |
| 胜率 | 区间涨跌 > 0 的占比 |
| 命中率 | 区间最高价 / 入选价 − 1 ≥ `--target`（默认 2%） |
| 平均最大浮盈 | 区间最高价 / 入选价 − 1 的均值 |
| 平均最大回撤 | `min(0, 区间最低价 / 入选价 − 1)` 的均值 |
| 平均峰值回撤 | 区间内峰值→谷值的最大回撤均值（日线高低点，保守） |

- 漏斗入选价默认用快照日收盘（`refresh` 补），不是实际成交价。
- 盘中信号用触发价。
- `zthc` / `intraday` 与 `funnel` 分开统计，不混算。
- 每周期 `n < --min-samples`（默认 5）只报 `n`，不算均值。

### 6.2 漏斗转化率口径

`funnel_snapshots` 每日累计数量：

```
candidate >= pullback >= shrink >= focus
候选→回落 = pullback / candidate
回落→缩量 = shrink / pullback
缩量→关注 = focus / shrink
候选→关注 = focus / candidate
```

- 输出每日各层数量、区间合计转化率、按月的合计转化率。
- 有候选的交易日少于 `--min-days`（默认 5）时只报数量，转化率返回
  `status=insufficient_data`，不硬算。
- 完全没导入过漏斗时提示“还没有漏斗快照”。

### 6.3 命令

```powershell
# 先算收益（需要本地日线）
python scripts\pick_stats.py refresh --tdx "D:\TradePrograms\new_tdx" --batch funnel

# 收益 + 漏斗（默认 batch=None 时包含 funnel）
python scripts\pick_stats.py stats --batch funnel --group-by level
python scripts\pick_stats.py stats --batch funnel --from 2026-12-01 --to 2026-12-31
python scripts\pick_stats.py stats --batch zthc
python scripts\pick_stats.py stats --batch funnel --level focus --refresh --tdx "D:\TradePrograms\new_tdx"
```

输出关键字段：

```json
{
  "status": "ok",
  "catalog": {"total_picks": 5, "by_batch": {"funnel": 5}, "by_level": {"focus": 2}},
  "horizons": {"1": {"status": "ok", "n": 2, "avg_return_pct": 2.5, "hit_rate_pct": 50.0}},
  "funnel": {
    "status": "ok",
    "days": 5,
    "counts": {"candidate": 50, "pullback": 26, "shrink": 12, "focus": 4},
    "conversion": {"candidate_to_pullback_pct": 52.0, "candidate_to_focus_pct": 8.0},
    "by_month": {"202612": {"days": 5, "counts": {}}}
  }
}
```

---

## 7. `run_daily.py` 为什么从 12-1 起没再写 `ZTHC.blk`

### 7.1 只读诊断结论（基于压缩包日志）

| 日期 | 日志事实 | 结果 |
|---|---|---|
| 2026-12-01 | 15:46 数据日 20261201，严格 0、放宽 0，最终 0，**已写入 ZTHC 0 只** | 板块被写成空文件 |
| 2026-12-02 | 放宽 7 只，5 分钟复核异常 7 只（“5分钟数据未同步(2026-11-25)”） | 退出码 3，不覆盖 |
| 2026-12-03 | 放宽 13 只，5 分钟异常（11-25） | 退出码 3 |
| 2026-12-04 | 放宽 16 只，5 分钟异常（12-03） | 退出码 3 |
| 2026-12-07/08/10/11/14/15/16/17 | 每天都“5分钟数据未同步(11-25/12-03/12-14/15)” | 退出码 3 |
| 2026-12-09 | 日线最新 20261208，等到 17:17 仍未更新 | 退出码 2 |

结论：

1. **主因是通达信 5 分钟数据没有继续更新**（`vipdoc/*/fzline/*.lc5` 停在 11-25/12-03/12-14/15），
   `run_daily.py` 的 5 分钟复核失败后按设计返回 3，**不覆盖** `ZTHC.blk`。
2. 12-1 本身不是“没写”，而是“写了 0 只”，所以板块变成空；之后一直保留这个空/旧结果。
3. 12-9 另有日线滞后（退出码 2），属于数据下载问题，不是代码/参数问题。
4. 计划任务每天都在 15:46 或 16:01 左右启动并写日志，说明**任务本身在跑**；
   参数 `win/vol_*` 也只影响选股结果，不会导致“完全不写”。
5. `报告` 在 12-1 后不再新增，是因为 5 分钟复核失败在写报告之前就返回了。

最可能的具体原因（按概率）：

- 通达信「盘后数据下载」没有勾选 **5 分钟线**，或下载任务失败/被杀；
- 通达信数据目录换过，`fzline` 不是当前根目录；
- TDX 客户端未登录/未收盘下载，`lc5` 只更新到某个旧日期；
- 磁盘/权限问题导致 `lc5` 无法写入（较少见，日志会表现为所有票都旧）。

### 7.2 只读排查脚本

```powershell
python scripts\diagnose_auto_picks.py `
  --picker-dir "C:\Users\guotx\Documents\deepseekharness\自动选股" `
  --tdx "D:\TradePrograms\new_tdx"

# 机器可读
python scripts\diagnose_auto_picks.py --picker-dir ... --tdx ... --json
```

检查项：

- TDX 根目录/`blocknew`/`vipdoc` 是否存在；
- `lday/*.day` 最新日期、`fzline/*.lc5` 最新日期（判断 5 分钟是否落后）；
- `ZTHC.blk` 是否存在、多少只、mtime 是否落后最新日线；
- 最近一次 `run_*.log` 尾部与关键词（5 分钟/日线/异常）；
- `报告/历史/盘中日志` 最新文件；
- `选股输出/*.ebk` 数量与 mtime；
- `data.db` 的 `signals`、`param`、`pool_snapshot`；
- `blocknew.cfg` 是否注册「涨停回踩」等板块；
- `task*.xml` 里的 Python/工作目录是否存在（只读解析，不执行/不注册任务）。

脚本**只读**：不写文件、不写库、不启动/停止/注册计划任务、不改 `ZTHC.blk`。

### 7.3 建议的处理顺序（需用户确认后操作）

1. 打开通达信 → 盘后数据下载 → 勾选 5 分钟线，确认下载完成；
2. 跑一次 `diagnose_auto_picks.py`，看 `fzline` 最新日期是否追上日线；
3. 手动跑一次原 `run_daily.py`（不改任务），确认日志出现“已写入通达信”；
4. 再让本项目 `import`，把当天漏斗/ZTHC 记录补进来。

不要为了“让它写”而改退出码逻辑或强制 `--force`；那会把旧数据当成当天数据。

---

## 8. 已知限制

1. **5 分钟数据缺失时原程序不会覆盖板块**：这是它的保护逻辑，不是 bug；接入侧只能诊断，不能替它修数据。
2. **文件没有日期字段**：漏斗 blk/ebk 依赖 mtime；复制/解压后需要 `--date` 回补。
3. **累计口径反推**：只存最深一层，浅层数量按 `level_rank >= N` 反推；如果原程序某天只写浅层文件，深层数量为 0。
4. **北交所**：入库但不映射 `SHSE./SZSE.`，进池跳过。
5. **入选价不是成交价**：漏斗用快照日收盘，盘中信号用触发价；实际收益还受滑点/手续费影响。
6. **进池只追加**：不删除旧票、不改池名额/金额/止盈止损；如需“每日替换”要扩展 `pool_request`。
7. **只读本地日线**：`refresh` 不联网补数据；没有日线就明确报数据不足。
8. **`ZTHC` 与 `funnel` 不可混算**：批次不同，统计时必须 `--batch` 区分。
9. **RMBK 只存指数**：不进入个股转化率和进池。
10. **未改原程序**：Python 路径、计划任务、输出目录、`data.db`、`.blk` 写入方式保持原样。

---

## 9. 测试

```powershell
python -m unittest tests.test_auto_picks -v
python -m unittest discover -s tests -q
```

覆盖：五级层级合并/累计计数、`.ebk` 加深 `.blk` 层级、幂等导入、RMBK 板块、
`signals`/`signal` 双表名、param 生效值与默认值、ZTHC 独立批次、前向收益/回撤、
漏斗转化率与样本不足、进池默认关闭/focus/shrink/过期/dry-run、CLI JSON。

---

## 10. 需要用户拍板的点

1. **进池目标池与参数**：专用池名、`max_symbols/buy_amount/take_profit/stop_loss`；
   默认关闭，确认前不会开。
2. **进池来源**：默认 `focus(GZCH)`；是否切 `shrink(SLCH)`（范围更大、更早）。
3. **追加还是每日替换**：当前只追加；若要每天只保留当日层，需要扩展 `pool_request` 协议。
4. **快照日约定**：是否接受“按文件 mtime”作为默认日期；回补时是否统一用 `--date`。
5. **历史漏斗数据**：目前只能从当前 blk/ebk 导入当天；若需要历史每日层级，需要原工作台
   `pool_snapshot` 表（压缩包中为空），是否允许后续从它回补。
6. **诊断后的数据修复**：是否要调整通达信盘后下载/5 分钟线设置（本项目不自动改）。
7. **计划任务**：是否新增 `JuejinPickImport` 定时导入；不加则手动 `import`。

---

## 11. 打开选股页自动导入（v0.2）

### 11.1 触发方式

- 前端每次切到「选股」页签时调用一次 `POST /api/picks/refresh`（异步，不阻塞首屏，
  不触发另外三个页签的任何请求）。
- 接口只允许**本机回环**来源调用（`127.0.0.1` / `::1`），非本机返回 403；
  不接受任何路径参数，目录只取配置。
- 成功后前端重新拉 `/api/picks`、`/api/funnel`、`/api/pick-stats`；失败只显示状态，
  **保留页面原有数据**，不清空、不回退成 0。
- 右上角轻量状态：`同步中…` / `已更新 HH:MM:SS` / `已是最新` / `同步失败（保留原数据）`；
  `busy` 显示“同步中…（其他任务）”，`skipped` 显示“未同步”并带配置提示。

### 11.2 配置

| 变量 | 含义 | 缺省 |
|---|---|---|
| `PICKER_DIR` | 自动选股程序目录（含 `报告/历史/日志/选股输出/data.db`） | 部署文档现网路径 `C:\Users\guotx\Documents\deepseekharness\自动选股` |
| `PICKER_TDX` | 通达信根目录（补名称/板块名） | 部署文档现网路径 `D:\TradePrograms\new_tdx` |
| `PICKER_AUTO_IMPORT` | 自动导入开关，`0/false/off/no` 关闭 | 打开 |

目录不存在或未配置时返回 `skipped` 并在 `message` 里提示该设哪个变量；
代码里没有接受任意外部路径的入口。

### 11.3 接口行为矩阵

| `status` | 触发条件 | `imported` | 前端表现 |
|---|---|---:|---|
| `ok` | 子进程导入成功 | 解析条数 | `已更新 HH:MM:SS`，随后重拉三个接口 |
| `cached` | 距上次成功 <60 秒且来源文件 mtime/大小未变 | 0 | `已是最新` |
| `busy` | 已有导入进程（原子锁被占用） | 0 | `同步中…（其他任务）`，不排队 |
| `skipped` | 开关关闭 / 目录缺失或不存在 | 0 | `未同步` + 配置提示 |
| `error` | 超时（>120 秒）、子进程非 0 退出、输出不可解析、启动失败 | 0 | `同步失败（保留原数据）` |

响应固定含 `{status, imported, duration_ms, message}`；`error` 的 `message` 带
stderr/stdout 尾部（最多 800 字符），便于排查但不刷屏。

### 11.4 节流与单飞

- **节流**：记录“上次成功时间 + 来源指纹”。指纹由 `data.db`、`ZTHC.blk`、`选股输出/*.ebk`、
  `报告/*.md`、`历史/*.blk`、`日志/盘中信号_*.log`、`T0002\blocknew\{HXCB,HLCH,SLCH,GZCH,RMBK}.blk`
  的相对路径 + mtime(ns) + size 组成。60 秒内且指纹不变直接 `cached`；文件变了则立即放行。
  状态只在 Web 进程内存里，重启后首次打开会重新导入一次（幂等）。
- **单飞**：系统临时目录下的原子锁文件（按状态库路径哈希命名，`O_CREAT|O_EXCL`）。
  拿不到锁立即返回 `busy`，不排队、不等待；锁超过 150 秒视为残留并自动清理。

### 11.5 子进程与只读边界

- 命令固定为列表参数，无 shell、无字符串拼接：
  `sys.executable scripts/pick_stats.py import --dir <PICKER_DIR> --tdx <PICKER_TDX> --db <状态库>`。
- Web 进程所有 SQLite 连接仍是 `mode=ro` + `PRAGMA query_only=ON`；
  写库只发生在子进程，Web 不持有写连接。
- 子进程超时 120 秒；超时/失败不会破坏已有表数据，下一次读取仍走原只读路径。

### 11.6 与策略写库并发

- 状态库由策略侧使用 WAL + `busy_timeout=8000ms`；读侧仍只读、`busy_timeout=200ms`。
- 导入是短事务，正常在秒级完成；与策略写库撞车时，SQLite 会按 `busy_timeout` 重试，
  超过后导入子进程报错 → 接口返回 `error`，页面保留原数据。
- **失败重试策略**：不做后台自动重试风暴。下一次切回选股页（受 60 秒节流）或手工
  `python scripts\pick_stats.py import ...` 即可；`busy` 时等当前导入结束再进页面。
- 不建议把 `PICKER_DIR` 指到网络盘/同步盘，也不要在盘中高频刷新页面强推导入。

### 11.7 关闭自动导入

```powershell
# 关闭：启动 Web 前设置，接口固定返回 skipped，前端显示“未同步”
$env:PICKER_AUTO_IMPORT = "0"
# 恢复
Remove-Item Env:PICKER_AUTO_IMPORT
```

关闭后所有导入行为回到手工命令；`/api/picks`、`/api/funnel`、`/api/pick-stats` 读取不受影响。

### 11.8 测试

```bash
python -m unittest tests.test_picks_refresh -v
```

覆盖：配置缺省与开关、目录缺失 `skipped`、query 路径被忽略、非本机 403、
成功导入并读回、60 秒节流与 mtime 变更放行、锁占用 `busy`、导入失败保留原数据、
带日志前缀/嵌套 JSON 的输出解析、并发两请求一 `ok` 一 `busy`。
全部用临时目录造 `.blk/.ebk`，不依赖真实 Windows 路径。
