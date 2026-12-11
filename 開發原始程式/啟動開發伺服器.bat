@echo off
chcp 65001 >nul
cd /d "%~dp0"
title 業績管理系統（開發模式 http://127.0.0.1:8766）
echo 開發模式：使用 dev_data 資料夾與 8766 連接埠，不影響正式資料。
set PY=
where py >nul 2>nul && set PY=py -3
if not defined PY where python >nul 2>nul && set PY=python
if not defined PY (echo 找不到 Python，請先安裝 Python 3。& pause & exit /b 1)
%PY% server.py --port 8766 --data dev_data %*
pause
