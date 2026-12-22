@echo off
chcp 65001 >nul
setlocal EnableExtensions
title juejintdx strategy
cd /d "%~dp0"
set "STRATEGY_DIR=%CD%"
set "LAUNCHER=%STRATEGY_DIR%\scripts\strategy_launcher.py"
set "TASK_NAME=juejintdx-strategy"

rem ==================== configurable ====================
rem Python: -Python argument > STRATEGY_PYTHON env > default path below
if not defined STRATEGY_PYTHON set "STRATEGY_PYTHON=C:\Users\guotx\AppData\Local\Programs\Python\Python312\python.exe"

rem ==================== option defaults ====================
set "OPT_SYNC="
set "OPT_FORCE="
set "OPT_REGISTER=0"
set "OPT_SCHEDULED=0"
set "OPT_DRYRUN=0"
if /i "%START_STRATEGY_DRYRUN%"=="1" set "OPT_DRYRUN=1"

rem ==================== parse arguments ====================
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
echo [ERROR] Unknown argument: %~1
echo [HINT] Options: -Sync -Force -DryRun -Python PATH -RegisterTask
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
echo [ERROR] -Python needs a full path, e.g. -Python "C:\Python312\python.exe"
if not "%OPT_SCHEDULED%"=="1" pause
exit /b 4

rem ==================== environment ====================
:args_done
if not defined TRADER_STATE_DB set "TRADER_STATE_DB=%STRATEGY_DIR%\trader_state.db"
set "PYTHONIOENCODING=utf-8"
set "PYTHONUNBUFFERED=1"

echo ============================================================
echo  juejintdx strategy
echo  dir : %STRATEGY_DIR%
echo  py  : %STRATEGY_PYTHON%
echo  db  : %TRADER_STATE_DB%
echo ============================================================

if not exist "%STRATEGY_PYTHON%" goto python_missing
if not exist "%LAUNCHER%" goto launcher_missing

if "%OPT_REGISTER%"=="1" goto register_task

rem ==================== preflight (mutex / file hash / env) ====================
"%STRATEGY_PYTHON%" -u "%LAUNCHER%" preflight --log "%STRATEGY_DIR%\logs\preflight-last.log" %OPT_SYNC% %OPT_FORCE%
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" goto preflight_failed

if "%OPT_DRYRUN%"=="1" goto dryrun_done

rem ==================== start strategy (console + log file) ====================
echo [INFO] Starting main.py; press Ctrl+C or close this window to stop
"%STRATEGY_PYTHON%" -u "%LAUNCHER%" run
set "RC=%ERRORLEVEL%"
echo [INFO] main.py exited with code %RC%
if "%RC%"=="0" goto run_done
echo [ERROR] Abnormal exit (code %RC%); window kept. Logs: %STRATEGY_DIR%\logs
if not "%OPT_SCHEDULED%"=="1" pause
:run_done
exit /b %RC%

rem ==================== branches ====================
:python_missing
echo [ERROR] Python not found: %STRATEGY_PYTHON%
echo [HINT] Use -Python "C:\path\python.exe" or set STRATEGY_PYTHON
if not "%OPT_SCHEDULED%"=="1" pause
exit /b 4

:launcher_missing
echo [ERROR] Missing launcher script: %LAUNCHER%
echo [HINT] Re-run deploy\windows\install.ps1, or copy scripts\strategy_launcher.py
if not "%OPT_SCHEDULED%"=="1" pause
exit /b 4

:preflight_failed
echo [ERROR] Preflight failed (exit %RC%); strategy NOT started
if "%RC%"=="2" echo [HINT] See BLOCK lines above: another instance / UI_EXPORT=0 / missing token / unreadable db
if "%RC%"=="3" echo [HINT] main.py differs from terminal copy: stop the terminal strategy, then rerun with -Sync
if "%RC%"=="4" echo [HINT] Interpreter or dependency problem: check -Python path, gm and protobuf 3.20.x
if not "%OPT_SCHEDULED%"=="1" pause
exit /b %RC%

:dryrun_done
echo [DRYRUN] Checks only, strategy NOT started (clear with: set START_STRATEGY_DRYRUN=)
if not "%OPT_SCHEDULED%"=="1" pause
exit /b 0

:register_task
echo [INFO] Registering task %TASK_NAME%: weekdays 09:10
schtasks /Create /F /SC WEEKLY /D MON,TUE,WED,THU,FRI /ST 09:10 /TN "%TASK_NAME%" /TR "\"%STRATEGY_DIR%\start_strategy.bat\" -Scheduled"
if errorlevel 1 goto register_failed
echo [OK] Registered. Query: schtasks /Query /TN "%TASK_NAME%"
echo [INFO] Trigger runs Mon-Fri only; public holidays are not skipped
echo [INFO] Delete: schtasks /Delete /TN "%TASK_NAME%" /F
echo [INFO] Registration only; strategy NOT started now
if not "%OPT_SCHEDULED%"=="1" pause
exit /b 0

:register_failed
echo [ERROR] Failed to register the scheduled task: admin rights needed, or task name is locked
if not "%OPT_SCHEDULED%"=="1" pause
exit /b 2

:usage
echo Usage: start_strategy.bat [options]
echo   -Sync         copy main.py to the terminal project dir when hash differs (old file kept as .bak-stamp)
echo   -Force        skip process-scan / unreadable-db blocks (heartbeat check is never bypassed)
echo   -DryRun       checks only, do not start (same as set START_STRATEGY_DRYRUN=1)
echo   -Python PATH  interpreter path, default %STRATEGY_PYTHON%
echo   -RegisterTask register a weekday 09:10 scheduled task (off by default)
echo   -Scheduled    used by the scheduled task: no pause
exit /b 0
