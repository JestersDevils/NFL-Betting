"""Version 2: the analysis site + Kalshi trading screen at /trading.

    python run_trading.py      -> http://127.0.0.1:5001/trading

Starts in PAPER mode with auto-trading OFF. See README "Version 2" before enabling demo or live.
"""
import os
from datetime import datetime, timedelta
import threading

from nflbet import create_app, db
from nflbet.config import Config
from nflbet.services import refresh
from nflbet.trading.engine import ENGINE

app = create_app(trading=True)
PORT = int(os.getenv("TRADING_PORT", Config.PORT + 1))


def start_scheduler():
    from apscheduler.schedulers.background import BackgroundScheduler

    sched = BackgroundScheduler(daemon=True)
    if Config.ODDS_API_KEY:     # the Sports lead-lag collector, if it was running when the app last stopped
        from nflbet import sports
        try:
            sports.resume(Config.ODDS_API_KEY)
        except Exception as e:  # noqa: BLE001
            print("sports collector could not restart:", e)
    sched.add_job(refresh.refresh_all, "interval", minutes=Config.REFRESH_INTERVAL_MINUTES,
                  id="refresh", max_instances=1, coalesce=True)
    sched.add_job(ENGINE.cycle, "interval", seconds=Config.TRADING_INTERVAL_SECONDS,
                  id="trading", max_instances=1, coalesce=True)
    sched.add_job(ENGINE.maker_tick, "interval", seconds=10, id="maker_first",   # maker-first wait over -> take?
                  max_instances=1, coalesce=True)
    sched.add_job(refresh.pull_social, "interval", minutes=Config.SOCIAL_INTERVAL_MINUTES,
                  id="social", max_instances=1, coalesce=True)
    sched.add_job(refresh.retrain_lstm, "interval", hours=1, id="lstm", max_instances=1, coalesce=True,
                  next_run_time=datetime.now() + timedelta(minutes=5))   # retrains once a day, first check at start
    sched.add_job(refresh.inplay_step, "interval", seconds=Config.INPLAY_SECONDS, id="inplay",
                  max_instances=1, coalesce=True)
    sched.add_job(refresh.pull_weather_live, "interval", minutes=Config.WEATHER_LIVE_MINUTES, id="weather_live",
                  max_instances=1, coalesce=True)
    from nflbet import history
    sched.add_job(history.export_all, "interval", minutes=60, id="history", max_instances=1, coalesce=True,
                  next_run_time=datetime.now() + timedelta(minutes=2))   # price history -> data/history (Parquet)
    sched.add_job(history.compact, "interval", hours=24, id="history_compact", max_instances=1, coalesce=True,
                  next_run_time=datetime.now() + timedelta(minutes=30))
    sched.add_job(history.restore, id="history_restore", next_run_time=datetime.now())   # once: refill a new database
    from nflbet.trading.feed import FEED      # live Kalshi prices every KALSHI_FEED_SECONDS
    FEED.start(Config.KALSHI_FEED_SECONDS)
    sched.start()
    return sched


if __name__ == "__main__":
    s = ENGINE.settings()
    print(f"Trading mode: {s['mode'].upper()} · auto-trading {'ON' if s['auto'] else 'OFF'}")

    def warmup():
        if not db.get_meta("last_refresh"):
            refresh.refresh_all()
        ENGINE.cycle()

    threading.Thread(target=warmup, daemon=True).start()
    start_scheduler()
    print(f"NFL Lines Lab v2 (trading) at http://{Config.HOST}:{PORT}/trading")
    app.run(host=Config.HOST, port=PORT, debug=False, use_reloader=False)
