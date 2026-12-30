@echo off
rem GiaSheng Manager launcher (ASCII only; window title is set by app.py)
cd /d "%~dp0"
set "PY=%LOCALAPPDATA%\Programs\Python\Python310\python.exe"
if not exist "%PY%" set "PY=python"
"%PY%" "%~dp0app.py" --open
if errorlevel 1 pause