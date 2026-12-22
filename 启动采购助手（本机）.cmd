@echo off
setlocal
cd /d "%~dp0"
rem Avoid the Windows Store python stub on this computer.
if not defined KUAILV_PYTHON if exist "%USERPROFILE%\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe" set "KUAILV_PYTHON=%USERPROFILE%\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe"
if not defined KUAILV_PYTHON set "KUAILV_PYTHON=python"
rem Use the same unreserved loopback port for adb.exe and adbutils.
set "ANDROID_ADB_SERVER_PORT=15037"
if exist "tools\mobile-deps\uiautomator2\__init__.py" set "PYTHONPATH=%~dp0tools\mobile-deps;%PYTHONPATH%"
if not defined KUAILV_ADB if exist "D:\Program Files\Netease\MuMu\nx_main\adb.exe" set "KUAILV_ADB=D:\Program Files\Netease\MuMu\nx_main\adb.exe"
if not defined KUAILV_ADB if exist "tools\mobile-deps\adbutils\binaries\adb.exe" set "KUAILV_ADB=%~dp0tools\mobile-deps\adbutils\binaries\adb.exe"
if defined KUAILV_ADB set "ADBUTILS_ADB_PATH=%KUAILV_ADB%"
if "%~1"=="" (
    rem Reopen an existing interactive workbench without starting a second instance.
    "%KUAILV_PYTHON%" -B -X utf8 -c "import urllib.request as u,webbrowser,sys; url='http://127.0.0.1:8774/'; page=u.build_opener(u.ProxyHandler({})).open(url,timeout=2).read().decode(); sys.exit(0 if 'dailySchedule' in page and (chr(34)+'mode'+chr(34)+': '+chr(34)+'interactive'+chr(34)) in page and webbrowser.open(url) else 1)" 2>nul
    if not errorlevel 1 exit /b 0
)
"%KUAILV_PYTHON%" -B -X utf8 workbench.py --interactive --port 8774 %*
if errorlevel 1 pause
