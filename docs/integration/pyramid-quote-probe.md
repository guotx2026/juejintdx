# 市场温度 · 行情源换成金字塔券商版实时行情（第一阶段：只读探测 + 方案对比）

「市场温度」现在读 `vipdoc` 日线：盘后准确、盘中非实时。用户要求换成**信达证券金字塔券商版**
（装在 `D:\Weisoft Stock(x64)XD`）的实时行情。本金字塔不在开发沙箱里，任何接口都没法在这里试，
所以第一阶段**只做两件事**：给一个能在用户机器上一键跑的只读探测脚本，和一份基于探测结果可落地的
方案对比。**不猜 API**，探测不到的一律进「待确认」。

- 脚本：`scripts/probe_pyramid.py`（纯标准库，Python 3.9+，目标 3.12）
- 自测：`tests/test_probe_pyramid.py`（9 个用例：结构、脱敏、GBK 配置、不写被探测目录、指纹稳定、拒绝不安全输出目录）
- 后端现状：`readside/breadth.py` + `scripts/breadth_cli.py`，见 [市场温度监控](breadth-monitor.md)

---

## 1. 一条命令

```bat
python "D:\juejintdx\scripts\probe_pyramid.py"
```

用只读 Web 的解释器跑也可以（脚本不 import 任何项目模块）：

```bat
"D:\juejintdx\.venv-web\Scripts\python.exe" "D:\juejintdx\scripts\probe_pyramid.py"
```

可选参数（默认值就是用户机器上的实际路径，通常不用改）：

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `--root` | `D:\Weisoft Stock(x64)XD` | 金字塔安装目录 |
| `--out` | `D:\juejintdx\logs` | 报告目录；**落在 `--root` 内会被拒绝**（退出码 2） |
| `--depth` | `2` | 目录结构展示层数（至少 2） |
| `--max-files` | `300000` | 遍历文件数上限，超过即截断并在报告里标注 |
| `--max-list` | `200` | 清单类字段最大条数（可疑文件、模块名） |

产出固定两个文件（同名覆盖，便于反复对照）：

```
D:\juejintdx\logs\pyramid_probe.json     机器可读，含内容指纹
D:\juejintdx\logs\pyramid_probe.txt      人读版，直接发回即可
```

退出码：`0` 正常；`1` 根目录不存在/不可读（报告照样写，便于看错在哪）；`2` 参数不合法或输出目录不安全。

---

## 2. 脚本保证什么、不保证什么

**保证（都有测试兜底）**

1. **只读**：只 `os.scandir` / `open(..., "rb")`，不创建、不修改、不删除被探测目录里的任何文件；
   报告写在 `--out`，且 `--out` 落在 `--root` 内时直接拒绝执行。
2. **不输出凭据**：配置文件只打印**键名 + 开关状态**，值一律不落盘；键名命中
   account / password / token / key / license / 账号 / 密码 / 密钥 等词时整条跳过，报告里只留一个条数。
   `.py`/`.txt` 头部内容里的 `xxx = yyy` 也会被替换成 `***（已省略）`。
3. **结果稳定**：每层目录按名字排序，截断只按文件计数（不看耗时）；`generated_at` / `duration_ms`
   之外的字段逐字节可复现，`fingerprint` 必须一致。金字塔自己改了文件，指纹才会变。
4. **零依赖**：只用标准库；没有金字塔也能跑；`winreg` 缺失（非 Windows）时自动跳过注册表探测。

**不保证（故意不写）**

- 不判断金字塔有没有 Python/COM 接口的**可调用性**。脚本只能看到「有没有 python dll、有没有
  site-packages、注册表里有没有 ProgID、demo 里怎么写」，看不到函数签名与返回值字段。
- 不读金字塔的数据文件内容（`.day`/`.dat`/数据库），只统计目录与体积。
- 不判断行情是否真的实时，只给「配置里有没有开启行情导出」这类间接证据。

---

## 3. 探测项 → 报告字段对照

| 用户要求 | 报告字段 | 口径 |
| --- | --- | --- |
| 目录结构（两层 + 体积） | `tree[]` / `walk` | 逐目录累计 `bytes` / `files` / `dirs`；`vipdoc`、`$RECYCLE.BIN`、`__pycache__` 等与接口无关的大目录剪枝，不参与遍历 |
| `.py/.pyw/.dll/.pyd` 里的可疑项 | `suspicious.items[]` | 文件名（含扩展名，忽略大小写）命中 `weisoft` / `pyramid` / `wstock` / `pyd` / `api`；`.pyd` 本身是 Python 扩展，全部列入并标注 `reasons` |
| 内嵌 Python | `python.dlls[]` / `python.exe[]` / `python.dirs` | `python*.dll`、`python.exe`（深度 ≤ 2），`Lib`、`Lib\site-packages`、`Scripts`、`DLLs` |
| 可 import 的模块清单 | `python.top_level` | **静态扫目录名**（有 `__init__.py` 的包 + `.py`/`.pyd` 文件名），不 import、不执行任何代码；只用 `find_spec` 查本机 Python |
| 示例 / 文档脚本 | `demo_docs[]` | `demo/demos/example/examples/sample/samples/doc/docs/help` 目录下 `.py/.pyw/.txt/.md`，取文件头 40 行（脱敏、单行截断 160 字） |
| 行情导出相关配置 | `config_scan.files[]` | `*.ini` / `*.cfg` / `*.xml`（≤ 1 MB），键名命中 `quote` / `market` / `export` / `数据` / `行情`；只给 `on` / `off` / `unset` / `numeric` / `configured` |
| 自动判定 | `verdict` / `findings` | 只写证据能支撑的结论，例如 `sidecar_python: possible`、`com_channel: traces_found`、`unknown`（无证据） |
| 探测不到的 | `open_questions[]` | 自动生成的待确认清单（问题 + 为什么卡住） |

`verdict` 取值只有三种，避免把猜测写成事实：

- `possible`：前置条件已具备（比如找到了内嵌 Python + `Lib\site-packages`）；
- `traces_found`：只发现痕迹（注册表 ProgID、配置里开着的导出项），是否真能用要人工确认；
- `unknown`：没有证据，不代表不存在。

---

## 4. 接入方案对比

先说共同约束（三条硬边界，三个方案都必须满足）：

1. 实时行情**只用于「市场温度」**，不得进入 `main.py` 的交易路径（下单、风控、池参数都不碰行情源）；
2. 只读 Web 进程（`readside/webapp.py`）**继续只读**，不 import 金字塔相关库、不持有金字塔句柄；
3. **不新增第二个常驻 Web 服务**。允许有一个「采集/发布」角色，但它不是 HTTP 服务，也不监听端口。

### 4.1 总表

| | A. 金字塔侧 Python 写文件 / SQLite（侧车发布器） | B. 金字塔 DLL / COM 直连 | C. 金字塔自带行情导出到本地文件 |
| --- | --- | --- | --- |
| 数据延迟量级 | 秒级：发布间隔（建议 3~5 秒）+ 消费轮询间隔（建议 ≤ 5 秒） | 毫秒~秒级（有推送回调则毫秒；只能轮询则是轮询间隔） | 分钟级或盘后级，取决于导出计划 |
| 进程边界 | 发布代码跑在**金字塔进程内**；Web 只读文件/库文件 | 采集代码跑在**独立采集进程**（Web 不能直连，见约束 2） | 全在金字塔内；我们只读导出文件；零新增进程 |
| 前置条件 | 金字塔内嵌 Python 可用（脚本自动判定）；能在金字塔里挂脚本/策略；能写一个共享目录；脚本里能拿到行情 | 官方公开 COM ProgID / SDK，位数匹配（x64），金字塔运行中，许可证允许 | 导出功能存在、字段与频率可配、导出目录可指定 |
| 主要失败模式 | 金字塔未启动→文件停更；脚本异常影响宿主策略；半截文件被读；多实例重复写；SQLite 锁竞争 | 升级改接口；STA/线程模型不当导致卡死；金字塔崩溃带走采集；高频调用拖慢行情刷新 | 导出被覆盖/清空；字段顺序或编码变化；只导自选股；停更无任何信号 |
| 与金字塔自身策略冲突 | **中**：同一进程共享 GIL / 事件循环，发布函数必须 O(少量) 且不阻塞；建议挂在独立策略槽位 | **中~高**：COM 调用若落在 UI 线程会拖慢行情；必须限速、异步、单独进程 | **低**：只是多一个导出任务，抢一点磁盘 IO |
| 我们侧改动量 | 小：`readside/breadth.py` 增加一个「实时快照」读取源，页面加数据源标注 | 中：新增独立采集进程 + 守护/自启 + 故障转移 | 小：加一个导出文件解析器（格式待确认） |
| 是否满足三条硬边界 | 满足 | 满足（采集进程不是 Web 服务，但需明确它不监听端口） | 满足 |
| 当前证据 | 见 `verdict.sidecar_python` / `verdict.sqlite_channel` | 见 `verdict.com_channel` | 见 `verdict.file_export_channel` |

### 4.2 A：金字塔侧 Python 发布器（首选，待探测结果确认）

两种发布通道，优先 **A2 SQLite**，A1 作为兜底：

- **A1 原子写文件**：发布器把快照写到 `D:\juejintdx\run\quote_snapshot.json`，
  先写 `.tmp` 再 `os.replace` 原子替换（现有 `readside/breadth.py` 的 `_atomic_write` 就是这个套路）；
  消费端按 `mtime` + 内容里的 `published_at` 判活。
- **A2 SQLite（WAL）**：发布器维护 `D:\juejintdx\run\quote.sqlite`，每次发布一个事务写入
  `meta` / `quotes` / `members` 三张表（草案见 §7）。Web 侧用 `sqlite3` 只读连接（`mode=ro`），
  不写、不加锁等待。WAL 下读写并发最友好。

前置条件（脚本能自动判定前两条）：

1. 存在内嵌 Python：`python*.dll` + `Lib\site-packages` → `verdict.sidecar_python = possible`；
2. 内嵌 Python 带 `sqlite3`（`DLLs\_sqlite3.pyd` 或 `Lib\sqlite3`）→ `verdict.sqlite_channel = possible`；
3. 金字塔允许挂自定义脚本/策略，且能取到行情（**待确认 Q1/Q2**）；
4. 有一个两边都能写的目录。**不要写金字塔安装目录**（升级会被覆盖、也可能被当成非法写入），
   统一写 `D:\juejintdx\run\`。

失败模式与对策（第二阶段要实现）：

| 失败 | 表现 | 对策 |
| --- | --- | --- |
| 金字塔没开 / 没登录 | 快照不再更新 | 快照带 `published_at`；页面超过 N 秒显示「实时源停更，回退日线」 |
| 发布脚本抛异常 | 宿主策略可能被拖累 | 发布函数整体 try/except + 计数，异常只停发布不停策略；单次发布限时 |
| 读到半截文件 | JSON 解析失败 | 原子替换 + 校验 `schema`/`seq`，失败保留上一份快照 |
| 多开金字塔实例 | 重复写、互相覆盖 | 快照带 `publisher_pid` + `seq`，同 `seq` 不重复落盘 |
| SQLite 锁 | 写超时 | WAL + `busy_timeout`，写失败退化为 A1 |

冲突控制：发布代码只做「取数 → 写盘」，**不做计算、不读日线、不写 `trader_state.db`**；
建议独立策略槽位或独立脚本，避免和用户自己的策略共用同一个事件回调。

### 4.3 B：DLL / COM 直连（A 不可行时的备选）

前置条件：官方文档给出 ProgID/接口签名，或提供 SDK（`.dll` + `.h`）；位数必须是 x64（与金字塔一致）；
调用时金字塔必须在运行；许可证/账号允许外部程序取数。这些都**只能人工确认**，脚本只能给
`verdict.com_channel`（注册表里有没有 weisoft/pyramid/wstock 的 ProgID）。

进程边界：**不能放进 Web 进程**（约束 2）。做法是独立采集进程（`scripts/quote_bridge.py` 之类，
非 HTTP、不开端口）→ 写 `run/quote_snapshot.json` 或 SQLite → Web 只读同一份文件，与方案 A 的消费端完全一样。
好处是 A/B 可以共用消费端，切换只换发布端。

失败模式：金字塔升级改接口（版本探测 + 启动自检）；COM 单元套间/线程模型不当导致挂起（后台线程 + 超时）；
金字塔崩溃带走采集器（守护 + 指数退避重连）；高频调用拖慢行情刷新（批量取数 + 限速 + 只取需要的 6 个指数
和其成分股）。

与策略冲突：真正风险在「COM 调用落进金字塔 UI 线程」。必须限速、异步、可熔断；一旦发现行情刷新变慢就
降频或退回方案 A/C。

### 4.4 C：金字塔自带行情导出（最低成本兜底）

前置条件：导出功能存在且能配（脚本的 `config_scan` 只能给「配置里有没有开着的 quote/market/export 键」，
**不能证明能导出实时逐笔**）；字段顺序、编码（GBK/UTF-8）、频率、是否只导自选股，都要人工确认（**Q5**）。

延迟：如果是「每分钟导出」就是分钟级，如果是「收盘后导出」就退化成现在的日线口径——那就没有解决用户的问题。
所以方案 C 只有在导出频率 ≤ 1 分钟时才可接受，且页面必须标注真实延迟。

失败模式：文件被覆盖/清空、字段顺序变化、编码变化、只导部分标的、停更无信号。对策：按表头/列数做格式校验，
解析失败保留上一份；`mtime` 超时判定停更。

与策略冲突：最低，只是多一个导出任务抢 IO；大批量导出时可能有卡顿。

### 4.5 推荐顺序

1. **A2 → A1**：延迟可控、边界最干净（Web 只读文件）、不新增 HTTP 服务；前提是探测结果确认内嵌 Python 可用；
2. **B**：A 不可行（没有内嵌 Python、也不允许挂脚本）时再上，成本是独立采集进程 + 版本适配；
3. **C**：只作为「分钟级也能接受」时的兜底，或作为 A/B 停更时的降级源。

无论选哪个，`readside/breadth.py` 的消费端都只认「一份带时间戳的快照」，日线路径保留为降级源，
页面明确显示当前用的是「实时 / 分钟级 / 盘后日线」哪一种——这是 R5（不拿盘后冒充实时）的延续。

---

## 5. 第一阶段验收标准

| 编号 | 要求 | 优先级 | 验收标准 |
| --- | --- | --- | --- |
| P1-1 | 一条命令产出两份报告 | P0 | 执行后 `D:\juejintdx\logs\pyramid_probe.json` 与 `.txt` 同时存在，退出码 0 |
| P1-2 | 只读 | P0 | 探测前后被探测目录的文件列表与大小完全一致（`test_probed_directory_is_untouched`） |
| P1-3 | 不泄露凭据 | P0 | 在 JSON/TXT 里搜不到 `quote.ini` 中的账号/密码值；配置文件只出现键名与 `on/off` |
| P1-4 | 结果稳定 | P0 | 连续两次执行 `fingerprint` 一致；除 `generated_at`/`duration_ms` 外内容一致 |
| P1-5 | 不写危险位置 | P0 | `--out` 位于 `--root` 内时退出码 2 且不创建目录 |
| P1-6 | 覆盖六类探测项 | P1 | 目录两层体积、可疑项、内嵌 Python 与模块清单、示例脚本头 40 行、行情配置键、待确认清单齐全 |
| P1-7 | 不猜 API | P0 | 报告里没有「某函数可调用」这类结论；`verdict` 只有 `possible`/`traces_found`/`unknown` |
| P1-8 | 零依赖 | P0 | 用系统 Python 3.12 直接跑通，不需要 `pip install` |

---

## 6. 优先确认的前三个问题

1. **金字塔券商版到底有没有可编程取数通道？** 是官方 Python（策略/脚本）、COM/加载项，还是只能靠内置导出？
   以哪份文档/示例为准？（脚本会把 `demo` 里的脚本头 40 行打出来，就是为了回答这个。）
2. **实时数据的粒度与字段**：推送频率多少、包含最新价/昨收/涨跌幅/成交量吗、一次能取多少只？
   这决定「市场温度」能不能 3~5 秒刷新，以及成分股涨跌家数是不是要批量拉。
3. **挂自定义脚本会不会和用户自己的策略抢资源/抢槽位？** 如果发布器只能寄生在策略进程里，
   就必须先确认它不会阻塞下单、不会被金字塔当成非法脚本。

其余待确认（脚本会按探测结果自动生成）：内嵌 Python 能否装第三方库、内置导出的目录/频率/字段、
有没有对外 COM、6 个指数的成分股名单在金字塔里的来源。

---

## 7. 第二阶段数据契约（草案，全部待确认）

> 下面只是为了让第一阶段结果能直接对照，字段名/表名在拿到探测结果前都可以改。
> 约束：只覆盖 6 个指数与其成分股，**不含任何委托、成交、账户字段**。

SQLite（方案 A2，`D:\juejintdx\run\quote.sqlite`，WAL）：

```
meta(key TEXT PRIMARY KEY, value TEXT)
    schema=juejintdx.quote/1
    source=pyramid:<通道名>
    published_at=2026-12-22 14:31:05      -- 发布端写入时间
    quote_ts=2026-12-22 14:31:03           -- 行情自身时间戳（待确认有没有）
    seq=1024                               -- 单调递增，消费端去重用
    publisher_pid=12345
    session_state=trading                  -- pre_open/trading/lunch/closed

quotes(code TEXT PRIMARY KEY, market TEXT, name TEXT,
       last REAL, prev_close REAL, pct REAL,
       volume REAL, amount REAL, ts TEXT)

members(index_code TEXT, member_code TEXT, market TEXT,
        PRIMARY KEY(index_code, member_code))
```

JSON（方案 A1/B/C 的统一格式，字段与上表一致）：

```json
{
  "schema": "juejintdx.quote/1",
  "source": "pyramid:unknown",
  "published_at": "2026-12-22 14:31:05",
  "quote_ts": "2026-12-22 14:31:03",
  "seq": 1024,
  "session_state": "trading",
  "quotes": [{"code": "000300", "market": "sh", "last": 3980.12, "prev_close": 3950.0, "pct": 0.76, "ts": "2026-12-22 14:31:03"}],
  "members": [{"index_code": "000300", "member_code": "600000", "market": "sh"}]
}
```

消费端规则（第二阶段实现时写进 `readside/breadth.py`）：

1. 只读打开（`sqlite3` 的 `mode=ro` 或直接读 JSON），拿不到就回退现在的日线口径；
2. `published_at` 超过阈值（建议 60 秒）视为停更 → 页面显示「实时源停更，回退日线」，不静默降级；
3. 成分股涨跌家数用 `quotes` 里 `pct` 的正负统计，停牌（无 `last`）单列，不改现有 `counts` 字段含义；
4. 页面新增一个「数据源」标注：`实时 / 分钟级 / 盘后日线`，与现有 `freshness` 合并展示。

---

## 8. 补丁包（用户机器没有 `.git`）

补丁包只含**新增文件**，不覆盖任何已有文件：

```
juejintdx-pyramid-probe-v1/
  files/scripts/probe_pyramid.py
  files/tests/test_probe_pyramid.py
  files/docs/integration/pyramid-quote-probe.md
  manifest.sha256
  install.bat
  rollback.bat
  README-PATCH.txt
```

覆盖：解压后双击 `install.bat`（默认目标 `D:\juejintdx`，可用 `install.bat "D:\juejintdx"` 指定）。
已存在同名文件时脚本会停下并提示，不会覆盖用户改过的版本；确认要覆盖加 `/force`。

回滚：双击 `rollback.bat`，只删除上面 3 个新增文件；`logs\pyramid_probe.*` 属于探测产物，不会被删。

校验：`certutil -hashfile <文件> SHA256` 与 `manifest.sha256` 对照；或解压后先跑一次
`python files\scripts\probe_pyramid.py --root <假目录> --out <临时目录>` 自测（脚本没有项目依赖）。

---

## 9. 已知限制

1. 探测的是**文件名与配置键**，不是接口可用性；注册表看不到 ProgID 不等于没有 COM，看到也不等于开放。
2. 体积统计会剪枝 `vipdoc` 等大目录，所以「总体积」是接口相关部分的体积，不是磁盘占用。
3. 文件数超过 `--max-files` 会截断，报告里会标注；截断只影响清单完整性，不影响已列项的正确性。
4. 报告里的示例脚本头 40 行经过脱敏，若发现仍有疑似凭据，请直接删掉那几行再发回，不要发原文件。
5. 第二阶段落地前，页面上「市场温度」仍然是日线口径，**不要**把本阶段的报告当成「已经实时」。
