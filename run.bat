@echo off
cd /d "%~dp0"
python update.py
if %errorlevel%==0 start "" "%~dp0index.html"
pause
