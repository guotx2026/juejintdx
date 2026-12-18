# 自动选股（涨停回踩）接入说明

> 接入对象：用户现有的「自动选股」程序（板块轮动 + 首板回踩）。
> 本文记录**现状说明**、**默认只读的接入方式**、**自动进池开关**、**成功率口径**与**已知限制**。
> 代码：`auto_picks.py`、`scripts/pick_stats.py`；测试：`tests/test_auto_picks.py`。

---

## 1. 现状说明（通读结论，未改动原程序）

### 1.1 选股逻辑一句话

每个交易日收盘后，先取通达信二级行业指数近 5 个交易日涨幅前 5 的板块，在板块成分股里找
「近 5 日内首板、首板后不再涨停、价格回落、成交量萎缩、5 分钟均线粘合后重新向上发散」的股票；
板块内一只都没有时，才放宽阈值扫全市场做备选。

### 1.2 筛选条件与参数

| 条件 | 板块内严格口径（`STRICT`） | 全市场备选（`LOOSE`） |
|---|---|---|
| 首板 | 最近 5 个交易日内首次涨停，此前 30 个交易日无涨停 | 同左 |
| 连板 | 首板后不再涨停 | 同左 |
| 回落 | 收盘较涨停收盘 −1.5% ~ −13%，且不破涨停前一日收盘 | −0.5% ~ −13% |
| 缩量 | 回调均量 ≤ 涨停日 65%，最新日 ≤ 60%，最低 ≤ 50% | 85% / 75% / 65% |
| 5 分钟 | MA5>MA10>MA20（MA10 允许低于 MA20 0.3% 内）、MA5 上翘、(MA5−MA20)/价 由收敛转扩张 ≥0.15%、价>MA5、首板以来三线最小间距 ≤0.6% | 同左 |
| 涨停幅度 | 主板 10%、创业板/科创板 20%、北交所 30%、ST 5% | 同左 |

参数落点：

| 文件 | 参数 |
|---|---|
| `screencore.py` | `STRICT` / `LOOSE`：首板窗口 `win=5`、`min_after=1`、`no_limit_before=30`、回落区间 `pb`、缩量阈值 `vol_avg/vol_last/vol_min` |
| `ma5.py` | `CONV_TOL=0.006`（三线粘合 0.6%）、`DIV_MIN=0.0015`（发散 0.15%）、`ALIGN_TOL=0.003`（MA10 容差 0.3%） |
| `run_daily.py` | `BLOCK_MAIN=("涨停回踩","ZTHC")`、`BLOCK_TOP5=("前5板块","Q5BK")`、`DAYS=5` |
| `pool_engine.py` | `TOP_N=5`、`WIN=10`、`NO_LIMIT_BEFORE=30`、`VOL_AVG_MAX=0.65`、`VOL_LAST_MAX=0.60`、`MA_BARS=96` |

### 1.3 运行频率 / 触发方式

Windows 计划任务（`task.xml` / `task_night.xml` / `task_morning.xml`）：

| 任务 | 时间 | 动作 |
|---|---|---|
| `AStockPick_Close` | 工作日 15:45 | `run_daily.py --wait 90`，收盘后第一轮 |
| `AStockPick_Night` | 工作日 21:30 | `run_daily.py --wait 90`，等通达信晚间数据下载完再跑 |
| `AStockPick_Morning` | 工作日 09:10 | `morning_refresh.ps1`：拉起选股台（`app.py`，端口 8765）并全量刷新 |

- **不是常驻进程**：盘后选股是一次性脚本；只有「选股台」`app.py` 是常驻 Web 服务（日线层 5 分钟、实时层盘中 5 秒/盘后 30 秒刷新）。
- 盘后脚本会等数据：日线没更新就每 2 分钟查一次，最多 90 分钟。
- 退出码：`0` 正常、`1` 异常、`2` 日线未更新到今天（不写板块）、`3` 5 分钟数据未同步（**不覆盖板块，保留上一次结果**）。

### 1.4 数据来源

| 数据 | 来源 | 说明 |
|---|---|---|
| 日线 `.day` | 本地通达信 `vipdoc/{sh,sz,bj}/lday/` | 选股主数据，不联网 |
| 5 分钟 `.lc5` | 本地通达信 `vipdoc/{sh,sz,bj}/fzline/` | 盘后 5 分钟复核；缺失会返回退出码 3 |
| 板块/成分/名称 | `T0002/hq_cache/tdxzs3.cfg`、`tdxhy.cfg`、`infoharbor_ex.code` | 均按 GBK 解码 |
| 盘中实时 | 腾讯 `qt.gtimg.cn` / `ifzq.gtimg.cn`，东财 `push2his` 兜底 | 仅选股台/盘中监控使用，`requests` 直连 |
| 持久化 | 脚本目录下 `data.db`（SQLite，WAL） | `track` / `signal` / `param` / `calendar` 等 |

默认通达信路径 `D:\TradePrograms\new_tdx`，可用环境变量 `TDX_HOME` 覆盖；程序本身不写死盘符以外的数据库，也不依赖网络，除非开启选股台/盘中监控。

### 1.5 输出：写哪个 `.blk`、格式与编码

| 位置 | 内容 |
|---|---|
| `T0002\blocknew\ZTHC.blk` | 通达信自定义板块「涨停回踩」，**每日覆盖**，主结果 |
| `T0002\blocknew\Q5BK.blk` | 通达信自定义板块「前5板块」，每日覆盖，5 个板块指数 |
| `T0002\blocknew\{RMBK,HXCB,HLCH,SLCH,GZCH}.blk` | 选股台五级流水线：热门板块/候选池/回落池/缩量池/关注池（盘中持续更新） |
| `报告\YYYYMMDD.md` | 当天板块排名、入选个股、筛选漏斗 |
| `历史\YYYYMMDD_涨停回踩.blk` | 每日主结果归档 |
| `日志\run_YYYYMMDD.log` | 盘后运行日志 |
| `选股输出\*.ebk` | 通达信板块导出格式，供选股台页面下载 |

`.blk` 格式：纯 ASCII、CRLF，每行「市场码 + 6 位代码」，`0` = 深市、`1` = 沪市，例如
`0002908`、`1688517`；没有表头。`blocknew.cfg` 是 120 字节定长记录、**GBK**，脚本会自动注册
板块名（写入前备份 `blocknew.cfg.bak_*`）。`.ebk` 首行是 `1|0|0|`，之后同样是 7 位代码。

### 1.6 日志与历史结果

- `报告\*.md`：本次压缩包中有 11 个交易日（2026-10-16 ~ 2026-12-01），其中 3 天有入选（2+2+1 只）。
- `历史\*_涨停回踩.blk`：11 个交易日归档；另有 2 个 `盘中信号_*.blk`。
- `日志\盘中信号_*.log`：2 天盘中信号（含触发时间、价格、MA5/10/20、粘合/发散、板块）。
- `data.db`：`track` 1364 条（failed 1230 / success 121 / tracking 13）、`signal` 80 条。
  **注意：`track` 是“候选池进入”级别的跟踪，不是最终入选名单**，不能与盘后结果混算。

### 1.7 依赖与特定路径

- `run_daily.py` / `screencore.py` / `ma5.py` / `tdx_local.py`：**纯标准库**（`struct`、`sqlite3`、`shutil`）。
- `app.py` / 选股台：`fastapi`、`uvicorn`、`requests`、`qrcode`（另需网络）。
- `push.py`：企业微信/Server酱/PushPlus，`push_config.json` 里有 webhook（敏感，未接入本项目）。
- 计划任务与 `.bat` 里写死了 `C:\Users\guotx\AppData\Local\Programs\Python\Python312\python.exe`
  和脚本绝对路径；换机器需要改任务 XML。
- 原程序会写自己的 `data.db`、`日志/`、`报告/`、`历史/`，运行方式不需要为本项目做任何改动。

### 1.8 现状风险（接入时要防的）

1. **退出码 3 会保留上一次的 `ZTHC.blk`**：如果当天 5 分钟数据没同步，板块里可能是旧票。
2. **数据滞后**：原程序自己的月报提到通达信日线曾滞后 1–3 天，导致候选池和建仓时点失真。
3. **`track.entry_price` 口径混**：早盘/盘中/盘后建仓的基准价不同，原程序自己的命中率也因此被复核过。
4. **报告只记录有结果的表**：无入选的日期只有漏斗，没有股票行；历史导入不能把“0 只”当成缺失。

---

## 2. 接入方案（默认只读）

### 2.1 数据流

```
原程序目录（只读）
  报告/YYYYMMDD.md ─┐
  历史/*.blk      ─┼─> auto_picks.discover/parse ─> stock_picks（trader_state.db）
  日志/盘中信号*.log┘                                   │
  data.db（可选）───┘                                   ├─> refresh_returns ─> stock_pick_returns
                                                        │        （本地通达信日线）
                                                        └─> feed_apply（开关打开时）
                                                              └─> meta.pool_request
                                                                    └─> 策略执行 add（终端池 + .blk 回写）
```

- **不改原程序**：只读它的报告/历史/日志/`data.db`，不写回、不改输出路径、不改计划任务。
- **不另造板块机制**：读 `.blk` 用现有 [`tdx_blocks.py`](../../tdx_blocks.py)；进池走现有
  `pool_ops` / `meta.pool_request`，由策略进程修改终端标的池并回写 `.blk`。
- **不碰策略买卖逻辑**：`main.py` 本次没有改动；是否买入仍由策略自己的 MA30/金叉/池名额决定。

### 2.2 `stock_picks` 记录表

建在项目状态库 `trader_state.db`（或 `TRADER_STATE_DB` 指向的库）里，由
`auto_picks.ensure_schema()` 在首次导入时创建：

| 字段 | 含义 |
|---|---|
| `pick_date` | 选股日 `YYYYMMDD`（盘后选股=数据日；盘中信号=信号日） |
| `code` / `symbol` | 6 位代码 / `SHSE.600000`、`SZSE.000001`（北交所暂不映射） |
| `name` / `market` | 名称 / 0 深、1 沪、2 北 |
| `entry_price` | 入选价：盘后为选股日收盘（导入时若报告没价，`refresh` 从日线补）；盘中为触发价 |
| `board` | 所属板块 |
| `trigger` | 触发条件（如“收盘选股/全市场备选（首板日 …）”“盘中信号/5分钟粘合发散”） |
| `batch` | `close`（盘后）/ `intraday`（盘中）/ `candidate`（原程序候选跟踪，需显式开启） |
| `source` | `report` / `history_blk` / `intraday_log` / `intraday_blk` / `picker_db` |
| `raw_path` | 原始文件绝对路径，便于回查 |
| `payload` | 原始关键指标 JSON（首板日、回落、量比、MA、触发时间等） |
| `imported_at` / `updated_at` | 导入/更新时间 |

唯一键 `(pick_date, code, batch)`：同一天同一代码重复导入只更新、不重复；报告优先于历史
`.blk`，盘中日志优先于盘中 `.blk`。

`stock_pick_returns` 按 `(pick_id, horizon)` 存前向收益，字段见 §4。

### 2.3 历史导入

```powershell
# 盘后结果 + 历史归档 + 盘中日志（默认）
python D:\juejintdx\scripts\pick_stats.py import `
  --dir "C:\Users\guotx\Documents\deepseekharness\自动选股"

# 可选：把原程序 data.db 的命中（signal）一起导入；候选（track）需显式加 --include-candidates
python D:\juejintdx\scripts\pick_stats.py import `
  --dir "C:\Users\guotx\Documents\deepseekharness\自动选股" `
  --picker-db "C:\Users\guotx\Documents\deepseekharness\自动选股\data.db" `
  --include-candidates
```

- 重复执行是幂等的；`--dry-run` 只解析不写库。
- 传入 `--tdx`（或设置 `TDX_HOME`、或控制台已保存 `meta.tdx_dir`）时，会用
  `T0002/hq_cache/infoharbor_ex.code`（GBK）补全 `.blk` 里没有名称的代码。
- 本次压缩包实测：报告 5 条（close）、盘中日志 22 条 + `data.db` signal 80 条（intraday）；
  候选 `track` 只有在 `--include-candidates` 时才导入，批量为 `candidate`，**不参与默认成功率**。

### 2.4 板块文件怎么沿用

原程序写的 `ZTHC.blk` 可以直接作为某个池的 `blk_file`（在控制台「池参数设置」里填写
`ZTHC.blk`），策略盘前 `_sync_universe_from_tdx` 会用 `tdx_blocks.read_blk_file` 整池覆盖。
这条路不需要本项目任何新代码，但它是**每日整池替换**，且原程序退出码 3 / 文件为空时会保留
上一次成分，存在“旧票继续留在池里”的风险。

因此默认推荐：

- **只读接入**：先只导入记录、算成功率，不把任何池绑到 `ZTHC.blk`。
- 确认策略和选股质量后，再选择「绑 `ZTHC.blk`」或「打开自动进池开关」（见 §3）。

无论哪种方式，本项目都不直接写 `ZTHC.blk`，也不改原程序的输出路径。

---

## 3. 自动进池开关（默认关闭）

### 3.1 默认状态

- 开关存在状态库 `meta.auto_pick_feed`；**不存在 = 关闭**。
- 关闭时：`import` 只写 `stock_picks`，不写 `meta.pool_request`，不改任何池、不触发买入。
- 开启必须显式执行 `feed enable --pool <池名>`，且池必须已存在于 `pools` 参数表。
- 开启后也只影响“哪些代码进入指定池”；买不买仍由策略的 MA30/金叉/池名额/止盈止损决定。

### 3.2 命令

```powershell
# 查看（只读）
python D:\juejintdx\scripts\pick_stats.py feed status

# 打开：把最近一批 close 选股投递到「池C」
python D:\juejintdx\scripts\pick_stats.py feed enable --pool 池C

# 立即投递一次（可先 dry-run 看代码）
python D:\juejintdx\scripts\pick_stats.py feed apply --dry-run
python D:\juejintdx\scripts\pick_stats.py feed apply --wait 5

# 关闭
python D:\juejintdx\scripts\pick_stats.py feed disable
```

配置项：

| 键 | 默认 | 说明 |
|---|---|---|
| `enabled` | `false` | 总开关 |
| `pool` | `""` | 目标池名（建议专门建一个池，不要和手工池混用） |
| `batch` | `close` | 投递哪一批；`intraday` 为盘中信号，`candidate` 不建议 |
| `max_age_days` | `3` | 选股日距最新交易日超过该值就不投递，防止旧结果被买入 |

### 3.3 开启后的行为与影响

1. `import` 成功后（未加 `--no-feed`）自动调用 `feed_apply`。
2. `feed_apply` 取该批次**最新选股日**的代码，转成 `SHSE./SZSE.`，写一条
   `meta.pool_request`（`action=add`，`source=auto_picks`）。
3. 策略运行中约 3 秒内消费：把代码合并进终端标的池，并通过现有 `tdx_blocks.append_symbols`
   追加到该池的 `.blk`；事件日志会记「池 X 新增 N 只」。
4. **只追加、不删除**：旧选股不会自动移出池；需要清理时用 `pool_cli.py remove` 或控制台手动移除。
5. **过期保护**：有日线时按交易日计算 `age_days`，无日线时退回自然日；超过 `max_age_days`
   返回 `status=stale`，什么都不写。
6. 北交所代码（`parse_tdx_code` 不支持）会被跳过并在 `skipped_codes` 里列出。
7. 原程序的 `ZTHC.blk` 不会被本项目修改；`Q5BK.blk`、报告、日志、`data.db` 也都不动。

> **为什么默认关闭**：选股结果进池会直接扩大策略的可买范围，属于资金相关取舍。必须先由用户
> 确认目标池、池名额、单只金额、止盈止损和“追加还是替换”，再打开。

---

## 4. 成功率统计

### 4.1 口径

以每条 `stock_picks` 的 `entry_price` 为基准，取入选日之后第 1/3/5/10 个**交易日**（以
`600000` 日线为交易日历）：

| 指标 | 定义 |
|---|---|
| 区间涨跌 `return_pct` | 第 N 个交易日收盘 / 入选价 − 1 |
| 胜率 `win_rate_pct` | `return_pct > 0` 的占比 |
| 命中率 `hit_rate_pct` | 区间内最高价 / 入选价 − 1 ≥ `--target`（默认 2%）的占比，对齐原选股台的“命中”口径 |
| 平均最大浮盈 `avg_max_gain_pct` | 区间最高价 / 入选价 − 1 的均值 |
| 平均最大回撤 `avg_max_drawdown_pct` | `min(0, 区间最低价 / 入选价 − 1)` 的均值（从入选价起算） |
| 平均峰值回撤 `avg_peak_drawdown_pct` | 区间内“峰值→谷值”的最大回撤均值（日线高低点，保守估计） |
| 最好/最差 | 区间涨跌的最大/最小值 |

- 盘后 `close`：入选价优先用报告/历史补出的当日收盘；**不是实际成交价**。
- 盘中 `intraday`：入选价是日志里的触发价。
- `candidate`：原程序候选池跟踪，**不是最终入选**；统计时单独分组，不与 `close/intraday` 混算。
- 样本不足：每个周期 `n < --min-samples`（默认 5）时只返回 `n` 和
  `status=insufficient_data`，**不计算均值/胜率**；全部周期都不足时顶层也是 `insufficient_data`。

### 4.2 命令

```powershell
# 先算前向收益（需要本地通达信日线；没有就只保留记录，统计会提示数据不足）
python D:\juejintdx\scripts\pick_stats.py refresh --tdx D:\TradePrograms\new_tdx

# 按批次看总体
python D:\juejintdx\scripts\pick_stats.py stats --batch close --group-by batch

# 按月份/日期/来源分组
python D:\juejintdx\scripts\pick_stats.py stats --group-by month
python D:\juejintdx\scripts\pick_stats.py stats --from 2026-10-01 --to 2026-12-31 --group-by date

# 一条命令：先重算再统计
python D:\juejintdx\scripts\pick_stats.py stats --refresh --tdx D:\TradePrograms\new_tdx `
  --batch close --horizons 1,3,5,10 --target 2 --min-samples 5

# 只看盘中信号
python D:\juejintdx\scripts\pick_stats.py stats --batch intraday --group-by month
```

输出是 JSON（便于后续接页面/报表），关键字段：

```json
{
  "status": "ok",
  "catalog": {"total_picks": 5, "by_batch": {"close": 5}, "with_entry_price": 5},
  "horizons": {
    "1":  {"status": "insufficient_data", "n": 3, "reason": "样本 3 < 最少 5"},
    "5":  {"status": "ok", "n": 12, "avg_return_pct": 1.2, "win_rate_pct": 58.3,
            "hit_rate_pct": 66.7, "avg_max_drawdown_pct": -4.1}
  },
  "groups": {"close": {"n_picks": 5, "horizons": {}}}
}
```

> 上面 `n` 只是示意；真实数字以本机数据为准。数据不够时不要引用均值，先积累样本或放宽
> `--min-samples`（不建议低于 5）。

### 4.3 数据不足时

- 没有 `stock_picks` 表 → `reason=还没有 stock_picks 表：先运行 pick_stats.py import`
- 有记录但没有前向收益 → `reason=还没有可用的前向收益：先运行 pick_stats.py refresh`
- 找不到交易日历 / 代码没有日线 → `refresh` 返回 `insufficient_data` 并列出缺失代码
- 某周期样本 `< min_samples` → 该周期不输出均值，只输出 `n` 与原因
- 股票停牌、退市、目标日没有日线 → 该条按“未到期”处理，不计入分母

---

## 5. 定时接入（可选，默认不做）

原程序的三次任务是它自己的，本项目不修改。若要让“导入 + 自动进池”跟着盘后任务走，可另建一个
计划任务（**建议 22:30，晚于 21:30 的夜间选股**）：

```powershell
schtasks /Create /TN "JuejinPickImport" /SC WEEKLY /D MON,TUE,WED,THU,FRI /ST 22:30 `
  /TR "python D:\juejintdx\scripts\pick_stats.py import --dir C:\Users\guotx\Documents\deepseekharness\自动选股 --picker-db C:\Users\guotx\Documents\deepseekharness\自动选股\data.db" `
  /F
```

- 只想记录、不想自动进池：保持 `feed` 关闭（默认），这个任务就是纯导入。
- 要算成功率，再在导入后加一条 `refresh`（或直接用 `stats --refresh`）。
- 该任务失败不影响原程序；原程序也不需要知道本项目存在。

---

## 6. 已知限制

1. **只读本地日线**：`refresh` 依赖通达信 `vipdoc` 日线；没有数据时不会联网补，直接报数据不足。
2. **报告不含入选价**：历史盘后入选价用选股日收盘补，不等于实际成交价；实际收益仍受滑点、手续费影响。
3. **停牌/缺日线**：目标日没有该股日线就按未到期跳过，不会用前一日价格硬算。
4. **原程序退出码 3**：它会保留上一次 `ZTHC.blk`；本项目导入的是报告/历史/日志，不会把“旧板块”当成
   当天新选股，但如果你手动把池绑到 `ZTHC.blk`，仍需自己检查文件是否过期。
5. **自动进池只追加**：不会自动移除旧选股，也不会改池名额/金额/止盈止损；这些仍是池参数。
6. **北交所**：`tdx_blocks` 不支持 `2` 前缀，相关代码会被跳过并列出。
7. **候选批次**：`track` 是候选池跟踪，不是最终入选；默认不导入，导入后也不参与默认成功率。
8. **盘中信号与盘后选股是两套口径**：`intraday` 的入选价是触发时价，不能与 `close` 的收盘价直接混算。
9. **敏感配置**：原程序 `push_config.json` 含企业微信 webhook，本项目未读取、未复制。
10. **没有改动原程序**：其 Python 路径、计划任务、输出目录、`data.db`、`.blk` 写入方式全部保持原样。

---

## 7. 测试

```powershell
python -m unittest tests.test_auto_picks -v
python -m unittest discover -s tests -q
```

覆盖：

- 报告/盘中日志/`.blk` 解析，GBK 报告与 GBK 名称文件
- 报告优先于历史 `.blk`、日志优先于盘中 `.blk`、重复导入幂等
- `data.db` 的 signal 默认导入、candidate 需显式开启
- 前向 1/3/5/10 日收益、最大浮盈、从入选价起的回撤、峰值回撤
- 样本不足时不算均值；样本足够时命中率/胜率
- 自动进池**默认关闭**、未知池拒绝、开启后只写 `meta.pool_request`、过期拦截、dry-run 不写
- CLI 的 `import` / `stats` / `feed status` JSON 输出

---

## 8. 需要用户拍板的点

1. **自动进池用哪个池、池参数是多少**：建议新建专用池（不要和手工池混），并确认
   `max_symbols / buy_amount / take_profit / stop_loss`。默认关闭，未确认前不会打开。
2. **追加还是每日替换**：当前实现是“追加最新一批，不删除旧票”。若要“每天只保留当日选股”，
   需要扩展 `pool_request` 协议（例如 `replace`），本次未做，等确认后再加。
3. **是否允许绑 `ZTHC.blk`**：这是最省事的整池替换方式，但原程序退出码 3 时会保留旧板块；
   需要确认是否接受这个风险，或是否要求先校验文件日期。
4. **命中口径**：默认「区间最高价 ≥ 入选价 +2%」；如果你更关心“收盘价 +2%”或“T+1 开盘买”，
   需要改统计口径。
5. **样本门槛**：默认每个周期至少 5 条才出均值；历史只有 5 条盘后入选，短期统计会一直提示数据不足，
   是否接受“先积累、不下结论”。
6. **定时任务**：是否允许新增 `JuejinPickImport`（22:30）计划任务；不加则只能手动导入/统计。
7. **路径确认**：原程序目录当前按
   `C:\Users\guotx\Documents\deepseekharness\自动选股`，通达信按 `D:\TradePrograms\new_tdx`；
   如果实际路径不同，请确认后再写进任务。
