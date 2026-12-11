@echo off
chcp 65001 >nul
cd /d "%~dp0"
title 發佈到安裝後程式
set DEST=%~dp0..\安裝後程式
echo 即將把程式更新到：%DEST%
echo 只會覆蓋程式檔，不會動到 data 資料夾（正式資料）。
echo 請先關閉正在執行的業績管理系統視窗。
pause
set PY=
where py >nul 2>nul && set PY=py -3
if not defined PY where python >nul 2>nul && set PY=python
if not defined PY (echo 找不到 Python，請先安裝 Python 3。& pause & exit /b 1)
echo.
echo [1/2] 執行自動測試...
%PY% tests\test_api.py || (echo 測試未通過，已停止發佈。& pause & exit /b 1)
echo.
echo [2/2] 複製檔案...
if not exist "%DEST%" mkdir "%DEST%"
copy /Y "server.py" "%DEST%\" >nul
xcopy /Y /E /I /Q "static" "%DEST%\static" >nul
copy /Y "發佈檔\啟動業績管理系統.bat" "%DEST%\" >nul
copy /Y "發佈檔\使用說明.md" "%DEST%\" >nul
echo 發佈完成。
pause
