# 市场温度（冰点 / 沸点）监控

指数涨跌幅 × 成分股涨跌家数的双状态监控：**涨跌家数**和**指数涨跌幅**两个条件同时满足，
才把该指数标记为「冰点」或「沸点」，并且**触发后锁存保持**（换日不重置），直到反向信号或解除阈值。
实时快照可用时优先用金字塔实时行情、不可用时回退本地日线
（见 [金字塔实时行情接入](pyramid-realtime.md)）；只写 `config/`，不碰 `trader_state.db`。

- 页面：Web 控制台 →「市场温度」页签（`web/static/index.html`）
- 后端：`readside/breadth.py` + `readside/webapp.py` 的四条只读接口
- CLI：`scripts/breadth_cli.py`（计划任务 / 上机排查）
- 自测：`tests/test_breadth.py`

---

## 1. 需求与验收标准

| 编号 | 需求 | 优先级 | 验收标准 |
| --- | --- | --- | --- |
| R1 | 关注清单里的指数逐个显示自身涨跌幅 | P0 | 6 个指数各显示涨跌幅，与通达信当日涨跌幅一致（误差 ≤ 0.01%） |
| R2 | 显示成分股上涨 / 平盘 / 下跌家数 | P0 | 家数合计 = 成员数 − 停牌 − 无前收 − 缺文件，且与占比条一致 |
| R3 | 冰点 / 沸点双条件触发，阈值按指数单独可配 | P0 | 改阈值后立即生效；等于阈值时即触发（含等号） |
| R4 | 两个状态一眼能分清 | P0 | 除颜色外还有文字（冰点保持中/沸点保持中/未触发）、方向符号（▼/▲）、边框样式（虚线/实线）差异 |
| R5 | 数据新鲜度显式展示，不拿盘后数据冒充实时 | P0 | 页头常驻「数据日期 / 采集时间 / 口径」，盘后或盘中未更新时给黄/红提示 |
| R6 | 状态切换留痕 | P1 | `config/breadth_history.jsonl` 记录触发/解除/反向切换事件，同状态重复采集不写，并带 reason（反向触发 / 解除阈值 / 手动） |
| R7 | 阈值可在页面上改，只写配置文件 | P1 | 保存后 `config/breadth.json` 更新，`trader_state.db` 的 mtime 不变 |
| R8 | 异常降级：无数据 / 部分指数 / 配置缺失或损坏 | P0 | 页面不白屏、无 JS 异常，缺失项显示「数据缺失」并给出原因 |
| R9 | 不影响策略进程 | P0 | 不 import 策略模块、不写状态库、不新增常驻服务 |
| R10 | 行业维度下钻（按 `tdxhy.cfg` 行业统计涨跌） | P2 | 本期不做，避免扩大范围；需要时再单独立项 |
| R11 | 事件式锁存：触发后保持、不随行情自动回正常 | P0 | 换日/重启/条件消失都不重置；只有反向触发、解除阈值或手动解除才离开，且落到 `breadth_state.json` 的 `latch` |
| R12 | 有效覆盖门槛，避免开盘报价不全误判 | P0 | 有报价成分 / 有效成员 < 门槛（默认 80%）时判「数据未就绪」，页面标注且不触发也不解除 |

## 2. 关注清单（用户提供的图）→ 监控对象

图里是 9 只 ETF，本质是 6 个指数（同一指数有多只 ETF）：

| 指数 | 代码 | 图中 ETF |
| --- | --- | --- |
| 上证50 | `000016`（sh） | 510050 50ETF |
| 沪深300 | `000300`（sh） | 510300 华泰柏瑞沪深300ETF、159919 嘉实沪深300ETF |
| 科创50 | `000688`（sh） | 588000 科创50ETF(沪)、588080 易方达科创50ETF |
| 中证500 | `000905`（sh） | 510500 中证500ETF(沪)、159922 中证500ETF(深) |
| 创业板指 | `399006`（sz） | 159915 创业板ETF |
| 深证100 | `399330`（sz） | 159901 深证100ETF |

**为什么监控指数而不是 ETF**：用户要的是「指数涨跌 + 成分股涨跌对比」，ETF 没有成分股概念；
且同一指数对应多只 ETF，按 ETF 各算一行会出现重复行。页面每张卡片会同时显示该指数跟踪 ETF 的涨跌幅，
所以看图里的合约也够用。

指数日线文件缺失时，自动回落到该指数第一只 ETF 的涨跌幅，并在卡片里标注来源（`index_source`）。

## 3. 阈值默认值与依据

两个状态各两个条件，全部满足才触发：

```
冰点：下跌占比 ≥ down_share  且  指数涨跌幅 ≤ index_pct（负值）   [且 下跌家数 ≥ down_count，可选]
沸点：上涨占比 ≥ up_share    且  指数涨跌幅 ≥ index_pct（正值）   [且 上涨家数 ≥ up_count，可选]
```

| 指数 | 成员数 | 冰点：下跌占比 / 指数 | 沸点：上涨占比 / 指数 | 依据 |
| --- | --- | --- | --- | --- |
| 上证50 | 50 | ≥ 80%（≈40 家） / ≤ -1.5% | ≥ 80% / ≥ +1.5% | 大盘蓝筹波动小，-1.5% 已是显著单日下跌；50 只里 80% 同向才算普跌 |
| 沪深300 | 300 | ≥ 75%（≈225 家） / ≤ -1.5% | ≥ 75% / ≥ +1.5% | 宽基代表，75% 成分同向基本排除结构性行情 |
| 科创50 | 50 | ≥ 80% / ≤ -2.5% | ≥ 80% / ≥ +2.5% | 高 β，日常 1.5% 抖动多，阈值放宽到 2.5% 才不误报 |
| 中证500 | 500 | ≥ 75%（≈375 家） / ≤ -2.0% | ≥ 75% / ≥ +2.0% | 中盘波动高于沪深300，指数阈值取 2% |
| 创业板指 | 100 | ≥ 75%（≈75 家） / ≤ -2.0% | ≥ 75% / ≥ +2.0% | 成长股波动大，与中证500 同档 |
| 深证100 | 100 | ≥ 78%（≈78 家） / ≤ -1.8% | ≥ 78% / ≥ +1.8% | 介于沪深300 与创业板之间 |

- **为什么用占比而不是绝对家数做默认**：6 个指数成员数从 50 到 500 不等，绝对家数无法横向比较；
  占比把「几只票在跌」换算成「多大比例在跌」，跨指数可比。绝对家数阈值仍保留（`down_count` / `up_count`），
  留空即不启用，需要「至少 X 家下跌」时填上即可。
- **边界语义**：所有比较都含等号（`≥` / `≤`），例如下跌占比正好 75.0%、指数正好 -1.50% 即触发。
- **冰点 / 沸点同时命中**（阈值设置互相矛盾时）：按冰点计，并在卡片里注明「阈值设置互相冲突」。
- 阈值全部可在页面上改，保存到 `config/breadth.json`；不写状态库、不需要重启服务（读接口每次按当前配置重算）。

### 3.1 状态机：事件式锁存（触发后保持）

口径已与用户确认：**触发后保持，不随行情自动回正常，换日/开盘也不重置**，只有反向信号才离开。

```
状态 ∈ { normal（未触发）, ice（冰点保持中）, boil（沸点保持中） }

normal --冰点条件满足--> ice        （事件 trigger，reason=condition）
normal --沸点条件满足--> boil       （事件 trigger，reason=condition）
ice    --沸点条件满足--> boil       （事件 switch，reason=reverse，反向触发）
boil   --冰点条件满足--> ice        （事件 switch，reason=reverse，反向触发）
ice    --解除阈值满足--> normal      （事件 release，reason=release_threshold）
boil   --解除阈值满足--> normal      （事件 release，reason=release_threshold）
ice/boil --页面「手动解除」--> normal（事件 release，reason=manual）
其余情况一律保持（含条件不再满足、换日、重启 Web）
```

- **同一点位语义**：冰点/沸点同时命中仍按冰点，与 §3 旧口径一致。
- **解除阈值（可选，按指数配置）**：
  - 冰点保持中：`上涨占比 ≥ X%` 且 `指数涨跌幅 ≥ +Y%` → 回正常；
  - 沸点保持中：`下跌占比 ≥ X%` 且 `指数涨跌幅 ≤ -Y%` → 回正常；
  - 默认 `X = 60%`、`Y = 0`（Y=0 表示只看方向）；配置项留空（`null`）= 只认反向触发，不做阈值解除。
- **有效覆盖门槛**：`有报价成分 / 有效成员 < min_coverage`（默认 80%）时判「数据未就绪」，
  **既不触发也不解除**，卡片明确标注覆盖比例与门槛，避免开盘头几分钟报价不全导致误判。
- **持久化**：状态、触发时间、触发时的占比与指数涨跌幅写 `config/breadth_state.json` 顶层 `latch`；
  重启 Web 后照旧读回来，换日不清零。旧版本只有 `last_status` 时自动迁移成锁存种子。
- **留痕**：`config/breadth_history.jsonl` 只记 `trigger` / `release` / `switch` 三类事件，
  同状态重复采集不写；每条带 `reason`（condition / reverse / release_threshold / manual）。
- **读写边界**：GET `/api/breadth` 只展示已落盘状态（不产生事件）；采集循环（或保存阈值、手动解除）
  才允许迁移并落盘。因此改阈值立即生效，但不需要重新扫盘。

## 4. 数据口径（做到哪一步就标到哪一步）

| 项目 | 结论 | 说明 |
| --- | --- | --- |
| 指数涨跌幅 | 盘后准确 | `vipdoc/{sh,sz}/lday/{sh,sz}<code>.day` 最后两根收盘价 |
| 成分股涨跌家数 | 盘后准确 | 同上，逐只比较最后两根收盘价；全市场只需读每只文件最后 64 字节 |
| 停牌 | 可识别并单列 | 个股最后一根日线早于指数当日 → 计入 `suspended`，**不参与**涨跌家数 |
| 新股 / 无前收 | 可识别并单列 | 只有一根日线或前收 ≤ 0 → 计入 `no_prev`，**不参与**涨跌家数 |
| ST | 只计数，默认不剔除 | 名称来自 `T0002/hq_cache/infoharbor_ex.code`；该文件缺失时 `st=0` 且页面提示 |
| 成分股名单 | 依赖通达信自带板块文件 | `T0002/hq_cache/block_zs.dat`（指数板块，记录格式：板块名 9 字节 + 2 字节 + 家数 2 字节 + 每条 7 字节「市场码+6 位代码」）；解析不到时用 `config/breadth_constituents.json` 覆盖；两者都没有 → 该指数状态「数据缺失」并说明原因 |
| 行业归属 | 本期不用 | 涨跌家数按指数成分统计，不需要行业；将来做行业下钻可复用 `auto_picks` 里已解析的 `tdxhy.cfg` |
| 盘中实时 | **拿不到**，如实标注 | 通达信 `vipdoc` 是客户端「盘后下载 / 定时补数据」的产物。当日日线若已写入，标为「今日日线（未收盘）」；否则明确标「盘中 · 日线仍停在 X（非实时）」。逐笔/分钟级实时口径需要行情推送，本期不做 |
| 数据新鲜度 | 页面常驻展示 | 数据日期、采集时间、口径（今日收盘 / 盘后日线 / 今日未收盘 / 无数据）；落后交易日数来自本地交易日历（`sh600000.day`），日历缺失时按「非今日」提示 |

采集成本：一次全量采集只读每个 `.day` 的最后 64 字节，实测 6 个指数 + 数百只成分股为毫秒级；
全市场 5000+ 文件也在秒级以内。默认 180 秒一轮（`BREADTH_SCAN_INTERVAL` 可调，最小 30 秒）。

## 5. 文件与接口

### 5.1 新增文件

| 文件 | 作用 |
| --- | --- |
| `readside/breadth.py` | 配置读写、TDX 日线读取、成分股统计、判定、留痕、接口数据组装 |
| `scripts/breadth_cli.py` | `scan` / `show` / `diagnose`，可挂计划任务 |
| `tests/test_breadth.py` | 33 个用例：口径、阈值边界、锁存状态机、覆盖门槛、切换留痕、配置降级、接口本机限制 |
| `config/breadth.json` | 阈值配置（触发阈值 + 解除阈值 + 覆盖门槛；页面保存，缺失时用内置默认值） |
| `config/breadth_state.json` | 最近一次采集快照 + 锁存表 `latch`（状态/触发时间/触发时占比与指数涨跌/释放时间） |
| `config/breadth_history.jsonl` | 状态切换留痕（JSONL，超 2000 行自动保留最近 600 行） |
| `config/breadth_constituents.json` | 可选：成分股名单覆盖，`{"000300": ["1600000", ...]}` |

`config/` 目录首次采集时自动创建，**不要**把它纳入 `trader_state.db` 的备份/迁移流程。

### 5.2 接口（都在只读 Web 上，不新增服务）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/breadth` | 页面数据：`indices[]` / `summary` / `freshness` / `history` / `config` / `warnings` |
| GET | `/api/breadth/config` | 阈值表单视图（含 `defaults`） |
| POST | `/api/breadth/config` | 保存阈值，**仅本机回环**；只写 `config/breadth.json` |
| POST | `/api/breadth/refresh` | 立即采集一次，**仅本机回环**；10 秒节流 + 跨进程单飞 |
| POST | `/api/breadth/latch` | 手动解除锁存，**仅本机回环**；body `{"code":"000300"}` 或 `{}`（全部）；只写 `config/` |

`indices[]` 关键字段：

```
status        ice | boil | normal | unknown | disabled（ice/boil 表示「保持中」）
index_pct     指数涨跌幅，百分数（-1.83 表示 -1.83%）
counts        up / down / flat / traded / suspended / no_prev / missing / st / members
shares        up / down / flat 占比（小数，0.903 = 90.3%）
conditions    ice[] / boil[]，每条含 label / actual / threshold / op / ok
thresholds    ice{down_share_pct, index_pct, down_count} / boil{up_share_pct, index_pct, up_count}
ready         本轮是否满足覆盖门槛（false → 数据未就绪，不触发也不解除）
coverage      有报价成分 / 有效成员（0~1）
min_coverage  本指数的覆盖门槛（0~1）
hold          锁存信息：state / since / since_date / duration_hours / cross_days / trigger{at,index_pct,up_share,down_share,traded,members} / released_at
release       ice{enabled,ok,share_pct,index_pct,conditions,progress{label,actual_pct,need_pct}}、boil 对称
latch_event   本轮产生的迁移事件（trigger / release / switch；GET 恒为空）
etfs[]        跟踪 ETF 的 code / name / pct
constituents  source（block_zs.dat | config | none）/ block / members
freshness     data_date / quote_mode / session_state / lag_trading_days / is_stale / level / label
```

### 5.3 环境变量

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `BREADTH_TDX` | `TDX_HOME` → `D:\TradePrograms\new_tdx` | 通达信根目录 |
| `BREADTH_CONFIG_DIR` | `<仓库>/config` | 配置文件目录 |
| `BREADTH_SCAN` | 开启 | 设 `0` 关闭 Web 内后台采集（改由计划任务驱动） |
| `BREADTH_SCAN_INTERVAL` | `180` | 后台采集间隔（秒），最小 30 |

## 6. 上机部署与验证

### 6.1 部署

1. 用补丁包覆盖 `D:\juejintdx`（`patch` 里的 `.patch` 走 `git apply`，或直接把 `files/` 覆盖过去）。
2. `readside\breadth.py`、`scripts\breadth_cli.py`、`web\static\index.html` 到位即可，**不需要装新依赖**。
3. 重启只读 Web（`start_web.bat` 或 `D:\juejintdx\.venv-web\Scripts\python.exe scripts\run_web.py`）。
   启动后 3 秒内会自己跑一次采集，无需手工触发。
4. 页面：`http://127.0.0.1:8770/` → 顶部「市场温度」页签。

### 6.2 第一步：先确认数据能取到（诊断）

```bat
cd /d D:\juejintdx
.venv-web\Scripts\python.exe scripts\breadth_cli.py diagnose --tdx "D:\TradePrograms\new_tdx"
```

重点看输出：

- `vipdoc: true`：通达信根目录找对了（不对就设 `BREADTH_TDX`）；
- `blocks[]` 里有没有「上证50 / 沪深300 / 中证500 / 科创50 / 创业板指 / 深证100」；
- `files[].index_last_date` 是不是最近一个交易日、`index_pct` 是否与通达信一致；
- `calendar.last_date` 是本地交易日历最新日期；
- `hints` 为空表示没有发现问题。

若 `blocks` 为空或没有匹配项，说明这台机器的 `block_zs.dat` 结构不被识别，需要补成分名单：

```json
// D:\juejintdx\config\breadth_constituents.json
{ "000300": ["1600000", "0000001", "0000002"] }
```

（7 位「市场码+代码」；6 位代码也接受，会按 60/68/11/50/51/56/58/90 判为沪市。）

### 6.3 第二步：命令行看判定结果

```bat
:: 采集一次并落盘（JSON 结果）
.venv-web\Scripts\python.exe scripts\breadth_cli.py scan --tdx "D:\TradePrograms\new_tdx"

:: 人类可读表格
.venv-web\Scripts\python.exe scripts\breadth_cli.py show --text
```

预期：6 行指数，状态列出现「冰点 / 沸点 / 正常 / 缺失」；表头显示数据日期与新鲜度；
汇总行给出冰点/沸点/正常/缺失数量与覆盖成分股家数。

### 6.4 第三步：页面验收

| 检查项 | 期望 |
| --- | --- |
| 页头 | 「数据日期 + 采集时间 + 新鲜度徽标」；盘后为绿色「今日收盘数据」，盘中未更新为红色「盘中 · 日线仍停在 X（非实时）」 |
| 每张卡片 | 指数涨跌幅（红涨绿跌）、上涨/平盘/下跌家数、三色占比条、状态徽标（冰点保持中/沸点保持中/未触发）、锁存时长（「已持续 N 小时」/「跨日第 N 天」）、解除阈值进度（「上涨占比 48.0% / 需 60.0%」）、冰点/沸点两条条件逐条「命中/未中」、阈值数值、跟踪 ETF 涨跌、成分来源 |
| 两个状态 | 冰点＝虚线边框+▼+「冰点保持中」；沸点＝实心红底+▲+「沸点保持中」；未触发＝灰底+「未触发」——不看颜色也能区分 |
| 锁存 | 触发后即使行情回落/换日，状态仍是「保持中」；点卡片「手动解除」才回「未触发」，并新增一条 reason=手动 的解除记录 |
| 覆盖未就绪 | 把大部分成分股 `.day` 删掉再采集 | 卡片标「数据未就绪：有报价成分 X% < 门槛 80%」，状态不触发也不解除 |
| 阈值设置 | 改一个值 → 保存 → 配置文件更新、卡片与汇总立即按新阈值重算；填 200 这类越界值会被拦下并标红 |
| 切换记录 | 新增一条时区分「触发 / 解除 / 反向切换」并给出 reason；状态不变时重复采集不新增 |
| 无异常 | 打开页面、切页签、保存、重新采集，控制台不出现 JS 异常 |

盘后自动采集：默认由 Web 进程每 180 秒跑一次。若希望只在收盘后跑一次，可关掉内置采集并挂计划任务：

```powershell
# 关闭 Web 内后台采集（写进 start_web.bat 或系统环境变量）
setx BREADTH_SCAN 0

# 每个交易日 15:20 采集一次
schtasks /Create /TN "juejintdx-breadth" /SC WEEKLY /D MON,TUE,WED,THU,FRI /ST 15:20 ^
  /TR "D:\juejintdx\.venv-web\Scripts\python.exe D:\juejintdx\scripts\breadth_cli.py scan --tdx D:\TradePrograms\new_tdx"
```

### 6.5 边界自查（对应 R8）

| 场景 | 做法 | 期望 |
| --- | --- | --- |
| 无数据 | 临时把 `BREADTH_TDX` 指到不存在的目录后重启 | 页头红色「尚无行情数据」，卡片「数据缺失」，提示条说明原因，无 JS 异常 |
| 只有部分指数 | 删掉某几个指数 `.day`（或换台没下全数据的机器） | 缺失的显示「数据缺失」，其余正常；汇总里缺失计数 +1 |
| 阈值边界 | 把某指数冰点占比调到正好等于当日下跌占比、指数阈值调到正好等于当日涨跌幅 | 状态变「冰点」（含等号） |
| 状态切换 | 把阈值调回宽松方向再采集 | 已触发的保持态**不**回落；要回正常需满足解除阈值或点「手动解除」，此时记录一条 `解除` |
| 配置损坏 | 把 `config\breadth.json` 改成 `{broken` | 页面黄色提示「阈值配置文件损坏，已回落内置默认值」，卡片仍可看 |
| 配置缺失 | 删掉 `config\breadth.json` | 走内置默认阈值，提示「配置文件不存在」 |
| 不影响策略 | 检查 `trader_state.db` 的 mtime | 保存阈值 / 采集前后 mtime 不变（只读连接、不写库） |

## 7. 已知限制

1. **不是实时行情**：所有口径都基于通达信本地日线，盘中若未下载当日数据，看到的是上一交易日；
   页面会明确标注，不做「伪实时」。
2. **依赖 `block_zs.dat` 的结构**：不同版本通达信该文件布局可能差 2 字节，代码两种都试；
   都失败时用 `breadth_constituents.json` 覆盖（诊断命令会给出提示）。
3. **成分名单时效**：用的是本机通达信里的板块名单，指数调仓后需要通达信更新该文件才跟上。
4. **ST 家数**依赖 `infoharbor_ex.code`；缺失时只影响 ST 计数，不影响涨跌家数与状态判定。
5. **冰点/沸点不是交易信号**：本功能只做观察与留痕，不参与 `main.py` 的买卖与风控逻辑。
