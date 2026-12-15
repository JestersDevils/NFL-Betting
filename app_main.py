"""Single entry point for the packaged NFL Lines Lab.exe (also runs from source: python app_main.py).

    NFLLinesLab.exe                 analysis site + Kalshi trading screen   http://127.0.0.1:5001/trading
    NFLLinesLab.exe --no-trading    analysis site only                      http://127.0.0.1:5000
    NFLLinesLab.exe --no-browser    don't open the browser
    NFLLinesLab.exe refresh|backfill|grade    the manage.py tasks

Data (.env, data/, expert_sources.json) is kept in the folder the exe is in, so the folder can be moved or
copied anywhere. Trading starts in PAPER mode with auto-trading OFF unless your saved settings say otherwise.
"""
import os
import socket
import sys
import threading
import time
import webbrowser


def _port_busy(host, port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex((host, port)) == 0


def main(argv):
    args = [a.lower() for a in argv[1:]]
    if args and args[0] in ("refresh", "backfill", "grade"):
        import manage
        manage.main([argv[0]] + argv[1:])
        return

    trading = "--no-trading" not in args
    from nflbet.config import BASE_DIR, Config
    host = "127.0.0.1" if Config.HOST in ("0.0.0.0", "") else Config.HOST
    port = int(os.getenv("TRADING_PORT", Config.PORT + 1)) if trading else Config.PORT
    url = f"http://{host}:{port}" + ("/trading" if trading else "")

    if _port_busy(host, port):   # already running: just bring it up in the browser
        print(f"NFL Lines Lab is already running at {url}")
        if "--no-browser" not in args:
            webbrowser.open(url)
        time.sleep(2)
        return

    print(f"NFL Lines Lab {'v2 (trading)' if trading else '(analysis)'}")
    print(f"Data folder: {BASE_DIR}")
    from nflbet import updates
    if updates.VERSION:
        print(f"Version {updates.VERSION} (checks GitHub for a newer release; a banner on every page links to it)")
        updates.status()          # starts the first check in the background; prints a notice if one is found
    if trading:
        import run_trading as entry
        s = entry.ENGINE.settings()
        print(f"Trading mode: {s['mode'].upper()} · auto-trading {'ON' if s['auto'] else 'OFF'}")

        def warmup():
            from nflbet import db
            from nflbet.services import refresh
            if not db.get_meta("last_refresh"):
                refresh.refresh_all()
            entry.ENGINE.cycle()
        threading.Thread(target=warmup, daemon=True).start()
        entry.start_scheduler()
    else:
        import run as entry
        from nflbet import db
        from nflbet.services import refresh
        if Config.ENABLE_SCHEDULER:
            entry.start_scheduler()
        if not db.get_meta("last_refresh"):
            def first_run():
                from nflbet.services import backfill
                refresh.refresh_all()
                try:
                    backfill.backfill()
                except Exception as e:  # noqa: BLE001
                    print("backfill failed:", e)
            threading.Thread(target=first_run, daemon=True).start()

    if "--no-browser" not in args:
        threading.Timer(2.5, webbrowser.open, args=(url,)).start()
    print(f"Running at {url}   (close this window or press Ctrl+C to stop)")
    entry.app.run(host=Config.HOST, port=port, debug=False, use_reloader=False)


if __name__ == "__main__":
    main(sys.argv)
