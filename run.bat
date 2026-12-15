@echo off
REM NFL Lines Lab: the full app - lines, predictions, insider news, live scores, real-time Kalshi prices
REM and the Live trading screen - at http://127.0.0.1:5001/trading
setlocal
cd /d "%~dp0"
set "NAME=NFL Lines Lab (port 5001)"
set "URL=http://127.0.0.1:5001/trading"
title %NAME% - starting...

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
REM torch / scikit-learn: only for retraining the LSTM and the in-game models; the app runs without them
".venv\Scripts\python.exe" -m pip install -q --disable-pip-version-check -r requirements-train.txt || ".venv\Scripts\python.exe" -m pip install -q --disable-pip-version-check scikit-learn || echo training libraries not installed: the models keep their shipped weights
if errorlevel 1 (
    echo Package install failed.
    pause
    exit /b 1
)

if not exist ".env" (
    copy ".env.example" ".env" >nul
    echo Created .env from .env.example - add your Odds API key there or on the Sources page.
)

title %NAME%

echo Starting NFL Lines Lab at %URL%  (Ctrl+C or close this window to stop)
start "" cmd /c "timeout /t 4 >nul & start "" %URL%"
".venv\Scripts\python.exe" run_trading.py
title %NAME% - stopped

endlocal
