@echo off
setlocal
cd /d "%~dp0"
python -B -X utf8 workbench.py --demo
if errorlevel 1 pause
