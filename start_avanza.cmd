@echo off
cd /d "%~dp0"
title Avanza Signal Dashboard
echo Starting Avanza Signal Dashboard...
echo Keep this window open while you use the dashboard. Press Ctrl+C to stop.
echo.
".venv\Scripts\python.exe" avanza.py %*
if errorlevel 1 pause
