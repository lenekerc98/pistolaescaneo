@echo off
chcp 65001 >nul
title Receptor Windows — Pistola Scanner Cloud (Render)
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo Preparando entorno Python por primera vez...
    python -m venv .venv
    ".venv\Scripts\pip.exe" install -r requirements.txt
)

".venv\Scripts\python.exe" receptor_pc.py %*
if errorlevel 1 (
    echo.
    pause
)
