"""nflverse game history (github.com/nflverse/nfldata): scores, closing lines, rest days, starting QBs.

Used for: the paper's line-conditional outcome distributions, Elo ratings, rest days,
starting-QB detection, and backfilling prior weeks' recommendations.
"""
import csv
import time

from ..config import Config
from ..http import get_text
from ..teams import team_abbr

URL = "https://github.com/nflverse/nfldata/raw/master/data/games.csv"
MAX_AGE_HOURS = 12


def _f(v):
    try:
        return float(v) if v not in ("", "NA", None) else None
    except ValueError:
        return None


def _i(v):
    f = _f(v)
    return int(f) if f is not None else None


def load_games(force=False):
    path = Config.NFLVERSE_CACHE
    fresh = path.exists() and (time.time() - path.stat().st_mtime) < MAX_AGE_HOURS * 3600
    if force or not fresh:
        try:
            text = get_text(URL, timeout=60)
            path.write_text(text, encoding="utf-8")
        except Exception:
            if not path.exists():
                raise
    rows = []
    with open(path, encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            rows.append({
                "game_id": r["game_id"], "season": int(r["season"]), "game_type": r["game_type"],
                "week": _i(r["week"]), "gameday": r["gameday"], "gametime": r["gametime"],
                "home": team_abbr(r["home_team"]), "away": team_abbr(r["away_team"]),
                "home_score": _i(r["home_score"]), "away_score": _i(r["away_score"]),
                "result": _f(r["result"]), "total": _f(r["total"]),
                "location": r["location"], "espn": r.get("espn") or None,
                "home_rest": _i(r["home_rest"]), "away_rest": _i(r["away_rest"]),
                "home_moneyline": _i(r["home_moneyline"]), "away_moneyline": _i(r["away_moneyline"]),
                "spread_line": _f(r["spread_line"]),
                "home_spread_odds": _i(r["home_spread_odds"]), "away_spread_odds": _i(r["away_spread_odds"]),
                "total_line": _f(r["total_line"]),
                "over_odds": _i(r["over_odds"]), "under_odds": _i(r["under_odds"]),
                "div_game": r["div_game"] == "1", "roof": r["roof"],
                "temp": _f(r["temp"]), "wind": _f(r["wind"]),
                "home_qb": r["home_qb_name"], "away_qb": r["away_qb_name"],
                "home_qb_id": r.get("home_qb_id") or None, "away_qb_id": r.get("away_qb_id") or None,
            })
    rows.sort(key=lambda g: (g["gameday"], g["gametime"] or ""))
    return rows


def starting_qbs(games):
    """Most recent starting QB per team from completed games."""
    qbs = {}
    for g in games:
        if g["result"] is None:
            continue
        if g["home_qb"]:
            qbs[g["home"]] = g["home_qb"]
        if g["away_qb"]:
            qbs[g["away"]] = g["away_qb"]
    return qbs


def by_espn_id(games):
    return {g["espn"]: g for g in games if g.get("espn")}
