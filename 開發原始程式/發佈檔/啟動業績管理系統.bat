@echo off
chcp 65001 >nul
cd /d "%~dp0"
title 業績管理系統
where py >nul 2>nul && (py -3 server.py %* & goto :end)
where python >nul 2>nul && (python server.py %* & goto :end)
echo 找不到 Python，請先至 https://www.python.org/downloads/ 安裝 Python 3（安裝時勾選 Add Python to PATH）。
:end
pause
