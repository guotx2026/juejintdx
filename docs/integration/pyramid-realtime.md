# 市场温度 · 接入金字塔券商版实时行情

探测（`pyramid_probe.*`）+ 用户已经在金字塔里跑通的参考实现 `ETFStatus_jzt.py` 两轮证据之后，
通道已经定死：**金字塔内 Python 通道，取数用 `PythonApi`，侧车以「策略脚本」形态运行**。
本文记录证据、接口细节、侧车实现、降级规则与上机步骤。

- 发布端：`scripts/quote_sidecar.py`（策略形态 `init/handle_bar/exit`）+ `scripts/quote_bridge.py`（归一/原子写）
- 消费端：`readside/quote_source.py`（只读快照）+ `readside/breadth.py`（实时优先、日线兜底）
- 页面：`web/static/index.html`（数据源标注 + 降级提示，不新增服务）
- 自测：`tests/test_quote_source.py`（19 个用例，含用假 `PythonApi` 驱动侧车取数）

---

## 1. 结论

| 问题 | 结论 |
| --- | --- |
| 通道 | **方案A**：金字塔内 Python 侧车发布器 → 写 `run/` 快照 → Web 只读 |
| 模块 | `from PythonApi import *` |
| 取数 | `get_dynainf(code, 14)`（字段 14 = 涨跌幅，小数）；`get_blocks(板块名, 1)`（板块成分） |
| 代码格式 | `SH510300` / `SZ159915`（市场前缀 + 6 位），`get_blocks` 返回的也是这个格式 |
| 刷新机制 | 金字塔按策略周期回调 `handle_bar(context)`；参考实现自带 60 秒节流，本侧车 5 秒 |
| 成分股 | **用 `get_blocks(板块名, 1)` 取**，板块名与参考实现一致；取不到才退回本地名单 |
| 延迟 | 发布端 5 秒 + Web 实时循环 5 秒 → 页面平均约 5 秒、最坏约 10 秒（受 `handle_bar` 周期约束） |
| 取不到的字段 | 最新价 / 昨收 / 成交量 / 成交额：`get_dynainf` 只用了字段 14，这些留 `None` 并写 warning |
| 无行情成分 | 不塞假值、也不从分母里消失：快照 `stats.no_quote_members` + 每行 `counts.missing`，页面写「无行情 N（不计涨跌）」 |
| 日志 | 只写一条通道（UTF-8 文件 + stdout），**不再调** `log_debug_info`，避免同一文件被 GBK 重复追加 |

---

## 2. 依据（逐条对文件）

### 2.1 参考实现给出的接口（`ETFStatus_jzt.py`，用户已跑通）

| 脚本里的位置 | 调用 | 含义 | 我们的用法 |
| --- | --- | --- | --- |
| L20 | `from PythonApi import *` | 金字塔注入的 API 模块名 | 侧车同样导入，`ImportError` 时降级为「不取数」 |
| L281 | `get_dynainf(code, 14)` | 动态行情，字段 14 = 涨跌幅 | 取 6 个指数 + 全部成分股的涨跌幅 |
| L305 | `float(val) * 100.0` | API 返回**小数**（0.01 = 1%） | `PCT_SCALE = 100.0`；若真机发现是百分数，改成 1.0 |
| L219/L233 | `get_blocks(板块名, 1)` | 取板块成分股列表 | 指数成分股名单直接用它 |
| L211 | `update_blocks(codes, 板块名)` | 建/改板块 | **不用**（不该改金字塔的板块配置） |
| L176 | `log_debug_info(路径, 文本)` | 金字塔日志 | **不用**：侧车只写自己的 UTF-8 日志（同一文件被 GBK 再追加会重复且乱码） |
| L164/L399/L263 | `init(context)` / `handle_bar(context)` / `exit(context)` | 策略生命周期 | 侧车入口照此实现 |
| L31 | `REFRESH_SEC = 60` + `time.time()` 节流 | `handle_bar` 频率高于 60 秒，脚本自己限速 | 侧车 `REFRESH_SEC = 5`，同样自限速 |
| L34-44 | `'SH510300'`… | 代码是「市场前缀 + 6 位」8 字符 | `pyramid_code()` / `split_code()` 负责与 6 位互转 |
| L51-59 | 板块名 `沪深300 / 上证50 / 中证500 / 科创50 / 创业板指 / 深证100` | 金字塔里的板块命名 | 与 `readside/breadth.py` 的 `blocks` 别名完全一致，直接复用 |

**生命周期结论**：这不是一个独立常驻进程，而是**金字塔里的一条 Python 策略**——金字塔负责反复调用
`handle_bar`，脚本自己节流。所以侧车也写成同一形态：放进金字塔的 Python 策略目录并在金字塔里启动，
**不需要**额外的守护进程、计划任务或端口。

### 2.2 第一轮探测成立的证据

| # | 证据 | 支撑 |
| --- | --- | --- |
| E1 | `Python/python37.dll` + `python.exe` + `Lib`（462 MB / 200 顶层模块）+ `DLLs` | 金字塔自带 CPython **3.7 x64**（报告里 3.12 是跑探测脚本的本机 Python） |
| E2 | `Lib/site-packages` 45 个包：numpy/pandas/scipy/sklearn/talib/xgboost/matplotlib/seaborn/PIL/lxml/openpyxl/xlrd/requests/redis/pip… | 第三方库已装好；侧车只用标准库，不新增依赖 |
| E3 | `DLLs/_sqlite3.pyd` + `Lib/sqlite3` | 快照可走 SQLite |
| E4 | `Document/Python` 201 个文件 + `Setting/PythonOutlining` 67 个文件 | 用户已在金字塔里跑 Python，策略目录就是这里 |
| E5 | `Setting/Option.ini` → `RennewDataMarket.SH/SZ = on` | 行情自动刷新开着 |
| E6 | `Data/` 15.9 GB、`Data/Config.ini` 有 `MarketCreate.*` | 金字塔自带本地缓存（格式未知，不作通道） |

### 2.3 排除项

- 第一轮「13 个示例脚本」是 CPython 自带的 `Tools/demo`（beer/hanoi/queens），与金字塔 API 无关；
- 349 个「可疑文件」命中词只有 `api`（`api-ms-win-*`）与 `pyd`（第三方扩展），**没有** weisoft/pyramid/wstock
  命名的 DLL/PYD → API 由主进程注入，这也解释了为什么必须跑在金字塔进程里；
- 注册表只有两条卸载项，`HKCR` 无 ProgID；内嵌 Python 无 `win32com`/`comtypes` → **方案B（COM）不成立**；
- 配置里的 3 个 `on` 是行情刷新与下单规则，没有 quote-export 开关 → **方案C（内置导出）无证据**；
- `OrderServiceEx/python27.dll` 是交易前置服务的 Python 2.7，与本任务无关，不要往里塞代码。

### 2.4 涨跌幅单位与兜底规则（侧车实现细节）

1. 字段 14 按参考实现当**小数**处理：`pct = value * 100`；
2. 单条换算后 `|pct| > 60%` 视为**单位可疑**（新股首日 +44%、北交所 ±30% 都属正常，超过 60 只可能是
   ×100 用错），整条丢弃并累计告警——宁可缺一条，也不发一个错 100 倍的数；
3. 指数代码（`SH000016` 等）参考实现没有直接用过，所以：先取指数代码，取不到再用**参考实现验证过的
   代理 ETF**（上证50→510050、沪深300→510300/159919、科创50→588000/588080、中证500→510500/159922、
   创业板指→159915、深证100→159901），并在快照 `warnings` 里写明「用 ETF 代理」；
4. 最新价/昨收/成交量/成交额没有可用字段号 → 留 `None`，`warnings` 里写一条总说明，**不填假值**。

---

## 3. 仍需现场确认的点（不阻塞上线）

| 编号 | 事项 | 现状 | 影响 |
| --- | --- | --- | --- |
| C1 | 指数代码 `SH000016` 是否有动态行情 | 未知，已用 ETF 代理兜底 | 若取不到，页面会显示「ETF 代理」告警，数值仍可用 |
| C2 | `handle_bar` 的实际周期 | 取决于金字塔里该策略的图表周期 | 1 分钟图 → 最快 1 分钟一次；要更快就把周期调小 |
| C3 | 板块名是否与本机一致 | 参考实现用的就是这 6 个名字 | 取不到会自动退回 `config/breadth_constituents.json` |
| C4 | 最新价/昨收字段号 | 未确认 | 页面只显示涨跌幅与家数，不影响冰点/沸点判定 |

以上都不需要再跑探测：侧车对每一项都有兜底与告警，第一次发布后看
`logs/quote_sidecar.log` 与快照 `warnings` 就能知道本机是哪种情况。
`scripts/probe_pyramid_api.py` 保留，仅用于想核对板块/文件布局时。

---

## 4. 管道

```
金字塔进程（CPython 3.7，PythonApi 注入）            只读 Web 进程（不 import 金字塔库）
┌────────────────────────────────┐            ┌────────────────────────────────────┐
│ quote_sidecar.py               │ run/quote_ │ quote_source.load()                │
│  init/handle_bar（5 秒节流）    │ snapshot.  │  → breadth.collect() 实时优先       │
│  get_dynainf / get_blocks      │ json/.sqlite│  → /api/breadth → 页面数据源标注    │
│  quote_bridge.normalize + 原子写│ ─────────▶ │                                    │
└────────────────────────────────┘            └────────────────────────────────────┘
```

### 4.1 数据契约（`juejintdx.quote/1`）

```json
{
  "schema": "juejintdx.quote/1",
  "source": "pyramid:pythonapi",
  "published_at": "2026-12-22 14:31:05",
  "quote_ts": "2026-12-22 14:31:03",
  "session_state": "trading",
  "seq": 1024,
  "warnings": ["指数字段...", "最新价/昨收..."],
  "stats": {
    "quotes": 824, "index_quotes": 6, "members": 1100, "unique_members": 1050,
    "member_quotes": 818, "no_quote_members": 232,
    "unit_dropped_members": 0, "unparsed_members": 0
  },
  "quotes": [
    {"code": "1000300", "market": "sh", "name": "", "last": null, "prev_close": null,
     "pct": -1.21, "volume": null, "amount": null, "ts": ""},
    {"code": "1000016", "market": "sh", "name": "", "last": null, "prev_close": null,
     "pct": 1.5, "volume": null, "amount": null, "ts": "", "proxy": "etf:510050"}
  ],
  "members": [{"index_code": "000300", "member_code": "1600000", "market": "sh"}]
}
```

- `code` 7 位（`1` 沪 / `0` 深 / `2` 北），消费端也接受 6 位 + `market`；
- `warnings` 会透传到 `realtime.warnings` 并在页面提示区出现（最多 2 条）；
- `stats` 让「没行情」与「代码没归一」可区分：`no_quote_members` 是停牌/未订阅（正常），
  `unparsed_members` 是 `split_code` 认不出的代码（bug，必须为 0）；两者都不进涨跌家数的分母；
- 每轮日志固定打印 6 行 `成分 <指数> ← 板块「…」N 只` 或 `← 缺席（试过哪些板块名→返回什么）`，
  指数缺席不再需要翻快照才知道；
- SQLite 同内容，表 `meta/quotes/members`，`journal_mode=DELETE`，读端 `mode=ro`。

### 4.2 侧车：策略形态 + 独立验证

| 入口 | 谁调用 | 做什么 |
| --- | --- | --- |
| `init(context)` | 金字塔 | 解析 repo、建 `run/`、起日志、检查 `PythonApi` 是否可见 |
| `handle_bar(context)` | 金字塔（按策略周期） | 5 秒节流 → 取数 → 归一 → 原子写 → 落日志；异常只记日志 |
| `exit(context)` | 金字塔 | 落一条停止日志 |

独立验证（不进金字塔、不取数）：

```bat
python "D:\juejintdx\scripts\quote_sidecar.py" --repo "D:\juejintdx" --self-test
python "D:\juejintdx\scripts\quote_sidecar.py" --repo "D:\juejintdx" --dry-run
python "D:\juejintdx\scripts\quote_sidecar.py" --repo "D:\juejintdx" --api-check
```

在金字塔里跑（两种都行）：

1. 把 `quote_sidecar.py` 复制到金字塔的 Python 策略目录（参考实现所在的目录），在金字塔里新建/挂一个
   Python 策略指向它，启动策略即可；图表周期建议 1 分钟或更小。
2. 或者先在命令行验一次取数：`"D:\Weisoft Stock(x64)XD\Python\python.exe" "D:\juejintdx\scripts\quote_sidecar.py" --repo "D:\juejintdx" --once`
   —— 注意这个进程必须能 `import PythonApi`，否则会明确报「接口不可用」。

侧车只写 `<repo>\run\` 与 `<repo>\logs\`，不写金字塔安装目录，不调 `update_blocks`，不碰交易。

### 4.3 消费端与降级规则

| 场景 | `quote_source.state` | `breadth` 行为 | 页面 |
| --- | --- | --- | --- |
| `quote_ts` ≤ 90 秒 | `fresh` | 指数涨跌与成分家数全部用实时 | 绿色「实时行情（金字塔）· N 秒前」+ 副标题数据源 |
| 超过 90 秒 | `stale` | 回退日线，`warnings` 写过期的秒数 | 黄色「实时源停更（N 秒前，阈值 90 秒）· 已回退日线」 |
| 坏文件 / schema 不符 | `invalid` | 回退日线 | 红色「实时源不可用 · 已回退日线」 |
| 没有快照 | `missing` | 完全维持原日线口径 | 「未接金字塔实时快照」 |
| `BREADTH_QUOTE=off` | `disabled` | 只用日线 | 不再尝试读快照 |

页面永远同时给出「值 + 来源 + 时间」；过期时卡片不再标「实时」，不会把旧值当实时。

采集频率自适应：实时源新鲜时 Web 后台循环 5 秒一轮，否则回到 180 秒。

### 4.4 索引文件与环境变量

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `BREADTH_QUOTE` | `<仓库>/run/quote_snapshot.json` | 快照路径（可指向 `.sqlite`）；`off` 关闭实时源 |
| `BREADTH_QUOTE_MAX_AGE` | `90` | 判活阈值（秒），最小 10 |
| `BREADTH_REALTIME_INTERVAL` | `5` | 实时模式采集间隔（秒），最小 3 |
| `JUEJINTDX_HOME` | — | 侧车找仓库目录的备用路径 |

---

## 5. 备选方案（A 不成立时才启用）

| | B. DLL/COM | C. 内置导出 |
| --- | --- | --- |
| 现状 | 无 ProgID，内嵌 Python 无 COM 客户端库 | 无任何 quote-export 开关 |
| 前置 | 官方 SDK + x64 匹配 + 装 COM 客户端 | 导出功能存在且可配 |
| 延迟 | 毫秒~秒（推送）/ 轮询间隔 | 分钟级或盘后 |
| 边界 | 独立采集进程（非 HTTP）→ 写同一份快照 | 全在金字塔内，我们只读文件 |
| 冲突 | 中~高（可能占 UI 线程） | 低 |

两种都复用同一份快照格式，`readside/` 与页面无需改动。

---

## 6. 指数成分股名单（按优先级）

1. **`get_blocks(板块名, 1)`**（金字塔板块，板块名以参考实现为准：上证50 / 沪深300 / 科创50 /
   中证500 / 创业板指 / 深证100；每个指数还带 2~3 个兜底名，如「创业板指数」「深证100R」「深证100ETF」）
   → 页面标「金字塔实时名单」；
2. **`config/breadth_constituents.json`**（本地名单，`{"000300": ["1600000", ...]}`）→ 板块取不到时自动退回，
   快照 `warnings` 里会写「改用本地名单」；
3. **`T0002/hq_cache/block_zs.dat`**（通达信板块，本机已证明解析不出，仅作最后兜底）。

板块名映射（与参考实现一致）：上证50 / 沪深300 / 科创50 / 中证500 / 创业板指 / 深证100。
改名单不需要重启：本地名单文件每次发布都会重新读；板块在金字塔里改了，下一轮 `handle_bar` 自动生效。

---

## 7. 需求与验收标准

| 编号 | 需求 | 优先级 | 验收标准 |
| --- | --- | --- | --- |
| R1 | 实时源只用于「市场温度」 | P0 | `main.py`/`console.py` 无 `quote_source`/`quote_bridge`/`quote_sidecar` 引用 |
| R2 | Web 只读、不 import 金字塔库 | P0 | `readside/` 只用标准库；快照 `mode=ro` 打开 |
| R3 | 不新增常驻 Web 服务 | P0 | 仍只有 `scripts/run_web.py`；侧车不开端口 |
| R4 | 实时默认生效、失败必降级 | P0 | 新鲜→「实时」；过期/损坏→「已回退日线」并给秒数 |
| R5 | 不拿旧值当实时 | P0 | `quote_ts` 超阈值即 `stale`，卡片不再标「实时」 |
| R6 | 原子写 | P0 | 先写 `.tmp` 再 `os.replace`，读不到半截文件 |
| R7 | 成分名单优先级 | P1 | 板块 > 本地 JSON > `block_zs.dat`，页面显示来源 |
| R8 | 侧车异常不影响宿主策略 | P0 | 取数异常被捕获、写日志、下一轮继续 |
| R9 | 刷新跟上 | P1 | 实时模式 5 秒一轮，页面平均延迟 ≤ 10 秒 |
| R10 | 字段缺失不造假 | P0 | 最新价/昨收为 `null` 且 `warnings` 写明 |
| R11 | 3.7 可运行 | P0 | `ast.parse(feature_version=(3,7))` 通过；只用标准库 |

---

## 8. 上机步骤（最少三步）

### 第 1 步：装补丁

解压 `juejintdx-pyramid-realtime-v3.zip` → 双击 `install.bat`（默认 `D:\juejintdx`，会先备份）。

### 第 2 步：验证管道（不需要金字塔行情）

```bat
python "D:\juejintdx\scripts\quote_bridge.py" selftest
python "D:\juejintdx\scripts\quote_sidecar.py" --repo "D:\juejintdx" --self-test
```

两条都应输出 `state=fresh`；此时 `run\quote_snapshot.json` 里是自检数据（页面会标「自检快照（非真实行情）」）。

### 第 3 步：把侧车挂进金字塔

1. 把 `D:\juejintdx\scripts\quote_sidecar.py` 复制到金字塔的 Python 策略目录（和 `ETFStatus_jzt.py` 放一起）；
2. 在金字塔里新建一个 Python 策略指向它（图表周期建议 ≤ 1 分钟），启动；
3. 看 `D:\juejintdx\logs\quote_sidecar.log`：出现「[发布] N 条行情 … → …quote_snapshot.json」即成功；
4. 打开 `http://127.0.0.1:8770/` →「市场温度」：副标题应是「数据源：金字塔实时行情（pyramid:pythonapi · … N 秒前）」。

### 验收对照

| 检查项 | 期望 |
| --- | --- |
| 指数涨跌幅 | 与金字塔里同一时刻的行情一致；若用 ETF 代理，`logs` 里有对应告警 |
| 涨跌家数 | 与金字塔板块成分数一致；板块取不到时 `logs` 写「改用本地名单」 |
| 停掉金字塔策略 | 90 秒后页面变黄「实时源停更 … 已回退日线」，日线数据仍在 |
| 只读边界 | `grep -r "PythonApi" D:\juejintdx\readside` 无输出 |
| 交易路径 | `main.py`/`console.py` 未改（`git diff` 只含侧车、bridge、页面、文档） |

---

## 9. 已知限制

1. 最新价/昨收/成交量/成交额没有字段号，只在快照里留 `null`；页面按「涨跌幅 + 家数」工作，不受影响。
2. 刷新粒度受金字塔 `handle_bar` 周期限制：策略跑 1 分钟图，最快就是 1 分钟一次；
   要更快就把周期调小，或把 `BREADTH_QUOTE_MAX_AGE` 调到与该周期匹配（否则会频繁报停更）。
3. 指数代码是否可用未验证，已用 ETF 代理兜底；代理值与指数值有细微差异（ETF 有折溢价）。
4. 金字塔是 CPython 3.7：侧车与 `quote_bridge.py` 只用 3.7 语法与标准库；
   `configparser.getfloat(sec, opt, fallback)` 这类 3.8+ 用法在金字塔里会报错（参考实现已踩过），不要加。
5. 盘后 `quote_ts` 会停在最后一次推送，超过阈值后自然降级为日线口径。
6. 成分股无行情（停牌/未订阅）是正常现象：只计入 `no_quote_members` 与每行「无行情 N」，不参与涨跌比例；
   若 `unparsed_members > 0` 才是代码归一出问题，需要看日志里打印的原始代码。
7. 日志只有一个写入者（侧车自己）；把金字塔的 `log_debug_info` 指向同一个文件会重新引入重复+乱码。
