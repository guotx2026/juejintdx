<#
.SYNOPSIS
    诊断 / 修复掘金 gm SDK 的 protobuf 兼容问题，并把策略状态库固定到 D:\juejintdx。

.DESCRIPTION
    典型症状：
      TypeError: Descriptors cannot be created directly
      栈顶: gm.pb.common_pb2 -> google.protobuf.descriptor
      终端策略解释器: C:\Users\guotx\AppData\Local\Programs\Python\Python312\python.exe

    背景：
      gm SDK 里的 *_pb2.py 是旧版 protoc 生成的，在 protobuf 4.x 的 C/upb 实现下
      会拒绝创建描述符。gm 自己声明依赖 protobuf < 4.0（本机常见可用版本 3.20.3），
      但 Python 3.12 上可能没有对应的平台二进制 wheel。

    默认 -Diagnose：只读诊断，不改环境变量、不装包，只把报告写到
      D:\juejintdx\logs\diag-<时间>.txt
    显式 -Fix：按优先级尝试，并在每次写操作前打印“将做什么”和回滚方法。

    安全边界（硬性）：
      * C:\Users\guotx\Documents\DuMate\掘金量化\multi_pool_trader 只读：
        不写入、不删除、不重命名其中任何文件。
      * 脚本的写操作只落在 -TargetDir（默认 D:\juejintdx）和用户级环境变量。
      * 不执行 pip install gm。gm 的安装方式、支持的 Python 版本以你确认过的
        官方说明为准；本脚本不猜测、不代装。
      * 不自动修改任何解释器的全局 site-packages；需要装 protobuf 时，
        优先在 D:\juejintdx 下创建策略专用 venv。

.PARAMETER Fix
    进入修复模式。不加该开关时默认只诊断。

.PARAMETER Diagnose
    显式声明诊断模式（默认行为，便于脚本里写清楚）。

.PARAMETER UsePurePythonProtobuf
    仅与 -Fix 同用。写入用户级环境变量
      PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION=python
    让旧版 pb2 能创建描述符。这是临时兜底：gm 行情解析会变慢，CPU 占用会上升。

.PARAMETER TargetDir
    部署目录，默认 D:\juejintdx。所有文件写入、venv、日志、报告都在这里。

.PARAMETER SourceDir
    C 盘旧策略目录（只读），默认
      C:\Users\guotx\Documents\DuMate\掘金量化\multi_pool_trader

.PARAMETER TerminalHome
    掘金终端用户目录，默认 $env:USERPROFILE\.emgm3。
    终端会把策略复制到 <TerminalHome>\projects\<uuid>\main.py 运行。

.PARAMETER ReportedPython
    报错栈里的解释器路径，默认
      C:\Users\guotx\AppData\Local\Programs\Python\Python312\python.exe
    诊断时即使 py -0p 没列出它，也会单独检查。

.EXAMPLE
    # 一、诊断（只读，报告在 D:\juejintdx\logs\diag-*.txt）
    powershell -NoProfile -ExecutionPolicy Bypass -File D:\juejintdx\deploy\windows\fix-gm-env.ps1

.EXAMPLE
    # 二、修复（按输出提示操作；会写 D:\juejintdx 与用户级环境变量）
    powershell -NoProfile -ExecutionPolicy Bypass -File D:\juejintdx\deploy\windows\fix-gm-env.ps1 -Fix

.EXAMPLE
    # 三、修复并启用纯 Python protobuf 临时兜底
    powershell -NoProfile -ExecutionPolicy Bypass -File D:\juejintdx\deploy\windows\fix-gm-env.ps1 -Fix -UsePurePythonProtobuf

.NOTES
    兼容 Windows PowerShell 5.1。除写用户级环境变量外不需要管理员权限。
    文件编码 UTF-8 BOM；报告同样带 BOM，方便记事本直接打开。
#>
[CmdletBinding()]
param(
    [switch]$Fix,
    [switch]$Diagnose,
    [switch]$UsePurePythonProtobuf,
    [string]$TargetDir = "D:\juejintdx",
    [string]$SourceDir = "C:\Users\guotx\Documents\DuMate\掘金量化\multi_pool_trader",
    [string]$TerminalHome = "",
    [string]$ReportedPython = "C:\Users\guotx\AppData\Local\Programs\Python\Python312\python.exe"
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"

$script:Mode = "Diagnose"
$script:ScriptPath = $PSCommandPath
$script:ReportPath = ""
$script:Report = New-Object 'System.Collections.Generic.List[string]'
$script:WorkRoot = ""
$script:WheelCounter = 0
$script:ActionFailures = 0
$script:Candidates = New-Object 'System.Collections.Generic.List[object]'
$script:CandidateSeen = @{}
$script:ReportedPythonNormalized = ""

# ==================== 路径与安全边界 ====================

function Get-NormalizedPath {
    param([Parameter(Mandatory = $true)][string]$Path)
    $expanded = [Environment]::ExpandEnvironmentVariables($Path)
    $full = [System.IO.Path]::GetFullPath($expanded)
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
    if (-not (Test-PathInside -Child $Path -Parent $TargetDir)) {
        throw "拒绝写入 $Path：本脚本只允许写 $TargetDir 与用户级环境变量。"
    }
}

function New-SafeDirectory {
    param([string]$Path)
    Assert-WriteAllowed $Path
    if (-not (Test-Path -LiteralPath $Path)) {
        $null = New-Item -ItemType Directory -Path $Path -Force
        Write-Log "创建目录: $Path"
    }
}

# ==================== 日志与报告 ====================

function Write-Log {
    param([string]$Message, [string]$Level = "INFO")
    $line = "[{0}] [{1}] {2}" -f (Get-Date -Format "HH:mm:ss"), $Level, $Message
    switch ($Level) {
        "ERROR" { Write-Host $line -ForegroundColor Red }
        "WARN"  { Write-Host $line -ForegroundColor Yellow }
        "OK"    { Write-Host $line -ForegroundColor Green }
        "FAIL"  { Write-Host $line -ForegroundColor Yellow }
        default { Write-Host $line }
    }
    $script:Report.Add($line)
}

function Write-Both {
    param([string]$Text, [string]$Color = "")
    if ($Color) {
        Write-Host $Text -ForegroundColor $Color
    } else {
        Write-Host $Text
    }
    $script:Report.Add($Text)
}

function Write-Block {
    param([string]$Text, [int]$MaxLines = 40)
    if ([string]::IsNullOrWhiteSpace($Text)) {
        Write-Both "    (无输出)"
        return
    }
    $lines = @($Text -split '\r?\n')
    $n = 0
    foreach ($line in $lines) {
        if ($n -ge $MaxLines) {
            $left = $lines.Count - $MaxLines
            if ($left -gt 0) {
                Write-Both ("    ...（其余 {0} 行省略）" -f $left)
            }
            break
        }
        Write-Both ("    " + $line)
        $n++
    }
}

function Write-Section {
    param([string]$Title)
    Write-Host ""
    Write-Host ("==== " + $Title + " ====") -ForegroundColor Cyan
    $script:Report.Add("")
    $script:Report.Add("==== " + $Title + " ====")
}

function Get-KeyErrorLines {
    param([string]$Text, [int]$Max = 8)
    if ([string]::IsNullOrWhiteSpace($Text)) { return "(无输出)" }
    $lines = @($Text -split '\r?\n' | Where-Object { $_ -match '\S' })
    if ($lines.Count -eq 0) { return "(无输出)" }
    $key = @($lines | Where-Object {
        $_ -match 'ERROR:|error:|No matching distribution|Could not find|Connection|Proxy|SSLError|timed out|not find a version|拒绝|失败'
    })
    if ($key.Count -gt 0) {
        return (($key | Select-Object -Last $Max) -join "`r`n")
    }
    return (($lines | Select-Object -Last $Max) -join "`r`n")
}

function Get-FirstLine {
    param([string]$Text)
    if ([string]::IsNullOrWhiteSpace($Text)) { return "" }
    $line = @($Text -split '\r?\n' | Where-Object { $_ -match '\S' } | Select-Object -First 1)
    if ($line.Count -eq 0) { return "" }
    return $line[0].Trim()
}

function Initialize-Report {
    param([string]$Prefix)
    if (-not (Test-Path -LiteralPath $TargetDir)) {
        Write-Host ("[INFO] 目标目录不存在，为保存报告创建: " + $TargetDir) -ForegroundColor Yellow
        $null = New-Item -ItemType Directory -Path $TargetDir -Force
    }
    $logs = Join-Path $TargetDir "logs"
    Assert-WriteAllowed $logs
    if (-not (Test-Path -LiteralPath $logs)) {
        $null = New-Item -ItemType Directory -Path $logs -Force
    }
    $script:ReportPath = Join-Path $logs ($Prefix + "-" + (Get-Date -Format "yyyyMMdd-HHmmss") + ".txt")
}

function Save-Report {
    if (-not $script:ReportPath) { return }
    try {
        $enc = New-Object -TypeName System.Text.UTF8Encoding -ArgumentList @($true)
        $lines = $script:Report.ToArray()
        [System.IO.File]::WriteAllLines($script:ReportPath, $lines, $enc)
        Write-Host ""
        Write-Host ("报告已保存: " + $script:ReportPath) -ForegroundColor Cyan
    } catch {
        Write-Host ("报告保存失败: " + $_.Exception.Message) -ForegroundColor Red
    }
}

function Initialize-WorkRoot {
    $logs = Join-Path $TargetDir "logs"
    New-SafeDirectory $logs
    $script:WorkRoot = Join-Path $logs (".pipcheck-" + (Get-Date -Format "yyyyMMdd-HHmmss") + "-" + $PID)
    New-SafeDirectory $script:WorkRoot
}

function Get-PipTempEnvironment {
    $tmpDir = Join-Path $script:WorkRoot "pip-temp"
    New-SafeDirectory $tmpDir
    return @{ "TEMP" = $tmpDir; "TMP" = $tmpDir }
}

function Cleanup-WorkRoot {
    if (-not $script:WorkRoot) { return }
    if (Test-Path -LiteralPath $script:WorkRoot) {
        try {
            Remove-Item -LiteralPath $script:WorkRoot -Recurse -Force -ErrorAction Stop
            Write-Log "已清理临时下载目录: $($script:WorkRoot)"
        } catch {
            Write-Log ("临时下载目录清理失败（可手工删除）: " + $script:WorkRoot + " / " + $_.Exception.Message) "WARN"
        }
    }
}

# ==================== 原生命令封装 ====================

function Invoke-Native {
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [string[]]$Arguments = @(),
        [hashtable]$Environment = @{}
    )
    $saved = @{}
    $oldEap = $ErrorActionPreference
    # 诊断只读：禁止子进程在全局 site-packages 里写 __pycache__。
    $effectiveEnv = @{ "PYTHONDONTWRITEBYTECODE" = "1" }
    foreach ($key in $Environment.Keys) {
        $effectiveEnv[$key] = $Environment[$key]
    }
    foreach ($key in $effectiveEnv.Keys) {
        $saved[$key] = [Environment]::GetEnvironmentVariable($key, "Process")
        [Environment]::SetEnvironmentVariable($key, [string]$effectiveEnv[$key], "Process")
    }
    try {
        # 原生命令的 stderr 在 PS 5.1 下可能被当成错误记录；这里局部放宽，统一按输出收集。
        $ErrorActionPreference = "Continue"
        $global:LASTEXITCODE = 0
        $raw = & $FilePath @Arguments 2>&1
        $lines = @()
        foreach ($item in @($raw)) {
            if ($null -ne $item) {
                $lines += $item.ToString()
            }
        }
        $code = $global:LASTEXITCODE
        if ($null -eq $code) { $code = 0 }
        return [pscustomobject]@{
            ExitCode = [int]$code
            Output   = ($lines -join "`r`n")
        }
    } catch {
        return [pscustomobject]@{
            ExitCode = -1
            Output   = $_.Exception.Message
        }
    } finally {
        $ErrorActionPreference = $oldEap
        foreach ($key in $saved.Keys) {
            [Environment]::SetEnvironmentVariable($key, $saved[$key], "Process")
        }
    }
}

# ==================== 用户级环境变量 ====================

function Get-UserEnv {
    param([string]$Name)
    return [Environment]::GetEnvironmentVariable($Name, "User")
}

function Get-ProcessEnv {
    param([string]$Name)
    return [Environment]::GetEnvironmentVariable($Name, "Process")
}

function Set-UserEnvValue {
    param([string]$Name, [string]$Value)
    $old = Get-UserEnv $Name
    $oldText = "<未设置>"
    if ($null -ne $old -and $old -ne "") { $oldText = $old }
    Write-Log ("写入用户级环境变量: {0}={1}（原值: {2}）" -f $Name, $Value, $oldText)
    [Environment]::SetEnvironmentVariable($Name, $Value, "User")
    $now = Get-UserEnv $Name
    if ($now -ne $Value) {
        throw "写入用户级环境变量后校验失败: $Name"
    }
    Write-Log ("已写入用户级环境变量: {0}（重启终端后生效）" -f $Name) "OK"
}

# ==================== 解释器发现 ====================

function Add-InterpreterCandidate {
    param([string]$Path, [string]$Source)
    if ([string]::IsNullOrWhiteSpace($Path)) { return }
    $p = $Path.Trim().Trim('"')
    if ([string]::IsNullOrWhiteSpace($p)) { return }
    $p = [Environment]::ExpandEnvironmentVariables($p)
    try {
        $full = [System.IO.Path]::GetFullPath($p)
    } catch {
        $full = $p
    }
    $key = $full.ToLowerInvariant()
    if ($script:CandidateSeen.ContainsKey($key)) {
        $existing = $script:CandidateSeen[$key]
        if ($existing.Source -notlike ("*" + $Source + "*")) {
            $existing.Source = $existing.Source + "; " + $Source
        }
        return
    }
    $obj = [pscustomobject]@{
        Path   = $full
        Source = $Source
        Exists = (Test-Path -LiteralPath $full)
    }
    $script:CandidateSeen[$key] = $obj
    $script:Candidates.Add($obj)
}

function Find-Interpreters {
    $script:Candidates = New-Object 'System.Collections.Generic.List[object]'
    $script:CandidateSeen = @{}

    $pyLauncher = Get-Command py -ErrorAction SilentlyContinue
    if ($pyLauncher -and $pyLauncher.Source) {
        $r = Invoke-Native -FilePath $pyLauncher.Source -Arguments @("-0p")
        Write-Log ("py -0p 退出码: {0}" -f $r.ExitCode)
        Write-Block $r.Output 80
        foreach ($line in @($r.Output -split '\r?\n')) {
            if ($line -match '^\s*-V:(\S+)\s+\*?\s*(.+?)\s*$') {
                Add-InterpreterCandidate -Path $matches[2] -Source ("py -0p " + $matches[1])
            } elseif ($line -match '^\s*-\S+\s+\*?\s*([A-Za-z]:\\.+?\.exe)\s*$') {
                Add-InterpreterCandidate -Path $matches[1] -Source "py -0p"
            }
        }
    } else {
        Write-Log "未找到 py 启动器（py.exe）；继续用 where python / Get-Command 查找。" "WARN"
    }

    $whereExe = Get-Command where.exe -ErrorAction SilentlyContinue
    if ($whereExe -and $whereExe.Source) {
        $r = Invoke-Native -FilePath $whereExe.Source -Arguments @("python")
    } else {
        $r = Invoke-Native -FilePath "cmd.exe" -Arguments @("/c", "where", "python")
    }
    Write-Log ("where python 退出码: {0}" -f $r.ExitCode)
    Write-Block $r.Output 40
    foreach ($line in @($r.Output -split '\r?\n')) {
        if ($line -match '^\s*([A-Za-z]:\\.+?\.exe)\s*$') {
            Add-InterpreterCandidate -Path $matches[1] -Source "where python"
        }
    }

    foreach ($c in @(Get-Command python -All -ErrorAction SilentlyContinue)) {
        if ($c.Source) {
            Add-InterpreterCandidate -Path $c.Source -Source "Get-Command python -All"
        }
    }
    $cmd3 = Get-Command python3 -ErrorAction SilentlyContinue
    if ($cmd3 -and $cmd3.Source) {
        Add-InterpreterCandidate -Path $cmd3.Source -Source "当前 PATH 中的 python3"
    }
    if ($ReportedPython) {
        Add-InterpreterCandidate -Path $ReportedPython -Source "报错栈中的解释器"
    }

    if ($script:Candidates.Count -eq 0) {
        Write-Log "没有发现任何 Python 解释器。请确认已安装 Python 并加入 PATH。" "WARN"
    }
}

# ==================== 单个解释器探测 ====================

function Test-ProtobufWheel {
    param([string]$Python, [string]$Tag)
    $script:WheelCounter++
    $dir = Join-Path $script:WorkRoot ("wheel-{0}-{1}" -f $script:WheelCounter, $Tag)
    try {
        New-SafeDirectory $dir
        $pipEnv = Get-PipTempEnvironment
        $pipArgs = @(
            "-m", "pip", "download",
            "--only-binary=:all:",
            "--no-deps",
            "--no-cache-dir",
            "--disable-pip-version-check",
            "--no-input",
            "--timeout", "20",
            "--retries", "0",
            "protobuf==3.20.3",
            "-d", $dir
        )
        $r = Invoke-Native -FilePath $Python -Arguments $pipArgs -Environment $pipEnv
        $files = @(Get-ChildItem -LiteralPath $dir -Filter "*.whl" -File -ErrorAction SilentlyContinue)
        if ($r.ExitCode -eq 0 -and $files.Count -gt 0) {
            $kind = "未能识别的 wheel"
            if ($files[0].Name -match '-none-any\.whl$') {
                $kind = "通用 wheel（纯 Python，不是平台二进制）"
            } elseif ($files[0].Name -match 'win' -and $files[0].Name -match '-cp\d+') {
                $kind = "Windows 平台二进制 wheel"
            }
            return [pscustomobject]@{
                Ok     = $true
                Kind   = $kind
                Files  = @($files | ForEach-Object { $_.Name })
                Reason = ""
            }
        }
        return [pscustomobject]@{
            Ok     = $false
            Kind   = ""
            Files  = @()
            Reason = ("退出码 {0}: {1}" -f $r.ExitCode, (Get-KeyErrorLines -Text $r.Output -Max 8))
        }
    } catch {
        return [pscustomobject]@{
            Ok     = $false
            Kind   = ""
            Files  = @()
            Reason = ("检查过程失败: " + $_.Exception.Message)
        }
    } finally {
        if (Test-Path -LiteralPath $dir) {
            try {
                Remove-Item -LiteralPath $dir -Recurse -Force -ErrorAction Stop
            } catch {
                Write-Log ("清理 wheel 检查目录失败: " + $dir) "WARN"
            }
        }
    }
}

function Get-InterpreterInfo {
    param([Parameter(Mandatory = $true)]$Candidate)

    $info = [pscustomobject]@{
        Path                = $Candidate.Path
        Source              = $Candidate.Source
        Exists              = [bool]$Candidate.Exists
        Skipped             = ""
        Version             = "unknown"
        VersionMajor        = 0
        VersionMinor        = 0
        RealPath            = ""
        PipOk               = $false
        PipVersion          = ""
        ShowOutput          = ""
        GmInstalled         = $false
        GmVersion           = ""
        GmLocation          = ""
        ProtobufInstalled   = $false
        ProtobufVersion     = ""
        ProtobufLocation    = ""
        ProtobufImportOk    = $false
        ProtobufImportText  = ""
        GmImportOk          = $false
        GmImportVersion     = ""
        GmImportError       = ""
        GmPbNormalOk        = $false
        GmPbNormalError     = ""
        GmPureImportOk      = $false
        GmPureImportVersion = ""
        GmPureImportError   = ""
        GmPbPureOk          = $false
        GmPbPureError       = ""
        WheelOk             = $false
        WheelKind           = ""
        WheelFiles          = @()
        WheelReason         = ""
    }

    if (-not $info.Exists) {
        $info.Skipped = "文件不存在"
        return $info
    }
    if ($info.Path -match '\\WindowsApps\\python(3)?\.exe$') {
        $info.Skipped = "Windows 应用商店占位程序，未执行"
        return $info
    }

    $r = Invoke-Native -FilePath $info.Path -Arguments @(
        "-c", "import sys; print('%d.%d.%d' % sys.version_info[:3]); print(sys.executable)"
    )
    if ($r.ExitCode -eq 0) {
        $m = [regex]::Match($r.Output, '(?m)^(\d+)\.(\d+)\.(\d+)\s*$')
        if ($m.Success) {
            $info.Version = $m.Groups[1].Value + "." + $m.Groups[2].Value + "." + $m.Groups[3].Value
            $info.VersionMajor = [int]$m.Groups[1].Value
            $info.VersionMinor = [int]$m.Groups[2].Value
        }
        $pathMatch = [regex]::Match($r.Output, '(?m)^([A-Za-z]:\\.+\.exe)\s*$')
        if ($pathMatch.Success) {
            $info.RealPath = $pathMatch.Groups[1].Value
        }
    } else {
        $info.Version = "无法执行"
        $info.Skipped = "执行失败: " + (Get-KeyErrorLines -Text $r.Output -Max 3)
        return $info
    }

    $r = Invoke-Native -FilePath $info.Path -Arguments @("-m", "pip", "--version")
    if ($r.ExitCode -eq 0) {
        $info.PipOk = $true
        $info.PipVersion = (Get-FirstLine $r.Output)
    }

    $show = Invoke-Native -FilePath $info.Path -Arguments @("-m", "pip", "show", "gm", "protobuf")
    $info.ShowOutput = $show.Output
    foreach ($block in @($show.Output -split '(?m)^---\s*$')) {
        $nameM = [regex]::Match($block, '(?m)^Name:\s*(.+?)\s*$')
        if (-not $nameM.Success) { continue }
        $pkgName = $nameM.Groups[1].Value.Trim()
        $verM = [regex]::Match($block, '(?m)^Version:\s*(.+?)\s*$')
        $locM = [regex]::Match($block, '(?m)^Location:\s*(.+?)\s*$')
        $pkgVer = ""
        $pkgLoc = ""
        if ($verM.Success) { $pkgVer = $verM.Groups[1].Value.Trim() }
        if ($locM.Success) { $pkgLoc = $locM.Groups[1].Value.Trim() }
        if ($pkgName -ieq "gm") {
            $info.GmInstalled = $true
            $info.GmVersion = $pkgVer
            $info.GmLocation = $pkgLoc
        } elseif ($pkgName -ieq "protobuf") {
            $info.ProtobufInstalled = $true
            $info.ProtobufVersion = $pkgVer
            $info.ProtobufLocation = $pkgLoc
        }
    }

    $r = Invoke-Native -FilePath $info.Path -Arguments @(
        "-c", "import google.protobuf as p; print(p.__version__)"
    )
    if ($r.ExitCode -eq 0) {
        $info.ProtobufImportOk = $true
        $info.ProtobufImportText = Get-FirstLine $r.Output
    } else {
        $info.ProtobufImportText = "导入失败: " + (Get-KeyErrorLines -Text $r.Output -Max 3)
    }

    $r = Invoke-Native -FilePath $info.Path -Arguments @(
        "-c", "import gm; print(getattr(gm, '__version__', 'unknown'))"
    )
    if ($r.ExitCode -eq 0) {
        $info.GmImportOk = $true
        $info.GmImportVersion = Get-FirstLine $r.Output
    } else {
        $info.GmImportError = Get-KeyErrorLines -Text $r.Output -Max 6
    }

    $r = Invoke-Native -FilePath $info.Path -Arguments @(
        "-c", "import gm.pb.common_pb2; print('ok')"
    )
    if ($r.ExitCode -eq 0) {
        $info.GmPbNormalOk = $true
    } else {
        $info.GmPbNormalError = Get-KeyErrorLines -Text $r.Output -Max 6
    }

    $pureEnv = @{ "PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION" = "python" }
    $r = Invoke-Native -FilePath $info.Path -Arguments @(
        "-c", "import gm; print(getattr(gm, '__version__', 'unknown'))"
    ) -Environment $pureEnv
    if ($r.ExitCode -eq 0) {
        $info.GmPureImportOk = $true
        $info.GmPureImportVersion = Get-FirstLine $r.Output
    } else {
        $info.GmPureImportError = Get-KeyErrorLines -Text $r.Output -Max 6
    }

    $r = Invoke-Native -FilePath $info.Path -Arguments @(
        "-c", "import gm.pb.common_pb2; print('ok')"
    ) -Environment $pureEnv
    if ($r.ExitCode -eq 0) {
        $info.GmPbPureOk = $true
    } else {
        $info.GmPbPureError = Get-KeyErrorLines -Text $r.Output -Max 6
    }

    if ($info.PipOk -and $info.VersionMajor -gt 0) {
        $wheel = Test-ProtobufWheel -Python $info.Path -Tag ($info.VersionMajor.ToString() + $info.VersionMinor.ToString())
        $info.WheelOk = [bool]$wheel.Ok
        $info.WheelKind = $wheel.Kind
        $info.WheelFiles = @($wheel.Files)
        $info.WheelReason = $wheel.Reason
    } else {
        $info.WheelReason = "pip 不可用或 Python 版本未知，无法检查"
    }

    return $info
}

function Write-InterpreterInfo {
    param($Info)
    Write-Log ("来源: " + $Info.Source)
    Write-Log ("存在: {0}" -f $Info.Exists)
    if ($Info.Skipped) {
        Write-Log ("跳过: " + $Info.Skipped) "WARN"
        return
    }
    Write-Log ("Python 版本: {0}" -f $Info.Version)
    if ($Info.RealPath) { Write-Log ("sys.executable: " + $Info.RealPath) }
    Write-Log ("pip: {0}" -f $Info.PipVersion)
    Write-Log "pip show gm protobuf 输出:"
    Write-Block $Info.ShowOutput 60
    Write-Log ("gm: 已安装={0} / 版本={1} / 路径={2}" -f $Info.GmInstalled, $Info.GmVersion, $Info.GmLocation)
    Write-Log ("protobuf: 已安装={0} / 版本={1} / 路径={2}" -f $Info.ProtobufInstalled, $Info.ProtobufVersion, $Info.ProtobufLocation)
    Write-Log ("protobuf 导入: {0} / {1}" -f $Info.ProtobufImportOk, $Info.ProtobufImportText)

    Write-Log ("import gm（普通）: {0} / 版本={1}" -f $Info.GmImportOk, $Info.GmImportVersion)
    if (-not $Info.GmImportOk) { Write-Block $Info.GmImportError 8 }
    Write-Log ("import gm.pb.common_pb2（普通）: {0}" -f $Info.GmPbNormalOk)
    if (-not $Info.GmPbNormalOk) { Write-Block $Info.GmPbNormalError 8 }

    Write-Log ("import gm（PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION=python）: {0} / 版本={1}" -f $Info.GmPureImportOk, $Info.GmPureImportVersion)
    if (-not $Info.GmPureImportOk) { Write-Block $Info.GmPureImportError 8 }
    Write-Log ("import gm.pb.common_pb2（纯 Python）: {0}" -f $Info.GmPbPureOk)
    if (-not $Info.GmPbPureOk) { Write-Block $Info.GmPbPureError 8 }

    if ($Info.WheelOk) {
        Write-Log ("protobuf==3.20.3 wheel: 可下载 / {0}" -f $Info.WheelKind) "OK"
        Write-Log ("  " + (@($Info.WheelFiles) -join ", "))
    } else {
        Write-Log ("protobuf==3.20.3 wheel: 不可用 / " + $Info.WheelReason) "WARN"
    }
}

function Get-AllInterpreterInfo {
    $infos = New-Object 'System.Collections.Generic.List[object]'
    $i = 0
    foreach ($c in $script:Candidates) {
        $i++
        Write-Section ("解释器 {0}/{1}: {2}" -f $i, $script:Candidates.Count, $c.Path)
        $info = Get-InterpreterInfo -Candidate $c
        $infos.Add($info)
        Write-InterpreterInfo -Info $info
    }
    return $infos.ToArray()
}

# ==================== .emgm3 与数据库 ====================

function Test-SameFileHash {
    param([string]$PathA, [string]$PathB)
    if (-not (Test-Path -LiteralPath $PathA)) { return $null }
    if (-not (Test-Path -LiteralPath $PathB)) { return $null }
    try {
        $a = (Get-FileHash -LiteralPath $PathA -Algorithm SHA256).Hash
        $b = (Get-FileHash -LiteralPath $PathB -Algorithm SHA256).Hash
        return ($a -eq $b)
    } catch {
        return $null
    }
}

function Write-Emgm3Report {
    Write-Section "掘金终端 .emgm3 项目目录（只读）"
    $result = [pscustomobject]@{
        Exists        = $false
        Projects      = 0
        MainCount     = 0
        MatchesD      = 0
        MatchesSource = 0
        ProjectPaths  = @()
    }
    Write-Log ("终端目录: " + $TerminalHome)
    if (-not (Test-Path -LiteralPath $TerminalHome)) {
        Write-Log "终端目录不存在（可能还没复制过策略）。" "WARN"
        return $result
    }
    $result.Exists = $true

    $projects = Join-Path $TerminalHome "projects"
    if (-not (Test-Path -LiteralPath $projects)) {
        Write-Log ("projects 子目录不存在: " + $projects) "WARN"
        return $result
    }
    $dirs = @(Get-ChildItem -LiteralPath $projects -Directory -ErrorAction SilentlyContinue)
    $result.Projects = $dirs.Count
    Write-Log ("projects 子目录数: {0}" -f $dirs.Count)

    $dMain = Join-Path $TargetDir "main.py"
    $sMain = Join-Path $SourceDir "main.py"
    foreach ($d in $dirs) {
        $main = Join-Path $d.FullName "main.py"
        if (-not (Test-Path -LiteralPath $main)) {
            Write-Log ("  [无 main.py] " + $d.FullName) "WARN"
            continue
        }
        $result.MainCount = $result.MainCount + 1
        $result.ProjectPaths = @($result.ProjectPaths) + $main
        $item = Get-Item -LiteralPath $main
        $hash = ""
        try {
            $hash = (Get-FileHash -LiteralPath $main -Algorithm SHA256).Hash
        } catch {
            $hash = "计算失败: " + $_.Exception.Message
        }
        $sameD = Test-SameFileHash -PathA $main -PathB $dMain
        $sameS = Test-SameFileHash -PathA $main -PathB $sMain
        if ($sameD -eq $true) { $result.MatchesD = $result.MatchesD + 1 }
        if ($sameS -eq $true) { $result.MatchesSource = $result.MatchesSource + 1 }

        Write-Log ("  [main.py] " + $main)
        Write-Log ("    大小: {0:N0} 字节 / 修改时间: {1}" -f $item.Length, $item.LastWriteTime)
        Write-Log ("    SHA256: " + $hash)
        if ($null -eq $sameD) {
            Write-Log ("    与 D:\juejintdx\main.py 比较: 无法比较（文件不存在）")
        } else {
            Write-Log ("    与 D:\juejintdx\main.py 一致: " + $sameD)
        }
        if ($null -eq $sameS) {
            Write-Log ("    与 C 盘源目录 main.py 比较: 无法比较（文件不存在）")
        } else {
            Write-Log ("    与 C 盘源目录 main.py 一致: " + $sameS)
        }
        $vendorPb = Join-Path $d.FullName "vendor\google\protobuf\__init__.py"
        $pbCompat = Join-Path $d.FullName "pb_compat.py"
        Write-Log ("    项目内 vendor\google\protobuf: " + (Test-Path -LiteralPath $vendorPb))
        Write-Log ("    项目内 pb_compat.py: " + (Test-Path -LiteralPath $pbCompat))
    }
    if ($result.MainCount -eq 0) {
        Write-Log "projects 下没有找到 main.py：策略可能还没在终端里打开过。" "WARN"
    }
    return $result
}

function Write-DbReport {
    Write-Section "状态库与 TRADER_STATE_DB"
    $userVal = Get-UserEnv "TRADER_STATE_DB"
    $procVal = Get-ProcessEnv "TRADER_STATE_DB"
    $targetDb = Join-Path $TargetDir "trader_state.db"
    $result = [pscustomobject]@{
        UserEnv        = $userVal
        ProcessEnv     = $procVal
        TargetDbExists = (Test-Path -LiteralPath $targetDb)
        StrayDbs       = @()
    }
    if ($null -eq $userVal -or $userVal -eq "") {
        Write-Log "用户级 TRADER_STATE_DB: <未设置>" "WARN"
    } else {
        Write-Log ("用户级 TRADER_STATE_DB: " + $userVal)
    }
    if ($null -eq $procVal -or $procVal -eq "") {
        Write-Log "当前进程 TRADER_STATE_DB: <未设置>"
    } else {
        Write-Log ("当前进程 TRADER_STATE_DB: " + $procVal)
    }
    Write-Log ("目标库: " + $targetDb)
    if ($result.TargetDbExists) {
        $dbItem = Get-Item -LiteralPath $targetDb
        Write-Log ("  大小: {0:N0} 字节 / 修改时间: {1}" -f $dbItem.Length, $dbItem.LastWriteTime)
    } else {
        Write-Log "  目标库不存在。设置变量后首次启动会新建空库；历史数据请按部署手册迁移。" "WARN"
    }

    $projects = Join-Path $TerminalHome "projects"
    if (Test-Path -LiteralPath $projects) {
        $stray = @(Get-ChildItem -LiteralPath $projects -Filter "trader_state.db" -Recurse -File -ErrorAction SilentlyContinue)
        $result.StrayDbs = @($stray | ForEach-Object { $_.FullName })
        Write-Log ("在 .emgm3\projects 下找到 trader_state.db: {0} 个" -f $stray.Count)
        foreach ($s in @($stray | Select-Object -First 10)) {
            Write-Log ("  " + $s.FullName)
        }
        if ($stray.Count -gt 0) {
            Write-Log "这些库通常是终端在 .emgm3 下运行、且没有 TRADER_STATE_DB 时产生的；设置变量后不会再写这里。" "WARN"
        }
    }
    return $result
}

# ==================== 诊断结论 ====================

function Write-DiagnoseSummary {
    param($Infos, $Emgm3, $DbState)
    Write-Section "诊断结论与建议"

    if (@($Infos).Count -eq 0) {
        Write-Log "没有可分析的解释器。" "WARN"
    } else {
        Write-Log "解释器摘要:"
        foreach ($i in @($Infos)) {
            $gmText = "未安装"
            if ($i.GmInstalled) { $gmText = $i.GmVersion }
            $pbText = "未安装"
            if ($i.ProtobufInstalled) { $pbText = $i.ProtobufVersion }
            $wheelText = "不可用"
            if ($i.WheelOk) { $wheelText = "可用 / " + $i.WheelKind }
            Write-Log ("- {0} | Python {1} | gm={2} | protobuf={3}" -f $i.Path, $i.Version, $gmText, $pbText)
            Write-Log ("  普通导入 gm.pb.common_pb2={0} / 纯 Python 导入={1} / wheel={2}" -f $i.GmPbNormalOk, $i.GmPbPureOk, $wheelText)
        }
    }

    $reported = $null
    if ($script:ReportedPythonNormalized) {
        foreach ($i in @($Infos)) {
            if ($i.Path -ieq $script:ReportedPythonNormalized) { $reported = $i; break }
        }
    }
    if ($reported) {
        Write-Log ("报错栈中的解释器: " + $reported.Path)
        Write-Log ("  Python={0} / protobuf={1} / gm={2}" -f $reported.Version, $reported.ProtobufVersion, $reported.GmVersion)
        if (-not $reported.GmPbNormalOk -and $reported.GmPbPureOk) {
            Write-Log "  典型 protobuf 4.x 不兼容：普通模式导入 gm.pb.common_pb2 失败，纯 Python 模式可导入。" "WARN"
        }
    } else {
        Write-Log "报错栈中的解释器没有在候选列表中成功执行，请核对路径。" "WARN"
    }

    $compat = @($Infos | Where-Object {
        $_.VersionMajor -eq 3 -and ($_.VersionMinor -eq 10 -or $_.VersionMinor -eq 11) -and $_.WheelOk
    })
    if ($compat.Count -gt 0) {
        Write-Log ("可用的 3.10/3.11 解释器: {0} 个（protobuf 3.20.3 wheel 可下载）。" -f $compat.Count) "OK"
    } else {
        Write-Log "没有发现同时满足「3.10/3.11」且「protobuf 3.20.3 wheel 可下载」的解释器。" "WARN"
    }

    if ($Emgm3.MainCount -gt 0) {
        Write-Log ("终端已复制策略: {0} 个 main.py；其中与 D:\juejintdx\main.py 一致 {1} 个，与 C 盘源目录一致 {2} 个。" -f $Emgm3.MainCount, $Emgm3.MatchesD, $Emgm3.MatchesSource)
    } else {
        Write-Log "终端目录下没有发现已复制的 main.py。" "WARN"
    }

    $targetDb = Join-Path $TargetDir "trader_state.db"
    $userDb = $DbState.UserEnv
    if ($null -eq $userDb -or $userDb -eq "" -or $userDb.TrimEnd('\') -ine $targetDb.TrimEnd('\')) {
        Write-Log "TRADER_STATE_DB 没有指向目标库；终端在 .emgm3 下运行策略时，库可能落到项目 uuid 目录。" "WARN"
    } else {
        Write-Log "TRADER_STATE_DB 已指向目标库。" "OK"
    }
    if ($DbState.StrayDbs.Count -gt 0) {
        Write-Log ("发现 .emgm3 下的库文件 {0} 个，可作为「库写错位置」的证据。" -f $DbState.StrayDbs.Count) "WARN"
    }

    Write-Log ""
    Write-Log "诊断模式没有修改环境变量或安装包；只写了本报告和临时 wheel 检查目录（已清理）。"
    Write-Log ("报告/日志是本次新增文件（" + $script:ReportPath + "）；回滚：删除对应 diag-*.txt / fix-*.txt 即可，不影响策略。")
    Write-Log "修复命令（会写 D:\juejintdx 与用户级环境变量）："
    Write-Log ('  powershell -NoProfile -ExecutionPolicy Bypass -File "' + $script:ScriptPath + '" -Fix')
    Write-Log "仅启用纯 Python protobuf 临时兜底："
    Write-Log ('  powershell -NoProfile -ExecutionPolicy Bypass -File "' + $script:ScriptPath + '" -Fix -UsePurePythonProtobuf')
    Write-Log "gm 的安装方式与支持的 Python 版本：待确认，以 gm 官方说明为准；本脚本不代装 gm。"
}

# ==================== 修复 ====================

function Get-CompatibleInterpreters {
    param($Infos)
    return @($Infos | Where-Object {
        $_.VersionMajor -eq 3 -and ($_.VersionMinor -eq 10 -or $_.VersionMinor -eq 11) -and $_.WheelOk
    })
}

function Select-BestCompatible {
    param($Compat)
    $sorted = @($Compat | Sort-Object VersionMinor -Descending)
    foreach ($c in $sorted) {
        if ($c.GmInstalled) { return $c }
    }
    if ($sorted.Count -gt 0) { return $sorted[0] }
    return $null
}

function New-StrategyVenv {
    param(
        [string]$BasePython,
        [string]$VenvDir,
        [string]$ExpectedVersion
    )
    Assert-WriteAllowed $VenvDir
    $vpy = Join-Path $VenvDir "Scripts\python.exe"
    if (Test-Path -LiteralPath $vpy) {
        $r = Invoke-Native -FilePath $vpy -Arguments @(
            "-c", "import sys; print('%d.%d' % sys.version_info[:2])"
        )
        if ($r.ExitCode -ne 0) {
            throw "已有 venv 的 python 无法执行: $vpy"
        }
        $actual = Get-FirstLine $r.Output
        if ($actual -ne $ExpectedVersion) {
            throw "已有 venv 版本是 $actual，与目标 $ExpectedVersion 不一致。请确认后手工删除或换目录: $VenvDir"
        }
        Write-Log "复用已有 venv: $VenvDir"
        return $vpy
    }
    if (Test-Path -LiteralPath $VenvDir) {
        throw "目录已存在但不是完整 venv: $VenvDir。请确认后手工删除或换目录。"
    }
    Write-Log ("创建策略专用 venv: " + $VenvDir)
    $pipEnv = Get-PipTempEnvironment
    $r = Invoke-Native -FilePath $BasePython -Arguments @("-m", "venv", $VenvDir) -Environment $pipEnv
    if ($r.ExitCode -ne 0 -or -not (Test-Path -LiteralPath $vpy)) {
        throw ("创建 venv 失败（退出码 {0}）：{1}" -f $r.ExitCode, (Get-KeyErrorLines -Text $r.Output -Max 6))
    }
    $pip = Invoke-Native -FilePath $vpy -Arguments @("-m", "pip", "--version")
    if ($pip.ExitCode -ne 0) {
        throw "venv 已创建，但 pip 不可用；请检查 Python 安装（ensurepip）后手工处理。"
    }
    Write-Log "venv 创建完成。" "OK"
    return $vpy
}

function Install-ProtobufIntoVenv {
    param([string]$VenvPython)
    Write-Log ('将执行: "' + $VenvPython + '" -m pip install --only-binary=:all: protobuf==3.20.3')
    $pipEnv = Get-PipTempEnvironment
    $r = Invoke-Native -FilePath $VenvPython -Arguments @(
        "-m", "pip", "install",
        "--only-binary=:all:",
        "--no-cache-dir",
        "--disable-pip-version-check",
        "--no-input",
        "protobuf==3.20.3"
    ) -Environment $pipEnv
    Write-Block $r.Output 30
    $ok = $false
    $version = ""
    if ($r.ExitCode -eq 0) {
        $v = Invoke-Native -FilePath $VenvPython -Arguments @(
            "-c", "import google.protobuf as p; print(p.__version__)"
        )
        $version = Get-FirstLine $v.Output
        $vm = [regex]::Match($v.Output, '(?m)^(\d+\.\d+\.\d+)\s*$')
        if ($vm.Success) { $version = $vm.Groups[1].Value }
        if ($v.ExitCode -eq 0 -and $version -eq "3.20.3") {
            $ok = $true
        }
    }
    return [pscustomobject]@{
        Ok       = $ok
        ExitCode = $r.ExitCode
        Version  = $version
        Output   = $r.Output
        Error    = (Get-KeyErrorLines -Text $r.Output -Max 8)
    }
}

function Write-TwoOptions {
    Write-Log "两条可选项：" "WARN"
    Write-Log "  1) 换解释器：使用 Python 3.10/3.11 建策略专用 venv；gm 安装方式与支持范围待确认，确认后把 gm 装进该 venv。"
    Write-Log "  2) 纯 Python 兜底：重跑 -Fix -UsePurePythonProtobuf（仅临时；gm 行情解析变慢，CPU 占用上升）。"
    Write-Log "说明：直接降全局 3.12 的 protobuf 不在本脚本写边界内；3.12 可能没有 cp312 二进制 wheel，且可能破坏 onnxruntime 等要求 protobuf>=4 的库，需你另行评估。"
}

function Invoke-Fix312 {
    param($Infos)
    Write-Section "B. 3.12 方案（没有可用的 3.10/3.11 时）"
    $twelve = @($Infos | Where-Object {
        $_.VersionMajor -eq 3 -and $_.VersionMinor -eq 12 -and $_.Exists -and (-not $_.Skipped)
    })
    $chosen = $null
    foreach ($c in $twelve) {
        if ($c.Path -ieq $script:ReportedPythonNormalized) { $chosen = $c; break }
    }
    if (-not $chosen -and $twelve.Count -gt 0) { $chosen = $twelve[0] }
    if (-not $chosen) {
        Write-Log "没有发现可用的 Python 3.12 解释器。" "WARN"
        Write-TwoOptions
        return
    }

    Write-Log ("选中: {0}（Python {1}）" -f $chosen.Path, $chosen.Version)
    if (-not $chosen.WheelOk) {
        Write-Log ("诊断阶段 wheel 检查未通过: " + $chosen.WheelReason) "WARN"
    }
    $venv = Join-Path $TargetDir ".venv-gm-312"
    Write-Log ("将创建/复用策略专用 venv: " + $venv)
    Write-Log "只在这个 venv 内尝试 pip install --only-binary=:all: protobuf==3.20.3；不改全局 site-packages。"
    try {
        $vpy = New-StrategyVenv -BasePython $chosen.Path -VenvDir $venv -ExpectedVersion "3.12"
        $install = Install-ProtobufIntoVenv -VenvPython $vpy
        if ($install.Ok) {
            Write-Log "protobuf 3.20.3 已安装到 venv 并可导入。" "OK"
            Write-Log "但 gm 没有安装到该 venv，不能直接用它启动策略；本脚本不安装 gm。"
            Write-Log ('验证 gm（装好之后）: & "' + $vpy + '" -c "import gm; print(gm.__version__)"')
            Write-TwoOptions
        } else {
            Write-Log ("3.12 venv 内安装/导入 protobuf 3.20.3 失败（退出码 {0}）。" -f $install.ExitCode) "ERROR"
            Write-Log ("原因: " + $install.Error) "ERROR"
            $script:ActionFailures++
            Write-TwoOptions
        }
        Write-Log "补充（需你确认，脚本不执行）：如允许改这个 3.12 解释器的全局 site-packages，可手工执行："
        Write-Log ('  & "' + $chosen.Path + '" -m pip install --only-binary=:all: --disable-pip-version-check protobuf==3.20.3')
        Write-Log ('  & "' + $chosen.Path + '" -c "import google.protobuf as p; print(p.__version__)"')
        if ($chosen.ProtobufVersion) {
            Write-Log ('  回滚: & "' + $chosen.Path + '" -m pip install --only-binary=:all: protobuf==' + $chosen.ProtobufVersion)
        } else {
            Write-Log "  回滚: 先记录原 protobuf 版本（pip show protobuf），再用同一命令装回原版本；本脚本不猜测版本。"
        }
        Write-Log "  风险: 全局降级可能破坏 onnxruntime 等要求 protobuf>=4 的库；优先用专用 venv。"
        Write-Log ('回滚: Remove-Item -LiteralPath "' + $venv + '" -Recurse -Force（仅在不被终端使用时）')
    } catch {
        Write-Log ("3.12 venv 方案执行失败: " + $_.Exception.Message) "ERROR"
        Write-Log ('回滚: 如目录已部分创建，确认无进程使用后 Remove-Item -LiteralPath "' + $venv + '" -Recurse -Force')
        $script:ActionFailures++
        Write-TwoOptions
    }
}

function Invoke-Fix {
    param($Infos)

    Write-Section "修复模式：计划与安全边界"
    Write-Log ("写边界: 仅 {0} 与用户级环境变量；绝不写/删 C 盘源目录。" -f $TargetDir)
    Write-Log "本脚本不会执行 pip install gm；gm 的安装方式与支持的 Python 版本待你确认。"
    Write-Log "每一步都会打印回滚方法；打印后如失败会回退到下一方案。"

    $compat = @(Get-CompatibleInterpreters -Infos $Infos)
    $compatibleUsable = $false

    if ($compat.Count -gt 0) {
        $chosen = Select-BestCompatible -Compat $compat
        Write-Section "A. 兼容解释器方案（3.10/3.11，优先）"
        Write-Log ("选中: {0}（Python {1}）" -f $chosen.Path, $chosen.Version)
        Write-Log ("protobuf 3.20.3 wheel: {0}" -f $chosen.WheelKind) "OK"
        Write-Log ("gm: 已安装={0} / 版本={1}" -f $chosen.GmInstalled, $chosen.GmVersion)

        if ($chosen.GmInstalled) {
            Write-Log "该解释器已安装 gm；脚本不会修改它的 site-packages（超出写边界）。" "WARN"
            Write-Log "请先确认 gm 支持这个 Python 版本（待确认），再手工执行：" "WARN"
            Write-Log ('  & "' + $chosen.Path + '" -m pip install --only-binary=:all: --disable-pip-version-check protobuf==3.20.3')
            Write-Log ('  & "' + $chosen.Path + '" -c "import google.protobuf as p; print(p.__version__)"')
            Write-Log ('  & "' + $chosen.Path + '" -c "import gm; print(gm.__version__)"')
            if ($chosen.ProtobufVersion) {
                Write-Log ('回滚: & "' + $chosen.Path + '" -m pip install --only-binary=:all: protobuf==' + $chosen.ProtobufVersion)
            } else {
                Write-Log "回滚: 先记录原 protobuf 版本（pip show protobuf），再用同一命令装回原版本；本脚本不猜测版本。"
            }
            Write-Log "风险: 该解释器如果还被 onnxruntime 等要求 protobuf>=4 的库使用，降级会破坏它们。"
            Write-Log "替代: 若不想动该解释器，可按 docs/ops/deploy-v0.1.md 手工建 venv，再用你确认过的 gm 安装方式装 gm。"
            $compatibleUsable = $true
        } else {
            Write-Log "该解释器未安装 gm。将创建策略专用 venv，并只安装 protobuf 3.20.3；gm 安装方式待你确认。"
            $venv = Join-Path $TargetDir (".venv-gm-" + $chosen.VersionMajor.ToString() + $chosen.VersionMinor.ToString())
            try {
                $vpy = New-StrategyVenv -BasePython $chosen.Path -VenvDir $venv -ExpectedVersion ($chosen.VersionMajor.ToString() + "." + $chosen.VersionMinor.ToString())
                $install = Install-ProtobufIntoVenv -VenvPython $vpy
                if ($install.Ok) {
                    Write-Log "protobuf 3.20.3 已安装到 venv 并可导入。" "OK"
                    Write-Log "gm 未安装：本脚本不提供 gm 安装命令；请用你确认过的方式安装到该 venv。"
                    Write-Log ('验证 gm（装好之后）: & "' + $vpy + '" -c "import gm; print(gm.__version__)"')
                    Write-Log "终端是否支持指定该 venv 的 python.exe：待确认；若不支持，此 venv 方案不可用。"
                    $compatibleUsable = $true
                } else {
                    Write-Log ("venv 内安装/导入 protobuf 失败（退出码 {0}）。" -f $install.ExitCode) "ERROR"
                    Write-Log ("原因: " + $install.Error) "ERROR"
                    $script:ActionFailures++
                }
                Write-Log ('回滚: Remove-Item -LiteralPath "' + $venv + '" -Recurse -Force（仅在不被终端使用时）')
            } catch {
                Write-Log ("兼容解释器 venv 方案执行失败: " + $_.Exception.Message) "ERROR"
                Write-Log ('回滚: 如目录已部分创建，确认无进程使用后 Remove-Item -LiteralPath "' + $venv + '" -Recurse -Force')
                $script:ActionFailures++
            }
        }
    } else {
        Write-Section "A. 兼容解释器方案（3.10/3.11，优先）"
        Write-Log "没有发现同时满足「3.10/3.11」且「protobuf 3.20.3 wheel 可下载」的解释器。" "WARN"
        foreach ($i in @($Infos)) {
            if ($i.VersionMajor -eq 3 -and ($i.VersionMinor -eq 10 -or $i.VersionMinor -eq 11)) {
                Write-Log ("- {0}（Python {1}）: wheel 不可用 / {2}" -f $i.Path, $i.Version, $i.WheelReason) "WARN"
            }
        }
    }

    if (-not $compatibleUsable) {
        Invoke-Fix312 -Infos $Infos
    } else {
        Write-Log "按 A 方案处理后，不需要再走 3.12 方案。" "OK"
    }

    if ($UsePurePythonProtobuf) {
        Write-Section "C. 纯 Python protobuf 临时兜底"
        $name = "PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION"
        $old = Get-UserEnv $name
        if ($old -eq "python") {
            Write-Log "用户级 $name 已经是 python，跳过写入。" "OK"
        } else {
            Write-Log "将设置用户级 $name=python。"
            try {
                Set-UserEnvValue -Name $name -Value "python"
            } catch {
                Write-Log ("设置 " + $name + " 失败: " + $_.Exception.Message) "ERROR"
                $script:ActionFailures++
            }
        }
        Write-Log "性能告警: gm 行情解析会走纯 Python 实现，CPU 占用和延迟上升；仅作临时兜底，不建议长期实盘。" "WARN"
        if ($old) {
            Write-Log ('关闭/恢复原值: [Environment]::SetEnvironmentVariable("' + $name + '", "' + $old + '", "User")')
        } else {
            Write-Log ('关闭（删除变量）: [Environment]::SetEnvironmentVariable("' + $name + '", $null, "User")')
        }
        Write-Log ('备选删除命令: reg delete "HKCU\Environment" /v ' + $name + ' /f')
        Write-Log "该变量只影响之后新启动的进程；当前已运行的终端/策略不受影响，需要重启掘金终端。"
        Write-Log "纯 Python 只绕过启动时的描述符错误；后续若报 FieldDescriptor.label，项目内 pb_compat.py 才能补，未带它时仍可能失败。"
    }

    Write-Section "D. 固定策略状态库路径（始终执行）"
    $dbName = "TRADER_STATE_DB"
    $dbValue = Join-Path $TargetDir "trader_state.db"
    $oldDb = Get-UserEnv $dbName
    $already = $false
    if ($null -ne $oldDb -and $oldDb -ne "") {
        if ($oldDb.Trim().TrimEnd('\') -ieq $dbValue.TrimEnd('\')) { $already = $true }
    }
    if ($already) {
        Write-Log ("用户级 {0} 已是 {1}，跳过。" -f $dbName, $dbValue) "OK"
    } else {
        Write-Log ("将设置用户级 {0}={1}。" -f $dbName, $dbValue)
        try {
            Set-UserEnvValue -Name $dbName -Value $dbValue
            Write-Log "原因: 掘金终端把策略复制到 .emgm3\projects\<uuid>\main.py 运行，进程目录不是 D:\juejintdx；不设该变量时 main.py 会按自身目录落库。" "WARN"
            Write-Log "必须重启掘金终端（以及已打开的 PowerShell/CMD）才会继承新变量；必要时注销或重启资源管理器刷新环境。" "WARN"
            Write-Log "注意: 用户级变量对该用户的所有掘金策略生效；多策略会共用一个库，先确认是否符合预期。" "WARN"
            if ($oldDb) {
                Write-Log ('回滚（恢复原值）: [Environment]::SetEnvironmentVariable("' + $dbName + '", "' + $oldDb + '", "User")')
            } else {
                Write-Log ('回滚（删除变量）: [Environment]::SetEnvironmentVariable("' + $dbName + '", $null, "User")')
            }
        } catch {
            Write-Log ("设置 " + $dbName + " 失败: " + $_.Exception.Message) "ERROR"
            $script:ActionFailures++
        }
    }

    Write-Section "修复流程结束"
    Write-Log "已按当前条件执行完可自动执行的部分；需要手工确认的项已在上方标出（gm 安装方式、终端是否支持指定 venv）。"
    Write-Log ("报告/日志是本次新增文件（" + $script:ReportPath + "）；回滚：删除对应 fix-*.txt 即可，不影响策略。")
    Write-Log "请重启掘金终端，然后重跑诊断（不加 -Fix）确认："
    Write-Log ('  powershell -NoProfile -ExecutionPolicy Bypass -File "' + $script:ScriptPath + '"')
    if ($script:ActionFailures -gt 0) {
        Write-Log ("存在 {0} 个失败动作，请按上面的原因处理。" -f $script:ActionFailures) "ERROR"
    }
}

# ==================== 主流程 ====================

$exitCode = 0
try {
    if ($PSVersionTable.PSVersion.Major -lt 5 -or
        ($PSVersionTable.PSVersion.Major -eq 5 -and $PSVersionTable.PSVersion.Minor -lt 1)) {
        throw "需要 Windows PowerShell 5.1 或更高版本，当前为 $($PSVersionTable.PSVersion)。"
    }
    if ($Fix -and $Diagnose) {
        throw "不能同时使用 -Fix 与 -Diagnose；默认就是诊断，修复请只用 -Fix。"
    }
    if ($UsePurePythonProtobuf -and -not $Fix) {
        throw "-UsePurePythonProtobuf 会写用户级环境变量，必须与 -Fix 同用。"
    }

    $TargetDir = Get-NormalizedPath $TargetDir
    $SourceDir = Get-NormalizedPath $SourceDir
    if (-not $TerminalHome) {
        if ($env:USERPROFILE) {
            $TerminalHome = Join-Path $env:USERPROFILE ".emgm3"
        } elseif ($HOME) {
            $TerminalHome = Join-Path $HOME ".emgm3"
        } else {
            $TerminalHome = ".emgm3"
        }
    }
    $TerminalHome = Get-NormalizedPath $TerminalHome
    if ($ReportedPython) {
        try {
            $script:ReportedPythonNormalized = Get-NormalizedPath $ReportedPython
        } catch {
            $script:ReportedPythonNormalized = $ReportedPython
        }
    }

    if ($TargetDir -ine "D:\juejintdx") {
        throw "按本脚本的安全边界，-TargetDir 只能是 D:\juejintdx；当前为 $TargetDir。"
    }
    if (Test-PathInside -Child $TargetDir -Parent $SourceDir) {
        throw "目标目录不能位于 C 盘源目录内（源目录只读）: $TargetDir"
    }

    $script:Mode = "Diagnose"
    if ($Fix) { $script:Mode = "Fix" }
    if (-not $script:ScriptPath) { $script:ScriptPath = $MyInvocation.MyCommand.Path }

    Initialize-Report ($(if ($Fix) { "fix" } else { "diag" }))

    Write-Section "运行信息"
    Write-Log ("时间: " + (Get-Date -Format "yyyy-MM-dd HH:mm:ss"))
    Write-Log ("脚本: " + $script:ScriptPath)
    Write-Log ("模式: " + $script:Mode)
    Write-Log ("目标目录: " + $TargetDir)
    Write-Log ("C 盘源目录（只读）: " + $SourceDir)
    Write-Log ("终端目录: " + $TerminalHome)
    Write-Log ("报错栈中的解释器: " + $ReportedPython)
    Write-Log ("PowerShell: {0} / 64 位进程: {1}" -f $PSVersionTable.PSVersion, [Environment]::Is64BitProcess)
    $userPb = Get-UserEnv "PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION"
    if ($null -eq $userPb -or $userPb -eq "") {
        Write-Log "用户级 PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION: <未设置>"
    } else {
        Write-Log ("用户级 PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION: " + $userPb)
    }

    Write-Section "当前会话与正在运行的 Python 进程"
    $pathPython = Get-Command python -ErrorAction SilentlyContinue
    if ($pathPython -and $pathPython.Source) {
        Write-Log ("当前会话 PATH 解析到的 python: " + $pathPython.Source)
        if ($pathPython.Source -match '\\WindowsApps\\python(3)?\.exe$') {
            Write-Log "当前 python 是 Windows 应用商店占位程序，未执行；请用 py -0p 列出的真实解释器。" "WARN"
        } else {
            $r = Invoke-Native -FilePath $pathPython.Source -Arguments @("-V")
            Write-Log ("python -V（退出码 {0}）: {1}" -f $r.ExitCode, (Get-FirstLine $r.Output))
            $r = Invoke-Native -FilePath $pathPython.Source -Arguments @("-c", "import sys; print(sys.executable)")
            Write-Log ("当前 python 的 sys.executable: " + (Get-FirstLine $r.Output))
        }
    } else {
        Write-Log "当前会话 PATH 中没有 python。" "WARN"
    }
    try {
        $procs = @(Get-CimInstance Win32_Process -ErrorAction Stop | Where-Object {
            $_.Name -match '^(python|python3|pythonw)\.exe$' -or
            $_.Name -match 'emgm|juejin|掘金' -or
            ($_.CommandLine -and $_.CommandLine -match 'emgm3|main\.py')
        })
        Write-Log ("匹配到的运行进程: {0} 个" -f $procs.Count)
        foreach ($p in @($procs | Select-Object -First 20)) {
            $cmdText = ""
            if ($p.CommandLine) {
                $cmdText = $p.CommandLine
                if ($cmdText.Length -gt 300) { $cmdText = $cmdText.Substring(0, 300) + "..." }
            }
            Write-Log ("  PID={0} / {1} / {2}" -f $p.ProcessId, $p.Name, $p.ExecutablePath)
            if ($cmdText) { Write-Log ("    " + $cmdText) }
        }
    } catch {
        Write-Log ("读取进程列表失败（可忽略）: " + $_.Exception.Message) "WARN"
    }

    Initialize-WorkRoot

    Write-Section "解释器发现"
    Find-Interpreters

    $infos = @(Get-AllInterpreterInfo)
    $emgm3 = Write-Emgm3Report
    $dbState = Write-DbReport

    if ($Fix) {
        Invoke-Fix -Infos $infos
    } else {
        Write-DiagnoseSummary -Infos $infos -Emgm3 $emgm3 -DbState $dbState
    }

    if ($Fix -and $script:ActionFailures -gt 0) {
        $exitCode = 1
    }
} catch {
    Write-Log ("脚本失败: " + $_.Exception.Message) "ERROR"
    $exitCode = 1
} finally {
    Cleanup-WorkRoot
    Save-Report
}

exit $exitCode
