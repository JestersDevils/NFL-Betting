"""Game weather as model inputs, from one source (Open-Meteo) for training and for live use.

- Past games: Open-Meteo's historical archive at the home stadium, averaged over kickoff -30 min to +3 h, the same
  window the app's forecast uses (table weather_hist, filled once by fill_history and topped up as weeks finish).
- Upcoming games: the app's forecast in the `weather` table (refresh.pull_weather: every app refresh, at least
  daily until kickoff).
- Games in progress: the forecast for the rest of the game from now, refreshed every WEATHER_LIVE_MINUTES (5) by
  refresh.pull_weather_live, written to the same `weather` row.

Domes and closed roofs count as indoor (no wind, no rain, 70 F). Neutral-site games use nflverse's reading if
there is one, otherwise mild defaults.

Every model reads the same five inputs: vector(g) -> WX_FEATS.
"""
import logging
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import numpy as np

from .. import db

log = logging.getLogger("nflbet.wx")
ARCHIVE = "https://archive-api.open-meteo.com/v1/archive"
WX_FEATS = ("wx_dome", "wx_temp", "wx_wind", "wx_precip", "wx_snow")
INDOOR = (1.0, 70.0, 0.0, 0.0)                  # dome, temp F, wind mph, precip in
DEFAULT = (0.0, 60.0, 6.0, 0.0)                 # outdoor game with no reading
ET = ZoneInfo("America/New_York")
SCHEMA = """
CREATE TABLE IF NOT EXISTS weather_hist (
  game_id TEXT PRIMARY KEY, temp_f REAL, wind_mph REAL, gust_mph REAL, precip_in REAL, source TEXT, fetched_at TEXT);
"""
# stadiums before a move (team, last season there) -> lat, lon; current stadiums come from teams.TEAMS
MOVED = {("LV", 2019): (37.7516, -122.2005),    # Oakland Coliseum
         ("LAC", 2016): (32.7831, -117.1196),   # San Diego (Qualcomm)
         ("LAC", 2019): (33.8644, -118.2611),   # Carson (Dignity Health), 2017-19
         ("LAR", 2019): (34.0141, -118.2879)}   # LA Coliseum, 2016-19 (St. Louis before: a dome)
_HIST = {"t": None, "rows": {}}


def _schema():
    with db.connect() as c:
        c.executescript(SCHEMA)


def normalise(dome, temp, wind, precip):
    """Raw readings -> the five model inputs."""
    temp = 70.0 if temp is None else float(temp)
    wind = 0.0 if wind is None else float(wind)
    precip = 0.0 if precip is None else float(precip)
    snow = float(precip > 0.02 and temp <= 34)
    return np.array([float(dome), (temp - 60) / 20, wind / 10, min(precip / 0.25, 2.0), snow])


def indoor(g):
    return (g.get("roof") or "").lower() in ("dome", "closed")


def location(home, season):
    from ..teams import TEAMS
    for (team, last), ll in sorted(MOVED.items(), key=lambda kv: kv[0][1]):
        if team == home and season <= last:
            return ll
    t = TEAMS.get(home)
    return (t["lat"], t["lon"]) if t else None


def kickoff_utc(g):
    try:
        t = datetime.fromisoformat(f"{g['gameday']}T{g.get('gametime') or '13:00'}").replace(tzinfo=ET)
        return t.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def _hist_rows():
    if _HIST["t"] is None or (datetime.now() - _HIST["t"]).total_seconds() > 600:
        _schema()
        _HIST["rows"] = {r["game_id"]: r for r in db.query("SELECT * FROM weather_hist")}
        _HIST["t"] = datetime.now()
    return _HIST["rows"]


def raw(g, live=None):
    """(dome, temp F, wind mph, precip in) for an nflverse game dict. live: the app's `weather` row (forecast or
    in-game) for a game not finished; otherwise the archive, then nflverse's own reading."""
    if indoor(g):
        return INDOOR
    if live and g.get("result") is None:
        return (0.0, live.get("temp_f"), live.get("wind_mph"), live.get("precip_in") or 0.0)
    h = _hist_rows().get(g.get("game_id"))
    if h and h["temp_f"] is not None:
        return (0.0, h["temp_f"], h["wind_mph"], h["precip_in"] or 0.0)
    if g.get("temp") is not None or g.get("wind") is not None:
        return (0.0, g.get("temp") if g.get("temp") is not None else 60.0, g.get("wind") or 0.0, 0.0)
    if live:
        return (0.0, live.get("temp_f"), live.get("wind_mph"), live.get("precip_in") or 0.0)
    return DEFAULT


def vector(g, live=None):
    return normalise(*raw(g, live))


def live_row(espn_id):
    return db.query_one("SELECT * FROM weather WHERE game_id=?", (espn_id,)) if espn_id else None


def describe(r):
    dome, temp, wind, precip = r
    if dome:
        return "indoors"
    return f"{temp:.0f}°F, wind {wind:.0f} mph" + (f", {precip:.2f} in precipitation" if precip else "")


# ---------------------------------------------------------------- archive download
def fill_history(games, first_season=2003, log_fn=print):
    """Archive weather for every finished outdoor game from first_season that has none yet: one request per
    stadium and season. Games from the last few days wait until the archive has them."""
    from ..http import get_json
    _schema()
    have = set(_hist_rows())
    todo = defaultdict(list)
    last_ok = datetime.now(timezone.utc) - timedelta(days=6)
    for g in games:
        if g["season"] < first_season or g["game_id"] in have or indoor(g) or g.get("location") == "Neutral":
            continue
        ko = kickoff_utc(g)
        ll = location(g["home"], g["season"])
        if ko is None or ll is None or ko > last_ok:
            continue
        todo[(ll, g["season"])].append((g, ko))
    n = 0
    for (ll, season), rows in sorted(todo.items(), key=lambda kv: kv[0][1]):
        start = min(ko for _, ko in rows).date()
        end = (max(ko for _, ko in rows) + timedelta(hours=5)).date()
        try:
            data, _ = get_json(ARCHIVE, {"latitude": ll[0], "longitude": ll[1], "start_date": start.isoformat(),
                                         "end_date": end.isoformat(),
                                         "hourly": "temperature_2m,wind_speed_10m,wind_gusts_10m,precipitation",
                                         "temperature_unit": "fahrenheit", "wind_speed_unit": "mph",
                                         "precipitation_unit": "inch", "timezone": "UTC"}, timeout=60)
        except Exception as e:  # noqa: BLE001
            log_fn(f"weather archive {ll} {season}: {e}")
            continue
        h = data.get("hourly") or {}
        times = np.array([datetime.fromisoformat(t).replace(tzinfo=timezone.utc).timestamp() for t in h.get("time", [])])
        col = {k: np.array([np.nan if v is None else v for v in h.get(k, [])], dtype=float)
               for k in ("temperature_2m", "wind_speed_10m", "wind_gusts_10m", "precipitation")}
        now = db.utcnow()
        with db.connect() as c:
            for g, ko in rows:
                t0 = ko.timestamp()
                ix = (times >= t0 - 1800) & (times <= t0 + 3 * 3600)
                if not ix.any() or np.isnan(col["temperature_2m"][ix]).all():
                    continue
                c.execute("INSERT OR REPLACE INTO weather_hist VALUES (?,?,?,?,?,?,?)",
                          (g["game_id"], float(np.nanmean(col["temperature_2m"][ix])),
                           float(np.nanmean(col["wind_speed_10m"][ix])), float(np.nanmax(col["wind_gusts_10m"][ix])),
                           float(np.nansum(col["precipitation"][ix])), "Open-Meteo archive", now))
                n += 1
    _HIST["t"] = None
    log_fn(f"weather archive: {n} games added ({len(todo)} stadium-seasons)")
    return n
