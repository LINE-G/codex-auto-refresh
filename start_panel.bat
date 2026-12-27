@echo off
chcp 65001 >nul
cd /d "%~dp0"
where pythonw >nul 2>nul
if %errorlevel%==0 (
  start "" pythonw -X utf8 "codex_auto_trigger.py"
) else (
  python -X utf8 "codex_auto_trigger.py"
)
