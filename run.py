"""Start the website (and the background refresh scheduler).

    python run.py            -> http://127.0.0.1:5000
"""
import threading
from datetime import datetime, timedelta

from nflbet import create_app, db
from nflbet.config import Config
from nflbet.services import refresh

app = create_app()


def start_scheduler():
    from apscheduler.schedulers.background import BackgroundScheduler

    sched = BackgroundScheduler(daemon=True)
    # one job; the Odds API and expert scraping run inside it only when their own intervals are due
    sched.add_job(refresh.refresh_all, "interval", minutes=Config.REFRESH_INTERVAL_MINUTES,
                  id="refresh", max_instances=1, coalesce=True)
    sched.add_job(refresh.pull_social, "interval", minutes=Config.SOCIAL_INTERVAL_MINUTES,
                  id="social", max_instances=1, coalesce=True)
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
    if Config.ENABLE_SCHEDULER:
        start_scheduler()
    # first launch: load schedule, odds and prior weeks in the background
    if not db.get_meta("last_refresh"):
        def first_run():
            from nflbet.services import backfill
            refresh.refresh_all()
            try:
                backfill.backfill()
            except Exception as e:  # noqa: BLE001
                print("backfill failed:", e)
        threading.Thread(target=first_run, daemon=True).start()
    print(f"NFL Lines Lab running at http://{Config.HOST}:{Config.PORT}")
    app.run(host=Config.HOST, port=Config.PORT, debug=False, use_reloader=False)
