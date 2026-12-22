@echo off
chcp 65001 >nul
setlocal EnableExtensions
title juejintdx strategy
cd /d "%~dp0"
set "STRATEGY_DIR=%CD%"
set "LAUNCHER=%STRATEGY_DIR%\scripts\strategy_launcher.py"
set "TASK_NAME=juejintdx-strategy"

rem ==================== 可配置项 ====================
rem 解释器：优先命令行 -Python，其次已有环境变量，最后是本机默认路径
if not defined STRATEGY_PYTHON set "STRATEGY_PYTHON=C:\Users\guotx\AppData\Local\Programs\Python\Python312\python.exe"

rem ==================== 开关默认值 ====================
set "OPT_SYNC="
set "OPT_FORCE="
set "OPT_REGISTER=0"
set "OPT_SCHEDULED=0"
set "OPT_DRYRUN=0"
if /i "%START_STRATEGY_DRYRUN%"=="1" set "OPT_DRYRUN=1"

rem ==================== 参数解析 ====================
:parse_args
if "%~1"=="" goto args_done
if /i "%~1"=="-Sync" goto arg_sync
if /i "%~1"=="-Force" goto arg_force
if /i "%~1"=="-DryRun" goto arg_dryrun
if /i "%~1"=="-RegisterTask" goto arg_register
if /i "%~1"=="-Scheduled" goto arg_scheduled
if /i "%~1"=="-Python" goto arg_python
if /i "%~1"=="/?" goto usage
if /i "%~1"=="-h" goto usage
if /i "%~1"=="--help" goto usage
echo [ERROR] 未知参数：%~1
echo [HINT] 可用参数：-Sync -Force -DryRun -Python PATH -RegisterTask
if not "%OPT_SCHEDULED%"=="1" pause
exit /b 4

:arg_sync
set "OPT_SYNC=--sync"
shift
goto parse_args

:arg_force
set "OPT_FORCE=--force"
shift
goto parse_args

:arg_dryrun
set "OPT_DRYRUN=1"
shift
goto parse_args

:arg_register
set "OPT_REGISTER=1"
shift
goto parse_args

:arg_scheduled
set "OPT_SCHEDULED=1"
shift
goto parse_args

:arg_python
shift
if "%~1"=="" goto python_value_missing
set "STRATEGY_PYTHON=%~1"
shift
goto parse_args

:python_value_missing
echo [ERROR] -Python 后面要跟解释器完整路径，例如 -Python "C:\Python312\python.exe"
if not "%OPT_SCHEDULED%"=="1" pause
exit /b 4

rem ==================== 环境 ====================
:args_done
if not defined TRADER_STATE_DB set "TRADER_STATE_DB=%STRATEGY_DIR%\trader_state.db"
set "PYTHONIOENCODING=utf-8"
set "PYTHONUNBUFFERED=1"

echo ============================================================
echo  juejintdx strategy
echo  目录  : %STRATEGY_DIR%
echo  解释器: %STRATEGY_PYTHON%
echo  状态库: %TRADER_STATE_DB%
echo ============================================================

if not exist "%STRATEGY_PYTHON%" goto python_missing
if not exist "%LAUNCHER%" goto launcher_missing

if "%OPT_REGISTER%"=="1" goto register_task

rem ==================== 启动前检查（互斥 / 一致性 / 环境） ====================
"%STRATEGY_PYTHON%" -u "%LAUNCHER%" preflight --log "%STRATEGY_DIR%\logs\preflight-last.log" %OPT_SYNC% %OPT_FORCE%
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" goto preflight_failed

if "%OPT_DRYRUN%"=="1" goto dryrun_done

rem ==================== 启动策略（窗口可见 + 同时写日志） ====================
echo [INFO] 启动 main.py；停止按 Ctrl+C 或关闭本窗口
"%STRATEGY_PYTHON%" -u "%LAUNCHER%" run
set "RC=%ERRORLEVEL%"
echo [INFO] 策略进程已退出，代码 %RC%
if "%RC%"=="0" goto run_done
echo [ERROR] 异常退出（代码 %RC%），窗口保留便于查看；日志目录 %STRATEGY_DIR%\logs
if not "%OPT_SCHEDULED%"=="1" pause
:run_done
exit /b %RC%

rem ==================== 分支 ====================
:python_missing
echo [ERROR] 找不到 Python 解释器：%STRATEGY_PYTHON%
echo [HINT] 用 -Python "C:\path\python.exe" 指定，或先设置 STRATEGY_PYTHON 环境变量
if not "%OPT_SCHEDULED%"=="1" pause
exit /b 4

:launcher_missing
echo [ERROR] 缺少检查脚本：%LAUNCHER%
echo [HINT] 重新执行 deploy\windows\install.ps1，或从仓库复制 scripts\strategy_launcher.py
if not "%OPT_SCHEDULED%"=="1" pause
exit /b 4

:preflight_failed
echo [ERROR] 启动前检查未通过（退出码 %RC%），未启动策略
if "%RC%"=="2" echo [HINT] 看上面的 BLOCK 行：已有实例在运行 / UI_EXPORT=0 / 缺 token / 读库失败
if "%RC%"=="3" echo [HINT] main.py 与终端副本不一致：关闭终端里的策略后加 -Sync 重新运行
if "%RC%"=="4" echo [HINT] 解释器或依赖不可用：检查 -Python 路径、gm 与 protobuf 3.20.x
if not "%OPT_SCHEDULED%"=="1" pause
exit /b %RC%

:dryrun_done
echo [DRYRUN] 只做检查，不启动策略（取消：set START_STRATEGY_DRYRUN=）
if not "%OPT_SCHEDULED%"=="1" pause
exit /b 0

:register_task
echo [INFO] 注册计划任务 %TASK_NAME%：工作日 09:10 运行本脚本
schtasks /Create /F /SC WEEKLY /D MON,TUE,WED,THU,FRI /ST 09:10 /TN "%TASK_NAME%" /TR "\"%STRATEGY_DIR%\start_strategy.bat\" -Scheduled"
if errorlevel 1 goto register_failed
echo [OK] 已注册。查看：schtasks /Query /TN "%TASK_NAME%"
echo [INFO] 只按周一到周五触发，不跳过法定节假日；节假日策略会连上终端但不下单
echo [INFO] 删除：schtasks /Delete /TN "%TASK_NAME%" /F
echo [INFO] 本次只注册，不启动策略
if not "%OPT_SCHEDULED%"=="1" pause
exit /b 0

:register_failed
echo [ERROR] 注册计划任务失败：可能需要管理员权限，或同名任务被占用
if not "%OPT_SCHEDULED%"=="1" pause
exit /b 2

:usage
echo 用法：start_strategy.bat [选项]
echo   -Sync          main.py 与终端项目副本不一致时自动复制过去（旧文件留 .bak-时间戳）
echo   -Force         跳过进程扫描和读库失败的拦截（心跳检查永不放行）
echo   -DryRun        只做检查，不启动策略（等价 set START_STRATEGY_DRYRUN=1）
echo   -Python PATH   指定解释器，默认 %STRATEGY_PYTHON%
echo   -RegisterTask  注册工作日 09:10 的计划任务，默认不注册
echo   -Scheduled     计划任务内部使用：不 pause
exit /b 0
