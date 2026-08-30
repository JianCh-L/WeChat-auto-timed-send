@echo off
rem CardPoint GUI launcher (ASCII-only to avoid codepage issues)
cd /d "%~dp0"

set "PY=D:\python\pythonw.exe"
if exist "%PY%" goto run
set "PY=pythonw.exe"
where pythonw >nul 2>nul && goto run
set "PY=pyw.exe"
where pyw >nul 2>nul && goto run

echo Python not found. Please install Python or edit this script.
pause
exit /b 1

:run
start "" "%PY%" "%~dp0main.py" gui
exit /b 0
