@echo off
chcp 65001 >nul
title Pistola Scanner Wi-Fi — Modo Red Local
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo Preparando entorno Python por primera vez...
    python -m venv .venv
    ".venv\Scripts\pip.exe" install -r requirements.txt
)

echo Iniciando Pistola Scanner en Modo Local Wi-Fi...
".venv\Scripts\python.exe" server.py
if errorlevel 1 (
    echo.
    echo Ocurrio un error al iniciar el servidor.
    pause
)
