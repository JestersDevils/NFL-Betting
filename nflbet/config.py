import os
import shutil
import sys
from pathlib import Path

from dotenv import load_dotenv

if getattr(sys, "frozen", False):
    # packaged .exe: user files (.env, data/, expert_sources.json) live next to the exe so the folder is
    # portable; read-only resources (templates, defaults) are unpacked by PyInstaller into _MEIPASS
    BASE_DIR = Path(sys.executable).resolve().parent
    RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", BASE_DIR))
    for _name in ("expert_sources.json",):
        if not (BASE_DIR / _name).exists() and (RESOURCE_DIR / _name).exists():
            shutil.copyfile(RESOURCE_DIR / _name, BASE_DIR / _name)
else:
    BASE_DIR = Path(__file__).resolve().parent.parent
    RESOURCE_DIR = BASE_DIR
ENV_PATH = BASE_DIR / ".env"
DATA_DIR = BASE_DIR / "data"
DATA_DIR.mkdir(exist_ok=True)

load_dotenv(ENV_PATH)


def _int(name, default):
    try:
        return int(os.getenv(name, default))
    except ValueError:
        return default


class Config:
    ODDS_API_KEY = os.getenv("ODDS_API_KEY", "").strip()
    ODDS_API_REGIONS = os.getenv("ODDS_API_REGIONS", "us").strip() or "us"
    ODDS_API_INTERVAL_MINUTES = _int("ODDS_API_INTERVAL_MINUTES", 360)
    REFRESH_INTERVAL_MINUTES = _int("REFRESH_INTERVAL_MINUTES", 60)
    EXPERTS_INTERVAL_MINUTES = _int("EXPERTS_INTERVAL_MINUTES", 360)
    ENABLE_SCHEDULER = os.getenv("ENABLE_SCHEDULER", "1") == "1"
    HOST = os.getenv("HOST", "127.0.0.1")
    PORT = _int("PORT", 5000)

    # v2 trading (Kalshi). Demo and live keys are separate on Kalshi.
    KALSHI_DEMO_KEY_ID = os.getenv("KALSHI_DEMO_KEY_ID", "").strip()
    KALSHI_DEMO_PRIVATE_KEY_PATH = os.getenv("KALSHI_DEMO_PRIVATE_KEY_PATH", "").strip()
    KALSHI_LIVE_KEY_ID = os.getenv("KALSHI_LIVE_KEY_ID", "").strip()
    KALSHI_LIVE_PRIVATE_KEY_PATH = os.getenv("KALSHI_LIVE_PRIVATE_KEY_PATH", "").strip()
    KALSHI_ALLOW_LIVE = os.getenv("KALSHI_ALLOW_LIVE", "0") == "1"
    KALSHI_TAKER_FEE_RATE = float(os.getenv("KALSHI_TAKER_FEE_RATE", "0.07"))
    TRADING_INTERVAL_SECONDS = _int("TRADING_INTERVAL_SECONDS", 60)
    INPLAY_SECONDS = _int("INPLAY_SECONDS", 15)       # in-game strategy loop during games
    WEATHER_LIVE_MINUTES = _int("WEATHER_LIVE_MINUTES", 5)   # rest-of-game forecast for outdoor games in progress
    KALSHI_FEED_SECONDS = float(os.getenv("KALSHI_FEED_SECONDS", "2"))   # Kalshi feed: polling fallback interval
    KALSHI_WS_URL = os.getenv("KALSHI_WS_URL", "").strip()   # override the feed websocket (default: by trading mode)
    X_BEARER_TOKEN = os.getenv("X_BEARER_TOKEN", "").strip()       # X API v2 (optional; X bills reads)
    X_API_KEY = os.getenv("X_API_KEY", "").strip()                 # X consumer key + secret -> bearer token
    THREADS_ACCESS_TOKEN = os.getenv("THREADS_ACCESS_TOKEN", "").strip()   # Threads API (profile discovery)
    X_API_SECRET = os.getenv("X_API_SECRET", "").strip()
    SOCIAL_INTERVAL_MINUTES = _int("SOCIAL_INTERVAL_MINUTES", 5)   # Bluesky / X insider feed

    DB_PATH = DATA_DIR / "nfl.db"
    EXPERT_SOURCES_PATH = BASE_DIR / "expert_sources.json"
    NFLVERSE_CACHE = DATA_DIR / "nflverse_games.csv"
    ELO_START_SEASON = 2012
    NFLREAD_INTERVAL_MINUTES = 360      # nflverse stats via nflreadpy (current season; past seasons copied once)

    @classmethod
    def set_env(cls, name: str, value):
        """Persist a setting to .env and apply it to the running app."""
        from dotenv import set_key

        if not ENV_PATH.exists():
            ENV_PATH.write_text("")
        if isinstance(value, bool):
            text, value = ("1" if value else "0"), value
        else:
            value = str(value).strip()
            text = value
        set_key(str(ENV_PATH), name, text, quote_mode="never")
        os.environ[name] = text
        setattr(cls, name, value)

    @classmethod
    def set_odds_key(cls, key: str):
        cls.set_env("ODDS_API_KEY", key)
