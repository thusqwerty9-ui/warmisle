@echo off
chcp 65001 >nul
cd /d %~dp0
if "%PORT%"=="" set PORT=8616
echo Starting Nuanyu ...
python server.py
pause
