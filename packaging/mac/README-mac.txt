NFL Lines Lab for macOS
=======================

Self-contained: Python and every library are inside the NFLLinesLab program. Nothing else to install.
Use the Apple Silicon zip on M1/M2/M3/M4 Macs and the Intel zip on older Intel Macs
( Apple menu > About This Mac shows "Chip: Apple ..." or "Processor: Intel ..." ).

FIRST RUN (once)
  The app is not signed with an Apple developer certificate, so macOS blocks it until you allow it.
  Easiest: open Terminal and run (adjust the folder if you moved it):

      xattr -dr com.apple.quarantine ~/Downloads/NFLLinesLab-macOS-*

  Or: double-click "Start NFL Lines Lab.command"; when macOS refuses, open
  System Settings > Privacy & Security, scroll down and click "Open Anyway", then double-click it again.

START
  Double-click "Start NFL Lines Lab.command". A Terminal window opens (that is the app running) and your
  browser opens http://127.0.0.1:5001/trading . Close the Terminal window to stop it.

  Options (run from Terminal in this folder):
      ./NFLLinesLab --no-trading     analysis site only (http://127.0.0.1:5000)
      ./NFLLinesLab --no-browser     don't open the browser
      ./NFLLinesLab refresh          pull all sources once and exit

YOUR DATA
  .env (settings), data/ (database, caches) and expert_sources.json are created in this folder, so move or
  back up the whole folder. To bring your history from another computer, copy its data/ folder and .env here.
  Kalshi private keys are stored in ~/.nflbet ; re-enter them on the Settings page on a new Mac.

The app starts in PAPER trading mode with auto-trading OFF.
