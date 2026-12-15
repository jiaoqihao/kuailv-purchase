@echo off
setlocal
cd /d "%~dp0"
if exist "tools\mobile-deps\uiautomator2\__init__.py" set "PYTHONPATH=%~dp0tools\mobile-deps;%PYTHONPATH%"
if not defined KUAILV_ADB if exist "D:\Program Files\Netease\MuMu\nx_main\adb.exe" set "KUAILV_ADB=D:\Program Files\Netease\MuMu\nx_main\adb.exe"
python -B -X utf8 workbench.py %*
if errorlevel 1 pause
