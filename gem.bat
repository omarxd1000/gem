@echo off
setlocal
set "DIR=%~dp0"
if exist "%DIR%.venv\Scripts\python.exe" (
    "%DIR%.venv\Scripts\python.exe" "%DIR%gem_fast.py" %*
) else (
    python "%DIR%gem_fast.py" %*
)
