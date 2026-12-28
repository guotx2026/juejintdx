# 交易监控 v0.1 运维部署手册（Windows 交易机）

> 适用对象：在**无限易 / 金字塔 / 掘金量化终端**所在交易机上，把 `main.py`、`state_store.py` 的最小补丁、`cash_flows` 数据层和只读 Web 服务部署到位。
>
> 目标：照着本文从第一步执行到最后一步，不需要再找人确认。每一步都写了**目的、命令、预期输出、失败怎么办**。
>
> **v0.1 部署模型：唯一运行目录是 `D:\juejintdx`。**
> 代码、状态库、venv、启动脚本全部在 `D:\juejintdx`；C 盘旧目录
> `C:\Users\guotx\Documents\DuMate\掘金量化\multi_pool_trader` **只读**：只从其中复制 `trader_state.db`（及 `-wal`/`-shm`）出来，**不迁移、不删除、不改名**，也不再把 `main.py` 复制回去。
> 策略、控制台、脚本统一读取环境变量 `TRADER_STATE_DB`；未设置时 `main.py` / `console.py` 落在自身所在目录，其它调用缺省落在当前工作目录。下文统一用 `$DB` 表示 `D:\juejintdx\trader_state.db`。

---

## 目录

- [0. 部署前准备与执行窗口](#0-部署前准备与执行窗口)
  - [0.0 一键部署（推荐）](#00-一键部署推荐)
  - [0.4 C 盘旧目录只读约束与迁移确认](#04-c-盘旧目录只读约束与迁移确认)
  - [0.5 启动策略报 protobuf 错误怎么办](#05-启动策略报-protobuf-错误怎么办)
- [1. 停止策略并备份数据库](#1-停止策略并备份数据库)
- [2. 安装 / 更新 D:\juejintdx 的代码（不写 C 盘）](#2-安装--更新-djuejintdx-的代码不写-c-盘)
- [3. 重启策略](#3-重启策略)
  - [3.4 双击 start_strategy.bat（可选）](#34-双击-start_strategybat可选)
- [4. 验证新字段开始落库](#4-验证新字段开始落库)
- [5. 执行 migration 建 cash_flows](#5-执行-migration-建-cash_flows)
- [6. 录入历史出入金并写每日核对标记](#6-录入历史出入金并写每日核对标记)
- [7. 建独立 venv 并启动 Web 服务](#7-建独立-venv-并启动-web-服务)
- [8. 把 Web 配成开机自启](#8-把-web-配成开机自启)
- [9. 次日开盘验收清单](#9-次日开盘验收清单)
- [10. 回滚方案](#10-回滚方案)
- [11. 不要做的事](#11-不要做的事)
- [12. 股票名称](#12-股票名称)
- [13. 池配置怎么改](#13-池配置怎么改)
- [附录 A：常用 SQL 查询包](#附录-a常用-sql-查询包)
- [附录 B：故障速查表](#附录-b故障速查表)

---

## 0. 部署前准备与执行窗口

### 0.0 一键部署（推荐）

**目的**：用脚本完成「代码 → D 盘、数据库迁移 → D 盘、venv、start_web.bat」，全程不写 C 盘源目录。

**前置**：Windows PowerShell 5.1（Win10 自带）、Python 3.9+（`py -3` 可用）、git（仅 `-FromGit` 需要）。

**命令**（解压发布包 `juejintdx-v0.1-win.zip` 后，在包根目录执行）：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\deploy\windows\install.ps1
```

同一入口的常用变体：

```powershell
# 从 zip 直接安装（解压到 D:\juejintdx\.install-tmp，装完自动清理）
powershell -NoProfile -ExecutionPolicy Bypass -File .\deploy\windows\install.ps1 -SourceZip D:\download\juejintdx-v0.1-win.zip

# 从 git 拉取 / 更新 D:\juejintdx
powershell -NoProfile -ExecutionPolicy Bypass -File .\deploy\windows\install.ps1 -FromGit

# 已手工放好库，只装代码和 Web
powershell -NoProfile -ExecutionPolicy Bypass -File .\deploy\windows\install.ps1 -SkipDbCopy

# 覆盖 D 盘已有库（脚本会先备份成 trader_state.db.bak.<时间戳>）
powershell -NoProfile -ExecutionPolicy Bypass -File .\deploy\windows\install.ps1 -Force

# 离线机器：跳过 pip，只装代码与脚本
powershell -NoProfile -ExecutionPolicy Bypass -File .\deploy\windows\install.ps1 -SkipWebDeps

# 可选：登录自启（计划任务 / 启动快捷方式）；不想每次登录都弹浏览器就加 -NoBrowser
powershell -NoProfile -ExecutionPolicy Bypass -File .\deploy\windows\install.ps1 -RegisterTask -NoBrowser
powershell -NoProfile -ExecutionPolicy Bypass -File .\deploy\windows\install.ps1 -CreateShortcut -NoBrowser
```

参数：`-SourceZip`、`-FromGit`、`-SkipDbCopy`、`-Force`、`-Port`（默认 8770）、`-NoBrowser`、`-TargetDir`（默认 `D:\juejintdx`）、`-SourceDir`（默认 C 盘旧目录，只读）、`-SkipWebDeps`、`-RegisterTask`、`-CreateShortcut`。

**脚本行为**：

1. 校验目标目录不在 C 盘源目录内；每次写操作前都做只读校验。
2. 复制代码：`main.py`、`state_store.py`、`signals.py`、`tdx_blocks.py`、`pb_compat.py`、`security_names.py`、`pool_ops.py`、`auto_picks.py`、`console.py`、`trade_stats.py`、`start_strategy.bat`、`scripts/`、`readside/`、`web/`、`vendor/`、`docs/`、`deploy/`、`requirements-web.txt`。
3. 复制 `trader_state.db` 及存在的 `-wal`/`-shm`：复制前打印源/目标并确认；默认不覆盖 D 盘已有库；复制后执行 `PRAGMA integrity_check`，不通过即停。
4. 建 `D:\juejintdx\.venv-web` 并 `pip install -r requirements-web.txt`；离线用 `-SkipWebDeps` 跳过。
5. 生成 `start_web.bat`（设置 `TRADER_STATE_DB`、`WEB_PORT`、`START_OPEN_BROWSER`，调用 `scripts\run_web.py`，端口就绪后自动打开浏览器，见 7.2.1）和 `启动策略.txt`。服务器 / 计划任务场景加 `-NoBrowser` 生成「不自动打开」的版本。
6. 复核 C 盘源码文件指纹未变，打印验收清单与下一步。

**每次重跑都幂等**：目录 / venv 已存在则跳过创建；`start_web.bat` 内容一致则不重写；D 盘已有库默认保留。任一步失败立即停止并打印原因，日志在 `D:\juejintdx\logs\install-*.log`。

脚本不能替代第 1 节的库备份与第 9 节的验收；首次部署后仍按 0.4 确认策略用的是新库。

### 0.1 建议执行窗口：非交易时段

**建议在交易日 15:10 之后、或周末/节假日执行。**
最稳妥的顺序是：收盘 15:05 定格完成 → 15:10 确认权益已定格 → 再停策略部署。

不要在 09:15–15:00 之间重启策略，尤其不要跨 09:15 盘前准备、09:25 集合竞价、14:55–15:05 收盘定格。

原因：

1. **持仓跟踪会从账户重新建立，不是原样保留。** 重启瞬间如果柜台持仓查询失败，内存里会短暂没有持仓跟踪；止盈止损、死叉卖出都依赖它。
2. **卖出冷却 `exit_cooldown` 会清空。** 刚卖出的标的在重启后可以立刻再次买入，丢掉原本 30 分钟的同标的再买入冷却。
3. **订阅状态会重建。** 重启后重新订阅，每只标的的第一根 bar 不判死叉/回落/买入（已有持仓仍会先判固定止盈止损）；新的买入信号会延后约 5 分钟。
4. **当日买入缓存、未回报委托、事件去抖状态会丢失。** T+1 仍然以柜台 `volume_today` / `available` 为准，但内部缓存不再完整。
5. **15:05 定格不能被错过。** 15:05 之后重启，新代码会从 `meta.equity_close` 恢复“今日已定格”；如果在 15:05 前重启，必须保证新进程能活到 15:05 并成功执行定格。
6. **回落止盈高点会从 `meta.trail_high` 恢复，但只有持仓重建成功才接得上。** 不要把这个恢复过程放在盘中。

如果只能在盘前做，最晚在 08:30 前完成并验证；不要拖到 09:15 盘前任务已经开始。

### 0.2 变量约定（先在一个 PowerShell 窗口里执行一次）

下面所有命令都假设这些变量已设置。**每开一个新的 PowerShell 窗口都要重新执行**。

```powershell
# ===== 路径约定（v0.1：只装 D 盘，C 盘只读）=====
$TARGET    = "D:\juejintdx"                                                              # 唯一运行目录
$REPO      = $TARGET                                                                      # 兼容旧章节：仓库工作副本
$STRAT_DIR = $TARGET                                                                      # 兼容旧章节：策略运行目录
$SRC_DIR   = "C:\Users\guotx\Documents\DuMate\掘金量化\multi_pool_trader"                # C 盘旧目录：只读
$BACKUP    = "D:\backup\juejintdx-20261218"                                               # 本次部署备份目录

# ===== 下面一般不用改 =====
$DB        = Join-Path $TARGET "trader_state.db"
$WEB_VENV  = Join-Path $TARGET ".venv-web"
$env:TRADER_STATE_DB = $DB
$env:DB_PATH  = $DB
$env:BAK_PATH = Join-Path $BACKUP "trader_state.db"

Write-Host "TARGET    = $TARGET"
Write-Host "SRC_DIR   = $SRC_DIR  (只读)"
Write-Host "DB        = $DB"
Write-Host "BACKUP    = $BACKUP"
```

`cmd` 等价写法：

```bat
set "TARGET=D:\juejintdx"
set "REPO=%TARGET%"
set "STRAT_DIR=%TARGET%"
set "SRC_DIR=%USERPROFILE%\Documents\DuMate\掘金量化\multi_pool_trader"
set "BACKUP=D:\backup\juejintdx-20261218"
set "DB=%TARGET%\trader_state.db"
set "WEB_VENV=%TARGET%\.venv-web"
set "TRADER_STATE_DB=%DB%"
set "DB_PATH=%DB%"
set "BAK_PATH=%BACKUP%\trader_state.db"
```

Linux 等价写法（如果只是本地验证）：

```bash
TARGET=/opt/juejintdx
REPO="$TARGET"
STRAT_DIR="$TARGET"
SRC_DIR="$TARGET"                 # Linux 验证时没有 C 盘，源目录按需替换
BACKUP=/backup/juejintdx-20261218
DB="$TARGET/trader_state.db"
WEB_VENV="$TARGET/.venv-web"
export TRADER_STATE_DB="$DB"
export DB_PATH="$DB"
export BAK_PATH="$BACKUP/trader_state.db"
```

> 路径含中文或空格时，PowerShell 用双引号包住；`cmd` 用 `set "变量=值"` 的写法，等号两边不要空格。
>
> 本文的 `sqlite3` 命令要求 PATH 里有 sqlite3 命令行工具。如果没有，直接用同一节给出的 Python 一行命令；不要用 Excel 或图形工具直接改库。

### 0.3 确认三件事

**目的**：确认仓库、真实库、策略进程三者的位置，避免把补丁装到错误的库或启动两个策略实例。

1. 仓库有最新 master。
2. `$DB` 指向策略目录下真实库。
3. 当前最多只有一个 `main.py` 进程。

**命令**：

```powershell
Set-Location $REPO
git status --short
git remote -v
git fetch origin
git pull --rebase origin master
git log -1 --oneline

Write-Host "--- 真实库 ---"
Test-Path $DB
if (Test-Path $DB) { Get-Item $DB | Select-Object FullName, Length, LastWriteTime }

Write-Host "--- 当前 main.py 进程 ---"
Get-CimInstance Win32_Process |
  Where-Object { $_.CommandLine -like "*main.py*" } |
  Select-Object ProcessId, CommandLine
```

**预期输出**：

- `git status --short` 没有已跟踪文件的改动；`git log -1` 至少包含 `b838494 fix(web): 默认 API 地址改为同源，file:// 回退 8770` 或更新的提交。
- `Test-Path $DB` 为 `True`，`LastWriteTime` 是最近交易时间。
- `main.py` 进程为 0 个或 1 个。部署前建议先停掉，后面第 1 步会做。

**失败怎么办**：

- `git pull` 报本地改动冲突：先 `git status` 看清楚改了哪些文件。**不要 `git reset --hard`**，也不要覆盖 `token.local`、`account.local`、`trader_state.db`；这些文件本来就在 `.gitignore` 里。必要时先 `git stash push -u`，部署完再按需恢复。
- `git pull` 认证失败：本机应使用现有 SSH 身份。先执行 `ssh -T git@github.com`，看到 `successfully authenticated` 再重试。远程是 HTTPS 时，可临时用 SSH 地址拉取：
  `git pull --rebase git@github.com:guotx2026/juejintdx.git master`。
- `Test-Path $DB` 为 `False`：首次迁移前 `D:\juejintdx\trader_state.db` 本来就不存在（由 install.ps1 从 C 盘只读复制）。已迁移后仍为 `False`，说明 `-SkipDbCopy` 用错或复制失败：回到 0.0 重跑，或按下面命令找真实库：

```powershell
Get-ChildItem "$env:USERPROFILE\Documents" -Filter trader_state.db -Recurse -ErrorAction SilentlyContinue |
  Select-Object FullName, Length, LastWriteTime

# 如果文档目录没有，再查 D 盘（可能较慢）
Get-ChildItem 'D:\' -Filter trader_state.db -Recurse -ErrorAction SilentlyContinue |
  Select-Object FullName, Length, LastWriteTime
```

- 同时存在 C 盘旧库和 D 盘库：迁移后**以 `D:\juejintdx\trader_state.db` 为唯一运行库**；C 盘旧库只作为回滚点保留，不写入、不删除。首次迁移前，C 盘旧库里正在被写入的那个才是真实库。
- 发现两个 `main.py` 进程：先全部停掉，确认只剩一个再继续。双实例会重复下单、重复写库。
- 如果终端是内嵌 Python 运行策略，进程命令行里可能看不到 `main.py`；这时以 `meta.heartbeat` 是否停止刷新来判断策略是否真的停了，不要只依赖进程列表。

### 0.4 C 盘旧目录只读约束与迁移确认

**只读约束（硬性）**：

- 只允许**读取** `C:\Users\guotx\Documents\DuMate\掘金量化\multi_pool_trader` 下的文件。
- 不迁移、不删除、不重命名、不改权限；不把新 `main.py` 复制回该目录；不在该目录建 venv / 日志 / 临时文件。
- 迁移后该目录保持原状，作为回滚点（见 10.6）。

**迁移后确认策略用的是新库**（三个独立证据，缺一不可）：

1. **文件时间**：策略启动 20 秒后，`D:\juejintdx\trader_state.db` 的 `LastWriteTime` 持续刷新；C 盘旧库停住不再变化。

```powershell
Get-Item D:\juejintdx\trader_state.db, (Join-Path $SRC_DIR "trader_state.db") |
  Select-Object FullName, Length, LastWriteTime
```

2. **心跳**：D 盘库 `meta.heartbeat` 在最近 1 分钟内刷新（Web 页面状态区也会显示；有 sqlite3 CLI 时）：

```powershell
sqlite3 "D:\juejintdx\trader_state.db" "select key, value, updated_at from meta where key='heartbeat';"
```

3. **进程与 Web 路径**：`main.py` 进程只有一个且是 D 盘文件；Web 启动日志 / `readyz` 指向 D 盘库。

```powershell
Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like "*main.py*" } |
  Select-Object ProcessId, CommandLine

Invoke-RestMethod http://127.0.0.1:8770/api/readyz | ConvertTo-Json -Compress
```

**判读**：

- D 盘库在写、C 盘库不写、心跳新鲜 → 迁移成功。
- 两个库都在写 → 终端里还开着 C 盘旧策略，立即停掉，只保留 D 盘那一个（双实例会重复下单）。
- D 盘库不写、C 盘库在写 → 终端打开的是旧目录的 `main.py`，关掉改开 `D:\juejintdx\main.py`。

---

### 0.5 启动策略报 protobuf 错误怎么办

**症状**：

```text
TypeError: Descriptors cannot be created directly
...
File "gm\pb\common_pb2.py", line ...
File "google\protobuf\descriptor.py", line ...
```

终端策略解释器是 `C:\Users\guotx\AppData\Local\Programs\Python\Python312\python.exe`，策略一启动就退出。

**原因**：

- gm SDK 里的 `gm/pb/*_pb2.py` 是旧版 protoc 生成的，在 protobuf 4.x（尤其是 4.21+ 的 C/upb 实现）下会拒绝创建描述符，于是抛 `TypeError: Descriptors cannot be created directly`。
- gm 自己声明依赖 `protobuf<4`，本项目 `vendor/` 里放的是 `protobuf==3.20.3`。但**终端实际用的解释器**不一定是仓库自带的环境；如果它全局装了 protobuf 4.x，仍会报这个错。
- 连上交易服务后还可能遇到第二个错：`AttributeError: 'FieldDescriptor' object has no attribute 'label'`。项目内 `pb_compat.py` 会补这个属性；`vendor/` 的 3.20.3 则从根上避开这两个问题。
- Python 3.12 上不一定有 `protobuf==3.20.3` 的 cp312 二进制 wheel；能不能装，要以诊断时 `pip download` 的实际结果为准。

**先诊断（只读，不改环境、不装包）**：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File D:\juejintdx\deploy\windows\fix-gm-env.ps1
```

报告写到 `D:\juejintdx\logs\diag-<时间>.txt`，包含：

- `py -0p` 的所有解释器、`where python`、当前会话 PATH 里的 Python 版本；
- 每个解释器的 `pip show gm protobuf`（版本、安装路径）；
- 每个解释器执行 `pip download --only-binary=:all: --no-deps protobuf==3.20.3 -d <临时目录>` 的结果（成功/失败原因、wheel 是平台二进制还是通用 wheel）；
- `import gm`、`import gm.pb.common_pb2` 在普通模式和 `PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION=python` 下是否成功；
- `.emgm3\projects` 下是否已有终端复制过去的 `main.py`，以及它与 `D:\juejintdx\main.py`、C 盘旧目录 `main.py` 的哈希是否一致；
- 用户级 `TRADER_STATE_DB` 当前值和 `.emgm3` 下是否已经落了 `trader_state.db`。

想手工复核时，把 `<PY>` 换成 `py -0p` 里对应的 `python.exe`：

```powershell
py -0p
where python

# 版本与安装位置
& "<PY>" -m pip show gm protobuf

# 3.20.3 有没有可用的 wheel（只下载、不安装）
& "<PY>" -m pip download --only-binary=:all: --no-deps protobuf==3.20.3 -d "$env:TEMP\pbcheck"

# 复现启动错误；再试纯 Python 实现
& "<PY>" -c "import gm.pb.common_pb2; print('ok')"
$env:PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION = "python"
& "<PY>" -c "import gm.pb.common_pb2; print('ok')"
Remove-Item Env:\PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION
```

上面的 `$env:` 只影响当前 PowerShell 窗口，不会持久化；关闭窗口即恢复。

**三种处理方式的取舍**：

| 方式 | 做法 | 优点 | 代价 / 风险 | 适用 |
| --- | --- | --- | --- | --- |
| 降 protobuf | 在**策略专用 venv**或确认不影响其它库的解释器里装 `protobuf==3.20.3`（`--only-binary=:all:`） | 与 gm 声明的 `<4` 最匹配；能同时避开描述符错误和 `label` 错误 | 3.12 可能没有 cp312 二进制 wheel；全局降级会破坏 `onnxruntime` 等要求 protobuf>=4 的库 | 有 3.10/3.11，或 3.12 确实能拿到 wheel |
| 换解释器 | 用 Python 3.10/3.11 建专用 venv，再按你确认过的方式安装 gm | 与其它项目隔离，长期最稳 | gm 支持哪些 Python 版本、终端能否指定 venv 解释器，均**待确认**；需要重装 gm | 机器上已有 3.10/3.11，或愿意装一个 |
| 纯 Python 兜底 | 用户级环境变量 `PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION=python` | 不改任何包，最快能绕过启动错误 | gm 行情解析变慢、CPU 升高；只是临时方案；后续若报 `label` 错误仍需 `pb_compat.py` | 盘中应急、先让策略跑起来 |

补充：

- 本仓库已经有 `vendor/`（protobuf 3.20.3），`main.py` 会在 `import gm.api` 之前把它插到 `sys.path` 最前。如果终端复制到 `.emgm3` 的项目里也带着 `vendor/`，通常不需要改全局环境；诊断报告会显示当前解释器实际导入的 protobuf 版本，以及 `.emgm3` 项目下有没有 `vendor/` 和 `pb_compat.py`。如果只有 `main.py` 被复制过去、没有 `vendor/`，就按下面的三种方式处理。
- `vendor/` 缺失时，`pb_compat.py` 会在进程内切纯 Python 实现并补 `FieldDescriptor.label`；它治不了所有 protobuf 4+ 差异，正式方案仍是 `vendor/` 或专用 venv。
- 不要为了“先跑起来”把 gm 的安装命令猜着执行。gm 的安装方式、支持的 Python 版本以官方说明为准；本仓库脚本只处理 protobuf 和环境变量，不代装 gm。

**修复命令**：

```powershell
# 常规修复：按优先级检查兼容解释器、按需建 D:\juejintdx\.venv-gm-*、设置 TRADER_STATE_DB
powershell -NoProfile -ExecutionPolicy Bypass -File D:\juejintdx\deploy\windows\fix-gm-env.ps1 -Fix

# 盘中应急：额外启用纯 Python protobuf 兜底（会打印关闭命令和性能告警）
powershell -NoProfile -ExecutionPolicy Bypass -File D:\juejintdx\deploy\windows\fix-gm-env.ps1 -Fix -UsePurePythonProtobuf
```

脚本的写边界：

- 只写 `D:\juejintdx`（venv、日志、报告）和**用户级**环境变量；不写、不删、不改名 C 盘旧目录 `C:\Users\guotx\Documents\DuMate\掘金量化\multi_pool_trader` 下的任何文件。
- 不自动改任何解释器的全局 `site-packages`；需要装 protobuf 时优先建 `D:\juejintdx\.venv-gm-<版本>`。
- 如果 3.10/3.11 解释器已经装了 gm，脚本只打印 `pip install protobuf==3.20.3` 的命令和回滚方法，不自动改它的 `site-packages`；确认 gm 支持该 Python 版本后再手工执行。
- 每个改动都会打印回滚方法（删除 venv、恢复/删除环境变量）。

**`.emgm3` 复制机制与 `TRADER_STATE_DB` 的关系**：

1. 掘金终端会把策略复制到 `C:\Users\guotx\.emgm3\projects\<uuid>\main.py` 再运行。此时进程的当前目录、`main.py` 的 `__file__` 都在 `.emgm3` 下，不是 `D:\juejintdx`。
2. `state_store.py` 的取库顺序是：`TRADER_STATE_DB` → 调用方传入的目录（`main.py` 传自身所在目录）→ 当前工作目录。终端复制运行且没有设置 `TRADER_STATE_DB` 时，库会落到 `.emgm3\projects\<uuid>\trader_state.db`，而 Web 仍在读 `D:\juejintdx\trader_state.db`，于是页面看不到最新持仓/盈亏，甚至像是“策略没写库”。
3. `-Fix` 会设置用户级 `TRADER_STATE_DB=D:\juejintdx\trader_state.db`，让终端里启动的策略、控制台、Web 指向同一个库。该变量对**当前用户的所有掘金策略**生效；如果终端里还有其它策略，先确认它们是否应该共库，否则不要直接共用。
4. 设置用户级变量后必须**重启掘金终端**（以及已打开的 PowerShell/CMD）才会继承；必要时注销或重启资源管理器刷新环境。重启后确认：
   - `D:\juejintdx\trader_state.db` 的修改时间持续刷新；
   - `meta.heartbeat` 是最近 1 分钟内的；
   - `.emgm3\projects\...\trader_state.db` 不再更新。
5. `.emgm3` 下历史遗留的 `trader_state.db` 不要直接删除；先确认没有策略正在使用，再按需归档。C 盘旧目录仍然只读，回滚见 10.6。

**未验证项 / 待确认**（不要当成已知结论）：

- gm 官方支持的 Python 版本范围（3.10/3.11 只是本机可尝试的组合，不代表 gm 官方支持）。
- 掘金终端是否支持为单个策略指定 venv 的 `python.exe`；如果不支持，专用 venv 方案只能用于验证，不能直接上线。
- Python 3.12 上 `protobuf==3.20.3` 是否有可安装的 cp312 平台 wheel；以诊断报告里的 `pip download` 结果为准。
- 终端重启后是否立即继承用户级环境变量；若没有，按 0.5 第 4 条注销/重启资源管理器后再试。

---

## 1. 停止策略并备份数据库

> 首次迁移时，真实库还在 C 盘旧目录（只读），由 `install.ps1` 复制到 `D:\juejintdx\trader_state.db`。本节及之后所有备份、migration、CLI 操作对象都是 **D 盘库**，不要对 C 盘库执行任何写操作。

### 1.1 停止策略

**目的**：保证数据库备份一致、源码文件不被占用，并避免部署期间产生新的成交/权益写入。

> 首次迁移：要停的是 **C 盘旧目录里正在运行的策略**（只停止运行，不改任何文件）。迁移完成后启动的是 `D:\juejintdx\main.py`。

**命令（优先在终端里操作）**：

1. 打开无限易 / 金字塔 / 掘金终端的策略列表，找到当前策略，点“停止”。
2. 如果策略是用 `startmain.bat` 或命令行 `python main.py` 启动的，在那个控制台窗口按 `Ctrl+C`，等进程退出。
3. 不要用“杀掉所有 python.exe”的方式；可能连带杀掉控制台、其它工具或别的策略。

验证进程已退出：

```powershell
Get-CimInstance Win32_Process |
  Where-Object { $_.CommandLine -like "*main.py*" } |
  Select-Object ProcessId, CommandLine
```

**预期输出**：没有任何行。如果还有，记下 `ProcessId`，只结束那一个：

```powershell
Stop-Process -Id <上面看到的PID>
```

**失败怎么办**：

- 终端里“停止”按钮无响应：先等 10 秒；仍不行再结束对应 PID，不要批量杀。
- 结束进程后文件仍被占用：关闭终端/IDE，或重启终端；不要强行覆盖正在被写入的 `.db`。

### 1.2 备份数据库：推荐用 SQLite backup API

**目的**：得到一份**包含 WAL 中已提交事务**的一致备份。`trader_state.db` 使用 WAL 模式，不能只复制主文件。

**命令**：

```powershell
New-Item -ItemType Directory -Force $BACKUP | Out-Null

python -c "import os,sqlite3; assert os.path.isfile(os.environ['DB_PATH']), 'DB not found: '+os.environ['DB_PATH']; s=sqlite3.connect(os.environ['DB_PATH']); d=sqlite3.connect(os.environ['BAK_PATH']); s.backup(d); d.close(); s.close(); print('backup ok ->', os.environ['BAK_PATH'])"
```

**预期输出**：

```text
backup ok -> D:\backup\juejintdx-20261218\trader_state.db
```

**为什么不用直接复制 `.db`**：

- WAL 模式下，最近提交的数据可能还在 `trader_state.db-wal` 里，没有合并进主文件。
- 只复制 `trader_state.db`，备份可能缺最后几分钟的成交、权益、心跳。
- 文件级复制只有在**策略、控制台、CLI、Web 全部停止写入**后，**同时复制三个文件**才安全：`trader_state.db`、`trader_state.db-wal`、`trader_state.db-shm`，文件名不能改。

如果一定要文件级复制（例如 Python 不可用），在停写后执行：

```powershell
$RAWDIR = Join-Path $BACKUP "raw"
New-Item -ItemType Directory -Force $RAWDIR | Out-Null
Copy-Item $DB                (Join-Path $RAWDIR "trader_state.db")     -Force
Copy-Item "$DB-wal"          (Join-Path $RAWDIR "trader_state.db-wal") -Force -ErrorAction SilentlyContinue
Copy-Item "$DB-shm"          (Join-Path $RAWDIR "trader_state.db-shm") -Force -ErrorAction SilentlyContinue
Get-ChildItem $RAWDIR
```

**预期输出**：至少能看到 `trader_state.db`；如果原库有 `-wal` / `-shm`，三个文件应一起出现。恢复时三个文件也要一起放回，缺一个都可能丢事务。

`cmd` 等价写法：

```bat
mkdir "%BACKUP%" 2>nul
python -c "import os,sqlite3; assert os.path.isfile(os.environ['DB_PATH']), 'DB not found'; s=sqlite3.connect(os.environ['DB_PATH']); d=sqlite3.connect(os.environ['BAK_PATH']); s.backup(d); d.close(); s.close(); print('backup ok')"
```

Linux 等价写法：

```bash
mkdir -p "$BACKUP"
python3 -c "import os,sqlite3; assert os.path.isfile(os.environ['DB_PATH']), 'DB not found'; s=sqlite3.connect(os.environ['DB_PATH']); d=sqlite3.connect(os.environ['BAK_PATH']); s.backup(d); d.close(); s.close(); print('backup ok ->', os.environ['BAK_PATH'])"
```

### 1.3 备份两个源码文件

**目的**：回滚时能原样还原，不依赖 git 历史或网络。

**命令**：

```powershell
$STAMP   = Get-Date -Format "yyyyMMdd-HHmmss"
$FILE_BAK = Join-Path $BACKUP "files-$STAMP"
New-Item -ItemType Directory -Force $FILE_BAK | Out-Null

Copy-Item (Join-Path $STRAT_DIR "main.py")        (Join-Path $FILE_BAK "main.py")        -Force
Copy-Item (Join-Path $STRAT_DIR "state_store.py") (Join-Path $FILE_BAK "state_store.py") -Force

Get-ChildItem $FILE_BAK | Select-Object Name, Length, LastWriteTime
Write-Host "源码备份目录: $FILE_BAK"
```

**预期输出**：`main.py`、`state_store.py` 两个文件都在，大小与原文件一致。**把 `$FILE_BAK` 的值记下来**，回滚要用。

`cmd` 等价写法：

```bat
set "FILE_BAK=%BACKUP%\files-manual"
mkdir "%FILE_BAK%" 2>nul
copy /Y "%STRAT_DIR%\main.py" "%FILE_BAK%\main.py"
copy /Y "%STRAT_DIR%\state_store.py" "%FILE_BAK%\state_store.py"
dir "%FILE_BAK%"
```

Linux 等价写法：

```bash
STAMP=$(date +%Y%m%d-%H%M%S)
FILE_BAK="$BACKUP/files-$STAMP"
mkdir -p "$FILE_BAK"
cp -a "$STRAT_DIR/main.py" "$STRAT_DIR/state_store.py" "$FILE_BAK/"
ls -l "$FILE_BAK"
```

### 1.4 校验备份完整性

**目的**：确认备份不是空库/坏库，避免出事时才发现备份不能用。

**命令**：

```powershell
python -c "import os,sqlite3; c=sqlite3.connect(os.environ['BAK_PATH']); print('integrity:', c.execute('PRAGMA integrity_check').fetchone()[0]); print('equity rows:', c.execute('select count(*) from equity').fetchone()[0]); print('positions rows:', c.execute('select count(*) from positions').fetchone()[0]); c.close()"
```

**预期输出**：

```text
integrity: ok
equity rows: 25
positions rows: 3
```

`equity rows` 应大于 0（除非是全新库）；`positions rows` 可以为 0（当前空仓）。关键是 `integrity: ok`。

**失败怎么办**：

- `database is locked`：说明还有进程在写。关闭控制台/策略/其它 CLI，等 10 秒重试；不要删除 `-wal` 文件。
- `integrity: ok` 以外的结果：不要继续部署。把原始库和 `-wal` / `-shm` 一起再复制一份到安全位置，保留现场，先排查磁盘/杀毒/异常关机。
- 磁盘空间不足：先清理 `$BACKUP` 所在盘，至少留出数据库大小 2 倍空间。不要在没有备份的情况下继续。
- `DB not found`：回到 0.3，重新确认真实库路径。

---

## 2. 安装 / 更新 D:\juejintdx 的代码（不写 C 盘）

### 2.1 确认仓库里是新版本

**目的**：确保复制的是带最小补丁的版本，而不是旧文件。

**命令**：

```powershell
Set-Location $REPO
git pull --rebase origin master
git log -1 --oneline

Select-String -Path .\main.py        -Pattern 'UI_EXPORT_VERSION = "v0.1-ui-patch"'
Select-String -Path .\state_store.py -Pattern '"prev_close"|"nav_source"'
```

**预期输出**：

- `git log -1` 是 `b838494 ...` 或更新提交。
- `main.py` 能匹配到 `UI_EXPORT_VERSION = "v0.1-ui-patch"`。
- `state_store.py` 能匹配到 `prev_close`、`prev_close_source`、`nav_source` 相关行。

**失败怎么办**：

- 匹配不到：确认当前分支和远程地址；执行 `git branch -vv`、`git remote -v`。不要在旧文件上继续。
- 网络不可用：从可信的发布包取同版本 `main.py`、`state_store.py`，记录文件 SHA256，再继续；不要手工改代码来“凑”字段。

### 2.2 更新代码：只在 `D:\juejintdx` 内操作

**目的**：新代码只装在 D 盘运行目录；C 盘旧目录保持原样（不覆盖、不复制、不删除）。

**推荐命令**（等价于 `install.ps1 -FromGit`）：

```powershell
Set-Location D:\juejintdx
git status --short
git pull --rebase origin master
git log -1 --oneline
```

已有部署但不用 git 时，用发布包更新（脚本内部按下面的清单复制，不动配置和库）：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File D:\juejintdx\deploy\windows\install.ps1 -SkipDbCopy
```

**校验**（D 盘文件齐全、版本正确，C 盘未被改动）：

```powershell
$required = @(
  "main.py", "state_store.py", "signals.py", "tdx_blocks.py", "pb_compat.py",
  "auto_picks.py", "requirements-web.txt", "scripts\run_web.py", "readside\webapp.py",
  "readside\picks_refresh.py",
  "web\static\index.html", "vendor\google\protobuf\__init__.py"
)
foreach ($f in $required) {
  "{0,-45} {1}" -f $f, (Test-Path (Join-Path "D:\juejintdx" $f))
}

Select-String -Path D:\juejintdx\main.py -Pattern 'UI_EXPORT_VERSION = "v0.1-ui-patch"'

Get-Item (Join-Path $SRC_DIR "main.py") | Select-Object FullName, LastWriteTime
```

**预期输出**：全部 `True`，能匹配到 `UI_EXPORT_VERSION`；C 盘 `main.py` 的修改时间仍是迁移前的时间。

**不要做的事**：

- 不要把 D 盘代码复制回 C 盘旧目录；不要在 C 盘目录里 `git pull`、建 venv 或写日志。
- 不要用整目录覆盖的方式更新 `D:\juejintdx`（会覆盖 `token.local`、`account.local`、`trader_state.db`）。
- `token.local`、`account.local` 是账户凭据：迁移后如需使用，按需只读复制到 `D:\juejintdx`，源文件保留。

### 2.3 检查依赖文件是否齐全

**目的**：新 `main.py` 仍然依赖 `pb_compat.py`、`signals.py`、`tdx_blocks.py`、`security_names.py`、`pool_ops.py`、`vendor/`。只替换两个文件的前提是策略目录本来就有这些文件。

**命令**：

```powershell
$required = @(
  "pb_compat.py",
  "signals.py",
  "tdx_blocks.py",
  "security_names.py",
  "pool_ops.py",
  "vendor\google\protobuf\__init__.py"
)
foreach ($f in $required) {
  $p = Join-Path $STRAT_DIR $f
  "{0,-45} {1}" -f $f, (Test-Path $p)
}
```

**预期输出**：全部为 `True`。

**失败怎么办**：

- 缺 `pb_compat.py` / `signals.py` / `tdx_blocks.py` / `security_names.py` / `pool_ops.py`：从仓库补齐（仍然不要覆盖配置和库）：

```powershell
Copy-Item (Join-Path $REPO "pb_compat.py")       (Join-Path $STRAT_DIR "pb_compat.py")       -Force
Copy-Item (Join-Path $REPO "signals.py")         (Join-Path $STRAT_DIR "signals.py")         -Force
Copy-Item (Join-Path $REPO "tdx_blocks.py")      (Join-Path $STRAT_DIR "tdx_blocks.py")      -Force
Copy-Item (Join-Path $REPO "security_names.py")  (Join-Path $STRAT_DIR "security_names.py")  -Force
Copy-Item (Join-Path $REPO "pool_ops.py")        (Join-Path $STRAT_DIR "pool_ops.py")        -Force
```

- 缺 `vendor/`：复制整个 `vendor` 目录，`main.py` 要靠它把 protobuf 3.20.3 插到 `sys.path` 最前：

```powershell
Copy-Item (Join-Path $REPO "vendor") (Join-Path $STRAT_DIR "vendor") -Recurse -Force
```

- 文件被占用/只读：先确认策略已停；`Set-ItemProperty -Path $p -Name IsReadOnly -Value $false` 后再复制。
- 哈希不一致：重新复制一次；仍不一致就检查是否复制到了另一个同名目录。

---

## 3. 重启策略

### 3.1 确认 UI_EXPORT 没有被设成 0

**目的**：正常部署时要让新增写入生效。`UI_EXPORT=0` 是止血开关，不是正常状态。

**命令**：

```powershell
Write-Host "当前进程: $env:UI_EXPORT"
Write-Host "用户变量: $([Environment]::GetEnvironmentVariable('UI_EXPORT','User'))"
Write-Host "机器变量: $([Environment]::GetEnvironmentVariable('UI_EXPORT','Machine'))"
```

**预期输出**：三处都是空或 `1`，不能是 `0` / `false` / `off` / `no`。

**失败怎么办**：

- 用户变量是 `0`：如果这是上次止血留下的，先恢复：

```powershell
[Environment]::SetEnvironmentVariable("UI_EXPORT","1","User")
```

然后**完全退出终端并重新打开**，让新进程继承变量。只在当前 PowerShell 里 `$env:UI_EXPORT="1"` 对已经启动的终端无效。

### 3.2 启动策略

**目的**：让新 `state_store.py` 完成幂等建表/加列，并让新 `main.py` 开始写心跳、昨收、`nav_source`。

**命令（二选一，不要同时做）**：

方式 A：在掘金终端打开 `D:\juejintdx\main.py`，再点“启动”（不要打开 C 盘旧目录里的 `main.py`）。

方式 B：命令行启动（适合用 `startmain.bat` 的机器）：

```powershell
Set-Location $STRAT_DIR
python main.py
```

> 裸 `python main.py` 没有互斥保护，两个窗口同时跑就会双实例。需要命令行启动时优先用
> `start_strategy.bat`（带心跳互斥、文件一致性检查、日志），见 3.4。

**预期输出**：

- 控制台打印 `使用 token: ...`、账户信息（如果配置了 `account.local`），没有 traceback。
- SDK 日志里不应出现 `state_store`、`sqlite3`、`no such column` 相关错误。
- 进程保持运行，不自动退出。

**失败怎么办**：

- `ModuleNotFoundError: No module named 'state_store'`：`state_store.py` 没复制到 `main.py` 同目录。
- `sqlite3.OperationalError: no such column`：复制到了错误的策略目录，或 `state_store.py` 未替换成功；重新做 2.2 和 2.3。
- `database is locked`：确认没有第二个策略、控制台、CLI 在写；状态库放本地盘，不要放网络盘。`busy_timeout` 是 8 秒，持续锁说明有长事务/杀毒扫描。
- token / 账户报错：按控制台提示修 `token.local` / `account.local`，这两个文件不要提交到 git。
- 启动即退出且没有明显错误：把控制台最后 30 行日志和 `events` 表最新记录一起保留，先回滚（见第 10 节），不要反复重启。

### 3.3 验证心跳和新版本标记

**目的**：确认策略真的在跑，而且跑的是新代码。

**命令**：

```powershell
Start-Sleep -Seconds 10

python -c "import os,sqlite3; c=sqlite3.connect(os.environ['DB_PATH']); print('heartbeat =', c.execute('select value from meta where key=?',('heartbeat',)).fetchone()); print('status    =', c.execute('select value from meta where key=?',('strategy_status',)).fetchone()); c.close()"
```

**预期输出**：

```text
heartbeat = ('"2026-12-18 20:15:32"',)
status    = ('{"strategy_id": "...", "account_masked": "...", "mode": "live", "started_at": "2026-12-18 20:15:22", "version": "v0.1-ui-patch"}',)
```

- `heartbeat` 是当前时间，10 秒内至少刷新过一次。
- `strategy_status.version` 是 `v0.1-ui-patch`。
- 如果刚启动不到 3 秒，再等一个定时器周期（3 秒）重查。

**失败怎么办**：

- `heartbeat` 为空或很旧：策略没跑、定时器未启用（回测模式不支持 `timer`）、或 `UI_EXPORT=0`。看控制台是否有 `未启用界面定时刷新` 事件。
- `strategy_status` 为空：`UI_EXPORT=0` 或初始化阶段写库失败；查 `meta.write_degraded`（见 4.3）。
- 进程存在但心跳不动：检查终端是否登录、策略是否被暂停；不要用“再启动一个”来解决。

### 3.4 双击 start_strategy.bat（可选）

**先给结论：不能脱离终端。** 仿真/实盘下 `run()` 会连本机掘金终端服务（SDK 的 `serv_addr` 默认本地，
连不上时报 `1001 无法连接到终端服务`），所以终端必须保持运行并已登录。这个 bat 只替代
「每天在终端里点一次启动」，不替代终端本身。

**适用前提（缺一不可）**：

- 终端已登录，且终端里存在 `STRATEGY_ID`（`52663679-e353-11f1-b36a-00090faa0001`）对应的策略；
- `main.py` 的 `MODE='live'`，`UI_EXPORT` 不是 `0`；
- `token.local`（或 `GM_TOKEN`）可用；
- 如果用 `account.local`，里面的账户必须与终端【策略设置】关联的账户一致，否则两种启动方式下的单会落到不同账户。

**用法**：

```bat
D:\juejintdx\start_strategy.bat                   :: 检查 + 启动
D:\juejintdx\start_strategy.bat -DryRun           :: 只做检查，不启动
D:\juejintdx\start_strategy.bat -Sync             :: main.py 与终端副本不一致时自动同步
D:\juejintdx\start_strategy.bat -Force            :: 跳过进程扫描/读库失败的拦截（不放行心跳）
D:\juejintdx\start_strategy.bat -Python "C:\Users\guotx\AppData\Local\Programs\Python\Python312\python.exe"
D:\juejintdx\start_strategy.bat -RegisterTask     :: 注册工作日 09:10 计划任务（默认不注册）
```

`set START_STRATEGY_DRYRUN=1` 等价 `-DryRun`；`set STRATEGY_PYTHON=...` 等价 `-Python`。
检查逻辑在 `scripts\strategy_launcher.py`，bat 只负责解析参数、设环境变量、跳转分支。

**启动前检查顺序**（任何一项 BLOCK 都不会启动）：

1. **解释器与模式**：用目标 Python 执行 `import gm, google.protobuf`，再 `py_compile main.py`；失败退出码 4。
   `main.py` 的 `MODE` 不是 `live` 时直接拒绝（回测不在交易机常驻）。
2. **UI_EXPORT**：为 `0/false/off/no` 时直接拒绝——这种配置下策略不写心跳，互斥检查失效。
3. **心跳互斥**：见下。
4. **进程扫描**：`Get-CimInstance Win32_Process` 找命令行里带 `main.py` 且路径含 `juejintdx` / `.emgm3` /
   `multi_pool_trader` 的 python 进程。终端内嵌解释器可能看不到 `main.py`，所以它只是补充证据。
5. **文件一致性**：`main.py` 与 `%USERPROFILE%\.emgm3\projects\<STRATEGY_ID>\main.py` 的 SHA256；
   不一致时退出码 3，加 `-Sync` 才会复制（旧文件备份成 `main.py.bak-<时间戳>`）。
6. **token / 账户**：缺 token 拒绝；缺账户只告警（用终端默认账户）。

**心跳互斥原理**：

- `main.py` 的 `ui_refresh` 定时器每 3 秒写一次 `meta.heartbeat`（`init` 里也会立即写一次），
  所以 180 秒内出现过心跳就说明有实例活着。
- 不只查 `D:\juejintdx\trader_state.db`，还会查 `TRADER_STATE_DB` 指向的库、`.emgm3\projects\*\trader_state.db`、
  C 盘旧目录的库。终端复制的策略在没设环境变量时会写到 `.emgm3` 自己的库，只查一个库会漏判成“没人在跑”。
- 心跳检查**不接受 `-Force`**：宁可等 3 分钟，也不允许两个进程同时下单。刚崩溃想立刻重启时，
  用终端启动（终端自己知道该策略已停止），不要硬闯。
- 局限：`UI_EXPORT=0` 的旧进程不写心跳（已用第 2 项拦掉），终端内嵌解释器的进程可能扫不到（第 4 项只是补充）。
  极端情况下仍有漏判可能，所以“不确定时用终端启动”始终是最稳的做法。

**双实例会造成什么后果**（这也是必须先做互斥的原因）：

- 两个进程拿同一个 `strategy_id`、同一个账户各自算信号：同一根 bar 可能各下一张买单，仓位翻倍；
  卖出同理，T+1 下当天卖不掉的部分第二天继续错。
- 同时写 `trader_state.db`：`positions` 快照、`trades`、`events`、`equity` 互相覆盖，
  资金曲线出现重复或错日；WAL + `busy_timeout=8s` 也可能报 `database is locked`。
- `context` 里的卖出冷却（`REENTRY_COOLDOWN_SECONDS`）、当日买入计数（T+1）都是进程内内存：
  两份状态各自为政，冷却等于没有。
- 15:05 权益定格两边都写，`equity` 的 `updated_at` 来回跳，验收第 7 项一定不过。
- 终端只认自己那一个策略状态：在终端里点「停止」只停掉终端起的那个，命令行起的仍在下单，容易误判“已经停了”。

**什么时候必须（或只能用）终端启动**：

- 第一次在终端建策略、改【策略设置】、改账户关联或资金分配；
- 升级代码后第一次启动（终端要重新加载 `main.py`，必要时配合 `-Sync`）；
- `UI_EXPORT=0`、或不确定是否有实例在跑；
- 需要在终端里看日志、手动干预、盘中临时停策略；
- 回测（不要在交易机后台跑回测，容易和实盘抢行情/账户）。

**日志与退出**：输出同时写窗口和 `D:\juejintdx\logs\strategy-YYYYMMDD-HHMMSS.log`，
每次启动前的检查结果另写到 `logs\preflight-last.log`（计划任务下没有窗口时靠它定位）；
非 0 退出码会 `pause` 保留错误（计划任务用 `-Scheduled` 不加 pause）。
退出码：`2` 拒绝启动（已有实例/环境不满足），`3` 文件不一致，`4` 解释器或依赖不可用。

**计划任务**：`-RegisterTask` 注册名为 `juejintdx-strategy` 的任务，周一到周五 09:10 运行本脚本
（`schtasks /SC WEEKLY /D MON,TUE,WED,THU,FRI`）。它不跳过法定节假日，节假日会连上终端但不下单；
任务以当前用户、仅在登录时运行，所以终端同样要保持登录。终端没启动/没登录时任务仍会拉起策略，
但 `run()` 会以 `1001 无法连接到终端服务` 退出，`logs\strategy-*.log` 里有记录；这种情况改用终端启动。删除：

```bat
schtasks /Delete /TN "juejintdx-strategy" /F
```

---

## 4. 验证新字段开始落库

### 4.1 验证表结构

**目的**：确认 `state_store.py` 的幂等升级已经把新列补上。

**命令（有 sqlite3 CLI）**：

```powershell
sqlite3 $DB ".headers on" ".mode column" "PRAGMA table_info(positions);"
sqlite3 $DB ".headers on" ".mode column" "PRAGMA table_info(account);"
```

**预期输出**：

`positions` 的列里应包含：

```text
sellable
volume_today
prev_close
prev_close_source
```

`account` 的列里应包含：

```text
nav_source
```

没有 sqlite3 CLI 时，用 Python：

```powershell
python -c "import os,sqlite3; c=sqlite3.connect(os.environ['DB_PATH']); print('positions:', [r[1] for r in c.execute('PRAGMA table_info(positions)')]); print('account  :', [r[1] for r in c.execute('PRAGMA table_info(account)')]); c.close()"
```

**预期输出**：

```text
positions: ['symbol', 'pool', 'volume', 'available', 'sellable', 'volume_today', 'cost', 'price', 'fpnl', 'fpnl_pct', 'tp_price', 'sl_price', 'prev_close', 'prev_close_source', 'updated_at']
account  : ['id', 'nav', 'available', 'market_value', 'nav_source', 'updated_at']
```

**失败怎么办**：

- 缺列：说明运行的还是旧 `state_store.py`，或 `$DB` 不是策略正在写的库。重新核对 2.2、0.3。
- `no such table`：`$DB` 指向了空库/新库；不要在这里继续 migration，先回到 0.3 找真实库。

### 4.2 验证账户和持仓数据

**目的**：确认 `nav_source`、`prev_close` 开始有值，并区分“还没到盘前”与“真的取不到”。

**命令**：

```powershell
python -c "import os,sqlite3; c=sqlite3.connect(os.environ['DB_PATH']); c.row_factory=sqlite3.Row; print('--- account ---'); print(dict(c.execute('select nav,available,market_value,nav_source,updated_at from account where id=1').fetchone() or {})); print('--- positions ---'); [print(dict(r)) for r in c.execute('select symbol,volume,cost,prev_close,prev_close_source,updated_at from positions order by symbol')]; c.close()"
```

**预期输出（重启后立即）**：

```text
--- account ---
{'nav': 1234567.89, 'available': 234567.89, 'market_value': 1000000.0, 'nav_source': 'counter', 'updated_at': '2026-12-18 20:16:02'}

--- positions ---
{'symbol': '600000', 'volume': 1000, 'cost': 10.20, 'prev_close': None, 'prev_close_source': 'missing', 'updated_at': '2026-12-18 20:16:02'}
```

说明：

- `nav_source` 的正常值是 `counter`（柜台总权益）或 `fallback`（可用 + 市值）；`none` 表示没取到有效资金。
- **重启后 `prev_close` 可能是 `None` / `missing`，这是正常的**：复权昨收在**下一交易日 09:15** 的 `pre_open_prepare` 里批量准备。不要在晚上因为 `prev_close` 为空就判定部署失败。
- 下一个交易日 09:15 之后，正常应看到：

```text
{'symbol': '600000', 'volume': 1000, 'cost': 10.20, 'prev_close': 10.52, 'prev_close_source': 'api_adjusted', 'updated_at': '2026-12-19 09:15:03'}
```

`prev_close_source` 的取值含义：

| 值 | 含义 |
| --- | --- |
| `api_adjusted` | 从行情接口取的复权昨收（优先 `current().pre_close`，失败退 `history_n` + 前复权） |
| `close_snapshot` | 接口没取到，用最近 4 个自然日内的收盘快照兜底 |
| `missing` | 两路都没有；今日盈亏显示“—”，**绝不用成本价顶替** |

**失败怎么办**：

- `nav_source = none`：终端【策略设置】里没有关联账户，或 `account.local` 填错。修好后重启策略。
- 09:15 后仍全部 `missing`：看 `events` 是否有 `复权昨收缺失` / `复权昨收已准备`；检查行情权限、代码是否停牌、终端是否登录。停牌股缺失是正常情况，保留 `—` 即可。
- `prev_close` 与 `cost` 完全相等且所有持仓都如此：不要接受这种“巧合”，按第 11 节排查数据来源，不能把成本价当昨收。

### 4.3 验证 meta：心跳、快照、策略状态

**目的**：确认心跳、快照、版本标记都在刷新，并检查是否有写库降级。

**命令**：

```powershell
python -c "import os,sqlite3; c=sqlite3.connect(os.environ['DB_PATH']); keys=('heartbeat','last_snapshot','snapshot_ok_at','strategy_status','prev_close_snapshot','equity_close','write_degraded'); [print(k, '=', c.execute('select value from meta where key=?',(k,)).fetchone()) for k in keys]; c.close()"
```

**预期输出（重启后 10 秒内）**：

```text
heartbeat = ('"2026-12-18 20:16:03"',)
last_snapshot = ('"2026-12-18 20:16:03"',)
snapshot_ok_at = ('"2026-12-18 20:16:03"',)
strategy_status = ('{"strategy_id": "...", "account_masked": "...", "mode": "live", "started_at": "2026-12-18 20:15:52", "version": "v0.1-ui-patch"}',)
```

`prev_close_snapshot` 在 09:15 后出现；`equity_close` 在 15:05 后出现；`write_degraded` 应该没有这一行。

**失败怎么办**：

- `write_degraded` 有值：新增 UI 写入失败了，但交易主流程不受影响。先看错误文本（通常是 `database is locked` / 磁盘满 / 权限）。修复前可以临时 `UI_EXPORT=0` 止血（见 10.4），但注意它会同时关掉 15:05 冻结保护。
- `last_snapshot` 在更新、`heartbeat` 不动：策略在跑但定时器没启用，或 `UI_EXPORT=0`。看 `events` 里的 `未启用界面定时刷新`。
- `snapshot_ok_at` 为空：持仓/资金查询没成功，检查终端账户关联、`get_position` 权限。

### 4.4 预期时间线（照着对）

| 时间点 | 应该看到 |
| --- | --- |
| 重启后 3 秒内 | `heartbeat`、`strategy_status`、`last_snapshot`、`snapshot_ok_at` 开始更新；`account.nav_source` 有值 |
| 重启后 3 秒内 | `positions.prev_close` 可能是 `None` / `missing`，正常 |
| 下一交易日 09:15 | `prev_close` 变成正数，`prev_close_source` 为 `api_adjusted` 或 `close_snapshot`；`meta.prev_close_snapshot` 出现；事件 `复权昨收已准备 N 只` |
| 下一交易日 15:05 | `meta.equity_close` 出现；`equity` 当日行 `updated_at` 固定在 15:05；之后的非 force 写入被跳过 |
| 15:05 后重启 | `meta.equity_close` 被 `_restore_equity_close` 恢复，不会重复覆盖当日权益 |

---

## 5. 执行 migration 建 cash_flows

### 5.1 执行 migration

**目的**：创建 `cash_flows` 表、唯一索引和日期索引；读侧只有在这个表存在后，资金曲线/今日盈亏才能按净入金口径计算。

**命令**：

```powershell
Set-Location $REPO
python .\scripts\migrate_cash_flows.py --db $DB
```

**预期输出（第一次）**：

```json
{
  "status": "ok",
  "db": "D:\\juejintdx\\trader_state.db",
  "created_db": false,
  "cash_flows_existed": false,
  "added_columns": [],
  "null_source_ref_rows": 0,
  "columns": [
    "amount",
    "created_at",
    "deleted_at",
    "direction",
    "id",
    "note",
    "source",
    "source_ref",
    "trade_date"
  ]
}
```

关键字段：

- `"created_db": false`：必须为 `false`。如果为 `true`，说明 `--db` 指到了一个不存在的路径，工具新建了一个空库；**不要继续**，见下面“失败怎么办”。
- `"cash_flows_existed": false`：第一次建表应为 false；第二次执行会变成 true。
- `"status": "ok"`。
- `"null_source_ref_rows": 0`。

重复执行一次做幂等验证：

```powershell
python .\scripts\migrate_cash_flows.py --db $DB
```

**预期输出**：`"cash_flows_existed": true`、`"added_columns": []`，其余不变。可以安全重复执行。

`cmd` 等价写法：

```bat
cd /d "%REPO%"
python scripts\migrate_cash_flows.py --db "%DB%"
```

Linux 等价写法：

```bash
cd "$REPO"
python3 scripts/migrate_cash_flows.py --db "$DB"
```

### 5.2 验证表和索引

**目的**：确认 `cash_flows`、唯一索引、日期索引都存在。

**命令（有 sqlite3 CLI）**：

```powershell
sqlite3 $DB ".headers on" ".mode column" "SELECT name, type FROM sqlite_master WHERE name LIKE '%cash_flows%' ORDER BY type, name;"
```

**预期输出**：

```text
name                          type
----------------------------  ------
cash_flows                    table
idx_cash_flows_trade_date     index
ux_cash_flows_source_ref      index
```

没有 sqlite3 CLI 时：

```powershell
python -c "import os,sqlite3; c=sqlite3.connect(os.environ['DB_PATH']); [print(r[1], r[0]) for r in c.execute('select name,type from sqlite_master where name like ? order by type,name',('%cash_flows%',))]; c.close()"
```

**预期输出**：`table cash_flows`、`index ux_cash_flows_source_ref`、`index idx_cash_flows_trade_date`。

**失败怎么办**：

- `database is locked`：关闭控制台/其它 CLI，等 10 秒重试；migration 自带 5 秒 `busy_timeout`。
- `unable to open database file`：`$DB` 目录不存在或当前用户无写权限。确认路径是策略目录，不要用 SYSTEM 账户去写用户目录。
- `"created_db": true`：**路径错了**。立即停止，找到刚被创建的空库（`$DB` 当前指向的那个文件），确认它是空的后删除；把 `$DB` 改回真实库，重新执行。
- `cash_flows 缺少核心列 ... 无法自动迁移`：说明库里已有一个不兼容的 `cash_flows` 表。**不要 DROP TABLE**；先备份整库，导出该表结构/数据，按第 10 节回滚，保留现场再处理。
- 不要在策略正在写库的交易时段做 migration；虽然只加表/索引，仍可能与写入争锁。

---

## 6. 录入历史出入金并写每日核对标记

### 6.1 CSV 模板

**目的**：把历史入金/出金一次性导入，作为净入金口径的唯一来源。

新建一个 UTF-8 的 CSV，例如 `$REPO\flows-20261218.csv`：

```csv
trade_date,direction,amount,note,source,source_ref
2026-12-01,DEPOSIT,50000.00,追加资金,manual,manual:20261201-01
2026-12-05,WITHDRAW,20000.00,部分出金,manual,manual:20261205-01
2026-12-18,DEPOSIT,10000.00,日常入金,manual,
```

字段规则：

| 列 | 必填 | 说明 |
| --- | --- | --- |
| `trade_date` | 是 | `YYYY-MM-DD`，必须是交易日期 |
| `direction` | 是 | `DEPOSIT`（入金）或 `WITHDRAW`（出金），不区分大小写，导入时转大写 |
| `amount` | 是 | **恒为正数**；出金也用正数，由 `direction` 表示方向。可带千分位逗号，但建议不要带 |
| `note` | 否 | 备注，参与自动幂等哈希 |
| `source` | 否 | 来源；CSV 导入缺省为 `csv:<文件名>` |
| `source_ref` | 否 | 幂等键；不填时按 `(trade_date, direction, amount, note)` 生成稳定哈希 |

注意：

- 同一天、同方向、同金额、同备注的两笔**真实不同**流水，自动哈希会冲突；请给每笔填不同的 `source_ref`（例如银行流水号）。
- CSV 用 UTF-8（Excel 里选“CSV UTF-8（逗号分隔）”）；不要用 GBK，否则备注可能乱码。
- 不要用负数金额表示出金。
- 不要把“成本价/持仓市值”当作出入金；出入金只记录外部资金进出。

检查文件头：

```powershell
Get-Content (Join-Path $REPO "flows-20261218.csv") -TotalCount 3
```

**预期输出**：第一行是表头，后面是数据行。

`cmd` 等价写法：`type "%REPO%\flows-20261218.csv"`。
Linux 等价写法：`head -3 "$REPO/flows-20261218.csv"`。

### 6.2 先 dry-run

**目的**：不写库、不备份，先看会新增多少行、累计净入金会变成多少、基准日是否正确。

**命令**：

```powershell
Set-Location $REPO
python .\scripts\cash_flow_cli.py import --csv .\flows-20261218.csv --db $DB --dry-run
```

**预期输出**（示例假设首个 `equity` 记录日是 `2026-11-30`，所以 `base_date` 是 `2026-11-27`；实际以 dry-run 输出为准）：

```json
{
  "status": "ok",
  "dry_run": true,
  "db": "D:\\juejintdx\\trader_state.db",
  "source": "csv:flows-20261218.csv",
  "rows_total": 3,
  "rows_would_add": 3,
  "rows_skipped": 0,
  "file_duplicate_skipped": 0,
  "backup": null,
  "dates": {
    "2026-12-01": {
      "rows_current": 0,
      "rows_would_add": 1,
      "rows_after": 1,
      "cum_net_flow_before": 0.0,
      "cum_net_flow_after": 50000.0,
      "base_date": "2026-11-27"
    },
    "2026-12-05": {
      "rows_current": 0,
      "rows_would_add": 1,
      "rows_after": 1,
      "cum_net_flow_before": 0.0,
      "cum_net_flow_after": 30000.0,
      "base_date": "2026-11-27"
    },
    "2026-12-18": {
      "rows_current": 0,
      "rows_would_add": 1,
      "rows_after": 1,
      "cum_net_flow_before": 0.0,
      "cum_net_flow_after": 40000.0,
      "base_date": "2026-11-27"
    }
  }
}
```

关键检查：

- `"dry_run": true`，`"backup": null`：确认这是 dry-run。
- `rows_would_add` 与 CSV 行数一致（重复导入时会变小）。
- `base_date` 是**首个 `equity` 记录日的前一交易日**。当前实现只按周一至周五推算，未内置法定节假日；长假前后以 dry-run 实际输出的 `base_date` 为准。如果它看起来不对，先查 `equity` 最早日期：

```powershell
python -c "import os,sqlite3; c=sqlite3.connect(os.environ['DB_PATH']); print(c.execute('select date from equity order by date asc limit 1').fetchone()); c.close()"
```

- `cum_net_flow_after` 不为 `null`；为 `null` 通常表示 `equity` 为空，基准日建立不了。先确认策略已经记录过权益。

**失败怎么办**：

- `数据层未升级（缺少 cash_flows）`：先做第 5 节 migration。
- `CSV 不存在`：路径不对；用绝对路径或确认当前目录是 `$REPO`。
- `CSV 缺少列`：表头必须是 `trade_date,direction,amount`，缺一不可。
- `trade_date 非法`：改成 `YYYY-MM-DD`；不要用 `2026/12/18` 或 Excel 序列号。
- `amount 必须为正数`：出金也用正数，方向填 `WITHDRAW`。
- `CSV 内 source_ref 冲突`：同一个 `source_ref` 对应了不同内容；给每笔不同流水不同的 `source_ref`。

### 6.3 正式导入

**目的**：写入 `cash_flows`，同时为 CSV 覆盖到的每个交易日写核对标记。

**命令**：

```powershell
Set-Location $REPO
python .\scripts\cash_flow_cli.py import --csv .\flows-20261218.csv --db $DB
```

**预期输出**：

```json
{
  "status": "ok",
  "dry_run": false,
  "db": "D:\\juejintdx\\trader_state.db",
  "source": "csv:flows-20261218.csv",
  "backup": "D:\\juejintdx\\trader_state.db.bak.20261218-201800-123456",
  "rows_total": 3,
  "rows_added": 3,
  "rows_skipped": 0,
  "file_duplicate_skipped": 0,
  "checks": {
    "2026-12-18": {
      "rows": 1,
      "cum_net_flow": 40000.0,
      "checked_at": "2026-12-18 20:18:00",
      "source": "csv:flows-20261218.csv",
      "base_date": "2026-11-27",
      "rows_added": 1,
      "rows_skipped": 0
    }
  }
}
```

要点：

- `backup` 非空：CLI 在写入前用 SQLite backup API 自动备份了一份，出问题可用它回退。
- 实际 `checks` 会包含 CSV 里出现的每个日期；上面只展示 `2026-12-18` 一天。每个日期都应有 `rows`、`cum_net_flow`、`checked_at`、`base_date`。
- 再执行一次同样的 import：预期 `rows_added: 0`、`rows_skipped: 3`，不会重复插入（`source_ref` 幂等）。

**失败怎么办**：

- `database is locked`：不要在策略写库高峰重试；关掉其它 CLI/控制台，等 10 秒再执行。
- `缺少 source_ref 唯一索引`：migration 没成功；回到第 5 节。
- `backup` 失败/磁盘满：先清理空间；没有备份时不要强行导入。
- 导入后发现金额/日期错了：不要直接 `UPDATE` 表，用 `delete` 软删除后重新导入或 `add`：

### 6.4 单笔登记与软删除

单笔入金：

```powershell
python .\scripts\cash_flow_cli.py add --trade-date 2026-12-18 --direction DEPOSIT --amount 50000 --note "追加资金" --db $DB
```

单笔出金：

```powershell
python .\scripts\cash_flow_cli.py add --trade-date 2026-12-19 --direction WITHDRAW --amount 20000 --note "部分出金" --db $DB
```

按 `source_ref` 软删除：

```powershell
python .\scripts\cash_flow_cli.py delete --source-ref "manual:20261218-01" --db $DB
```

预期输出包含 `"soft_deleted": true`。删除只是写 `deleted_at`，行还在，读侧会排除；删除后**必须重跑当天的 check**，否则核对标记的 `rows` / `cum_net_flow` 会对不上，页面显示“待核对”：

```powershell
python .\scripts\cash_flow_cli.py check --trade-date 2026-12-18 --db $DB
```

### 6.5 写每日核对标记（每天都要做）

**目的**：区分“今天确实 0 笔”和“今天还没核对”。页面只有在 `meta["cash_flow_check:<日期>"]` 存在且 `rows` / `cum_net_flow` 与复算一致时，才把当日标为“已核对”。

**命令**：

```powershell
# 每天收盘后（或第二天开盘前）执行一次；没有出入金也要执行
python .\scripts\cash_flow_cli.py check --trade-date 2026-12-18 --db $DB
```

**预期输出**：

```json
{
  "status": "ok",
  "trade_date": "2026-12-18",
  "check": {
    "rows": 1,
    "cum_net_flow": 40000.0,
    "checked_at": "2026-12-18 20:20:00",
    "source": "check",
    "base_date": "2026-11-27",
    "rows_added": 0,
    "rows_skipped": 0
  }
}
```

没有出入金时，`rows: 0`、`cum_net_flow` 与前一天相同；这仍然是一条有效标记，表示“确认 0 笔”。

哪些日期需要标记：

- **今天的账户今日盈亏**：必须有今天的核对标记。
- **资金曲线**：曲线覆盖的每个 `equity` 日期都建议有标记，否则该日显示“待核对/partial”。
- 基准日之前的流水不追溯，不需要为基准日之前的日期补标记。

**失败怎么办**：

- `trade_date 非法`：用 `YYYY-MM-DD`。
- `数据层未升级`：回到第 5 节。
- 标记写完后页面仍“待核对”：按 6.6 复算 `rows` / `cum_net_flow`，看是否与标记一致；删除/新增流水后一定要重跑 `check`。
- 不要手工往 `meta` 里塞 JSON 冒充核对标记；用 CLI，避免基准日和累计净额算错。

### 6.6 验证导入结果

**命令**：

```powershell
sqlite3 $DB ".headers on" ".mode column" "SELECT trade_date, direction, amount, note, source, source_ref, deleted_at FROM cash_flows ORDER BY trade_date, id;"
sqlite3 $DB ".headers on" ".mode column" "SELECT key, value FROM meta WHERE key='cash_flow_check:2026-12-18';"
```

**预期输出**：

```text
trade_date  direction  amount   note      source  source_ref           deleted_at
----------  ---------  ------   --------  ------  -------------------  ----------
2026-12-18  DEPOSIT    50000.0  追加资金  manual  manual:20261218-01
```

```text
key                          value
---------------------------  ------------------------------------------------------------------------------------------------
cash_flow_check:2026-12-18   {"rows": 1, "cum_net_flow": 50000.0, "checked_at": "2026-12-18 20:20:00", "source": "check", "base_date": "2026-11-27", "rows_added": 0, "rows_skipped": 0}
```

**失败怎么办**：

- `amount` 是负数或 0：CLI 应该已经拦截；如果表里已有脏数据，用 `delete` 软删除后重新导入，不要直接改历史。
- `source_ref` 重复：唯一索引会拦截；检查是否同一笔重复导入，或是否真的两笔不同流水。
- 标记里的 `cum_net_flow` 与手算不一致：先查 `base_date`，再按“基准日之后、当日及之前”的 DEPOSIT − WITHDRAW 复算；不要手工改标记。

---

## 7. 建独立 venv 并启动 Web 服务

### 7.1 建独立 venv

**目的**：Web 只依赖 FastAPI/uvicorn，不能污染终端策略的 Python 环境（尤其不能动 `protobuf<4`）。用独立 venv，和策略进程完全隔离。

**命令**：

```powershell
# 先看机器上有哪些 Python；选 3.10+，不要用终端里的旧环境
py -0p

py -3.11 -m venv $WEB_VENV

& "$WEB_VENV\Scripts\python.exe" -m pip install --upgrade pip
& "$WEB_VENV\Scripts\python.exe" -m pip install "fastapi" "uvicorn[standard]"
& "$WEB_VENV\Scripts\python.exe" -c "import fastapi,uvicorn; print('fastapi', fastapi.__version__, 'uvicorn', uvicorn.__version__)"
```

**预期输出**：

```text
fastapi 0.115.x uvicorn 0.34.x
```

版本号以实际安装为准，只要能 import 即可。

**失败怎么办**：

- `py` 不存在：改用 `python -m venv $WEB_VENV`；如果 `python` 是 3.6/3.7，FastAPI 新版本装不上，请单独安装 Python 3.10–3.12 再建 venv，**不要升级终端策略用的 Python**。
- `No module named venv` / `ensurepip is not available`：Windows 重装 Python 时勾选 `pip` 和 `venv`；Linux 安装 `python3-venv`。
- pip 下载失败：检查代理/镜像；公司网络可临时用 `--index-url` 指向内部源。
- 权限错误：不要把 venv 建在 `C:\Program Files`；放 `D:\juejintdx\.venv-web`。
- 绝不要把 `fastapi`/`uvicorn` 装进终端策略 Python；那可能连带升级 `protobuf`，导致 gm SDK 起不来。

Linux 等价写法：

```bash
python3 -m venv "$WEB_VENV"
"$WEB_VENV/bin/python" -m pip install --upgrade pip
"$WEB_VENV/bin/python" -m pip install fastapi 'uvicorn[standard]'
"$WEB_VENV/bin/python" -c "import fastapi,uvicorn; print(fastapi.__version__, uvicorn.__version__)"
```

### 7.2 手动启动 Web 服务

**目的**：先手动跑通，再配自启；方便看日志和验证。

**命令**：

```powershell
$env:TRADER_STATE_DB = $DB
$env:WEB_PORT = "8770"

& "$WEB_VENV\Scripts\python.exe" "$REPO\scripts\run_web.py"
```

**预期输出**：

```text
[run_web] 只读服务启动: http://127.0.0.1:8770
[run_web] 状态库: D:\juejintdx\trader_state.db
[run_web] 单 worker · WEB_PORT 可配 · 端口占用直接失败
INFO:     Uvicorn running on http://127.0.0.1:8770 (Press CTRL+C to quit)
```

窗口保持打开；按 `Ctrl+C` 停止。

**失败怎么办**：

- `缺少依赖 uvicorn` / `缺少依赖 fastapi`：回到 7.1，确认用的是 `$WEB_VENV\Scripts\python.exe`，不是系统 Python。
- `端口 127.0.0.1:8770 已被占用`：查占用进程，不要盲目杀：

```powershell
Get-NetTCPConnection -LocalPort 8770 -State Listen | Select-Object LocalAddress,LocalPort,OwningProcess
Get-Process -Id <OwningProcess> | Select-Object Id,ProcessName,Path
```

  确认是自己的旧 Web 进程后停掉；或换端口：`$env:WEB_PORT="8771"`。`run_web.py` 不会自动换端口。
- `状态库: ...` 不是你期望的路径：`TRADER_STATE_DB` 没设或设错。它只影响读侧，**不会**改变策略写库路径。
- 启动即退出：看完整 stderr；常见是 `readside` 导入失败（工作目录不对）或 Python 版本过低。

Linux 等价写法：

```bash
cd "$REPO"
TRADER_STATE_DB="$DB" WEB_PORT=8770 "$WEB_VENV/bin/python" scripts/run_web.py
```

### 7.2.1 双击 start_web.bat（端口就绪后自动打开浏览器）

**目的**：日常只看行情时双击即用，不用记命令、不用手敲地址；服务没起来时能看出卡在哪一步。

`install.ps1` 生成的 `start_web.bat` 执行顺序：

1. `set` 好 `TRADER_STATE_DB`、`WEB_PORT`、`PYTHONIOENCODING`，`cd /d` 到 `D:\juejintdx`；
2. 检查状态库和 `.venv-web\Scripts\python.exe`，缺一个就打印 `[ERROR]` 并 `pause`（窗口不会一闪而过）；
3. `start "" /b "%~f0" --open-browser` 在**后台**起一个临时子进程：最多轮询本机端口 30 秒（每 500ms 一次），**端口就绪才** `start "" http://127.0.0.1:8770/` 打开浏览器；30 秒没起来只打印提示、不打开，也不死等；
4. 主窗口前台跑 `scripts\run_web.py`（阻塞）。关窗口或 `Ctrl+C` 即停服务；后台等待子进程最多 30 秒自行退出，不留常驻进程、不需要额外清理。

这套写法解决的是「把开页面写在启动命令后面永远不执行」的问题：`run_web.py` 是前台阻塞的，它后面（以及 `exit /b` 之后）的 `start` / `timeout` 都只在服务退出后才轮得到。

**开关**：`START_OPEN_BROWSER=0` 关闭自动打开（默认 `1`）。

```bat
rem 方式一：改 start_web.bat 里那行默认值（install.ps1 -NoBrowser 生成的就是 0）
if not defined START_OPEN_BROWSER set "START_OPEN_BROWSER=0"

rem 方式二：不改文件，启动前设环境变量（同一个窗口内 set，再调用 bat）
set START_OPEN_BROWSER=0
D:\juejintdx\start_web.bat
```

重新部署时直接生成「不自动打开」的版本（服务器 / 计划任务 / 远程桌面）：`install.ps1 -NoBrowser`。

**预期输出**（窗口内）：

```text
[juejintdx] DB   = D:\juejintdx\trader_state.db
[juejintdx] URL  = http://127.0.0.1:8770/
[juejintdx] Stop with Ctrl+C
[juejintdx] Browser = auto open when port 8770 is ready
[run_web] 只读服务启动: http://127.0.0.1:8770
[juejintdx] 已自动打开 http://127.0.0.1:8770/
INFO:     Uvicorn running on http://127.0.0.1:8770 (Press CTRL+C to quit)
```

关掉自动打开时，第三行之后的浏览器相关行变成 `[juejintdx] Browser = disabled, START_OPEN_BROWSER=0`，其余不变。

**验证**：

```powershell
# 1) 端口确实在监听（需要 PowerShell 5.1+ 的 Test-NetConnection）
Test-NetConnection 127.0.0.1 -Port 8770 | Select-Object TcpTestSucceeded
# 2) 是我们的服务而不是别的程序
Invoke-RestMethod http://127.0.0.1:8770/api/healthz | ConvertTo-Json -Compress
# 3) 关窗口后再查一次，应为 False（服务已随窗口退出）
Test-NetConnection 127.0.0.1 -Port 8770 | Select-Object TcpTestSucceeded
```

- 浏览器自动开到 `http://127.0.0.1:8770/` 且页面有数据、`TcpTestSucceeded : True`、`healthz` 返回 `{"ok":true}` → 通过。
- 只打印 `30 秒内端口 8770 未就绪（或 PowerShell 不可用），未自动打开浏览器` 而没开窗口：看同窗口里 `run_web.py` 的退出原因（端口被占 / 依赖缺失 / 库路径错），按 7.2 的排查修好后重开 bat。
- 浏览器打开的是别的程序的页面：8770 被占用，`run_web.py` 会直接失败退出；按 7.2 查占用进程，或 `install.ps1 -Port 8771` 重新生成。
- 想验证开关生效：先 `set START_OPEN_BROWSER=0` 再运行 bat，窗口里应出现 `Browser = disabled`，且不会弹浏览器。

**失败怎么办**：

- 双击后窗口一闪就没：说明卡在库 / venv 检查（这种情况 bat 会 `pause`）；仍闪退就用 `cmd /k D:\juejintdx\start_web.bat` 看完整报错。
- 中文提示乱码：bat 必须是 UTF-8 **无 BOM**、且开头有 `chcp 65001`；用记事本另存为 UTF-8 时不要选「带 BOM」，或重跑 `install.ps1` 重新生成。
- 防火墙 / 安全软件拦截 `start` 打开浏览器：手工访问 `http://127.0.0.1:8770/` 即可，bat 的 `start "" URL` 就是调用系统默认浏览器。

### 7.3 验证 healthz / readyz / 页面 / API

**目的**：确认进程活着、数据库可读、结构已升级、页面和接口正常。

另开一个 PowerShell 窗口（不要关掉 Web 窗口）：

```powershell
Invoke-RestMethod http://127.0.0.1:8770/api/healthz | ConvertTo-Json -Compress
Invoke-RestMethod http://127.0.0.1:8770/api/readyz  | ConvertTo-Json -Compress
(Invoke-WebRequest http://127.0.0.1:8770/ -UseBasicParsing).StatusCode
```

**预期输出**：

```text
{"ok":true}
{"db":"ok","schema":"ok"}
200
```

- `healthz`：只证明 Web 进程活着，不检查数据库。
- `readyz`：检查数据库能否以只读打开、结构是否达到读侧最低要求。
  - `{"db":"ok","schema":"not_upgraded"}`：库能读，但 `cash_flows` 或必需列缺失；先做第 5 节 migration。
  - `{"db":"unavailable","schema":"not_upgraded"}`：库路径/权限/文件不存在；检查 `TRADER_STATE_DB`。

继续验证业务接口：

```powershell
$o = Invoke-RestMethod http://127.0.0.1:8770/api/overview
$o | Select-Object nav,today_pnl,today_pnl_verified,today_pnl_status,available,market_value,nav_source,degraded | Format-List

$s = Invoke-RestMethod http://127.0.0.1:8770/api/status
$s | Select-Object state,state_text,heartbeat_at,heartbeat_age,last_snapshot,snapshot_ok_at,degraded | Format-List

$p = Invoke-RestMethod http://127.0.0.1:8770/api/positions
$p.total | Format-List
$p.positions | Select-Object symbol,prev_close,prev_close_source,today_pnl,today_pnl_pct,pnl_basis | Format-Table
```

**预期输出（正常情况下）**：

```text
nav                   : 1234567.89
today_pnl             : 1234.56
today_pnl_verified    : True
today_pnl_status      : ok
available             : 234567.89
market_value          : 1000000.0
nav_source            : counter
degraded              :
```

```text
state          : running
state_text     : 运行中
heartbeat_at   : 2026-12-18 20:25:03
heartbeat_age  : 4.2
last_snapshot  : 2026-12-18 20:25:03
snapshot_ok_at : 2026-12-18 20:25:03
degraded       :
```

`/api/positions` 的 `total.missing_prev_close_count` 应为 0；如果有停牌股，允许非 0，但对应行 `today_pnl` 为 `null`、`prev_close_source: "missing"`，页面显示“—”。

**失败怎么办**：

- `readyz schema=not_upgraded`：migration 没做，或 Web 指向了另一个库。比较 `readyz` 的库和 `$DB` 是否一致（`run_web.py` 启动时会打印状态库路径）。
- `today_pnl_status: not_reported` / 页面“待核对”：当天没有 `cash_flow_check` 标记，或标记与流水不一致；执行第 6.5 节。
- `today_pnl_verified: False`：同上的核对问题，不是策略没跑。
- `degraded: missing_prev_close`：正常出现在 09:15 之前；09:15 后仍有，查 4.2。
- `degraded: heartbeat_missing`：策略心跳没有写入；检查策略是否运行、`UI_EXPORT` 是否为 0。
- `404 /`：`web/static` 不存在。只从仓库根目录运行 `run_web.py`，不要手工把仓库根挂成静态目录。
- 页面能开但数据不动：看 `/api/status` 心跳和 `data_ts`；心跳不动先查策略，不要先怀疑 Web。

安全边界：

- 服务固定绑 `127.0.0.1`，只允许本机访问；不要改成 `0.0.0.0`，当前没有登录鉴权。
- 需要远程看，用 Windows 远程桌面 / SSH 隧道，不要把 8770 直接映射到公网。

### 7.4 选股页自动导入（v0.2，可选）

打开页面「选股」页签时，前端会异步调用一次 `POST /api/picks/refresh`，由 Web 进程拉起
`scripts\pick_stats.py import` 子进程写库；Web 自己的连接仍是 `mode=ro + query_only`。
详细机制见 `docs/integration/auto-picks.md` 第 11 节。

**配置（写进 `start_web.bat` 或启动前 PowerShell）**：

```bat
set PICKER_DIR=C:\Users\guotx\Documents\deepseekharness\自动选股
set PICKER_TDX=D:\TradePrograms\new_tdx
```

```powershell
$env:PICKER_DIR  = "C:\Users\guotx\Documents\deepseekharness\自动选股"
$env:PICKER_TDX  = "D:\TradePrograms\new_tdx"
```

- 不设置时按部署文档缺省路径解析；目录不存在返回 `skipped`，页面右上角显示“未同步”，
  不影响其它接口和已有数据。
- **关闭自动导入**：在启动 Web 前设置 `PICKER_AUTO_IMPORT=0`（也接受 `false/off/no`），
  接口固定返回 `skipped`；重新打开需删除该变量或设为 `1` 后重启 Web。
- 目录只来自环境变量，接口不接受任何路径参数；禁止把 query/body 里的路径拼进命令。

**验证**（Web 窗口保持运行）：

```powershell
Invoke-RestMethod -Method Post http://127.0.0.1:8770/api/picks/refresh | ConvertTo-Json -Compress
```

预期返回 `status` 为 `ok / cached / busy / skipped / error` 之一，并带 `imported / duration_ms / message`。
首次为 `ok`；60 秒内且来源文件未变为 `cached`；与其它导入重叠为 `busy`。

**并发注意**：导入子进程会短暂写 `trader_state.db`，策略侧 WAL + `busy_timeout=8000ms`
通常可覆盖；若 SQLite 仍报锁冲突，导入返回 `error`，页面保留原数据，不阻塞策略。
不要通过反复刷新页面强推；等下一次打开页签（受 60 秒节流）或手工执行第 4 节的 `import`。

---

## 8. 把 Web 配成开机自启

> 自启只守护 Web，**不要**把策略也塞进同一个服务/脚本。策略必须由交易终端启动，Web 挂了不能影响策略，策略重启也不能由 Web 的守护代劳。

### 8.1 方案 A：NSSM（推荐，日志和自动重启好管）

**目的**：把 `run_web.py` 注册成 Windows 服务，开机自动运行，异常退出自动拉起。

前置：

- 已安装 NSSM，例如 `C:\tools\nssm\nssm.exe`。
- 用**管理员 PowerShell**执行。
- 先按 7.2 手动验证通过，并 `Ctrl+C` 停掉手动进程，避免端口冲突。

**命令**：

```powershell
$NSSM = "C:\tools\nssm\nssm.exe"
New-Item -ItemType Directory -Force (Join-Path $REPO "logs") | Out-Null

& $NSSM install JuejinReadside "$WEB_VENV\Scripts\python.exe" "$REPO\scripts\run_web.py"
& $NSSM set JuejinReadside AppDirectory "$REPO"
& $NSSM set JuejinReadside AppEnvironmentExtra "TRADER_STATE_DB=$DB" "WEB_PORT=8770" "PYTHONUNBUFFERED=1"
& $NSSM set JuejinReadside AppStdout (Join-Path $REPO "logs\readside.out.log")
& $NSSM set JuejinReadside AppStderr (Join-Path $REPO "logs\readside.err.log")
& $NSSM set JuejinReadside AppRotateFiles 1
& $NSSM set JuejinReadside AppRotateOnline 1
& $NSSM set JuejinReadside AppRotateBytes 10485760
& $NSSM set JuejinReadside Start SERVICE_AUTO_START
& $NSSM set JuejinReadside DisplayName "Juejin Readside Web"
& $NSSM start JuejinReadside
```

**预期输出**：

```text
JuejinReadside: SERVICE_RUNNING
```

验证：

```powershell
& $NSSM status JuejinReadside
Get-Service JuejinReadside | Select-Object Status, StartType
Invoke-RestMethod http://127.0.0.1:8770/api/healthz | ConvertTo-Json -Compress
```

**预期输出**：

```text
SERVICE_RUNNING
Status   StartType
------   ---------
Running  Automatic
{"ok":true}
```

**失败怎么办**：

- 服务启动后马上停止：看错误日志：

```powershell
Get-Content (Join-Path $REPO "logs\readside.err.log") -Tail 80
```

  常见原因：`TRADER_STATE_DB` 路径写错、venv 路径不存在、8770 被占用、服务账户读不到数据库。
- 服务账户权限：NSSM 默认 LocalSystem。数据库如果在用户目录/加密盘/映射网络盘，LocalSystem 可能读不到；把库放本地固定盘，或在 `services.msc` 的“登录”页改成有权限的账户。
- 端口冲突：先停掉手动 Web / 旧服务，再 `nssm restart JuejinReadside`。
- 修改配置：`& $NSSM edit JuejinReadside` 打开 GUI，或重复 `nssm set` 后 `nssm restart`。
- 卸载：

```powershell
& $NSSM stop JuejinReadside
& $NSSM remove JuejinReadside confirm
```

### 8.2 方案 B：任务计划程序

**目的**：没有 NSSM 时，用 Windows 自带任务计划在开机时启动 Web。

先创建一个启动批处理。**路径含中文时，建议把仓库放到纯英文路径**，避免批处理编码问题。

```powershell
$bat = @"
@echo off
set "TRADER_STATE_DB=$DB"
set "WEB_PORT=8770"
set "START_OPEN_BROWSER=0"
cd /d "$REPO"
"$WEB_VENV\Scripts\python.exe" "scripts\run_web.py"
"@
$bat | Set-Content -Path (Join-Path $REPO "start_web.bat") -Encoding ASCII
Get-Content (Join-Path $REPO "start_web.bat")
```

`START_OPEN_BROWSER=0`：计划任务在后台跑，不要弹浏览器。直接用 `install.ps1` 生成时等价写法是
`install.ps1 -NoBrowser`（见 7.2.1）。

**预期输出**：批处理里能看到正确的库路径、工作目录和 venv Python 路径。

创建任务（管理员 `cmd` 或 PowerShell）：

```powershell
$TR = '"' + (Join-Path $REPO "start_web.bat") + '"'
schtasks /Create /TN "JuejinReadside" /SC ONSTART /DELAY 0000:30 /RU "SYSTEM" /RL HIGHEST /TR $TR /F
```

`cmd` 写法（`%REPO%` 不含空格时可直接用；含空格时用 `/TR "\"%REPO%\start_web.bat\""`）：

```bat
schtasks /Create /TN "JuejinReadside" /SC ONSTART /DELAY 0000:30 /RU "SYSTEM" /RL HIGHEST /TR "%REPO%\start_web.bat" /F
```

立即测试：

```powershell
schtasks /Run /TN "JuejinReadside"
Start-Sleep -Seconds 10
schtasks /Query /TN "JuejinReadside" /V /FO LIST
Get-ScheduledTaskInfo -TaskName "JuejinReadside" | Select-Object LastRunTime, LastTaskResult
Invoke-RestMethod http://127.0.0.1:8770/api/healthz | ConvertTo-Json -Compress
```

**预期输出**：

- `LastTaskResult` 为 `0`。
- `healthz` 返回 `{"ok":true}`。
- 任务状态为 `Running` 或 `Ready`（取决于是否还在运行）。

**失败怎么办**：

- `LastTaskResult` 非 0：先把任务“运行”一次，然后检查 `start_web.bat` 是否能在普通命令行窗口双击运行；常见是路径错、Python 路径错、端口占用。
- 数据库在映射网络盘：`SYSTEM` 账户看不到映射盘。改用本地盘路径，或用有权限的账户运行任务。
- 想让任务“不管用户是否登录都运行”：创建时用 `/RU "SYSTEM"` 已满足；如果改成普通用户，需要在任务计划程序 GUI 里保存密码。
- 停止/删除任务：

```powershell
schtasks /End /TN "JuejinReadside"
schtasks /Delete /TN "JuejinReadside" /F
```

### 8.3 Linux 等价（systemd）

如果同一套代码跑在 Linux 上，用 systemd 用户/系统服务等价配置：

```ini
# /etc/systemd/system/juejin-readside.service
[Unit]
Description=Juejin read-only web
After=network.target

[Service]
Type=simple
WorkingDirectory=/opt/juejintdx
Environment=TRADER_STATE_DB=/opt/juejintdx/trader_state.db
Environment=WEB_PORT=8770
ExecStart=/opt/juejintdx/.venv-web/bin/python /opt/juejintdx/scripts/run_web.py
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now juejin-readside
sudo systemctl status juejin-readside
curl -s http://127.0.0.1:8770/api/healthz
```

---

## 9. 次日开盘验收清单

> 部署完成不等于验收通过。以下项目在**下一个交易日**逐项打勾；任何一项不通过，先按“检查方法”定位，不要靠重启碰运气。

### 9.1 验收表

| # | 检查项 | 时间 | 检查方法 | 通过标准 |
| --- | --- | --- | --- | --- |
| 1 | 策略在跑、心跳新鲜 | 09:20 后 | `Invoke-RestMethod .../api/status` 看 `state`、`heartbeat_age` | `state=running`、`state_text=运行中`、`heartbeat_age ≤ 60` |
| 2 | `prev_close` 有值 | 09:20 后 | 查 `positions` 或 `/api/positions` | 有昨仓的标的 `prev_close > 0`；`prev_close_source` 为 `api_adjusted`/`close_snapshot`；停牌股可为 `missing` |
| 3 | `nav_source` 正常 | 09:20 后 | 查 `account.nav_source` | `counter` 或 `fallback`，不能是 `none` |
| 4 | 今日盈亏出数 | 09:20 后 | `/api/overview` 的 `today_pnl`、`today_pnl_verified`、`today_pnl_status` | `today_pnl` 是数字、`today_pnl_verified=True`、`today_pnl_status=ok` |
| 5 | 持仓今日盈亏逐行正确 | 09:20 后 | `/api/positions` 的 `positions[].today_pnl`、`total.missing_prev_close_count` | 有昨收的行有金额；缺昨收行为 `null` 且显示“—”；`missing_prev_close_count` 有解释（0 或仅停牌股） |
| 6 | 心跳持续刷新 | 任意交易时段 | 间隔 10 秒查两次 `meta.heartbeat` | 两次时间不同，且最新时间距当前 ≤ 60 秒 |
| 7 | 15:05 后权益不再被覆盖 | 15:06 与 15:12 | 查 `equity` 当日行 `updated_at` / `nav`，以及 `meta.equity_close` | 两次 `updated_at` 相同、`nav` 相同；`equity_close.date` 是今天且 `nav` 与 `equity.nav` 一致 |
| 8 | 出入金核对标记 | 15:10 后 | `/api/equity` 的 `check_status`；查 `meta.cash_flow_check:<今天>` | `check_status=ok`；标记存在；0 笔时 `rows=0` 也算通过 |
| 9 | Web 健康 | 任意 | `healthz`、`readyz`、页面 `/` | `{"ok":true}`、`{"db":"ok","schema":"ok"}`、HTTP 200 |
| 10 | 无降级/无 ERROR | 任意 | `/api/status` 的 `degraded`、`meta.write_degraded`、`events` 最新记录 | `degraded` 为空；无 `write_degraded`；没有新增 ERROR |

补充说明：

- **盘中 `equity` 行会被刷新为最新权益，这是设计行为**；要验收的是 15:05 定格之后不再被覆盖。不要把 15:05 之前的日内变化当成故障。
- **如果部署发生在 15:05 之后，部署当天不要验收第 7 项。** 旧进程没有写过 `meta.equity_close`，新进程启动时无法知道“今天已经收盘”，当天 `equity` 仍可能继续刷新到当天结束；从部署后的下一个 15:05 起才会严格冻结。这是过渡日现象，不是新代码失效。
- 如果这是资金曲线第一天，或还没有上一交易日的 `equity` 记录，今日盈亏会显示“—”，这是预期；至少让策略完整跑两个交易日后再验收今日盈亏。

### 9.2 对应命令

```powershell
# 1 + 6：策略状态和心跳
Invoke-RestMethod http://127.0.0.1:8770/api/status |
  Select-Object state,state_text,heartbeat_at,heartbeat_age,last_snapshot,snapshot_ok_at,degraded | Format-List

python -c "import os,sqlite3; c=sqlite3.connect(os.environ['DB_PATH']); print(c.execute('select value from meta where key=?',('heartbeat',)).fetchone()); c.close()"

# 2 + 3 + 5：持仓与账户
python -c "import os,sqlite3; c=sqlite3.connect(os.environ['DB_PATH']); c.row_factory=sqlite3.Row; [print(dict(r)) for r in c.execute('select symbol,volume,prev_close,prev_close_source from positions order by symbol')]; print(dict(c.execute('select nav,available,market_value,nav_source,updated_at from account where id=1').fetchone() or {})); c.close()"

# 4：账户今日盈亏
$o = Invoke-RestMethod http://127.0.0.1:8770/api/overview
$o | Select-Object nav,today_pnl,today_pnl_verified,today_pnl_status,nav_source,degraded | Format-List

# 7：15:05 定格（15:06 和 15:12 各执行一次，比较结果）
python -c "import os,sqlite3; c=sqlite3.connect(os.environ['DB_PATH']); print(c.execute('select date,nav,available,market_value,updated_at from equity order by date desc limit 1').fetchone()); print(c.execute('select value from meta where key=?',('equity_close',)).fetchone()); c.close()"

# 8：资金曲线核对状态
Invoke-RestMethod "http://127.0.0.1:8770/api/equity?days=5" |
  Select-Object check_status,base_date,data_ts,degraded | Format-List

python -c "import os,sqlite3,datetime; c=sqlite3.connect(os.environ['DB_PATH']); d=datetime.date.today().isoformat(); print(c.execute('select key,value from meta where key=?',('cash_flow_check:'+d,)).fetchone()); c.close()"

# 9：Web 健康
Invoke-RestMethod http://127.0.0.1:8770/api/healthz | ConvertTo-Json -Compress
Invoke-RestMethod http://127.0.0.1:8770/api/readyz  | ConvertTo-Json -Compress

# 10：降级和错误
python -c "import os,sqlite3; c=sqlite3.connect(os.environ['DB_PATH']); print('write_degraded:', c.execute('select value from meta where key=?',('write_degraded',)).fetchone()); [print(r) for r in c.execute('select ts,level,message from events where level in (?,?) order by id desc limit 10',('WARN','ERROR'))]; c.close()"
```

### 9.3 不通过时的处理顺序

1. **心跳/状态不对**：先确认策略进程和终端登录，再看 `meta.heartbeat` 是否被 `UI_EXPORT=0` 关掉；不要先怀疑 Web。
2. **`prev_close` 全空**：确认是否已过 09:15；确认 `meta.prev_close_snapshot` 和 `events` 的“复权昨收”记录；停牌股缺失属正常。
3. **今日盈亏“待核对”**：执行 6.5 的 `check`，再看标记与流水是否一致。
4. **15:05 后仍被覆盖**：确认跑的是新 `main.py`（`strategy_status.version`），且 `UI_EXPORT` 不为 0；看 `meta.equity_close` 是否存在。若仍是旧代码，按第 10 节回滚/重新部署。
5. **Web 不可用**：先 `healthz` 判断进程，再 `readyz` 判断库/结构，最后看 `TRADER_STATE_DB` 和端口；Web 挂了不影响策略。

---

## 10. 回滚方案

> 原则：**先隔离问题，再决定回滚范围**。Web 回滚最简单；两个源码文件回滚不需要动数据库；只有在数据库本身损坏/写坏时才还原整库。

### 10.1 只回滚 Web（策略不受影响）

适用：页面打不开、Web 进程异常、端口冲突、确认只是读侧问题。

```powershell
# NSSM
& $NSSM stop JuejinReadside
& $NSSM status JuejinReadside

# 或任务计划
schtasks /End /TN "JuejinReadside"

# 确认 8770 已无监听
Get-NetTCPConnection -LocalPort 8770 -State Listen -ErrorAction SilentlyContinue
```

**预期结果**：8770 无监听；策略进程心跳继续更新，交易不受影响。需要恢复时再 `nssm start` / `schtasks /Run`。

### 10.2 回滚两个源码文件（推荐，不动数据库）

适用：新代码启动失败、交易逻辑异常、需要快速回到旧版。

**命令**：

```powershell
# 先停策略，避免替换时文件被占用
# 找到第 1 步记录的源码备份目录；忘了就用最新的 files-*
$FILE_BAK = Get-ChildItem $BACKUP -Directory -Filter "files-*" |
            Sort-Object Name -Descending | Select-Object -First 1
Write-Host "使用源码备份: $($FILE_BAK.FullName)"

Copy-Item (Join-Path $FILE_BAK.FullName "main.py")        (Join-Path $STRAT_DIR "main.py")        -Force
Copy-Item (Join-Path $FILE_BAK.FullName "state_store.py") (Join-Path $STRAT_DIR "state_store.py") -Force

# 校验
(Get-FileHash (Join-Path $FILE_BAK.FullName "main.py")).Hash -eq (Get-FileHash (Join-Path $STRAT_DIR "main.py")).Hash
(Get-FileHash (Join-Path $FILE_BAK.FullName "state_store.py")).Hash -eq (Get-FileHash (Join-Path $STRAT_DIR "state_store.py")).Hash
```

**预期输出**：两行 `True`。然后按第 3 节重新启动策略。

**新增列和表的处理**：

- `positions.prev_close`、`positions.prev_close_source`、`account.nav_source` **可以留空**，旧代码不会读它们，不影响启动和交易。
- `cash_flows` 表、`meta` 里的核对标记也可以留着，旧代码不读。
- **不要**为了回滚去 `ALTER TABLE DROP COLUMN` 或 `DROP TABLE cash_flows`；SQLite 旧版本不支持删列，删表会丢历史出入金，且没有必要。
- 回滚后旧代码不会写心跳/昨收/`nav_source`；Web 的 `readyz` 仍可能是 `ok`（表结构还在），但 `/api/status` 会显示心跳缺失/过期，这是预期现象。

### 10.3 还原整个数据库（仅在库损坏/写坏时）

适用：`PRAGMA integrity_check` 不通过、误写了大量错误数据、文件损坏。**普通回滚不要走这一步**，会丢掉备份之后的新成交/权益。

步骤：

1. 停止策略、控制台、Web、所有 CLI，确认没有进程持有数据库。
2. 先给当前库再做一份备份（即使它有问题，也保留现场）：

```powershell
$NOW = Get-Date -Format "yyyyMMdd-HHmmss"
$BAD = Join-Path $BACKUP "before-restore-$NOW"
New-Item -ItemType Directory -Force $BAD | Out-Null
Copy-Item $DB       (Join-Path $BAD "trader_state.db")     -Force -ErrorAction SilentlyContinue
Copy-Item "$DB-wal" (Join-Path $BAD "trader_state.db-wal") -Force -ErrorAction SilentlyContinue
Copy-Item "$DB-shm" (Join-Path $BAD "trader_state.db-shm") -Force -ErrorAction SilentlyContinue
```

3. 移除当前库及 WAL/SHM（确认进程都已停止）：

```powershell
Remove-Item $DB        -Force -ErrorAction SilentlyContinue
Remove-Item "$DB-wal"  -Force -ErrorAction SilentlyContinue
Remove-Item "$DB-shm"  -Force -ErrorAction SilentlyContinue
```

4. 还原备份：

```powershell
Copy-Item (Join-Path $BACKUP "trader_state.db") $DB -Force
```

5. 校验：

```powershell
$env:DB_PATH = $DB
python -c "import os,sqlite3; c=sqlite3.connect(os.environ['DB_PATH']); print(c.execute('PRAGMA integrity_check').fetchone()[0]); print('equity', c.execute('select count(*) from equity').fetchone()[0]); print('positions', c.execute('select count(*) from positions').fetchone()[0]); c.close()"
```

**预期输出**：`ok`，行数与备份时一致。

6. 启动策略，按第 3、4 节验证心跳；启动 Web，按 7.3 验证 `readyz`。

**失败怎么办**：

- `database is locked`：还有进程在跑；用 0.3 的进程查询逐个停。
- 还原后 `integrity_check` 仍不 ok：不要继续写入；换更早的备份，或保留现场找专业恢复工具。
- 还原后丢失备份之后的成交：这是整库回滚的代价；先确认确实无法用“只回滚源码”解决，再走这一步。

### 10.4 `UI_EXPORT=0` 快速止血

**用途**：新增 UI 状态写入导致问题时，不换文件、不回滚数据库，先让新增写入停下来。**它只关闭本次新增的 UI 状态写入，不是只读模式。**

**会关闭的新增写入**：

- `meta.heartbeat`、`meta.strategy_status`、`meta.snapshot_ok_at`
- `positions.prev_close` / `prev_close_source`（快照里会写 `NULL`）
- `account.nav_source`
- `meta.prev_close_snapshot`、`meta.equity_close`
- **15:05 权益定格保护也会被关闭**：`_record_equity` 里的 `equity_closed_date` 跳过逻辑依赖 `UI_EXPORT`，设为 0 后权益又可能被 15:05 后的写入覆盖。

**不会关闭的原有写入**：

- `positions`、`account`、`equity`、`trades`、`events`
- `meta.last_snapshot`、`meta.trail_high`（原有逻辑仍写）
- `state_store.py` 的建表/加列（幂等结构升级不受开关影响）

因此：**如果问题是“15:05 后 equity 仍被覆盖”，不要用 `UI_EXPORT=0`，它会让情况回到旧行为；应该确认新代码已生效。**

设置方法：

方式 A：只影响当前 PowerShell 启动的终端/策略（推荐临时验证）：

```powershell
$env:UI_EXPORT = "0"
# 从同一个 PowerShell 启动终端，子进程会继承这个变量
& "C:\Path\To\InfiniteEasy.exe"
```

方式 B：设置用户级环境变量，影响之后新启动的进程（需要完全退出并重开终端）：

```powershell
[Environment]::SetEnvironmentVariable("UI_EXPORT","0","User")
# 或 cmd：
# setx UI_EXPORT 0
```

然后**彻底退出**无限易/金字塔/命令行策略进程，再重新打开并启动策略。

恢复：

```powershell
[Environment]::SetEnvironmentVariable("UI_EXPORT","1","User")
# 或删除变量：
# [Environment]::SetEnvironmentVariable("UI_EXPORT",$null,"User")
```

再完全重启终端和策略。

验证是否生效：

```powershell
# 策略保持运行，间隔 15 秒查两次；heartbeat 应该不再变化
python -c "import os,sqlite3; c=sqlite3.connect(os.environ['DB_PATH']); print(c.execute('select value from meta where key=?',('heartbeat',)).fetchone()); c.close()"
Start-Sleep -Seconds 15
python -c "import os,sqlite3; c=sqlite3.connect(os.environ['DB_PATH']); print(c.execute('select value from meta where key=?',('heartbeat',)).fetchone()); c.close()"
```

注意：

- `UI_EXPORT` 在 `main.py` 导入时读取一次，改完必须重启策略才生效。
- 设成 0 后 `meta.heartbeat` 会停在上一次时间，Web 会显示“延迟/已失联”，这是预期；不要因此再启动一个策略。
- 止血后仍要找到根因；`UI_EXPORT=0` 不是长期运行状态，尤其不能用来掩盖权益覆盖问题。

### 10.5 回滚后的验证

- 策略进程唯一、能正常启动，无 traceback。
- `events` 没有新增 ERROR；交易规则未变。
- 如果回滚 Web：8770 已关闭或旧版本已启动，策略心跳仍在更新。
- 如果回滚源码：`main.py` / `state_store.py` 哈希与备份一致。
- 如果还原数据库：`integrity_check=ok`，`equity` / `positions` 行数与备份一致。

### 10.6 回滚到旧目录（C 盘，最快止血）

**适用**：D 盘新部署出现无法快速定位的问题，需要立刻回到迁移前的策略。

**前提**：C 盘旧目录自始至终只读——旧 `main.py`、旧 `trader_state.db` 仍在原处（迁移只做了复制，没有搬移）。

**步骤**：

1. 停止 D 盘策略：在掘金终端停止策略，确认 `main.py` 进程为 0。
2. 停止 D 盘 Web：`schtasks /End /TN "JuejinReadside"`，或关掉 `start_web.bat` 窗口。
3. 确认 C 盘旧库最后修改时间停在迁移前（没有被写入过）：

```powershell
Get-Item (Join-Path $SRC_DIR "trader_state.db") |
  Select-Object FullName, Length, LastWriteTime
```

4. 在掘金终端重新打开并启动旧策略：

```text
C:\Users\guotx\Documents\DuMate\掘金量化\multi_pool_trader\main.py
```

5. 验证回滚成功：旧库 `meta.heartbeat` 恢复刷新，D 盘库停止刷新（重复 0.4 的三个证据，方向相反即可）。

**注意**：

- 回滚期间保留 `D:\juejintdx` 不动，方便继续排查；不要删除。
- 迁移后到回滚之间，D 盘库里的新成交 / 权益不会回到旧库。确认要回到 D 盘数据时，按 10.3 用 D 盘备份还原；**不要**把 D 盘库直接覆盖到 C 盘旧目录（会破坏只读约定和回滚点）。
- 回滚只是临时状态；修复后重新按第 0 节部署到 D 盘，并再次确认 0.4。

---

## 11. 不要做的事

1. **不要用同一个守护/同一个计划任务一起重启策略和 Web。**
   策略必须由交易终端启动，Web 是独立只读进程。把两者绑在一起，Web 升级/重启会误伤策略；策略异常时守护也可能在盘中反复拉起策略，导致重复下单或错过信号。Web 挂了只停 Web，策略照常跑。

2. **不要把仓库根目录挂成静态目录。**
   仓库根有 `token.local`、`account.local`、`trader_state.db`、日志和策略源码。`webapp.py` 只挂 `web/static`，不要改成 `StaticFiles(directory=".")`，也不要用 `python -m http.server` 在仓库根起服务。当前 Web 也没有鉴权，暴露根目录等于把 token 和账户信息送出去。

3. **不要给 Web 加写接口。**
   Web 的边界是“只读打开 SQLite、`PRAGMA query_only=ON`、不写任何策略表”。加写接口会绕过策略的持仓跟踪和下单校验，造成锁竞争、状态不一致，破坏“策略是唯一写入方”的安全边界。出入金用 CLI，参数用控制台，交易只走策略。

4. **不要手工改 `equity` 历史。**
   `equity` 是资金曲线和今日盈亏的审计底稿。直接 `UPDATE equity SET nav=...` 会让曲线、回撤、今日盈亏全部失真，且无法追溯。录错了就修账户/数据源，或通过 `cash_flows` 修正净入金口径；必要时还原备份，不要改历史行。

5. **不要用成本价冒充昨收。**
   `prev_close` 必须是复权昨收。成本价是买入价，和昨收没有关系；用成本价顶替会在除权除息日、隔夜跳空时算出完全错误的今日盈亏。取不到就保留 `NULL` / `missing`，页面显示“—”，并去查行情权限、停牌、代码是否正确。

6. **不要在交易时段做替换/重启。**
   重启会丢冷却、订阅预热、当日买入缓存和未回报委托跟踪；盘中重启可能错过卖出信号。把部署放在 15:10 之后或非交易日。

7. **不要把 `fastapi`/`uvicorn` 装进终端策略的 Python。**
   Web 用独立 venv；终端策略环境需要 `protobuf<4`，随便装包可能把 gm SDK 弄坏。

---

## 12. 股票名称

### 12.1 名称从哪里来

策略取名称只在**非交易主流程**的三个时机，`on_bar` 不查名称：

* 启动补齐：`init()` 末尾 `_prepare_security_names()`，按当前池成分/持仓一次性补齐
  （不等次日 09:15，解决“每天 09:15 后才启动 → 永远取不到名称”）；
* 盘前刷新：每日 09:15 的 `pre_open_prepare` → `_prepare_security_names()`，池成分被
  `.blk` 覆盖后整批重刷；
* 增量重试：`ui_refresh` 定时器（约 3 秒一轮）里 `_maybe_retry_security_names()`，只补
  缓存里缺的名称，默认 300 秒一次、单次最多 40 只；接口失败只跳过本轮，不写错误缓存。

取数范围：当前池成分 ∪ 策略内存持仓 ∪ `positions` 表里的持仓；
* 接口：优先 `get_instruments(symbols=..., fields="symbol,sec_name",
  skip_suspended=False, skip_st=False)`，失败自动退 `get_instrumentinfos`，
  再退公版 `get_symbol_infos(1010, symbols=...)`；按 40 只一批，启动/盘前最多十几批，
  增量重试每次只查一批；
* 落库位置：`meta.security_names`，结构如下（`names` 是 `代码 -> 名称`）：

```json
{
  "names": {"SHSE.600000": "浦发银行", "SZSE.000001": "平安银行"},
  "date": "2026-12-18",
  "updated_at": "2026-12-18 09:15:03",
  "missing": 0
}
```

**名称查询不进交易主流程**：`_snapshot()` 和 Web 的 3 秒刷新只读这份 meta 缓存；
`ui_refresh` 里只有缓存的增量重试（有缺失才查、300 秒一次、单批 <=40 只、异常吞掉），
`on_bar` 完全不查名称，不影响交易效率。

### 12.2 页面怎么显示

`/api/positions` 每行新增两个字段：

| 字段 | 说明 |
| --- | --- |
| `name` | 缓存里的名称；没有时为 `null` |
| `name_display` | 有名称用名称，没有回落成 `代码（未同步）`，**不会是空白** |

Web 持仓表的“代码 / 名称”列、持仓详情抽屉标题都使用 `name_display`。
老库没有 `meta.security_names`、或持仓没有名称时，页面照常工作，只是名称显示
“代码（未同步）”，盈亏、风控、止盈止损列都不受影响。

### 12.3 时间线与新买入标的

| 场景 | 什么时候有名称 |
| --- | --- |
| 升级/部署后第一次 | 策略启动时立即补齐（`init` 里同步一次）；此前显示“代码（未同步）” |
| 当天买入、且已在池成分里 | 立即有名称（启动/盘前已按池成分取过） |
| 盘中临时加池、手工买入、池外持仓 | 最多等一次增量重试（默认 300 秒）就自动补 |
| 行情接口失败/无权限 | 保留旧缓存并写 WARN 事件；缺失项继续显示“未同步”，之后按 300 秒自动重试 |

因此不需要手动执行命令补名称：启动、盘前、增量重试三条路径都会自动写缓存；
接口持续失败时页面保持“未同步”，等接口恢复后自动补齐。

### 12.4 验证

```sql
-- 名称缓存（JSON）
SELECT key, value, updated_at FROM meta WHERE key='security_names';

-- 事件里应能看到“证券名称已同步 N 只”
SELECT ts, level, message FROM events
WHERE message LIKE '证券名称%' ORDER BY id DESC LIMIT 5;
```

Web 侧直接看接口：

```powershell
# 浏览器或 curl 打开 8770
# /api/positions 的 positions[].name / name_display
```

### 12.5 不要做的事

1. 不要在 `_snapshot()`、`ui_refresh()` 或 Web 请求里加名称查询——那会把行情
   调用带进盘中高频路径。
2. 不要为了补名称手工改 `positions` 表；名称只来自 `meta.security_names`。
3. 接口取不到名称时不要拿代码/成本价顶替 `name`，页面会用“未同步”明确标识。

---

## 13. 池配置怎么改

### 13.1 先分清两层配置

| 层 | 存在哪里 | 谁读 | 谁写 |
| --- | --- | --- | --- |
| **池参数**：`max_symbols`、`buy_amount`、`take_profit`、`stop_loss`、`trail_trigger`、`trail_drawdown`、`blk_file` | SQLite `pools` 表 | 策略 `_load_params()`，每 30 秒热加载 | `console.py` 表单，或 `scripts/pool_cli.py update`（策略代写） |
| **池成分**：股票代码列表 | 终端标的池（universe），源头是通达信 `.blk` | 策略 `_load_universe()` → `universe_get_symbols()` | 盘前 `.blk` 覆盖、`console.py`「立即同步/加入选中股票」、`pool_cli add/remove`（策略 `universe_set`） |

相关 meta 键各管什么：

| 键 | 作用 |
| --- | --- |
| `meta.pool_names` | 策略加载到的池名快照，只给界面展示 |
| `meta.pool_sizes` | 每个池当前成分数量快照，只给界面展示 |
| `meta.tdx_dir` | 通达信 `blocknew` 目录；盘前和“立即同步”都从这里读 `.blk` |
| `meta.tdx_sync_request` | 界面点「立即同步标的池」写入的时间戳；策略 3 秒内轮询并**全量覆盖**各池成分 |
| `meta.pool_add_request` | 控制台「加入选中股票」写的加池请求（`ts/pool/symbols`） |
| `meta.pool_request` | `pool_cli` 写的统一请求（`add/remove/update`），策略执行后回写 `meta.pool_request_result` |

**池成分不在 SQLite 里。** 所以“改池”不能只改数据库：参数改表，成分必须走
终端 universe，并同时把 `.blk` 改掉，否则次日盘前会被旧 `.blk` 覆盖。

### 13.2 入口 A：控制台（适合人工改参数、加持仓）

从部署目录启动（`console.py` 只用标准库，不需要终端 Python）：

```bat
cd /d D:\juejintdx
python console.py
```

* 不设 `TRADER_STATE_DB` 时，`console.py` 读自己所在目录的
  `D:\juejintdx\trader_state.db`，与策略一致；
* 库在别处时：`python console.py --db D:\path\trader_state.db`；
* 「池参数」页保存后，策略在 **30 秒内**（`PARAM_RELOAD_SECONDS`）重新加载；
* 「加入选中股票」和「立即同步标的池」由策略在 **约 3 秒内**消费；
* 限制：控制台只能**加**成分，不能删单个成分；删/改名用 `pool_cli` 或直接改
  `.blk` 后点「立即同步」。

### 13.3 入口 B：`scripts/pool_cli.py`（适合脚本、批量、可审计）

```bat
cd /d D:\juejintdx

rem 看当前参数 + .blk 成分数量（纯只读）
python scripts\pool_cli.py list

rem 看具体代码
python scripts\pool_cli.py list --symbols

rem 改参数（8% / 8 / 0.08 三种写法都行）
python scripts\pool_cli.py update --pool 池A --max-symbols 3 --buy-amount 12000 ^
    --take-profit 8% --stop-loss 4% --blk-file A.blk

rem 新建池（参数缺省时用 3 只 / 1 万 / 8% / 4%）
python scripts\pool_cli.py update --pool 池C --create --max-symbols 2

rem 新建池只有参数行，成分还要 add，或在 blocknew 放 <池名>.blk 后点“立即同步”
rem 加 / 删成分（自动写 .blk，避免次日盘前被覆盖）
python scripts\pool_cli.py add --pool 池A --symbol 600000 --symbol 000001
python scripts\pool_cli.py remove --pool 池A --symbol 600000

rem 重命名（建议同时指定 --blk-file，避免盘前找 <新池名>.blk）
python scripts\pool_cli.py update --pool 池A --new-name 池A2 --blk-file A.blk

rem 等策略执行完并打印结果
python scripts\pool_cli.py add --pool 池A --symbol 600519 --wait 10
```

它**不直接改 `pools` 表**，而是写 `meta.pool_request`；策略在 `init` 和
`ui_refresh`（约 3 秒）里读取，依次完成：

1. `update`：`store.upsert_pool` / `delete_pool`，必要时复制 universe、改
   `manual_pool_map` 与持仓池名；
2. `add/remove`：`universe_get_symbols` → 合并/剔除 → `universe_set`，并把
   `append_symbols` / `remove_symbols` 回写 `.blk`；
3. `_load_params(force=True)`、`_load_universe(force=True)`、补订阅、刷快照；
4. 把 `status/message` 写回 `meta.pool_request_result`（`--wait` 就是等这个键）。

策略没运行时，请求会留在 `meta.pool_request`，下次启动时执行；连续提交多条时，
只执行 `ts` 最大的一条。

### 13.4 入口 C：直接改 `.blk` + 立即同步（适合整池替换）

1. 编辑 `D:\TradePrograms\new_tdx\T0002\blocknew\<池>.blk`（每行一个 7 位代码，
   如 `1600000`；也兼容 6 位）；
2. 控制台点「立即同步标的池」，或等次日 09:15 盘前自动同步；
3. 只有 `pools` 表里有同名池参数，成分才会被策略加载。

`blk_file` 留空时按 `<池名>.blk` 找文件；文件名与池名不一致时日志会 WARN。

### 13.5 生效时间

| 操作 | 生效时间 |
| --- | --- |
| 改 `pools` 参数（控制台保存 / `pool_cli update`） | ≤ 30 秒（策略 `_load_params` 节流） |
| `pool_cli add/remove`、控制台加池 | ≤ 3 秒（策略定时器）；策略未运行则下次启动 |
| 控制台「立即同步」 | ≤ 3 秒，且会用 `.blk` **全量覆盖**各池成分 |
| 手工改 `.blk` | 不主动生效；等下次盘前 09:15 或点「立即同步」 |

### 13.6 盘中改池的影响（务必先看）

1. **改 `max_symbols` / `buy_amount`**：立即影响之后的新开仓（名额、下单金额），
   不会加仓、也不会卖出已有持仓。
2. **改 `take_profit` / `stop_loss` / 回落参数**：**不会重算已持仓的止盈止损价**。
   持仓在买入/接管时已把价位存进内存，改参数只影响之后新买入的标的；重启策略后
   启动接管才会按当前参数重新计算。这是现有交易逻辑，本次没有改动。
3. **加成分**：下一轮定时器补订阅；该标的**第一根 bar 只建立跟踪、不判买**，
   从第二根 bar 起才可能触发买入，避免用回补的历史 bar 误买。
4. **删成分**：已持仓**不平仓**，仍保留订阅，继续按原止盈止损和死叉管理；只是
   不再新开仓。若该代码同时属于别的池，会按池名排序归到第一个池。
5. **删池**（控制台删除，CLI 不提供）：已持仓会失去池参数，只按死叉卖出；请先
   确认这些持仓能接受没有止盈止损。
6. **重命名池**：参数表新建 + 旧行删除，成分复制到新 universe；旧 universe 不会
   自动删除，会残留在终端。`blk_file` 没指定时沿用旧文件名；指定了就要保证对应
   `.blk` 存在，否则盘前会告警并保留原成分。已有持仓的池名会改到新名字，但止盈
   止损价不变。
7. **空池**：`remove` 掉最后一只后，universe 为空，该池不会再有买入信号；参数仍
   在表里，下一只 `add` 后会恢复。
8. **`.blk` 写不进去**（目录不对/文件不存在）：`pool_cli` 的返回 message 会明确
   写“只在终端生效，次日盘前同步会被覆盖”；请先修 `meta.tdx_dir` 或文件名。

### 13.7 池到底在哪里改（结论）

* **改参数** → 改 `pools` 表：用 `console.py` 的「池参数」页，或
  `python scripts\pool_cli.py update ...`。两条入口最终都由策略
  `_load_params` 读表生效。
* **改成分** → 改终端标的池：用 `console.py`「加入选中股票」/「立即同步」，或
  `python scripts\pool_cli.py add|remove`；长期真相是 `.blk`，策略盘前会用它覆盖。
* **不要**用 SQLite 工具直接改 `pools` 或手工改 universe 来“绕过策略”；Web 8770
  是只读的，本来就不提供改池入口。

### 13.8 验证

```sql
-- 参数是否落表
SELECT pool_name, max_symbols, buy_amount, take_profit, stop_loss, blk_file, updated_at
FROM pools ORDER BY pool_name;

-- 请求与执行结果
SELECT key, value, updated_at FROM meta
WHERE key IN ('pool_request','pool_request_result','pool_sizes','pool_names','tdx_dir');

-- 策略是否真的执行了
SELECT ts, level, pool, message FROM events
WHERE message LIKE '池 %' OR message LIKE '%参数已更新%'
ORDER BY id DESC LIMIT 10;
```

`python scripts\pool_cli.py list --symbols` 可以同时看参数和 `.blk` 里的代码；
`--wait 10` 能直接看到策略返回的 `ok/error` 和 message。

---

## 附录 A：常用 SQL 查询包

> 有 `sqlite3` CLI 时直接用；没有时用每节给出的 Python 一行命令。所有查询都是只读，不会改库。

### A.1 结构

```sql
-- positions 新列
PRAGMA table_info(positions);

-- account 新列
PRAGMA table_info(account);

-- cash_flows 表与索引
SELECT name, type FROM sqlite_master
WHERE name LIKE '%cash_flows%'
ORDER BY type, name;
```

### A.2 新字段

```sql
-- 持仓昨收（有昨仓的标的）
SELECT symbol, volume, cost, prev_close, prev_close_source, updated_at
FROM positions
WHERE volume > 0
ORDER BY symbol;

-- 账户 nav 来源
SELECT nav, available, market_value, nav_source, updated_at
FROM account
WHERE id = 1;

-- 汇总：多少只持仓有昨收、多少只 missing
SELECT
  COUNT(*) AS total,
  SUM(CASE WHEN prev_close IS NOT NULL AND prev_close > 0 THEN 1 ELSE 0 END) AS has_prev_close,
  SUM(CASE WHEN prev_close_source = 'missing' THEN 1 ELSE 0 END) AS missing_source
FROM positions
WHERE volume > 0;
```

正常（09:15 后、无停牌）：

```text
total  has_prev_close  missing_source
-----  --------------  --------------
3      3               0
```

### A.3 meta

```sql
SELECT key, value FROM meta
WHERE key IN (
  'heartbeat',
  'last_snapshot',
  'snapshot_ok_at',
  'strategy_status',
  'prev_close_snapshot',
  'equity_close',
  'write_degraded'
)
ORDER BY key;
```

### A.4 权益与 15:05 定格

```sql
-- 最近 3 天权益
SELECT date, nav, available, market_value, updated_at
FROM equity
ORDER BY date DESC
LIMIT 3;

-- 收盘定格标记
SELECT value FROM meta WHERE key = 'equity_close';
```

15:05 后正确状态：

- `equity` 当日行的 `updated_at` 停在 15:05 左右；
- `equity_close.date` 等于当日，`equity_close.nav` 与 `equity.nav` 一致；
- 15:12 再查，`updated_at` / `nav` 不变。

### A.5 出入金与核对

```sql
-- 流水
SELECT trade_date, direction, amount, note, source, source_ref, deleted_at
FROM cash_flows
ORDER BY trade_date, id;

-- 核对标记
SELECT key, value FROM meta
WHERE key LIKE 'cash_flow_check:%'
ORDER BY key DESC
LIMIT 10;

-- 某日未删除流水笔数
SELECT COUNT(*) AS rows
FROM cash_flows
WHERE trade_date = '2026-12-18'
  AND (deleted_at IS NULL OR deleted_at = '');
```

### A.6 事件

```sql
-- 最近事件
SELECT ts, level, pool, symbol, message
FROM events
ORDER BY id DESC
LIMIT 20;

-- 最近的 WARN / ERROR
SELECT ts, level, message
FROM events
WHERE level IN ('WARN', 'ERROR')
ORDER BY id DESC
LIMIT 20;
```

---

## 附录 B：故障速查表

| 现象 | 优先检查 | 处理 |
| --- | --- | --- |
| 策略启动报 `no such column` | `$DB` 是否真实库；`state_store.py` 哈希 | 重新确认 0.3，重新复制 2.2 |
| 策略启动报 `TypeError: Descriptors cannot be created directly` | 终端解释器的 gm/protobuf 版本；是否带 `vendor/` | 按 0.5 诊断，再选降 protobuf / 换解释器 / 纯 Python 兜底 |
| 策略在 `.emgm3` 下运行、Web 看不到持仓 | `TRADER_STATE_DB` 是否指向 `D:\juejintdx\trader_state.db` | 按 0.5 设置用户级变量并重启终端 |
| 心跳一直不动 | 策略是否运行；`UI_EXPORT`；定时器是否支持 | 停掉多余实例；恢复 `UI_EXPORT`；看 `events` |
| `readyz` 返回 `schema_not_upgraded` | `cash_flows` 是否创建；Web 指向的库 | 执行第 5 节；核对 `TRADER_STATE_DB` |
| `readyz` 返回 `db_unavailable` | 库路径、权限、文件是否存在 | 用绝对路径；确认服务账户可读 |
| `prev_close` 全为 `missing` | 是否已过 09:15；行情权限；停牌 | 等盘前任务；查 `events`；停牌股保留“—” |
| 今日盈亏显示“待核对” | 当天 `cash_flow_check` 标记 | 执行 6.5 的 `check`；删除/新增流水后重跑 |
| 今日盈亏显示“—”但 `prev_close` 有值 | 上一条 `equity` 是否已核对；基准日 | 补历史日期标记；查 `/api/equity` 的 `check_status` |
| 15:05 后 `equity` 仍变化 | 跑的是不是新 `main.py`；`UI_EXPORT` | 看 `strategy_status.version`；恢复新代码，不要用 0 止血 |
| 端口 8770 被占用 | 旧 Web / 其它进程 | `Get-NetTCPConnection` 查 PID，停旧进程或改 `WEB_PORT` |
| NSSM 服务起不来 | `logs\readside.err.log`；venv/路径/权限 | 先手动 7.2 跑通，再修服务配置 |
| 任务计划 `LastTaskResult` 非 0 | `start_web.bat` 能否手工运行 | 修路径/编码/权限；网络盘改本地盘 |
| `database is locked` | 是否有多个写进程；网络盘/杀毒 | 保证策略单实例；库放本地盘；等锁释放 |
| 中文乱码 | CSV 编码；批处理编码 | CSV 用 UTF-8 BOM；路径尽量纯英文 |
| 页面 404 | `web/static` 是否存在 | 从仓库根运行 `run_web.py`；不要改静态目录 |

---

## 附录 C：本次部署的最小命令顺序（速查）

```powershell
# 0. 一条命令：解压后在包根目录执行（代码 + 库 + venv + 启动脚本）
powershell -NoProfile -ExecutionPolicy Bypass -File .\deploy\windows\install.ps1

# 1. 变量（后续手工验证用）
$TARGET = "D:\juejintdx"
$SRC_DIR = "C:\Users\guotx\Documents\DuMate\掘金量化\multi_pool_trader"   # 只读
$DB = Join-Path $TARGET "trader_state.db"
$env:TRADER_STATE_DB = $DB

# 2. 校验新库与源库
python -c "import os,sqlite3; c=sqlite3.connect(os.environ['TRADER_STATE_DB']); print(c.execute('PRAGMA integrity_check').fetchone()[0]); c.close()"
Get-Item $DB, (Join-Path $SRC_DIR "trader_state.db") | Select-Object FullName, LastWriteTime

# 3. 启动 Web（或直接双击 start_web.bat）
& "$TARGET\.venv-web\Scripts\python.exe" "$TARGET\scripts\run_web.py"

# 4. 另开窗口验证
Invoke-RestMethod http://127.0.0.1:8770/api/healthz | ConvertTo-Json -Compress
Invoke-RestMethod http://127.0.0.1:8770/api/readyz  | ConvertTo-Json -Compress

# 5. 在掘金终端打开并启动：D:\juejintdx\main.py

# 6. migration 与出入金（库统一指向 D 盘）
python "$TARGET\scripts\migrate_cash_flows.py" --db $DB
python "$TARGET\scripts\cash_flow_cli.py" import --csv .\flows-20261218.csv --db $DB --dry-run
python "$TARGET\scripts\cash_flow_cli.py" check --trade-date 2026-12-18 --db $DB
```

> 回滚到旧目录（C 盘）见 10.6；C 盘旧目录只读，任何情况下都不写入、不删除、不重命名。

---

**文档版本**：v0.1  
**对应代码**：`main.py` / `state_store.py` 的 `v0.1-ui-patch`，只读 Web `127.0.0.1:8770`  
**最后更新**：2026-12-18
