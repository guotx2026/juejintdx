<#
.SYNOPSIS
    juejintdx v0.1 Windows 一键部署：把代码装到 D:\juejintdx，迁移状态库，生成启动脚本。

.DESCRIPTION
    安全边界（硬性）：
      * C:\Users\guotx\Documents\DuMate\掘金量化\multi_pool_trader 是只读源：
        本脚本只读取其中 trader_state.db / -wal / -shm，绝不写入、删除、重命名。
      * 所有写操作都落在 -TargetDir（默认 D:\juejintdx），每次写前校验路径。
      * 默认不覆盖 D 盘已有 trader_state.db；确需覆盖时显式加 -Force（覆盖前自动备份）。

    典型用法：
      # 1) 解压发布包后，在包根目录执行（复制包内源码到 D:\juejintdx）
      powershell -NoProfile -ExecutionPolicy Bypass -File .\deploy\windows\install.ps1

      # 2) 从 zip 安装
      powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -SourceZip D:\download\juejintdx-v0.1-win.zip

      # 3) 直接从 git 拉取 / 更新
      powershell -NoProfile -ExecutionPolicy Bypass -File .\deploy\windows\install.ps1 -FromGit

      # 4) 已手工迁移过库，只要代码和 Web
      powershell -NoProfile -ExecutionPolicy Bypass -File .\deploy\windows\install.ps1 -SkipDbCopy

.PARAMETER SourceZip
    发布包 zip 路径；解压到目标目录下的临时目录后复制源码，全部落在 D 盘。

.PARAMETER FromGit
    用 git 安装 / 更新 D:\juejintdx（git clone 或 pull --rebase origin master）。

.PARAMETER SkipDbCopy
    跳过数据库迁移（D 盘已有库、或稍后手工放库时使用）。

.PARAMETER Force
    覆盖 D 盘已有 trader_state.db（覆盖前自动备份 .bak.<时间戳>），同时跳过交互确认。

.PARAMETER Port
    Web 端口，默认 8770，写入 start_web.bat 的 WEB_PORT。

.PARAMETER NoBrowser
    生成的 start_web.bat 默认不自动打开浏览器（写入 START_OPEN_BROWSER=0）。
    服务器 / 计划任务 / 远程桌面场景使用；需要时仍可在运行时用 START_OPEN_BROWSER=1 覆盖。

.PARAMETER TargetDir
    安装目录，默认 D:\juejintdx。

.PARAMETER SourceDir
    C 盘旧策略目录（只读），默认 C:\Users\guotx\Documents\DuMate\掘金量化\multi_pool_trader。

.PARAMETER SkipWebDeps
    跳过 pip 安装 Web 依赖（离线机器），之后可手工补装。

.PARAMETER RegisterTask
    注册计划任务 JuejinReadside（登录时启动 start_web.bat）。

.PARAMETER CreateShortcut
    在「启动」文件夹创建 start_web.bat 快捷方式（登录自启）。

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File D:\juejintdx\deploy\windows\install.ps1

.NOTES
    兼容 Windows PowerShell 5.1。除 -RegisterTask 外不需要管理员权限。
    每一步幂等，可反复执行；失败即停并打印原因。
#>
[CmdletBinding()]
param(
    [string]$SourceZip = "",
    [switch]$FromGit,
    [switch]$SkipDbCopy,
    [switch]$Force,
    [ValidateRange(1, 65535)]
    [int]$Port = 8770,
    [switch]$NoBrowser,
    [string]$TargetDir = "D:\juejintdx",
    [string]$SourceDir = "C:\Users\guotx\Documents\DuMate\掘金量化\multi_pool_trader",
    [string]$GitRemote = "https://github.com/guotx2026/juejintdx.git",
    [string]$GitBranch = "master",
    [switch]$SkipWebDeps,
    [switch]$RegisterTask,
    [switch]$CreateShortcut
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"

$script:LogFile = $null
$script:Checks = New-Object System.Collections.ArrayList
$script:SourceCodeSnapshot = ""

# ==================== 基础工具 ====================

function Get-NormalizedPath {
    param([Parameter(Mandatory = $true)][string]$Path)
    $full = [System.IO.Path]::GetFullPath($Path)
    if ($full.Length -gt 3) {
        $full = $full.TrimEnd('\', '/')
    }
    return $full
}

function Test-PathInside {
    param([string]$Child, [string]$Parent)
    if (-not $Parent) { return $false }
    $c = (Get-NormalizedPath $Child).TrimEnd('\')
    $p = (Get-NormalizedPath $Parent).TrimEnd('\')
    if (-not $p) { return $false }
    if ($c -ieq $p) { return $true }
    return $c.StartsWith($p + '\', [System.StringComparison]::OrdinalIgnoreCase)
}

function Assert-WriteAllowed {
    param([Parameter(Mandatory = $true)][string]$Path)
    if (Test-PathInside -Child $Path -Parent $SourceDir) {
        throw "拒绝写入 C 盘源目录（只读）：$Path"
    }
}

function Write-Log {
    param([string]$Message, [string]$Level = "INFO")
    $line = "[{0}] [{1}] {2}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $Level, $Message
    switch ($Level) {
        "ERROR" { Write-Host $line -ForegroundColor Red }
        "WARN"  { Write-Host $line -ForegroundColor Yellow }
        "OK"    { Write-Host $line -ForegroundColor Green }
        default { Write-Host $line }
    }
    if ($script:LogFile) {
        try { Add-Content -LiteralPath $script:LogFile -Value $line -Encoding UTF8 } catch { }
    }
}

function Invoke-Step {
    param([string]$Title)
    Write-Host ""
    Write-Log ("==== " + $Title + " ====")
}

function Add-Check {
    param([string]$Name, [bool]$Passed, [string]$Detail = "")
    $null = $script:Checks.Add([pscustomobject]@{ Name = $Name; Passed = $Passed; Detail = $Detail })
}

function New-SafeDirectory {
    param([string]$Path)
    Assert-WriteAllowed $Path
    if (-not (Test-Path -LiteralPath $Path)) {
        $null = New-Item -ItemType Directory -Path $Path -Force
        Write-Log "创建目录: $Path"
    }
}

function Copy-Tree {
    param([string]$Source, [string]$Destination)
    Assert-WriteAllowed $Destination
    if (-not (Test-Path -LiteralPath $Destination)) {
        $null = New-Item -ItemType Directory -Path $Destination -Force
    }
    Get-ChildItem -LiteralPath $Source -Force | ForEach-Object {
        $target = Join-Path $Destination $_.Name
        if ($_.PSIsContainer) {
            Copy-Tree -Source $_.FullName -Destination $target
        } else {
            Copy-Item -LiteralPath $_.FullName -Destination $target -Force
        }
    }
}

function Write-IfChanged {
    param([string]$Path, [string]$Content, [switch]$Bom)
    Assert-WriteAllowed $Path
    $text = (($Content -replace "`r`n", "`n") -replace "`n", "`r`n")
    if (Test-Path -LiteralPath $Path) {
        $existing = (([System.IO.File]::ReadAllText($Path)) -replace "`r`n", "`n") -replace "`n", "`r`n"
        if ($existing -eq $text) {
            Write-Log "已存在且内容一致，跳过写入: $Path"
            return
        }
    }
    $withBom = [bool]$Bom.IsPresent
    $encoding = New-Object -TypeName System.Text.UTF8Encoding -ArgumentList @($withBom)
    [System.IO.File]::WriteAllText($Path, $text, $encoding)
    Write-Log "已生成: $Path" "OK"
}

function Confirm-Action {
    param([string]$Message)
    if ($Force) { return $true }
    try {
        $answer = Read-Host -Prompt ($Message + " [Y/n]")
    } catch {
        Write-Log "当前会话非交互，按默认继续（Y）。" "WARN"
        return $true
    }
    if (-not $answer) { return $true }
    return ($answer -notmatch '^(n|N|no|No|NO|否)$')
}

function Get-PythonExe {
    $venvPy = Join-Path $TargetDir ".venv-web\Scripts\python.exe"
    if (Test-Path -LiteralPath $venvPy) { return $venvPy }
    # py 启动器优先：避免命中 Windows 应用商店的 python.exe 占位程序
    $launcher = Get-Command py -ErrorAction SilentlyContinue
    if ($launcher -and $launcher.Source) { return $launcher.Source }
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd -and $cmd.Source) { return $cmd.Source }
    return $null
}

function Get-SourceCodeSnapshot {
    if (-not $SourceDir) { return "" }
    $parts = @()
    foreach ($name in @("main.py", "state_store.py", "signals.py", "tdx_blocks.py", "pb_compat.py",
                        "security_names.py", "pool_ops.py")) {
        $p = Join-Path $SourceDir $name
        if (Test-Path -LiteralPath $p) {
            $item = Get-Item -LiteralPath $p
            $parts += ("{0}|{1}|{2}" -f $name, $item.Length, $item.LastWriteTimeUtc.Ticks)
        } else {
            $parts += ("{0}|missing" -f $name)
        }
    }
    return ($parts -join ";")
}

# ==================== 各步骤 ====================

function Resolve-PackageRoot {
    if ($SourceZip) {
        if (-not (Test-Path -LiteralPath $SourceZip)) {
            throw "找不到 -SourceZip 指定的文件: $SourceZip"
        }
        $tmp = Join-Path $TargetDir ".install-tmp"
        if (Test-Path -LiteralPath $tmp) {
            Remove-Item -LiteralPath $tmp -Recurse -Force
        }
        New-SafeDirectory $tmp
        Write-Log "解压发布包: $SourceZip -> $tmp"
        Expand-Archive -LiteralPath $SourceZip -DestinationPath $tmp -Force
        if (Test-Path -LiteralPath (Join-Path $tmp "main.py")) { return $tmp }
        $dirs = @(Get-ChildItem -LiteralPath $tmp -Directory)
        if ($dirs.Count -eq 1 -and (Test-Path -LiteralPath (Join-Path $dirs[0].FullName "main.py"))) {
            return $dirs[0].FullName
        }
        throw "发布包里没有找到 main.py（zip 结构不对）: $SourceZip"
    }
    if ($FromGit) { return $TargetDir }
    if (-not $PSScriptRoot) {
        throw "无法定位脚本目录；请改用 -SourceZip 或 -FromGit。"
    }
    $pkg = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
    if (-not (Test-Path -LiteralPath (Join-Path $pkg "main.py"))) {
        throw "脚本上级目录没有 main.py（$pkg）。请从发布包根目录执行，或用 -SourceZip / -FromGit。"
    }
    return $pkg
}

function Install-FromGit {
    $git = Get-Command git -ErrorAction SilentlyContinue
    if (-not $git -or -not $git.Source) {
        throw "未找到 git.exe。请安装 Git for Windows，或去掉 -FromGit 改用包内源码安装。"
    }
    if (Test-Path -LiteralPath (Join-Path $TargetDir ".git")) {
        Write-Log "更新已有 git 工作副本: git pull --rebase origin $GitBranch"
        & $git.Source -C $TargetDir fetch origin
        if ($LASTEXITCODE -ne 0) {
            throw "git fetch 失败（网络或凭据）。修好 git 后重跑；本脚本不做强拉/强推。"
        }
        & $git.Source -C $TargetDir pull --rebase origin $GitBranch
        if ($LASTEXITCODE -ne 0) {
            throw "git pull --rebase 失败：工作区可能有本地改动。先 git status 处理，再重跑。"
        }
    } else {
        $entries = @(Get-ChildItem -LiteralPath $TargetDir -Force -ErrorAction SilentlyContinue |
                     Where-Object { $_.Name -ne "logs" -and $_.Name -ne ".venv-web" })
        if ($entries.Count -gt 0) {
            throw "目标目录存在非部署文件且不是 git 工作副本，无法 clone: $TargetDir。请先清空该目录或换 -TargetDir。"
        }
        $tmpClone = $TargetDir + ".clone-tmp"
        Assert-WriteAllowed $tmpClone
        if (Test-Path -LiteralPath $tmpClone) { Remove-Item -LiteralPath $tmpClone -Recurse -Force }
        Write-Log "git clone $GitRemote ($GitBranch) -> $tmpClone"
        & $git.Source clone --branch $GitBranch $GitRemote $tmpClone
        if ($LASTEXITCODE -ne 0) {
            throw "git clone 失败: $GitRemote。检查网络/凭据，或改用发布包安装。"
        }
        Copy-Tree -Source $tmpClone -Destination $TargetDir
        Remove-Item -LiteralPath $tmpClone -Recurse -Force
        Write-Log "已合并 git 工作副本到 $TargetDir" "OK"
    }
}

function Install-SourceCode {
    param([string]$PackageRoot)
    $pkg = Get-NormalizedPath $PackageRoot
    $dst = Get-NormalizedPath $TargetDir
    if ($pkg -ieq $dst) {
        Write-Log "已经在目标目录内，跳过复制: $dst"
        return
    }
    $items = @(
        "main.py", "state_store.py", "signals.py", "tdx_blocks.py", "pb_compat.py",
        "security_names.py", "pool_ops.py", "auto_picks.py",
        "console.py", "trade_stats.py", "requirements-web.txt", "README.md",
        "start_strategy.bat",
        "scripts", "readside", "web", "vendor", "docs", "deploy", "tests"
    )
    $copied = 0
    foreach ($item in $items) {
        $srcPath = Join-Path $pkg $item
        if (-not (Test-Path -LiteralPath $srcPath)) { continue }
        $dstPath = Join-Path $dst $item
        Assert-WriteAllowed $dstPath
        if ((Get-Item -LiteralPath $srcPath).PSIsContainer) {
            New-SafeDirectory $dstPath
            Copy-Tree -Source $srcPath -Destination $dstPath
        } else {
            Copy-Item -LiteralPath $srcPath -Destination $dstPath -Force
        }
        $copied++
    }
    Write-Log ("已复制 {0} 项到 {1}" -f $copied, $dst) "OK"
}

function Test-DbIntegrity {
    param([string]$DbPath)
    $py = Get-PythonExe
    if (-not $py) {
        throw "找不到 Python（python / py）。无法执行 PRAGMA integrity_check；请先安装 Python 3.9+ 并加入 PATH。"
    }
    $code = @'
import sqlite3, sys
path = sys.argv[1]
conn = sqlite3.connect(path)
row = None
counts = []
try:
    row = conn.execute('PRAGMA integrity_check').fetchone()
    for table in ('equity', 'positions', 'trades'):
        try:
            n = conn.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0]
            counts.append('%s=%s' % (table, n))
        except sqlite3.Error:
            counts.append('%s=-1' % table)
finally:
    conn.close()
ok = bool(row) and row[0] == 'ok'
print('integrity_check: ' + ('ok' if ok else str(row[0] if row else 'unknown')))
print('rows: ' + ', '.join(counts))
sys.exit(0 if ok else 1)
'@
    & $py -c $code $DbPath
    if ($LASTEXITCODE -ne 0) {
        throw "PRAGMA integrity_check 未通过：$DbPath。保留 -wal/-shm 现场，停掉策略后重新复制。"
    }
}

function Copy-StateDatabase {
    Invoke-Step "3/8 迁移状态库（C 盘只读，不写不删）"
    if ($SkipDbCopy) {
        Write-Log "按 -SkipDbCopy 跳过数据库迁移。" "WARN"
        Add-Check "数据库迁移" $false "已跳过（-SkipDbCopy）"
        return
    }
    if (-not $SourceDir) {
        throw "未指定 -SourceDir，无法复制数据库；已手工放库请加 -SkipDbCopy。"
    }
    if (-not (Test-Path -LiteralPath $SourceDir)) {
        throw "源目录不存在: $SourceDir。确认路径，或加 -SkipDbCopy 跳过库迁移。"
    }

    $srcDb = Join-Path $SourceDir "trader_state.db"
    $dstDb = Join-Path $TargetDir "trader_state.db"

    if (-not (Test-Path -LiteralPath $srcDb)) {
        Write-Log "源目录没有 trader_state.db，跳过复制: $srcDb" "WARN"
        if (Test-Path -LiteralPath $dstDb) {
            Write-Log "校验 D 盘现有库: $dstDb"
            Test-DbIntegrity -DbPath $dstDb
            Add-Check "数据库" $true "D 盘已有库，校验通过"
            return
        }
        throw "源库和 D 盘目标库都不存在，无法继续；请确认源库位置或用 -SkipDbCopy。"
    }

    try {
        $running = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
                     Where-Object { $_.CommandLine -like "*main.py*" })
        if ($running.Count -gt 0) {
            Write-Log "检测到 $($running.Count) 个 main.py 相关进程：迁移期间旧策略仍在写库会导致快照不一致，建议先在终端停策略。" "WARN"
        }
    } catch { }

    if (Test-Path -LiteralPath $dstDb) {
        if (-not $Force) {
            Write-Log "D 盘已有状态库，默认不覆盖: $dstDb（需要覆盖请加 -Force，脚本会先备份）" "WARN"
            Test-DbIntegrity -DbPath $dstDb
            Add-Check "数据库迁移" $true "保留 D 盘已有库"
            return
        }
        $stamp = Get-Date -Format "yyyyMMdd-HHmmss"
        $bak = "$dstDb.bak.$stamp"
        Assert-WriteAllowed $bak
        Write-Log "覆盖前备份 D 盘现有库 -> $bak"
        Copy-Item -LiteralPath $dstDb -Destination $bak -Force
        foreach ($suffix in @("-wal", "-shm")) {
            if (Test-Path -LiteralPath ($dstDb + $suffix)) {
                Copy-Item -LiteralPath ($dstDb + $suffix) -Destination ($bak + $suffix) -Force
            }
        }
        foreach ($suffix in @("-wal", "-shm")) {
            if (Test-Path -LiteralPath ($dstDb + $suffix)) {
                Remove-Item -LiteralPath ($dstDb + $suffix) -Force
            }
        }
    }

    Write-Log "即将从（只读）源复制状态库："
    Write-Log "  源  : $srcDb"
    Write-Log "  目标: $dstDb"
    if (-not (Confirm-Action "确认复制到 D 盘？")) {
        Write-Log "已取消数据库复制（其余步骤继续）。" "WARN"
        Add-Check "数据库迁移" $false "用户取消"
        return
    }

    Copy-Item -LiteralPath $srcDb -Destination $dstDb -Force
    Write-Log "已复制 trader_state.db"
    foreach ($suffix in @("-wal", "-shm")) {
        $s = $srcDb + $suffix
        if (Test-Path -LiteralPath $s) {
            Copy-Item -LiteralPath $s -Destination ($dstDb + $suffix) -Force
            Write-Log "已复制 trader_state.db$suffix"
        } else {
            Write-Log "源目录没有 trader_state.db$suffix，跳过" "WARN"
        }
    }

    Write-Log "复制完成，执行 PRAGMA integrity_check ..."
    Test-DbIntegrity -DbPath $dstDb
    Add-Check "数据库迁移" $true "已复制并校验"
    Add-Check "库完整性 integrity_check" $true $dstDb
}

function Install-WebEnvironment {
    Invoke-Step "4/8 建 venv 并安装 Web 依赖"
    $venvDir = Join-Path $TargetDir ".venv-web"
    $venvPy = Join-Path $venvDir "Scripts\python.exe"
    $req = Join-Path $TargetDir "requirements-web.txt"

    if ($SkipWebDeps) {
        Write-Log "按 -SkipWebDeps 跳过依赖安装；之后手动补装：" "WARN"
        Write-Log "  py -3 -m venv `"$venvDir`""
        Write-Log "  `"$venvPy`" -m pip install -r `"$req`""
        Add-Check "Web venv/依赖" $false "已跳过（-SkipWebDeps）"
        return
    }

    $basePy = Get-PythonExe
    if (-not $basePy) {
        throw "找不到 Python（python / py）。请安装 Python 3.9+ 并勾选 Add Python to PATH，或手工建 .venv-web 后重跑。"
    }

    if (-not (Test-Path -LiteralPath $venvPy)) {
        Write-Log "创建 venv: $venvDir"
        & $basePy -m venv $venvDir
        if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $venvPy)) {
            throw "创建 venv 失败: $venvDir。检查 Python 安装与磁盘权限，或手工创建后重跑。"
        }
        Write-Log "venv 创建完成" "OK"
    } else {
        Write-Log "venv 已存在，跳过创建: $venvDir"
    }

    if (-not (Test-Path -LiteralPath $req)) {
        throw "缺依赖清单: $req"
    }
    Write-Log "安装 Web 依赖: $req"
    & $venvPy -m pip install --disable-pip-version-check -r $req
    if ($LASTEXITCODE -ne 0) {
        throw ("安装 Web 依赖失败（可能离线或镜像不可用）。可重跑并加 -SkipWebDeps 先完成其余步骤，" +
               "再在有网时手工执行：`"$venvPy`" -m pip install -r `"$req`"")
    }
    & $venvPy -c "import fastapi, uvicorn; print('fastapi', fastapi.__version__, '/ uvicorn', uvicorn.__version__)"
    if ($LASTEXITCODE -ne 0) {
        throw "依赖导入失败：fastapi / uvicorn 没有装进 venv。"
    }
    Add-Check "Web venv/依赖" $true "fastapi + uvicorn 可用"
}

function Write-LaunchScripts {
    Invoke-Step "5/8 生成 start_web.bat 与策略启动说明"
    $batPath = Join-Path $TargetDir "start_web.bat"
    $openDefault = "1"
    if ($NoBrowser) { $openDefault = "0" }
    elseif ($RegisterTask -or $CreateShortcut) {
        Write-Log "已启用登录自启；若不想每次登录都弹浏览器，重跑时加 -NoBrowser。" "WARN"
    }
    # 单引号 here-string：bat 里的 $p / %WEB_PORT% 必须原样保留，用 @@TOKEN@@ 占位再替换
    $bat = @'
@echo off
chcp 65001 >nul
setlocal
cd /d "@@TARGET_DIR@@"
set "TRADER_STATE_DB=@@TARGET_DIR@@\trader_state.db"
set "WEB_PORT=@@PORT@@"
set "PYTHONIOENCODING=utf-8"
rem 自动打开浏览器开关：1=开（默认），0=关；计划任务 / 服务器场景设 0
if not defined START_OPEN_BROWSER set "START_OPEN_BROWSER=@@OPEN_DEFAULT@@"
set "WEB_URL=http://127.0.0.1:%WEB_PORT%/"

rem 后台分支：由下面的 start /b 带着 --open-browser 重新进入本脚本，只等端口并开页面
if /i "%~1"=="--open-browser" goto :open_browser

title juejintdx readside web
if not exist "%TRADER_STATE_DB%" (
    echo [ERROR] state db not found: %TRADER_STATE_DB%
    echo Put trader_state.db into @@TARGET_DIR@@, or rerun deploy\windows\install.ps1
    pause
    exit /b 1
)
if not exist ".venv-web\Scripts\python.exe" (
    echo [ERROR] venv not found: @@TARGET_DIR@@\.venv-web
    echo Run: py -3 -m venv .venv-web
    echo Then: .venv-web\Scripts\python.exe -m pip install -r requirements-web.txt
    pause
    exit /b 1
)
echo [juejintdx] DB   = %TRADER_STATE_DB%
echo [juejintdx] URL  = %WEB_URL%
echo [juejintdx] Stop with Ctrl+C
rem 必须开在阻塞的 run_web.py 之前：start /b 起临时子进程等端口，主窗口继续启动服务
if not "%START_OPEN_BROWSER%"=="1" goto :browser_disabled
echo [juejintdx] Browser = auto open when port %WEB_PORT% is ready
start "" /b "%~f0" --open-browser
goto :browser_ready
:browser_disabled
echo [juejintdx] Browser = disabled, START_OPEN_BROWSER=%START_OPEN_BROWSER%
:browser_ready
".venv-web\Scripts\python.exe" "scripts\run_web.py"
set "RC=%ERRORLEVEL%"
echo [juejintdx] run_web.py exited: %RC%
if not "%RC%"=="0" pause
exit /b %RC%

:open_browser
rem 轮询本机端口，最多 30 秒（每 500ms 试一次）；就绪才开浏览器，没起来只提示不死等
powershell -NoProfile -ExecutionPolicy Bypass -Command "$p=%WEB_PORT%; $t=(Get-Date).AddSeconds(30); while((Get-Date) -lt $t){ try { $c=New-Object System.Net.Sockets.TcpClient; $c.Connect('127.0.0.1',$p); if($c.Connected){ $c.Close(); exit 0 } } catch { } ; Start-Sleep -Milliseconds 500 }; exit 1" 2>nul
if errorlevel 1 (
    echo [juejintdx] 30 秒内端口 %WEB_PORT% 未就绪（或 PowerShell 不可用），未自动打开浏览器
    echo [juejintdx] 服务起来后请手动打开 %WEB_URL%
) else (
    start "" "%WEB_URL%"
    echo [juejintdx] 已自动打开 %WEB_URL%
)
exit /b 0
'@
    $bat = $bat.Replace("@@TARGET_DIR@@", $TargetDir).Replace("@@PORT@@", "$Port").Replace("@@OPEN_DEFAULT@@", $openDefault)
    Write-IfChanged -Path $batPath -Content $bat

    $readmePath = Join-Path $TargetDir "启动策略.txt"
    $readme = @"
juejintdx v0.1 策略启动说明（Windows）
==================================================

部署目录（唯一运行目录）：$TargetDir
C 盘旧目录（只读，不迁移、不删除）：
  $SourceDir

一、启动只读 Web（看持仓 / 盈亏 / 资金曲线）
  1. 双击 $TargetDir\start_web.bat
  2. 端口就绪后脚本会自动打开 http://127.0.0.1:$Port/ ；没打开就手动访问
  3. 不想自动开浏览器：双击前先执行 set START_OPEN_BROWSER=0，
     或把 start_web.bat 里那行默认值改成 0（计划任务 / 服务器场景）
  4. 关掉窗口或 Ctrl+C 即停止；它只读数据库，不影响策略

二、在掘金终端启动策略
  1. 打开掘金量化终端 -> 策略 -> 打开已有策略
  2. 选择 $TargetDir\main.py（务必是这个路径，不要打开 C 盘旧目录里的 main.py）
  3. 终端策略 Python 用 3.10+；不要往这个 Python 里装 fastapi / uvicorn
  4. 启动策略（实盘 / 仿真按终端设置）

三、确认策略确实写的是新库（关键）
  1. 策略启动 20 秒后，$TargetDir\trader_state.db 的「修改时间」应持续刷新
  2. C 盘旧目录的 trader_state.db 修改时间应停住（旧目录只读，不再启动旧策略）
  3. Web 页面状态区心跳应是最近 1 分钟内；也可用 sqlite3 命令行核对：
     sqlite3 "$TargetDir\trader_state.db" "select key, value, updated_at from meta where key='heartbeat';"
  4. 若心跳不动：多半是终端仍在跑 C 盘旧策略，停掉后改开 $TargetDir\main.py

四、数据库位置规则
  * 策略 / 控制台 / 脚本统一读环境变量 TRADER_STATE_DB
  * start_web.bat 已设置 TRADER_STATE_DB=$TargetDir\trader_state.db
  * 未设置时缺省落到当前工作目录；从 $TargetDir 启动即读写该目录

五、不要做的事
  * 不要写入 / 删除 / 重命名 C 盘旧目录下任何文件（包括 token.local、account.local、trader_state.db）
  * 不要把 $TargetDir 的 main.py 再复制回 C 盘旧目录
  * 不要在盘中重启策略（会丢卖出冷却和订阅预热）
"@
    Write-IfChanged -Path $readmePath -Content $readme -Bom

    $batOk = Test-Path -LiteralPath $batPath
    Add-Check "start_web.bat" $batOk $batPath
    Add-Check "策略启动说明" (Test-Path -LiteralPath $readmePath) $readmePath
}

function Register-AutoStart {
    if (-not ($RegisterTask -or $CreateShortcut)) { return }
    Invoke-Step "6/8 可选：注册计划任务 / 启动快捷方式"
    $batPath = Join-Path $TargetDir "start_web.bat"

    if ($RegisterTask) {
        $taskName = "JuejinReadside"
        try {
            $action = New-ScheduledTaskAction -Execute $batPath -WorkingDirectory $TargetDir
            $trigger = New-ScheduledTaskTrigger -AtLogOn
            $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
            Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings -Description "juejintdx 只读 Web 服务" -Force | Out-Null
            Write-Log "已注册计划任务: $taskName" "OK"
            Add-Check "计划任务 $taskName" $true "登录时启动"
        } catch {
            Write-Log ("Register-ScheduledTask 失败（$($_.Exception.Message)），改用 schtasks.exe ...") "WARN"
            $schArgs = @("/Create", "/F", "/SC", "ONLOGON", "/TN", $taskName, "/TR", ('"{0}"' -f $batPath))
            $proc = Start-Process -FilePath "schtasks.exe" -ArgumentList $schArgs -Wait -PassThru -NoNewWindow
            if ($proc.ExitCode -ne 0) {
                throw "注册计划任务失败（schtasks 退出码 $($proc.ExitCode)）。请用管理员身份重跑，或手工在任务计划程序里创建；也可只用 -CreateShortcut。"
            }
            Write-Log "已用 schtasks 注册: $taskName" "OK"
            Add-Check "计划任务 $taskName" $true "schtasks ONLOGON"
        }
    }

    if ($CreateShortcut) {
        $startup = [Environment]::GetFolderPath("Startup")
        $lnkPath = Join-Path $startup "juejintdx Web.lnk"
        Assert-WriteAllowed $lnkPath
        $shell = New-Object -ComObject WScript.Shell
        $shortcut = $shell.CreateShortcut($lnkPath)
        $shortcut.TargetPath = $batPath
        $shortcut.WorkingDirectory = $TargetDir
        $shortcut.Description = "juejintdx readside web"
        $shortcut.Save()
        Write-Log "已创建启动快捷方式: $lnkPath" "OK"
        Add-Check "启动快捷方式" $true $lnkPath
    }
}

function Write-AcceptanceChecklist {
    Write-Host ""
    Write-Host "================ 验收清单 ================" -ForegroundColor Cyan
    $allOk = $true
    foreach ($c in $script:Checks) {
        $mark = "[--]"
        $color = "Yellow"
        if ($c.Passed) {
            $mark = "[OK]"
            $color = "Green"
        } else {
            $allOk = $false
        }
        $detail = ""
        if ($c.Detail) { $detail = "  (" + $c.Detail + ")" }
        Write-Host ("{0} {1}{2}" -f $mark, $c.Name, $detail) -ForegroundColor $color
    }
    Write-Host "=========================================" -ForegroundColor Cyan
    if (-not $allOk) {
        Write-Log "存在未通过项（标 [--]）：多为 -SkipDbCopy / -SkipWebDeps 主动跳过，或需要人工补做。" "WARN"
    }
}

function Write-NextSteps {
    Write-Host ""
    Write-Host "下一步（上机操作）：" -ForegroundColor Cyan
    Write-Host "  1. 双击 $TargetDir\start_web.bat，端口就绪后自动打开浏览器（要关自动打开用 START_OPEN_BROWSER=0）"
    Write-Host "  2. 掘金终端 -> 策略 -> 打开 $TargetDir\main.py -> 启动"
    Write-Host "  3. 20 秒后确认 $TargetDir\trader_state.db 修改时间在刷新，C 盘旧库已停更"
    Write-Host "  4. C 盘旧目录只读：不写入、不删除、不重命名（回滚见 docs\ops\deploy-v0.1.md 第 10 节）"
    Write-Host ""
}

# ==================== 主流程 ====================

Write-Host ""
Write-Host "juejintdx v0.1 Windows 一键部署" -ForegroundColor Cyan
Write-Host "  目标目录 : $TargetDir"
Write-Host "  源目录   : $SourceDir （只读）"
Write-Host "  Web 端口 : $Port"
Write-Host "  模式     : SourceZip=$SourceZip / FromGit=$FromGit / SkipDbCopy=$SkipDbCopy / Force=$Force"

try {
    if ($PSVersionTable.PSVersion.Major -lt 5) {
        throw "需要 Windows PowerShell 5.1 或更高版本，当前为 $($PSVersionTable.PSVersion)。"
    }

    # 0. 路径安全校验 + 目标目录 + 日志
    $TargetDir = Get-NormalizedPath $TargetDir
    if (Test-PathInside -Child $TargetDir -Parent $SourceDir) {
        throw "目标目录不能位于 C 盘源目录内（源目录只读）: $TargetDir"
    }
    if (-not (Test-PathInside -Child (Join-Path $TargetDir "x") -Parent "D:\")) {
        Write-Log "注意：目标目录不在 D 盘（$TargetDir），确认是你想要的安装位置。" "WARN"
    }

    Invoke-Step "1/8 环境检查与目标目录"
    New-SafeDirectory $TargetDir

    if ($SourceDir -and -not (Test-Path -LiteralPath $SourceDir)) {
        if ($SkipDbCopy) {
            Write-Log "源目录不存在（$SourceDir），已按 -SkipDbCopy 继续。" "WARN"
        } else {
            throw "源目录不存在: $SourceDir。确认路径，或加 -SkipDbCopy 跳过库迁移。"
        }
    }

    $script:SourceCodeSnapshot = Get-SourceCodeSnapshot

    # 1. 代码
    Invoke-Step "2/8 安装代码到 $TargetDir"
    if ($FromGit) {
        Install-FromGit
        Add-Check "代码安装（git）" $true "$GitRemote ($GitBranch)"
    } else {
        $pkgRoot = Resolve-PackageRoot
        Write-Log "代码来源: $pkgRoot"
        Install-SourceCode -PackageRoot $pkgRoot
        Add-Check "代码安装（内嵌源码）" $true $pkgRoot
        if ($SourceZip) {
            $tmpPkg = Join-Path $TargetDir ".install-tmp"
            if (Test-Path -LiteralPath $tmpPkg) {
                Remove-Item -LiteralPath $tmpPkg -Recurse -Force
                Write-Log "已清理解压临时目录: $tmpPkg"
            }
        }
    }

    $required = @(
        "main.py",
        "state_store.py",
        "security_names.py",
        "pool_ops.py",
        "auto_picks.py",
        "scripts\run_web.py",
        "readside\webapp.py",
        "readside\picks_refresh.py",
        "readside\breadth.py",
        "scripts\breadth_cli.py",
        "web\static\index.html",
        "requirements-web.txt"
    )
    $missing = @()
    foreach ($rel in $required) {
        if (-not (Test-Path -LiteralPath (Join-Path $TargetDir $rel))) { $missing += $rel }
    }
    if ($missing.Count -gt 0) {
        throw ("安装后缺少关键文件: " + ($missing -join ", ") + "。检查发布包内容。")
    }
    Add-Check "关键文件齐全" $true "main.py / run_web.py / webapp.py / index.html"

    # 代码就位后再建 logs 并开始落盘（-FromGit 首装要求目录为空）
    New-SafeDirectory (Join-Path $TargetDir "logs")
    $script:LogFile = Join-Path $TargetDir ("logs\install-{0}.log" -f (Get-Date -Format "yyyyMMdd-HHmmss"))
    Write-Log "日志文件: $($script:LogFile)"

    # 2. 数据库
    Copy-StateDatabase

    # 3. Web 环境
    Install-WebEnvironment

    # 4. 启动脚本
    Write-LaunchScripts

    # 5. 可选自启
    Register-AutoStart

    # 6. 源目录只读复核
    Invoke-Step "7/8 复核 C 盘源目录未被改动"
    $after = Get-SourceCodeSnapshot
    if ($script:SourceCodeSnapshot -and $after -ne $script:SourceCodeSnapshot) {
        throw "检测到 C 盘源目录源码文件发生变化！请立即检查是否有其它进程写入源目录。"
    }
    Write-Log "源目录源码文件指纹一致（只读约束成立）" "OK"
    Add-Check "C 盘源目录未改动" $true "源码文件指纹一致"

    $srcDb = ""
    if ($SourceDir) {
        $srcDb = Join-Path $SourceDir "trader_state.db"
    }
    if ($srcDb -and (Test-Path -LiteralPath $srcDb)) {
        $srcInfo = Get-Item -LiteralPath $srcDb
        Write-Log ("源库最后修改时间: {0}（迁移期间若旧策略仍在跑，该时间会变化，属旧策略写入，不是本脚本）" -f $srcInfo.LastWriteTime)
    }

    $dstDb = Join-Path $TargetDir "trader_state.db"
    if (Test-Path -LiteralPath $dstDb) {
        $dstInfo = Get-Item -LiteralPath $dstDb
        Add-Check "D 盘状态库" $true ("{0} / {1:N0} 字节 / 修改于 {2}" -f $dstDb, $dstInfo.Length, $dstInfo.LastWriteTime)
    }

    Write-AcceptanceChecklist
    Write-NextSteps

    Write-Log "部署完成。" "OK"
    exit 0
} catch {
    Write-Log ("失败: " + $_.Exception.Message) "ERROR"
    Write-Host ""
    Write-Host "已停止。按上面红色原因处理后重跑即可（脚本幂等，不会重复破坏已有文件）。" -ForegroundColor Red
    if ($script:Checks.Count -gt 0) {
        Write-AcceptanceChecklist
    }
    exit 1
}
