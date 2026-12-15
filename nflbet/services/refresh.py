"""Pull every source, store snapshots, then (re)predict upcoming games and grade finished ones."""
import json
import logging
import threading
import traceback
from datetime import datetime, timedelta, timezone

from .. import db
from ..config import Config
from ..model import predictor, tuning
from ..model import efficiency
from ..sources import espn, experts, kalshi, nflread, odds_api, polymarket, social, weather
from ..teams import TEAMS
from . import context, grading

log = logging.getLogger("nflbet")
LOCK = threading.Lock()


def _parse_dt(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None


def _due(meta_key, minutes):
    last = db.get_meta(meta_key)
    if not last:
        return True
    return datetime.now(timezone.utc) - _parse_dt(last) >= timedelta(minutes=minutes)


def _step(name, fn, *a, **kw):
    try:
        msg = fn(*a, **kw)
        db.set_status(name, True, msg or "ok")
        return True
    except Exception as e:  # one bad source never stops the rest
        log.warning("%s failed: %s", name, e)
        log.debug(traceback.format_exc())
        db.set_status(name, False, f"{type(e).__name__}: {e}")
        return False


# ------------------------------------------------------------------ ESPN
def upsert_game(g):
    db.execute("""
        INSERT INTO games(id, season, season_type, week, kickoff, home, away, venue, indoor, neutral,
                          status, status_detail, home_score, away_score, updated_at)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(id) DO UPDATE SET season=excluded.season, season_type=excluded.season_type,
            week=excluded.week, kickoff=excluded.kickoff, home=excluded.home, away=excluded.away,
            venue=COALESCE(excluded.venue, games.venue), indoor=excluded.indoor, neutral=excluded.neutral,
            status=excluded.status, status_detail=excluded.status_detail,
            home_score=excluded.home_score, away_score=excluded.away_score, updated_at=excluded.updated_at
    """, (g["id"], g["season"], g["season_type"], g["week"], g["kickoff"], g["home"], g["away"], g.get("venue"),
          g.get("indoor", 0), g.get("neutral", 0), g["status"], g.get("status_detail"), g.get("home_score"),
          g.get("away_score"), db.utcnow()))


def store_espn_odds(g, now):
    o = g.get("odds") or {}
    if not o or g["status"] != "pre":
        return
    book = f"{o.get('provider') or 'ESPN'} (via ESPN)"
    rows = []
    if o.get("home_spread") is not None:
        rows += [("spreads", "home", o.get("home_spread_odds") or -110, o["home_spread"]),
                 ("spreads", "away", o.get("away_spread_odds") or -110, -o["home_spread"])]
    if o.get("total") is not None:
        rows += [("totals", "over", o.get("over_odds") or -110, o["total"]),
                 ("totals", "under", o.get("under_odds") or -110, o["total"])]
    if o.get("home_ml") and o.get("away_ml"):
        rows += [("h2h", "home", o["home_ml"], None), ("h2h", "away", o["away_ml"], None)]
    with db.connect() as c:
        for m, side, price, pt in rows:
            c.execute("INSERT INTO odds_snapshots(game_id, fetched_at, book, market, outcome, price, point) "
                      "VALUES(?,?,?,?,?,?,?)", (g["id"], now, book, m, side, int(price), pt))
        hp = None
        if o.get("home_ml") and o.get("away_ml"):
            fair = odds_api.devig([odds_api.american_to_prob(o["home_ml"]), odds_api.american_to_prob(o["away_ml"])],
                                  int(tuning.get()["devig_method"]))
            hp = fair[0] if fair else None
        c.execute("INSERT INTO consensus(game_id, fetched_at, source, home_spread, total, home_prob, home_ml, "
                  "away_ml, books) VALUES(?,?,?,?,?,?,?,?,1)",
                  (g["id"], now, "espn", o.get("home_spread"), o.get("total"), hp, o.get("home_ml"), o.get("away_ml")))
        c.execute("""INSERT INTO espn_info(game_id, fetched_at, open_home_spread, open_total, espn_home_spread,
                     espn_total, home_record, away_record) VALUES(?,?,?,?,?,?,?,?)
                     ON CONFLICT(game_id) DO UPDATE SET fetched_at=excluded.fetched_at,
                       open_home_spread=COALESCE(excluded.open_home_spread, espn_info.open_home_spread),
                       open_total=COALESCE(excluded.open_total, espn_info.open_total),
                       espn_home_spread=excluded.espn_home_spread, espn_total=excluded.espn_total,
                       home_record=excluded.home_record, away_record=excluded.away_record""",
                  (g["id"], now, o.get("open_home_spread"), o.get("open_total"), o.get("home_spread"),
                   o.get("total"), g.get("home_record"), g.get("away_record")))


def current_scoreboard():
    """ESPN's scoreboard week, moved on to the next calendar week once every game in it is final: ESPN only
    switches weeks on Wednesday morning, so after Monday night it would keep showing a finished week with no
    upcoming games. Saves the week to meta current_week. Returns (week, its games, finished games skipped, data)."""
    data = espn.fetch_scoreboard()
    wk = espn.current_week(data)
    games, done = espn.parse_events(data), []
    for _ in range(3):
        if not games or any(g["status"] != "post" for g in games):
            break
        nxt = espn.adjacent_week(data, wk, 1)
        if not nxt:
            break
        try:
            nxt_games = espn.parse_events(espn.fetch_scoreboard(nxt["season"], nxt["season_type"], nxt["week"]))
        except Exception:
            break
        if not nxt_games:      # next round not scheduled yet (e.g. playoff matchups not set)
            break
        done += games
        wk, games = nxt, nxt_games
    db.set_meta("current_week", wk)
    return wk, games, done, data


def pull_espn():
    now = db.utcnow()
    wk, games, done, data = current_scoreboard()
    games = games + done
    # previous week too, so final scores land for grading
    prev = None if done else espn.adjacent_week(data, wk, -1)
    if prev:
        try:
            games += espn.parse_events(espn.fetch_scoreboard(prev["season"], prev["season_type"], prev["week"]))
        except Exception:
            pass
    for g in games:
        upsert_game(g)
        store_espn_odds(g, now)
    return f"{len(games)} games; season {wk['season']} type {wk['season_type']} week {wk['week']}"


def upcoming_games():
    return db.query("SELECT * FROM games WHERE status='pre' AND kickoff >= ? ORDER BY kickoff",
                    ((datetime.now(timezone.utc) - timedelta(hours=6)).isoformat(),))


def pull_espn_details():
    now, n = db.utcnow(), 0
    for g in upcoming_games():
        s = espn.parse_summary(espn.fetch_summary(g["id"]))
        with db.connect() as c:
            c.execute("INSERT INTO espn_info(game_id, fetched_at, fpi_home_prob) VALUES(?,?,?) "
                      "ON CONFLICT(game_id) DO UPDATE SET fpi_home_prob=excluded.fpi_home_prob, "
                      "fetched_at=excluded.fetched_at", (g["id"], now, s["fpi_home_prob"]))
            if s["injuries"]:
                _injury_news(c, g, s["injuries"], now)
                c.execute("DELETE FROM injuries WHERE game_id=?", (g["id"],))
                for i in s["injuries"]:
                    c.execute("INSERT INTO injuries(game_id, team, player, position, status, detail, fetched_at) "
                              "VALUES(?,?,?,?,?,?,?)", (g["id"], i["team"], i["player"], i["position"],
                                                        i["status"], i["detail"], now))
            w = s["weather"]
            if w and not g["indoor"]:
                existing = c.execute("SELECT source FROM weather WHERE game_id=?", (g["id"],)).fetchone()
                if not existing or existing["source"] == "ESPN":
                    c.execute("INSERT OR REPLACE INTO weather(game_id, fetched_at, source, temp_f, gust_mph, "
                              "precip_prob, description) VALUES(?,?,?,?,?,?,?)",
                              (g["id"], now, "ESPN", w["temp_f"], w["gust_mph"], w["precip_prob"], w["description"]))
        n += 1
    return f"{n} game summaries (FPI, injuries, weather)"


NEWS_STATUSES = ("out", "doubtful", "questionable", "injured reserve", "suspension")


def _injury_news(c, g, new, now):
    """Record status changes that matter (any QB change, anyone newly out/doubtful/questionable) so the
    maker strategy can stand aside while the market digests the news (adverse selection risk)."""
    old = {(r["team"], r["player"]): (r["status"] or "").lower()
           for r in c.execute("SELECT team, player, status FROM injuries WHERE game_id=?", (g["id"],))}
    if not old:
        return   # first pull for this game: nothing to compare against
    notes = []
    for i in new:
        st = (i.get("status") or "").lower()
        prev = old.get((i["team"], i["player"]))
        if prev == st:
            continue
        qb = (i.get("position") or "").upper() == "QB"
        if qb or any(k in st for k in NEWS_STATUSES):
            notes.append(f"{i['team']} {i['player']} ({i.get('position')}): {prev or 'not listed'} -> {st}")
    if notes:
        c.execute("INSERT INTO news_events(game_id, ts, kind, note) VALUES(?,?,?,?)",
                  (g["id"], now, "injury", "; ".join(notes)[:500]))


# ------------------------------------------------------------------ Odds API
def _match_game(home, away, commence):
    ko = _parse_dt(commence)
    for g in db.query("SELECT * FROM games WHERE home=? AND away=? ORDER BY kickoff DESC", (home, away)):
        if ko is None or abs(_parse_dt(g["kickoff"]) - ko) <= timedelta(days=2):
            return g
    return None


def pull_odds_api():
    if not Config.ODDS_API_KEY:
        raise RuntimeError("No Odds API key set (add it on the Sources page or in .env)")
    events, usage = odds_api.fetch_odds(Config.ODDS_API_KEY, Config.ODDS_API_REGIONS)
    db.set_meta("odds_api_usage", usage)
    db.set_meta("last_odds_pull", db.utcnow())
    now, matched = db.utcnow(), 0
    with db.connect() as c:
        for ev in events:
            home, away, commence, rows = odds_api.parse_event(ev)
            g = _match_game(home, away, commence)
            if not g or not rows:
                continue
            matched += 1
            c.execute("UPDATE games SET odds_api_id=? WHERE id=?", (ev["id"], g["id"]))
            for r in rows:
                c.execute("INSERT INTO odds_snapshots(game_id, fetched_at, book, market, outcome, price, point) "
                          "VALUES(?,?,?,?,?,?,?)", (g["id"], now, r["book"], r["market"], r["outcome"],
                                                    r["price"], r["point"]))
            T = tuning.get()
            cons = odds_api.consensus(rows, T["sharp_weight"], int(T["devig_method"]))
            bh, ba = cons["best"].get(("h2h", "home")), cons["best"].get(("h2h", "away"))
            c.execute("INSERT INTO consensus(game_id, fetched_at, source, home_spread, total, home_prob, home_ml, "
                      "away_ml, books) VALUES(?,?,?,?,?,?,?,?,?)",
                      (g["id"], now, "odds_api", cons["home_spread"], cons["total"], cons["home_prob"],
                       bh and bh["price"], ba and ba["price"], cons["books"]))
    return f"{matched}/{len(events)} events matched; credits remaining {usage.get('remaining')}"


def recompute_consensus():
    """Re-derive each upcoming game's latest Odds API consensus from its stored book prices (after the
    de-vig method or sharp-book weight changes), without spending API credits."""
    T, n = tuning.get(), 0
    for g in upcoming_games():
        last = db.query_one("SELECT id, fetched_at FROM consensus WHERE game_id=? AND source='odds_api' "
                            "ORDER BY fetched_at DESC LIMIT 1", (g["id"],))
        if not last:
            continue
        rows = db.query("SELECT book, market, outcome, price, point FROM odds_snapshots WHERE game_id=? AND "
                        "fetched_at=? AND book NOT LIKE '%(via ESPN)'", (g["id"], last["fetched_at"]))
        if not rows:
            continue
        cons = odds_api.consensus(rows, T["sharp_weight"], int(T["devig_method"]))
        db.execute("UPDATE consensus SET home_spread=?, total=?, home_prob=? WHERE id=?",
                   (cons["home_spread"], cons["total"], cons["home_prob"], last["id"]))
        n += 1
    return n


# ------------------------------------------------------------------ Polymarket (pricing only)
def pull_polymarket():
    now, matched, n_q = db.utcnow(), 0, 0
    for e in polymarket.fetch_events():
        ev = polymarket.parse_event(e)
        a, b = ev["teams"]
        if not (a and b):
            continue
        g = _match_game(b, a, ev["start"]) or _match_game(a, b, ev["start"])
        if not g or g["status"] != "pre":
            continue
        matched += 1
        ml = {q["team"]: q for q in ev["quotes"] if q["kind"] == "game"}
        hp = None
        if g["home"] in ml and ml[g["home"]]["mid"] is not None:
            hp = ml[g["home"]]["mid"]
        with db.connect() as c:
            c.execute("DELETE FROM polymarket_quotes WHERE game_id=?", (g["id"],))
            for q in ev["quotes"]:
                c.execute("INSERT INTO polymarket_quotes(game_id, fetched_at, kind, team, strike, bid, ask, mid, last, "
                          "volume, liquidity) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                          (g["id"], now, q["kind"], q["team"], q["strike"], q["bid"], q["ask"], q["mid"], q["last"],
                           q["volume"], q["liquidity"]))
                n_q += 1
            c.execute("INSERT INTO polymarket(game_id, fetched_at, home_prob, volume, slug) VALUES(?,?,?,?,?)",
                      (g["id"], now, hp, ev["volume"], ev["slug"]))
    return f"{matched} games matched, {n_q} quotes (pricing only - never traded)"


# ------------------------------------------------------------------ Kalshi
def pull_kalshi():
    events = kalshi.parse_markets(kalshi.fetch_markets())
    now, matched = db.utcnow(), 0
    for ev in events:
        a, b = list(ev["teams"])
        g = None
        for home, away in ((a, b), (b, a)):
            g = _match_game(home, away, ev["time"].isoformat() if ev["time"] else None)
            if g:
                break
        if not g:
            continue
        ph, pa = ev["teams"][g["home"]], ev["teams"][g["away"]]
        if ph + pa <= 0:
            continue
        matched += 1
        db.execute("INSERT INTO kalshi(game_id, fetched_at, home_prob, away_prob, volume, tickers) VALUES(?,?,?,?,?,?)",
                   (g["id"], now, ph / (ph + pa), pa / (ph + pa), ev["volume"], ",".join(ev["tickers"])))
    return f"{matched}/{len(events)} Kalshi game markets matched"


# ------------------------------------------------------------------ weather
def pull_weather():
    now, n = db.utcnow(), 0
    for g in upcoming_games():
        t = TEAMS.get(g["home"])
        if not t or g["indoor"] or g["neutral"] or t["roof"] == "dome":
            continue
        w = weather.forecast(t["lat"], t["lon"], g["kickoff"])
        if not w:
            continue
        n += 1
        db.execute("INSERT OR REPLACE INTO weather(game_id, fetched_at, source, temp_f, wind_mph, gust_mph, "
                   "precip_prob, precip_in, description) VALUES(?,?,?,?,?,?,?,?,?)",
                   (g["id"], now, "Open-Meteo", w["temp_f"], w["wind_mph"], w["gust_mph"], w["precip_prob"],
                    w["precip_in"], w["description"]))
    return f"{n} outdoor forecasts"


def pull_weather_live():
    """Scheduler job (every WEATHER_LIVE_MINUTES): for outdoor games in progress, the forecast for the rest of the
    game from now (Open-Meteo, now - 30 min to + 3 h), written over the pregame forecast. The in-game models read
    it on their next pass; finished games get archive readings once the archive has them (wx.fill_history)."""
    now = datetime.now(timezone.utc)
    games = db.query("SELECT * FROM games WHERE kickoff<=? AND kickoff>=? AND status!='post'",
                     ((now + timedelta(minutes=5)).isoformat(), (now - timedelta(hours=5)).isoformat()))
    n = 0
    for g in games:
        t = TEAMS.get(g["home"])
        if not t or g["indoor"] or g["neutral"] or t["roof"] == "dome":
            continue
        try:
            w = weather.forecast(t["lat"], t["lon"], now.isoformat())
        except Exception as e:  # noqa: BLE001
            log.warning("live weather %s: %s", g["id"], e)
            continue
        if not w:
            continue
        n += 1
        db.execute("INSERT OR REPLACE INTO weather(game_id, fetched_at, source, temp_f, wind_mph, gust_mph, "
                   "precip_prob, precip_in, description) VALUES(?,?,?,?,?,?,?,?,?)",
                   (g["id"], db.utcnow(), "Open-Meteo (in-game)", w["temp_f"], w["wind_mph"], w["gust_mph"],
                    w["precip_prob"], w["precip_in"], w["description"]))
    return f"{n} in-game forecasts"


def fill_weather_history():
    """Once a day: archive weather for games finished since the last run (model training data)."""
    from ..model import wx
    from . import context
    day = datetime.now(timezone.utc).date().isoformat()
    if db.get_meta("wx_hist_day") == day:
        return "already done today"
    n = wx.fill_history(context.get()["games"], log_fn=log.info)
    db.set_meta("wx_hist_day", day)
    return f"{n} games added"


# ------------------------------------------------------------------ experts
def _save_picks(picks, games_by_pair):
    now, n = db.utcnow(), 0
    with db.connect() as c:
        for p in picks:
            g = games_by_pair.get((p["home"], p["away"]))
            if not g:
                continue
            n += 1
            c.execute("""INSERT INTO expert_picks(game_id, source, expert, pick_team, pick_type, line, url, snippet,
                         manual, fetched_at) VALUES(?,?,?,?,?,?,?,?,0,?)
                         ON CONFLICT(game_id, source, expert, pick_type) DO UPDATE SET pick_team=excluded.pick_team,
                         line=excluded.line, url=excluded.url, snippet=excluded.snippet, fetched_at=excluded.fetched_at
                         WHERE expert_picks.manual=0""",
                      (g["id"], p["source"], p["expert"], p["pick_team"], p["pick_type"], p.get("line"),
                       p.get("url"), p.get("snippet"), now))
    return n


def _week_games():
    wk = db.get_meta("current_week") or {}
    return db.query("SELECT * FROM games WHERE season=? AND season_type=? AND week IN (?, ?)",
                    (wk.get("season"), wk.get("season_type"), wk.get("week"), (wk.get("week") or 0) - 1)), wk


def pull_cbs_experts():
    games, wk = _week_games()
    pairs = {(g["home"], g["away"]): g for g in games}
    picks = experts.fetch_cbs(wk.get("week") if wk.get("season_type") == 2 else None)
    return f"{_save_picks(picks, pairs)} CBS expert picks matched"


def pull_article_experts():
    games, wk = _week_games()
    upcoming = [g for g in games if g["status"] == "pre"]
    pairs = {(g["home"], g["away"]): g for g in upcoming}
    picks, visited = experts.fetch_articles(wk.get("week"), [(g["home"], g["away"]) for g in upcoming])
    db.set_meta("expert_articles", visited)
    db.set_meta("last_experts_pull", db.utcnow())
    return f"{_save_picks(picks, pairs)} picks from {len(visited)} articles"


# ------------------------------------------------------------------ predictions
def _latest_offers(game_id):
    """Each book's most recent prices."""
    return db.query("""
        SELECT o.book, o.market, o.outcome AS side, o.price, o.point FROM odds_snapshots o
        JOIN (SELECT book, MAX(fetched_at) AS ts FROM odds_snapshots WHERE game_id=? GROUP BY book) m
          ON o.book=m.book AND o.fetched_at=m.ts
        WHERE o.game_id=?""", (game_id, game_id))


def build_context(g, ctx):
    gid = g["id"]
    cons = db.query_one("SELECT * FROM consensus WHERE game_id=? AND source='odds_api' ORDER BY fetched_at DESC "
                        "LIMIT 1", (gid,)) or \
        db.query_one("SELECT * FROM consensus WHERE game_id=? ORDER BY fetched_at DESC LIMIT 1", (gid,)) or {}
    first = db.query_one("SELECT * FROM consensus WHERE game_id=? ORDER BY fetched_at LIMIT 1", (gid,)) or {}
    info = db.query_one("SELECT * FROM espn_info WHERE game_id=?", (gid,)) or {}
    k = db.query_one("SELECT * FROM kalshi WHERE game_id=? ORDER BY fetched_at DESC LIMIT 1", (gid,)) or {}
    pm = db.query_one("SELECT * FROM polymarket WHERE game_id=? ORDER BY fetched_at DESC LIMIT 1", (gid,)) or {}
    nv = ctx["by_espn"].get(gid)
    if nv and nv["game_id"] in ctx["pre_game"]:
        elo_t = ctx["pre_game"][nv["game_id"]]
    else:
        from ..model import tuning
        from ..model.elo import MEAN
        hfa = tuning.get()["elo_hfa"]
        elo_t = (ctx["ratings"].get(g["home"], MEAN), ctx["ratings"].get(g["away"], MEAN), 0 if g["neutral"] else hfa)
    open_spread = info.get("open_home_spread") if info.get("open_home_spread") is not None else first.get("home_spread")
    open_total = info.get("open_total") if info.get("open_total") is not None else first.get("total")
    return {
        "home": g["home"], "away": g["away"],
        "market_line": predictor.to_paper(cons.get("home_spread")),
        "market_total": cons.get("total"),
        "market_home_prob": cons.get("home_prob"),
        "open_line": predictor.to_paper(open_spread),
        "open_total": open_total,
        "kalshi_home_prob": k.get("home_prob"),
        "poly_home_prob": pm.get("home_prob"),
        "fpi_home_prob": info.get("fpi_home_prob"),
        "elo": elo_t,
        "injuries": social.merge_injuries(gid, db.query("SELECT * FROM injuries WHERE game_id=?", (gid,)),
                                          g.get("kickoff")),
        "starter_qbs": ctx["starter_qbs"],
        "rest": (nv["home_rest"], nv["away_rest"]) if nv else None,
        "weather": db.query_one("SELECT * FROM weather WHERE game_id=?", (gid,)),
        "indoor": bool(g["indoor"]) or TEAMS.get(g["home"], {}).get("roof") == "dome",
        "experts": db.query("SELECT * FROM expert_picks WHERE game_id=?", (gid,)),
        "efficiency": efficiency.for_game(ctx.get("efficiency"), nv["game_id"] if nv else None, g["home"], g["away"],
                                          g.get("season"), bool(g.get("neutral"))),
        "offers": _latest_offers(gid),
    }


def _bet_cols(bet, home, away):
    if not bet:
        return None, None, None, None, None
    side = bet["side"]
    pick = home if side == "home" else away if side == "away" else side
    return pick, bet.get("point"), bet.get("price"), bet.get("book"), bet["ev"]


def save_prediction(g, res, backfill=False):
    now = db.utcnow()
    ats = _bet_cols(res.get("ats_bet"), g["home"], g["away"])
    tot = _bet_cols(res.get("total_bet"), g["home"], g["away"])
    ml = _bet_cols(res.get("ml_bet"), g["home"], g["away"])
    detail = {k: res.get(k) for k in ("offers", "injury_notes", "total_notes", "band", "total_band",
                                       "ats_best", "total_best", "ml_best")}
    vals = (g["id"], now, now, 1 if backfill else 0, res["home_prob"], res["pick_team"], res["confidence"],
            res["median_margin"], res["band"][0], res["band"][1], res["fair_home_spread"], res["market_home_spread"],
            *ats, res.get("market_total"), res.get("fair_total"), *tot, ml[0], ml[2], ml[3], ml[4],
            json.dumps(res["factors"]), json.dumps(detail, default=str))
    db.execute("""
        INSERT INTO predictions(game_id, created_at, updated_at, backfill, home_prob, pick_team, confidence,
            median_margin, band_lo, band_hi, fair_home_spread, market_home_spread,
            ats_pick, ats_point, ats_price, ats_book, ats_ev, market_total, fair_total,
            total_pick, total_point, total_price, total_book, total_ev, ml_pick, ml_price, ml_book, ml_ev,
            factors, detail)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(game_id) DO UPDATE SET updated_at=excluded.updated_at, home_prob=excluded.home_prob,
            pick_team=excluded.pick_team, confidence=excluded.confidence, median_margin=excluded.median_margin,
            band_lo=excluded.band_lo, band_hi=excluded.band_hi, fair_home_spread=excluded.fair_home_spread,
            market_home_spread=excluded.market_home_spread, ats_pick=excluded.ats_pick,
            ats_point=excluded.ats_point, ats_price=excluded.ats_price, ats_book=excluded.ats_book,
            ats_ev=excluded.ats_ev, market_total=excluded.market_total, fair_total=excluded.fair_total,
            total_pick=excluded.total_pick, total_point=excluded.total_point, total_price=excluded.total_price,
            total_book=excluded.total_book, total_ev=excluded.total_ev, ml_pick=excluded.ml_pick,
            ml_price=excluded.ml_price, ml_book=excluded.ml_book, ml_ev=excluded.ml_ev,
            factors=excluded.factors, detail=excluded.detail
        WHERE predictions.locked=0
    """, vals)
    if not backfill:
        db.execute("INSERT INTO prediction_history(game_id, ts, home_prob, fair_home_spread) VALUES(?,?,?,?)",
                   (g["id"], now, res["home_prob"], res["fair_home_spread"]))


def run_predictions():
    ctx = context.get()
    now = datetime.now(timezone.utc)
    # lock everything that has kicked off: the recorded pick is what you could have bet
    for g in db.query("SELECT id, kickoff FROM games WHERE status != 'pre'"):
        db.execute("UPDATE predictions SET locked=1 WHERE game_id=?", (g["id"],))
    n = 0
    for g in upcoming_games():
        if _parse_dt(g["kickoff"]) <= now:
            continue
        res = predictor.predict(build_context(g, ctx), ctx["spread_model"], ctx["total_model"])
        if res:
            save_prediction(g, res)
            n += 1
    return f"{n} games predicted"


# ------------------------------------------------------------------ orchestration
def refresh_all(force_odds=False, force_experts=False):
    if not LOCK.acquire(blocking=False):
        return "refresh already running"
    try:
        db.set_meta("refresh_running", True)
        if force_odds or _due(nflread.STAMP, Config.NFLREAD_INTERVAL_MINUTES):
            if nflread.available():
                _step("nflverse stats (nflreadpy)", nflread.sync)
            else:
                db.set_status("nflverse stats (nflreadpy)", False, "nflreadpy is not installed: pip install nflreadpy")
        _step("nflverse + model", lambda: (context.get(), "distributions, Elo and rest days loaded")[1])
        _step("ESPN scoreboard", pull_espn)
        if Config.ODDS_API_KEY and (force_odds or _due("last_odds_pull", Config.ODDS_API_INTERVAL_MINUTES)):
            _step("The Odds API", pull_odds_api)
        elif not Config.ODDS_API_KEY:
            db.set_status("The Odds API", False, "No API key set - add it on the Sources page")
        _step("ESPN details (FPI, injuries)", pull_espn_details)
        _step("Kalshi", pull_kalshi)
        _step("Polymarket (pricing only)", pull_polymarket)
        _step("Weather (Open-Meteo)", pull_weather)
        _step("Insider posts (Bluesky / X)", social.pull)
        if force_experts or _due("last_experts_pull", Config.EXPERTS_INTERVAL_MINUTES):
            _step("CBS expert picks", pull_cbs_experts)
            _step("Expert articles", pull_article_experts)
        _step("Predictions", run_predictions)
        _step("Grading", grading.grade_all)
        db.set_meta("last_refresh", db.utcnow())
        return "done"
    finally:
        db.set_meta("refresh_running", False)
        LOCK.release()


def pull_social():
    """Scheduler job (every SOCIAL_INTERVAL_MINUTES): insider posts only, outside the hourly refresh lock."""
    if _step("Insider posts (Bluesky / X)", social.pull) and social.LAST_CHANGED:
        # a player's status moved: re-price the site's picks now (the trading engine re-reads every minute)
        _step("Predictions", run_predictions)


def retrain_lstm():
    """Scheduler job (hourly; does the work once a day): extend the LSTM weekly backtest with the newest finished
    week and retrain the live LSTM on every game played. Its predictions are re-run every engine scan (every
    minute) with the current lines and the insiders' latest injury statuses."""
    from ..model import lstm
    _step("Weather archive (finished games)", fill_weather_history)
    _step("LSTM daily retrain", lstm.daily)


def inplay_step():
    """Scheduler job (every INPLAY_SECONDS): the in-game strategy's pass over games in progress."""
    from ..model import inplay
    try:
        inplay.live_step()
    except Exception as e:  # noqa: BLE001
        log.warning("in-game step failed: %s", e)
        db.set_meta("inplay_live", {**(db.get_meta("inplay_live") or {}), "error": f"{type(e).__name__}: {e}",
                                    "ts": db.utcnow()})
