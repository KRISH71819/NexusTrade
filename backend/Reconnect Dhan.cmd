@echo off
setlocal
cd /d "%~dp0"
python -B dhan_connect.py
if errorlevel 1 pause
