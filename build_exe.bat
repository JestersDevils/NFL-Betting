@echo off
REM Build a portable single-file NFLLinesLab.exe into dist\  (needs the .venv that run.bat creates).
REM Your data, .env and keys are NOT put inside the exe: they stay next to it / in your user folder.
REM The macOS build runs on GitHub Actions (.github/workflows/build.yml) - see README "macOS".
setlocal
title NFL Lines Lab - Building NFLLinesLab.exe
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" ( echo Run run.bat once first to create the .venv. & pause & exit /b 1 )
".venv\Scripts\python.exe" -m pip install -q --disable-pip-version-check -r requirements.txt pyinstaller
".venv\Scripts\python.exe" packaging\build.py
if errorlevel 1 ( echo Build failed. & pause & exit /b 1 )
endlocal
