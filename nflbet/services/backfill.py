"""Backfill prior weeks so the History page has a track record from day one.

Inputs available retroactively are limited to: nflverse closing consensus line/total/moneylines and
their prices, pre-game Elo (no look-ahead) and rest days. Kalshi, FPI, injuries, weather and expert
picks weren't captured for those games, so backfilled rows are flagged and shown separately.
Note: the paper's line-conditional distributions are fit on 2002-present, so backfilled seasons are
partly in-sample (as in the paper's own analysis).
"""
from datetime import datetime
from zoneinfo import ZoneInfo

from .. import db
from ..model import efficiency, predictor
from . import context, grading
from .refresh import save_prediction

POST = {"WC": 1, "DIV": 2, "CON": 3, "SB": 5}
ET = ZoneInfo("America/New_York")


def _kickoff(g):
    try:
        dt = datetime.strptime(f"{g['gameday']} {g['gametime'] or '13:00'}", "%Y-%m-%d %H:%M").replace(tzinfo=ET)
        return dt.astimezone(ZoneInfo("UTC")).isoformat()
    except ValueError:
        return f"{g['gameday']}T17:00:00+00:00"


def backfill(season=None):
    ctx = context.get()
    games = ctx["games"]
    if season is None:
        season = max(g["season"] for g in games if g["result"] is not None)
    n = 0
    for g in games:
        if g["season"] != season or g["result"] is None or g["spread_line"] is None:
            continue
        gid = g["espn"] or f"nflv:{g['game_id']}"
        existing = db.query_one("SELECT backfill FROM predictions WHERE game_id=?", (gid,))
        if existing and existing["backfill"] == 0:
            continue  # a live prediction exists - never overwrite it
        st, wk = (2, g["week"]) if g["game_type"] == "REG" else (3, POST.get(g["game_type"], g["week"]))
        row = {"id": gid, "season": g["season"], "season_type": st, "week": wk, "kickoff": _kickoff(g),
               "home": g["home"], "away": g["away"], "venue": None, "indoor": 1 if g["roof"] in ("dome", "closed") else 0,
               "neutral": 1 if g["location"] == "Neutral" else 0, "status": "post", "status_detail": "Final",
               "home_score": g["home_score"], "away_score": g["away_score"]}
        exists = db.query_one("SELECT id FROM games WHERE id=?", (gid,))
        if not exists:
            from .refresh import upsert_game
            upsert_game(row)
        offers = []
        book = "Closing consensus (nflverse)"
        offers += [{"book": book, "market": "spreads", "side": "home", "point": -g["spread_line"],
                    "price": g["home_spread_odds"] or -110},
                   {"book": book, "market": "spreads", "side": "away", "point": g["spread_line"],
                    "price": g["away_spread_odds"] or -110}]
        if g["total_line"] is not None:
            offers += [{"book": book, "market": "totals", "side": "over", "point": g["total_line"],
                        "price": g["over_odds"] or -110},
                       {"book": book, "market": "totals", "side": "under", "point": g["total_line"],
                        "price": g["under_odds"] or -110}]
        hp = None
        if g["home_moneyline"] and g["away_moneyline"]:
            offers += [{"book": book, "market": "h2h", "side": "home", "point": None, "price": g["home_moneyline"]},
                       {"book": book, "market": "h2h", "side": "away", "point": None, "price": g["away_moneyline"]}]
            from ..sources.odds_api import american_to_prob
            ph, pa = american_to_prob(g["home_moneyline"]), american_to_prob(g["away_moneyline"])
            hp = ph / (ph + pa)
        pctx = {
            "home": g["home"], "away": g["away"],
            "market_line": g["spread_line"], "market_total": g["total_line"], "market_home_prob": hp,
            "elo": ctx["pre_game"].get(g["game_id"]), "rest": (g["home_rest"], g["away_rest"]),
            "starter_qbs": {}, "injuries": [], "experts": [], "offers": offers,
            "indoor": row["indoor"] == 1,
            "efficiency": efficiency.for_game(ctx.get("efficiency"), g["game_id"], g["home"], g["away"], g["season"],
                                              g["location"] == "Neutral"),
        }
        res = predictor.predict(pctx, ctx["spread_model"], ctx["total_model"])
        if not res:
            continue
        db.execute("UPDATE predictions SET locked=0 WHERE game_id=? AND backfill=1", (gid,))
        save_prediction({"id": gid, "home": g["home"], "away": g["away"]}, res, backfill=True)
        db.execute("UPDATE predictions SET locked=1 WHERE game_id=?", (gid,))
        n += 1
    grading.grade_all()
    return f"backfilled {n} games for {season}"
