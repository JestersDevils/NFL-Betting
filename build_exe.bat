@echo off
REM Build a portable single-file NFLLinesLab.exe into dist\  (needs the .venv that run.bat creates).
REM Your data, .env and keys are NOT put inside the exe: they stay next to it / in your user folder.
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" ( echo Run run.bat once first to create the .venv. & pause & exit /b 1 )
".venv\Scripts\python.exe" -m pip install -q --disable-pip-version-check -r requirements.txt pyinstaller
".venv\Scripts\python.exe" -m PyInstaller --noconfirm --clean --onefile --console --name NFLLinesLab ^
  --add-data "nflbet\web\templates;nflbet\web\templates" ^
  --add-data "nflbet\web\static;nflbet\web\static" ^
  --add-data "expert_sources.json;." ^
  --collect-submodules nflbet ^
  --collect-submodules apscheduler --copy-metadata apscheduler ^
  --collect-data tzdata ^
  --exclude-module tkinter ^
  app_main.py
if errorlevel 1 ( echo Build failed. & pause & exit /b 1 )
echo.
echo Built dist\NFLLinesLab.exe
endlocal
