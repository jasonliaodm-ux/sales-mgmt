@echo off
chcp 65001 >nul
cd /d "%~dp0"
title 業績管理系統 自動測試
set PY=
where py >nul 2>nul && set PY=py -3
if not defined PY where python >nul 2>nul && set PY=python
if not defined PY (echo 找不到 Python，請先安裝 Python 3。& pause & exit /b 1)
%PY% tests\test_api.py
pause
