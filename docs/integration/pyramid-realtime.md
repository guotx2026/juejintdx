# 市场温度 · 接入金字塔券商版实时行情（第二阶段）

第一阶段探测结果已到手（指纹 `sha256:d78299aa…5a5a89`，与本仓库 `scripts/probe_pyramid.py` 输出一致）。
本文回答三件事：**通道能不能定、依据是什么、下一步用户最少要做什么**。

- 发布端：`scripts/quote_sidecar.py`（贴到金字塔侧，唯一待填 3~8 行）+ `scripts/quote_bridge.py`（管道）
- 消费端：`readside/quote_source.py`（只读快照）+ `readside/breadth.py`（实时优先、日线兜底）
- 页面：`web/static/index.html`（数据源标注 + 冗余降级提示，不新增服务）
- 第二轮探测：`scripts/probe_pyramid_api.py`（回答「API 叫什么、入口是什么、成分股名单在哪」）
- 自测：`tests/test_quote_source.py`、`tests/test_probe_pyramid.py`

---

## 1. 结论先说

| 问题 | 结论 | 依据强度 |
| --- | --- | --- |
| 有没有可编程取数通道？ | **有，且只有 Python 通道有正面证据**：金字塔自带 CPython 3.7 + 完整 site-packages，`Document\Python` 里有 201 个文件 | 强（文件与目录都在） |
| 走哪条路？ | **方案A：金字塔内 Python 侧车发布器 → 我们只读快照** | 强（其余两条没有证据） |
| 现在能直接写调用代码吗？ | **不能**：API 模块名与函数签名未确认，按约定不猜 | — |
| 还缺什么？ | ① API 模块名与取数函数 ② 策略入口形式 ③ 指数成分股名单来源 | 见 §3 |
| 用户最少做什么？ | 跑一条第二轮探测命令 + 贴回两个文件 | 见 §3.1 |

数据延迟量级（方案A 落地后）：发布端默认 5 秒一次，Web 侧实时模式下采集间隔也自动缩到 5 秒，
页面平均延迟约 5 秒、最坏约 10 秒（可用 `--interval` 与 `BREADTH_REALTIME_INTERVAL` 调）。

---

## 2. 通道判定与依据（逐条对文件）

### 2.1 成立的证据

| # | 证据（来自探测报告） | 说明 | 支撑哪条结论 |
| --- | --- | --- | --- |
| E1 | `Python/python37.dll`（3.6 MB）、`Python/python3.dll`、`Python/python.exe`、`Python/pythonw.exe` | 金字塔目录里有一套**完整的 CPython 3.7（x64）**，不是只嵌了个解释器 dll | 方案A 的前置条件 |
| E2 | `Python/Lib`（462.8 MB，200 个顶层模块）、`Python/DLLs`（25 个 `.pyd`）、`Python/Scripts`、`Python/include`、`Python/libs` | 是标准 CPython 发行版布局，标准库齐全 | 能在里面跑任意纯 Python 脚本 |
| E3 | `Python/DLLs/_sqlite3.pyd` + `Lib/sqlite3` | SQLite 可用（不需要额外装） | 快照可以走 SQLite（A2） |
| E4 | `Python/Lib/site-packages` 45 个顶层包：`numpy`、`pandas`、`scipy`、`sklearn`、`talib`、`xgboost`、`matplotlib`、`seaborn`、`PIL`、`lxml`、`openpyxl`、`xlrd`、`requests`、`redis`、`yagmail`、`m2cgen`、`pip`、`setuptools`… | 第三方库**已经装好且在被人用**，不是空的 | 「能否 import 第三方库」= 能，且无需再装 |
| E5 | `Document/Python`（201 个文件 / 1.6 MB）+ `Setting/PythonOutlining`（67 个文件） | 前者是本项目约定的金字塔 Python 策略目录、里面确实有 201 个文件；后者是编辑器的大纲缓存，两者同时存在说明**用户确实在金字塔里跑 Python** | 方案A 不止「能跑」，而是「已经在跑」 |
| E6 | `Setting/Option.ini` → `RennewDataMarket.SH = on`、`RennewDataMarket.SZ = on` | 行情自动刷新开着，SH/SZ 两个市场都在刷 | 实时数据源是活的（不能证明 API 可调用） |
| E7 | `Data/` 15.9 GB，`Data/SH` 7.7 GB / `Data/SZ` 8.0 GB；`Data/Config.ini` 有 `MarketCreate.Daysopen / NMin1 / NMin5 / NSec5` | 金字塔自带本地行情缓存（日线/1 分钟/5 分钟/5 秒都有开关位，当前除 SH/SZ 都是 `off`） | 说明数据面很全，但**文件格式未知**，不能直接当通道 |

### 2.2 不成立的证据（第一轮的误报，必须纠正）

| # | 探测里看起来像证据的东西 | 为什么不能用 |
| --- | --- | --- |
| N1 | 「发现 13 个示例脚本：`Python/Tools/demo/beer.py`、`hanoi.py`、`queens.py`…」 | 这些是 **CPython 官方发行版自带的 `Tools/demo`**（啤酒歌、汉诺塔、皇后问题），跟金字塔 API 毫无关系。第一轮把「示例脚本数」当结论是误报，本轮已纠正 |
| N2 | 「注册表里有金字塔痕迹」 | 只有两条**卸载项**：`信达证券 - 股票期权金字塔决策交易系统(X64)`、`金字塔决策交易系统(x64)`；`HKCR` 里**没有任何** weisoft/pyramid/wstock 的 ProgID。COM 通道无证据 |
| N3 | 「内置行情导出：发现痕迹」 | 3 个 `on` 分别是 `RennewDataMarket.SH/SZ`（行情刷新）与 `TradingVolumeRules…MinMarketOrderVolume`（下单规则）；`FormulaBoomark.ini` 的 `PythonDlgEdit.etfexport` 是编辑器书签。**没有任何 quote-export 开关被打开** → 方案C 无证据 |
| N4 | 「可疑文件 349 个」 | 命中词只有 `api`（73，全是 `api-ms-win-*` 系统 DLL）与 `pyd`（277，全是第三方 `.pyd`）。**没有一个文件名含 weisoft / pyramid / wstock** → 金字塔的 Python API 不是独立的 `.pyd`/`.dll`，几乎可以断定是**主进程注入的内建模块** |
| N5 | `OrderServiceEx/python27.dll`（2.6 MB） | 这是交易前置服务里的 **Python 2.7**，与行情无关，明确不用（也不要往那里塞代码） |
| N6 | `Help/Readme.txt` | 3 字节，空文件。没有任何内置文档可依 |

### 2.3 由证据推出的两条硬事实

1. **API 只能在金字塔进程内用**：`site-packages` 45 个包里没有金字塔自有包，也没有同名 `.pyd`，
   说明 API 由主程序运行时注入（内建模块或隐藏路径）。所以**不要**指望用 `Python\python.exe`
   单独 import 到行情接口——这也正是必须做「侧车运行在金字塔里」的原因。
2. **内嵌 Python 没有 COM 客户端能力**：`win32com`、`comtypes` 在内嵌环境里都缺失（探测
   `import_probe` 显示 `embedded: false`）。即使金字塔对外有 COM，方案B 还得额外装客户端库，
   成本与风险都高于方案A。

---

## 3. 还缺的三件事（不猜，等确认）

| 编号 | 缺什么 | 为什么必须确认 | 怎么确认 |
| --- | --- | --- | --- |
| M1 | **API 模块名 + 取数函数名/参数/返回字段** | 决定 `fetch_quotes()` 那 3~8 行怎么写；猜错等于白写，还可能把宿主策略搞崩 | 第二轮探测的 `imports` 段落会列出「非标准库、非 site-packages」的模块名，那就是候选名 |
| M2 | **策略入口形式**（模块级脚本 / `init` / `handle_bar` / 类） | 决定侧车以什么形式被金字塔调起（策略槽位还是脚本运行） | 第二轮探测会把 `Document\Python` 里真实策略的头 60 行打出来 |
| M3 | **指数成分股名单来源** | 涨跌家数的前置条件；`block_zs.dat` 已证明解析不出 | 第二轮探测会扫 `Data`、`temp` 下 `block/index/zs/板块/成分` 文件名；没有就继续用本地名单 |

### 3.1 用户只需要跑这一条命令

```bat
python "D:\juejintdx\scripts\probe_pyramid_api.py" --root "D:\Weisoft Stock(x64)XD" --out "D:\juejintdx\logs"
```

产出两个文件，直接发回即可：

```
D:\juejintdx\logs\pyramid_api_probe.json
D:\juejintdx\logs\pyramid_api_probe.txt
```

它只读：不写被探测目录、不执行金字塔代码（`--exec-python` 默认关闭）、凭据脱敏。

如果 M1 的候选名出现在报告里（例如 `WeiSoftTrader` 之类），再补一条**在金字塔 Python 编辑器里**
执行的一行验证就够（把 `<候选名>` 换成报告里的名字）：

```python
import <候选名>; print([n for n in dir(<候选名>) if not n.startswith("_")])
```

把输出贴回来，`fetch_quotes()` 就能一次填对。

---

## 4. 已实现的管道（不依赖未知 API，现在就能验）

```
金字塔进程（CPython 3.7）                          只读 Web 进程（不 import 金字塔库）
┌───────────────────────────┐                  ┌──────────────────────────────────┐
│ quote_sidecar.py          │  run/quote_       │ quote_source.load()              │
│  fetch_quotes(codes) ←待填 │  snapshot.json   │  → breadth.collect() 实时优先     │
│  quote_bridge.normalize() │ ───────────────▶ │  → /api/breadth → 页面数据源标注  │
│  原子写 + 可选 SQLite      │  run/quote.sqlite │                                  │
└───────────────────────────┘                  └──────────────────────────────────┘
```

### 4.1 数据契约（`juejintdx.quote/1`）

```json
{
  "schema": "juejintdx.quote/1",
  "source": "pyramid:python",
  "published_at": "2026-12-22 14:31:05",
  "quote_ts": "2026-12-22 14:31:03",
  "session_state": "trading",
  "seq": 1024,
  "quotes": [
    {"code": "sh000300", "market": "sh", "name": "沪深300", "last": 3980.12,
     "prev_close": 3950.0, "pct": 0.76, "volume": null, "amount": null, "ts": "2026-12-22 14:31:03"}
  ],
  "members": [{"index_code": "000300", "member_code": "sh600000", "market": "sh"}]
}
```

- `code` 用 7 位「市场码+代码」（`1` 沪 / `0` 深 / `2` 北），消费端也接受 6 位 + `market`；
- `pct` 缺失时用 `last/prev_close` 折算；`pct` 越界（±100 外）整条丢弃；
- `members` 可省略：省略时消费端退回 `config/breadth_constituents.json` → `block_zs.dat`；
- SQLite 版本同一份内容，表 `meta(key,value)` / `quotes` / `members`，`journal_mode=DELETE`
  （读端用 `mode=ro` 打开，不需要 `-wal`/`-shm`）。

### 4.2 发布端怎么用

```bat
:: 现在就能跑：自检（不需要金字塔，验证写盘 + 读回）
python "D:\juejintdx\scripts\quote_bridge.py" selftest

:: 已经有行情文件时（JSON/CSV）：归一 + 落盘 + 读回校验
python "D:\juejintdx\scripts\quote_bridge.py" publish --input quotes.json --sqlite --verify

:: 侧车自检（模拟金字塔侧那条链路）
python "D:\juejintdx\scripts\quote_sidecar.py" --repo "D:\juejintdx" --self-test
```

API 确认后，在金字塔里跑（或挂成策略）：

```bat
"D:\Weisoft Stock(x64)XD\Python\python.exe" "D:\juejintdx\scripts\quote_sidecar.py" --repo "D:\juejintdx" --interval 5
```

`fetch_quotes()` 是唯一要改的函数（`scripts/quote_sidecar.py` 顶部），现在故意 `raise`，
异常会被吞掉并写日志（`logs/quote_sidecar.log`），**不会**影响宿主策略。

### 4.3 消费端与降级规则（已实现）

| 场景 | `quote_source.state` | `breadth` 行为 | 页面表现 |
| --- | --- | --- | --- |
| 快照新鲜（`quote_ts` ≤ 90 秒） | `fresh` | 指数涨跌、成分家数全部用实时；`quote_mode=realtime` | 页头绿色「实时行情（金字塔）· N 秒前更新」，副标题「数据源：金字塔实时行情」，卡片标「实时」 |
| 快照过期 | `stale` | 回退日线；`warnings` 写明过期秒数 | 黄色提示「实时源停更（N 秒前，阈值 90 秒）· 已回退日线：…」 |
| 快照损坏 / schema 不符 | `invalid` | 回退日线；`warnings` 写明原因 | 红色「实时源不可用 · 已回退日线」 |
| 没有快照 | `missing` | 完全维持原来的日线口径 | 副标题「未接金字塔实时快照」 |
| `BREADTH_QUOTE=off` | `disabled` | 只用日线 | 不再尝试读快照 |

关键点：**页面永远同时给出「值 + 来源 + 时间」**，过期时不会把旧值当实时；实时源坏掉时
日线照常可用，不会白屏。

采集频率自适应：实时源新鲜时 Web 后台循环缩到 5 秒（`BREADTH_REALTIME_INTERVAL`，最小 3 秒），
否则回到 180 秒（`BREADTH_SCAN_INTERVAL`）。

### 4.4 索引文件与环境变量

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `BREADTH_QUOTE` | `<仓库>/run/quote_snapshot.json` | 快照路径（可指向 `.sqlite` 或目录）；`off` 关闭实时源 |
| `BREADTH_QUOTE_MAX_AGE` | `90` | 判活阈值（秒），最小 10 |
| `BREADTH_REALTIME_INTERVAL` | `5` | 实时模式下的采集间隔（秒），最小 3 |

`run/` 与 `logs/` 都在 `.gitignore` 里，不参与备份/迁移。

---

## 5. 备选方案（只有 A 失败时才启用）

| | B. DLL/COM 直连 | C. 内置行情导出 |
| --- | --- | --- |
| 现状证据 | 无 ProgID；内嵌 Python 无 `win32com`/`comtypes` | 无任何开着的 quote-export 配置 |
| 前置条件 | 官方 SDK/文档 + x64 匹配 + 额外装 COM 客户端 | 导出功能确实存在、字段与频率可配 |
| 延迟 | 毫秒~秒（有推送）/ 轮询间隔 | 分钟级或盘后（取决于导出计划） |
| 进程边界 | 独立采集进程（非 HTTP、不开端口）→ 写同一份快照 → 消费端不变 | 全在金字塔内，我们只读文件 |
| 主要失败模式 | 升级改接口、STA 线程卡死、金字塔崩溃带走采集 | 文件被覆盖、字段顺序/编码变化、只导自选股、停更无信号 |
| 与策略冲突 | 中~高（COM 可能占 UI 线程，需限速） | 低（只抢一点磁盘 IO） |
| 启动条件 | A 被证实不可用（例如 v2 探测发现 API 只能在交易前置 2.7 里） | 用户接受分钟级延迟 |

方案B 的采集器与方案A 共用消费端：只要写同一份 `run/quote_snapshot.json`，页面与
`readside/breadth.py` 一行都不用改。

---

## 6. 指数成分股名单怎么来（三种来源，按优先级）

1. **实时快照里的 `members`**（发布端从金字塔取，最准）→ 页面标注「金字塔实时名单」；
2. **`config/breadth_constituents.json`**（本地名单，`{"000300": ["1600000", ...]}`）→ 标注「breadth_constituents.json」；
3. **`T0002/hq_cache/block_zs.dat`**（通达信板块，本机已证明解析不出）→ 标注「通达信 block_zs.dat」。

金字塔侧是否有指数成分接口，目前**没有证据**：`Data/` 下只看到行情缓存目录，没有板块/成分文件
被本轮扫到（第二轮探测会针对性再扫一次 `block/index/zs/板块/成分`）。在确认之前，**继续用本地名单文件**，
它已经支持 6 位/7 位两种写法，且改完不需要重启服务。

---

## 7. 需求与验收标准

| 编号 | 需求 | 优先级 | 验收标准 |
| --- | --- | --- | --- |
| R1 | 实时源只用于「市场温度」 | P0 | `main.py` / `console.py` 无 `quote_source` / `quote_bridge` / `quote_sidecar` 任何引用 |
| R2 | Web 只读、不 import 金字塔库 | P0 | `readside/` 里只有 `json/sqlite3/os` 等标准库；快照以 `mode=ro` 打开 |
| R3 | 不新增常驻 Web 服务 | P0 | 仍只有 `scripts/run_web.py` 一个 HTTP 服务；侧车不开端口 |
| R4 | 实时默认生效、失败必降级 | P0 | 快照新鲜时页面显示「实时行情」；过期/损坏时显示「已回退日线」并给出秒数 |
| R5 | 不拿旧值当实时 | P0 | `quote_ts` 超阈值 → `state=stale`，页面黄色提示，卡片不再标「实时」 |
| R6 | 发布端原子写，读不到半截文件 | P0 | 先写 `.tmp` 再 `os.replace`；消费端解析失败保留上一版并降级 |
| R7 | 成分名单优先级明确 | P1 | 实时 `members` > 本地 JSON > `block_zs.dat`，页面显示当前来源 |
| R8 | 侧车异常不影响宿主策略 | P0 | `fetch_quotes` 抛错被捕获、写日志、下一轮继续；不 `sys.exit` 宿主 |
| R9 | 实时模式下刷新频率跟上 | P1 | 实时源新鲜时后台循环 5 秒一轮；页面平均延迟 ≤ 10 秒 |
| R10 | 不猜 API | P0 | `fetch_quotes()` 未确认前保持 `raise`；文档与代码都标注「待确认」 |

---

## 8. 上机验证步骤

### 8.1 现在就能做（不需要金字塔 API）

```bat
cd /d D:\juejintdx

:: 1) 发布器自检：写 JSON + SQLite，并用消费端读回
python scripts\quote_bridge.py selftest

:: 2) 侧车自检：模拟金字塔侧那条链路
python scripts\quote_sidecar.py --repo D:\juejintdx --self-test
```

预期：两条命令都输出 `"state": "fresh"`，`run\quote_snapshot.json` 出现，`quotes ≥ 9`（selftest 造了 9 条）。

### 8.2 页面（用自检产生的快照）

```bat
start D:\juejintdx\start_web.bat
```

打开 `http://127.0.0.1:8770/` → 「市场温度」：

| 检查项 | 期望 |
| --- | --- |
| 副标题 | 「数据源：金字塔实时行情（… · N 秒前）」 |
| 页头徽标 | 绿色「实时行情（金字塔）· N 秒前更新」 |
| 卡片 | 「实时 日期（金字塔实时行情）」；只有 6 个指数里有报价的那几个有涨跌幅 |
| 90 秒内不刷新 | 徽标变黄「实时源停更（N 秒前，阈值 90 秒）· 已回退日线：…」，提示条同步出现 |
| 把 `run\quote_snapshot.json` 改坏 | 红色「实时源不可用 · 已回退日线」；页面不白屏、日线数据照常 |
| `setx BREADTH_QUOTE off` 后重启 | 副标题「未接金字塔实时快照」，与改造前完全一致 |

### 8.3 API 确认后（侧车真正取数）

1. 填 `scripts/quote_sidecar.py` 的 `fetch_quotes()`；
2. 在金字塔里以策略/脚本方式启动它（入口形式见第二轮探测结果），或先用
   `"D:\Weisoft Stock(x64)XD\Python\python.exe" ...\quote_sidecar.py --once` 验证一次；
3. 看 `logs\quote_sidecar.log`：出现「[发布] N 条行情 … → …\quote_snapshot.json」即为成功；
4. 页面照 §8.2 验收，「N 秒前」应持续刷新。

---

## 9. 已知限制

1. **API 未确认前侧车不取数**：`fetch_quotes()` 保持 `raise`，`--self-test` 只验证管道。这是刻意的，
   避免猜错接口把宿主策略拖崩。
2. 金字塔用的是 **CPython 3.7**，侧车与 `quote_bridge.py` 都按 3.7 语法写（已用 `ast.parse(feature_version=(3,7))` 校验）；
   不要往侧车里加 3.8+ 语法（海象、`dict |` 等）。
3. 实时段数取决于发布端能一次性取多少只标的：6 个指数 + 成分股（沪深300 就 300 只），
   如果 API 只支持自选股/有限只数，需要分批并在侧车里限速。
4. 指数成分名单仍可能依赖本地文件；金字塔若没有成分接口，`config/breadth_constituents.json` 就是唯一来源，
   调仓后要手工更新（诊断命令会提示缺失）。
5. 盘后（`session_state=closed`）实时快照可能停在 15:00 的最后一次推送：页面会显示「休市」，
   但**不会**自动切回日线口径；如需收盘后按日线结算，等 `quote_ts` 超阈值即可自然降级。
