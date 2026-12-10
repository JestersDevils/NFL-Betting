@echo off
REM NFL Lines Lab quick start.
REM   run.bat           -> analysis site  (http://127.0.0.1:5000)
REM   run.bat trading   -> v2 with Kalshi trading screen (http://127.0.0.1:5001/trading)
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo Creating virtual environment...
    where py >nul 2>nul && (py -3 -m venv .venv) || (python -m venv .venv)
    if errorlevel 1 (
        echo Could not create the virtual environment. Is Python installed and on PATH?
        pause
        exit /b 1
    )
)

echo Installing / updating requirements...
".venv\Scripts\python.exe" -m pip install -q --disable-pip-version-check -r requirements.txt
if errorlevel 1 (
    echo Package install failed.
    pause
    exit /b 1
)

if not exist ".env" (
    copy ".env.example" ".env" >nul
    echo Created .env from .env.example - add your Odds API key there or on the Sources page.
)

if /i "%~1"=="trading" (
    set "URL=http://127.0.0.1:5001/trading"
    set "SCRIPT=run_trading.py"
) else (
    set "URL=http://127.0.0.1:5000"
    set "SCRIPT=run.py"
)

echo Starting %SCRIPT% at %URL%  (Ctrl+C to stop)
start "" cmd /c "timeout /t 4 >nul & start "" %URL%"
".venv\Scripts\python.exe" %SCRIPT%

endlocal
