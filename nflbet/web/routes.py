import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from flask import Blueprint, abort, flash, jsonify, redirect, render_template, request, url_for

from .. import db, updates
from ..config import Config
from ..model.distribution import payout
from ..services import refresh
from ..teams import TEAMS, name

bp = Blueprint("main", __name__)
ET = ZoneInfo("America/New_York")
POST_WEEKS = {1: "Wild Card", 2: "Divisional", 3: "Conference Champ.", 4: "Pro Bowl", 5: "Super Bowl"}


# ------------------------------------------------------------------ filters
def register_filters(app):
    from .security import init_security
    init_security(app)

    def missing(x):
        return not isinstance(x, (int, float))

    @app.template_filter("spread")
    def f_spread(x):
        if missing(x):
            return "–"
        return "PK" if x == 0 else f"{x:+g}"

    @app.template_filter("odds")
    def f_odds(x):
        if missing(x):
            return "–"
        return f"{int(x):+d}"

    @app.template_filter("pct")
    def f_pct(x, digits=0):
        return "–" if missing(x) else f"{x * 100:.{digits}f}%"

    @app.template_filter("num")
    def f_num(x, digits=1):
        return "–" if missing(x) else f"{x:.{digits}f}"

    @app.template_filter("signed")
    def f_signed(x, digits=1):
        return "–" if missing(x) else f"{x:+.{digits}f}"

    @app.template_filter("et")
    def f_et(iso, fmt="%a %b %-d, %-I:%M %p ET"):
        if not iso:
            return ""
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(ET)
        return dt.strftime(fmt.replace("%-", "%#") if _windows() else fmt)

    @app.template_filter("teamname")
    def f_teamname(abbr):
        return name(abbr)

    @app.context_processor
    def inject():
        return {"current_week": db.get_meta("current_week") or {}, "week_label": week_label,
                "last_refresh": db.get_meta("last_refresh"), "refresh_running": db.get_meta("refresh_running"),
                "has_key": bool(Config.ODDS_API_KEY), "update": updates.status(), "app_version": updates.VERSION}


def _windows():
    import os
    return os.name == "nt"


def week_label(season_type, week):
    if season_type == 3:
        return POST_WEEKS.get(week, f"Postseason {week}")
    if season_type == 1:
        return f"Preseason {week}"
    return f"Week {week}"


# ------------------------------------------------------------------ helpers
def latest(table, gid, source=None):
    if source:
        return db.query_one(f"SELECT * FROM {table} WHERE game_id=? AND source=? ORDER BY fetched_at DESC LIMIT 1",
                            (gid, source))
    return db.query_one(f"SELECT * FROM {table} WHERE game_id=? ORDER BY fetched_at DESC LIMIT 1", (gid,))


def game_card(g):
    gid = g["id"]
    cons = latest("consensus", gid, "odds_api") or latest("consensus", gid) or {}
    info = db.query_one("SELECT * FROM espn_info WHERE game_id=?", (gid,)) or {}
    first = db.query_one("SELECT * FROM consensus WHERE game_id=? ORDER BY fetched_at LIMIT 1", (gid,)) or {}
    pred = db.query_one("SELECT * FROM predictions WHERE game_id=?", (gid,))
    k = latest("kalshi", gid) or {}
    pm = latest("polymarket", gid) or {}
    w = db.query_one("SELECT * FROM weather WHERE game_id=?", (gid,))
    inj_out = db.query("SELECT team, player, position, status FROM injuries WHERE game_id=? AND "
                       "(lower(status) LIKE '%out%' OR lower(status) LIKE '%doubtful%' OR lower(status) LIKE "
                       "'%reserve%')", (gid,))
    n_exp = db.query_one("SELECT COUNT(*) AS n FROM expert_picks WHERE game_id=?", (gid,))["n"]
    open_spread = info.get("open_home_spread") if info.get("open_home_spread") is not None else first.get("home_spread")
    open_total = info.get("open_total") if info.get("open_total") is not None else first.get("total")
    return {**g, "cons": cons, "info": info, "pred": pred, "kalshi": k, "poly": pm, "weather": w, "inj_out": inj_out,
            "n_experts": n_exp, "open_spread": open_spread, "open_total": open_total, "lstm": _lstm_pred(gid),
            "qb_out": [i for i in inj_out if (i["position"] or "") == "QB"]}


def _lstm_pred(gid):
    """LSTM game model's latest prediction (saved by the trading engine's scan), in home-spread terms."""
    from ..model import lstm
    p = lstm.saved_predictions().get(gid)
    if not p:
        return None
    return {**p, "home_spread": -p["margin"], "market_home_spread": -p["line"],
            "win_p": p["home_win_p"] if p["winner"] == p["home"] else 1 - p["home_win_p"]}


def available_weeks():
    return db.query("SELECT DISTINCT season, season_type, week FROM games WHERE week IS NOT NULL "
                    "ORDER BY season DESC, season_type DESC, week DESC")


# ------------------------------------------------------------------ pages
@bp.route("/")
def index():
    cw = db.get_meta("current_week") or {}
    season = request.args.get("season", type=int) or cw.get("season")
    stype = request.args.get("type", type=int) or cw.get("season_type")
    week = request.args.get("week", type=int) or cw.get("week")
    from . import weekview
    games = db.query("SELECT * FROM games WHERE season=? AND season_type=? AND week=? ORDER BY kickoff, id",
                     (season, stype, week)) if season else []
    nvs = weekview.nflverse_games(season, stype, week) if season else []
    if games:
        by_espn = {g.get("espn"): g for g in nvs}
        cards = [{**game_card(g), "linkable": True, "nv": by_espn.get(g["id"])} for g in games]
    else:       # a week the app never loaded: the nflverse schedule, lines and results
        cards = [weekview.lite_card(g) for g in nvs]
    from ..trading import strategies
    sid = request.args.get("strategy") if request.args.get("strategy") in strategies.STRATEGIES else None
    sview, ssum = weekview.strategy_view(sid, cards, season, stype, week) if sid and cards else ({}, None)
    for c in cards:
        c["strat"] = sview.get(c["id"])
    bets = []
    for c in cards:
        p = c["pred"]
        if not p or c["status"] != "pre":
            continue
        for key, label in (("ats", "Spread"), ("total", "Total"), ("ml", "Moneyline")):
            ev = p.get(f"{key}_ev")
            if ev is not None:
                bets.append({"card": c, "type": label, "pick": p[f"{key}_pick"], "ev": ev,
                             "point": p.get(f"{key}_point"), "price": p[f"{key}_price"], "book": p[f"{key}_book"]})
    bets.sort(key=lambda b: -b["ev"])
    return render_template("index.html", cards=cards, bets=bets, season=season, stype=stype, week=week,
                           seasons=weekview.seasons(), week_choices=weekview.WEEK_CHOICES, loaded=bool(games),
                           strategy=sid, ssum=ssum,
                           strategy_list=[(k, v["name"]) for k, v in strategies.STRATEGIES.items()])


@bp.route("/game/<gid>")
def game(gid):
    g = db.query_one("SELECT * FROM games WHERE id=?", (gid,))
    if not g:
        abort(404)
    card = game_card(g)
    pred = card["pred"]
    factors = json.loads(pred["factors"]) if pred and pred["factors"] else []
    detail = json.loads(pred["detail"]) if pred and pred.get("detail") else {}
    offers = detail.get("offers") or []
    books = {}
    for o in offers:
        books.setdefault(o["book"], {})[(o["market"], o["side"])] = o
    best_ev = {}
    for o in offers:
        k = (o["market"], o["side"])
        if k not in best_ev or o["ev"] > best_ev[k]:
            best_ev[k] = o["ev"]
    return render_template(
        "game.html", g=card, pred=pred, factors=factors, detail=detail, books=books, best_ev=best_ev,
        injuries=db.query("SELECT * FROM injuries WHERE game_id=? ORDER BY team, status, position", (gid,)),
        experts=db.query("SELECT * FROM expert_picks WHERE game_id=? ORDER BY source, expert", (gid,)),
        teams=TEAMS, stats=_matchup_stats(g), posts=_game_posts(gid), insider_changes=_insider_changes(g))


def _insider_changes(g):
    from ..sources import social
    try:
        return social.insider_changes(g["id"], db.query("SELECT * FROM injuries WHERE game_id=?", (g["id"],)),
                                      g.get("kickoff"))
    except Exception:  # noqa: BLE001
        return []


def _game_posts(gid):
    from ..sources import social
    try:
        return social.recent(hours=96, game_id=gid, limit=30)
    except Exception:  # noqa: BLE001 - the feed never breaks the game page
        return []


def _matchup_stats(g):
    from ..services import stats
    try:
        return stats.matchup(g)
    except Exception:  # noqa: BLE001 - a stats problem never breaks the game page
        import logging
        logging.getLogger("nflbet").exception("matchup stats failed")
        return None


@bp.route("/api/game/<gid>/series")
def game_series(gid):
    cons = db.query("SELECT fetched_at, source, home_spread, total, home_prob FROM consensus WHERE game_id=? "
                    "ORDER BY fetched_at", (gid,))
    k = db.query("SELECT fetched_at, home_prob FROM kalshi WHERE game_id=? ORDER BY fetched_at", (gid,))
    ph = db.query("SELECT ts, home_prob, fair_home_spread FROM prediction_history WHERE game_id=? ORDER BY ts", (gid,))
    info = db.query_one("SELECT open_home_spread, open_total FROM espn_info WHERE game_id=?", (gid,)) or {}

    def pts(rows, x, y):
        return [{"x": r[x], "y": r[y]} for r in rows if r[y] is not None]

    oa = [r for r in cons if r["source"] == "odds_api"]
    es = [r for r in cons if r["source"] == "espn"]
    return jsonify({
        "spread": {"Sportsbook consensus": pts(oa, "fetched_at", "home_spread"),
                   "DraftKings (ESPN)": pts(es, "fetched_at", "home_spread"),
                   "Model fair line": pts(ph, "ts", "fair_home_spread")},
        "prob": {"Sportsbooks (de-vigged)": pts(oa or es, "fetched_at", "home_prob"),
                 "Kalshi": pts(k, "fetched_at", "home_prob"),
                 "Model": pts(ph, "ts", "home_prob")},
        "total": {"Market total": pts(oa or es, "fetched_at", "total")},
        "open": info,
    })


@bp.route("/history")
def history():
    include_backfill = request.args.get("backfill", "1") == "1"
    rows = db.query(f"""
        SELECT p.*, g.season, g.season_type, g.week, g.kickoff, g.home, g.away, g.home_score, g.away_score
        FROM predictions p JOIN games g ON g.id=p.game_id
        WHERE g.status='post' AND p.su_result IS NOT NULL {'' if include_backfill else 'AND p.backfill=0'}
        ORDER BY g.season DESC, g.season_type DESC, g.week DESC, g.kickoff""")
    weeks, order = {}, []
    for r in rows:
        key = (r["season"], r["season_type"], r["week"])
        if key not in weeks:
            weeks[key] = {"season": key[0], "season_type": key[1], "week": key[2], "games": [], "backfill": True}
            order.append(key)
        weeks[key]["games"].append(r)
        if not r["backfill"]:
            weeks[key]["backfill"] = False

    def summarize(games):
        s = {"su": [0, 0, 0], "ats": [0, 0, 0], "tot": [0, 0, 0], "ats_u": 0.0, "tot_u": 0.0, "ml_u": 0.0,
             "ml_n": 0, "n": len(games)}
        for r in games:
            for key, res in (("su", r["su_result"]), ("ats", r["ats_result"]), ("tot", r["total_result"])):
                if res:
                    s[key]["WLP".index(res)] += 1
            s["ats_u"] += r["ats_units"] or 0
            s["tot_u"] += r["total_units"] or 0
            if r["ml_units"] is not None:
                s["ml_u"] += r["ml_units"]
                s["ml_n"] += 1
        # closing-line value: live picks only (backfilled picks were made AT the close, so CLV is 0 by design)
        clvs = [r[k] for r in games if not r["backfill"] for k in ("ats_clv", "total_clv") if r.get(k) is not None]
        s["clv_n"] = len(clvs)
        s["clv_avg"] = sum(clvs) / len(clvs) if clvs else None
        s["clv_pos"] = sum(1 for c in clvs if c > 0) / len(clvs) if clvs else None
        bets = sum(s["ats"]) + sum(s["tot"]) + s["ml_n"]
        s["bets"] = bets
        s["units"] = s["ats_u"] + s["tot_u"] + s["ml_u"]
        s["roi"] = s["units"] / bets if bets else None
        return s

    week_list = [{**weeks[k], "summary": summarize(weeks[k]["games"])} for k in order]
    return render_template("history.html", weeks=week_list, total=summarize(rows), include_backfill=include_backfill)


@bp.route("/sources")
def sources():
    usage = db.get_meta("odds_api_usage") or {}
    return render_template("sources.html", status=db.query("SELECT * FROM source_status ORDER BY source"),
                           usage=usage, articles=db.get_meta("expert_articles") or [], cfg=Config,
                           key_tail=Config.ODDS_API_KEY[-4:] if Config.ODDS_API_KEY else None)


# ------------------------------------------------------------------ actions
@bp.post("/refresh")
def do_refresh():
    force_odds = request.form.get("odds") == "1"
    force_exp = request.form.get("experts") == "1"
    threading.Thread(target=refresh.refresh_all, kwargs={"force_odds": force_odds, "force_experts": force_exp},
                     daemon=True).start()
    flash("Refresh started - reload in a minute." + (" (includes an Odds API pull)" if force_odds else ""))
    return redirect(request.referrer or url_for("main.index"))


# ------------------------------------------------------------------ settings
KEY_DIR = Path.home() / ".nflbet"   # private keys live outside the project (never committed)
ENVS = {"live": "LIVE", "demo": "DEMO"}


def _kalshi_status(env):
    tag = ENVS[env]
    key_id = getattr(Config, f"KALSHI_{tag}_KEY_ID", "")
    path = getattr(Config, f"KALSHI_{tag}_PRIVATE_KEY_PATH", "")
    return {"env": env, "key_id": key_id, "key_id_masked": (key_id[:4] + "…" + key_id[-4:]) if len(key_id) > 8 else key_id,
            "path": path, "pem_ok": bool(path) and Path(path).exists()}


@bp.route("/settings")
def settings():
    from flask import current_app
    trading = current_app.config.get("TRADING_ENABLED")
    mode = None
    if trading:
        from ..trading.engine import ENGINE
        mode = ENGINE.settings()
    return render_template("settings.html", odds_tail=Config.ODDS_API_KEY[-4:] if Config.ODDS_API_KEY else None,
                           usage=db.get_meta("odds_api_usage") or {}, kalshi=[_kalshi_status(e) for e in ENVS],
                           trading=trading, tmode=mode, allow_live=Config.KALSHI_ALLOW_LIVE, cfg=Config,
                           key_dir=str(KEY_DIR), social_accounts=_social_text(), x_error=db.get_meta("x_error"),
                           threads_error=db.get_meta("threads_error"))


# ------------------------------------------------------------------ tuning (model + strategies)
def _after_tuning_change(refit):
    """Re-run predictions (and a trading scan) in the background so the new numbers show up."""
    from flask import current_app
    trading = current_app.config.get("TRADING_ENABLED")

    def work():
        from ..services import context
        try:
            if refit:
                context._cache.update(key=None, ctx=None)
            refresh.recompute_consensus()
            refresh.run_predictions()
            if trading:
                from ..trading.engine import ENGINE
                ENGINE.scan()
        except Exception:  # noqa: BLE001
            import logging
            logging.getLogger("nflbet").exception("re-predict after tuning change failed")
    threading.Thread(target=work, daemon=True).start()


@bp.app_context_processor
def _setting_help():
    from markupsafe import Markup, escape
    from . import settings_help

    def help_q(scope, key):
        """Small '?' after a setting label: hover for the tooltip, click for the detailed explanation."""
        url = url_for("main.help_page") + "#" + settings_help.anchor(scope, key)
        return Markup(f'<a class="help-q" href="{url}" target="_blank" rel="noopener" '
                      f'title="{escape(settings_help.tip(scope, key))} (click for details)">?</a>')
    return {"setting_tip": settings_help.tip, "help_q": help_q}


@bp.route("/help/settings")
def help_page():
    from . import settings_help
    return render_template("help.html", sections=settings_help.sections())


@bp.route("/tuning")
def tuning_page():
    from flask import current_app
    from ..model import tuning
    from ..trading import edgecheck, strategies
    trading = current_app.config.get("TRADING_ENABLED")
    strat, stats, mode = None, {}, None
    if trading:
        from ..trading.engine import ENGINE
        strategies.migrate_from_limits(ENGINE.settings())
        strat = strategies.view()
        mode = ENGINE.settings()["mode"]
        stats = ENGINE.strategy_stats(mode)
    return render_template("tuning.html", groups=tuning.grouped(), trading=trading, strategies=strat,
                           stats=stats, mode=mode, overlays=strategies.OVERLAYS,
                           calib=db.get_meta("calibration_fit"), calib_status=db.get_meta("calibration_status") or {},
                           edge=edgecheck.view() if strat is not None else None)


@bp.post("/tuning/calibration/run")
def run_calibration():
    from flask import current_app
    if not current_app.config.get("TRADING_ENABLED"):
        abort(404)
    from ..trading import calibration
    calibration.start_background()
    flash("Calibration study started. The first run downloads every settled Kalshi NFL contract and takes about "
          "10-20 minutes; later runs only fetch new games. This page shows progress.")
    return redirect(url_for("main.tuning_page") + "#calibration")


@bp.route("/api/calibration")
def calibration_api():
    return jsonify({"status": db.get_meta("calibration_status") or {}, "fit": db.get_meta("calibration_fit")})


@bp.post("/tuning/model")
def save_tuning():
    from ..model import tuning
    try:
        _, refit = tuning.save(request.form)
    except ValueError as e:
        flash(f"Not saved: {e}")
        return redirect(url_for("main.tuning_page"))
    _after_tuning_change(bool(refit))
    flash("Model tuning saved. Predictions are being recalculated" +
          (" (distributions/Elo are being rebuilt, about 30 s)." if refit else "."))
    return redirect(url_for("main.tuning_page") + "#model")


@bp.post("/tuning/model/reset")
def reset_tuning():
    from ..model import tuning
    tuning.reset()
    _after_tuning_change(True)
    flash("Model tuning reset to defaults.")
    return redirect(url_for("main.tuning_page") + "#model")


@bp.post("/tuning/strategy/<sid>")
def save_strategy(sid):
    from flask import current_app
    if not current_app.config.get("TRADING_ENABLED"):
        abort(404)
    from ..trading import strategies
    try:
        if request.form.get("reset"):
            strategies.reset(sid)
            flash(f"{strategies.STRATEGIES[sid]['name']}: reset to defaults.")
        else:
            cur = strategies.save(sid, request.form)
            flash(f"{strategies.STRATEGIES[sid]['name']}: saved ({'ON' if cur['enabled'] else 'OFF'}).")
    except (ValueError, KeyError) as e:
        flash(f"Not saved: {e}")
    _after_tuning_change(False)
    return redirect(url_for("main.tuning_page") + f"#s-{sid}")


_SCORES = {"t": 0.0, "err": None}


@bp.route("/api/scores")
def api_scores():
    """This week's games with live scores and totals for the strip under the menu on every page.
    The ESPN scoreboard is re-read at most every 30 s (every page polls this) and saved to the games table."""
    import time
    from ..services import refresh
    if time.monotonic() - _SCORES["t"] > 30:
        _SCORES["t"] = time.monotonic()
        try:
            _wk, games, done, _data = refresh.current_scoreboard()   # moves to next week once all are final
            for g in games + done:
                refresh.upsert_game(g)
            _SCORES["err"] = None
        except Exception as e:  # noqa: BLE001  fall back to the last scores saved
            _SCORES["err"] = str(e)
    wk = db.get_meta("current_week") or {}
    q = "SELECT * FROM games WHERE season=? AND season_type=? AND week=? ORDER BY kickoff, id"
    games = db.query(q, (wk.get("season"), wk.get("season_type"), wk.get("week"))) if wk.get("week") else []
    if not games:
        now = datetime.now(timezone.utc)
        games = db.query("SELECT * FROM games WHERE kickoff>=? AND kickoff<=? ORDER BY kickoff, id",
                         ((now - timedelta(days=4)).isoformat(), (now + timedelta(days=4)).isoformat()))
    out = []
    for g in games:
        line = db.query_one("SELECT total FROM consensus WHERE game_id=? AND total IS NOT NULL AND fetched_at<=? "
                            "ORDER BY fetched_at DESC LIMIT 1", (g["id"], g["kickoff"])) or \
            db.query_one("SELECT total FROM consensus WHERE game_id=? AND total IS NOT NULL ORDER BY fetched_at "
                         "DESC LIMIT 1", (g["id"],))
        hs, as_ = g["home_score"], g["away_score"]
        pts = hs + as_ if hs is not None and as_ is not None else None
        out.append({"id": g["id"], "home": g["home"], "away": g["away"], "home_score": hs, "away_score": as_,
                    "state": g["status"], "detail": g["status_detail"], "kickoff": g["kickoff"],
                    "points": pts, "line": line["total"] if line else None})
    live = [x for x in out if x["state"] == "in"]
    return jsonify({"games": out, "live": len(live), "error": _SCORES["err"],
                    "points": sum(x["points"] or 0 for x in out if x["state"] in ("in", "post")),
                    "week": wk})


@bp.route("/api/kalshi/live")
def api_kalshi_live():
    """Live Kalshi odds for every matched game (and every contract of ?game=<id>), from the feed thread."""
    from ..trading.feed import FEED
    FEED.start(Config.KALSHI_FEED_SECONDS)       # no-op when already running
    return jsonify(FEED.view(request.args.get("game") or None))


@bp.route("/lstm")
def lstm_page():
    """LSTM game model: this week's predictions (with the insiders' effect) and the walk-forward weekly backtest."""
    from ..model import lstm
    cw = db.get_meta("current_week") or {}
    games = db.query("SELECT * FROM games WHERE season=? AND season_type=? AND week=? ORDER BY kickoff, id",
                     (cw.get("season"), cw.get("season_type"), cw.get("week"))) if cw.get("week") else []
    upcoming = [{**g, "l": _lstm_pred(g["id"])} for g in games]
    bt = db.get_meta("lstm_weekly") or {}
    weeks = sorted((bt.get("weeks") or {}).values(), key=lambda w: (w["season"], w["week"]), reverse=True)

    def rec(key, strong=None):
        sel = [g for w in weeks for g in w["games"] if strong is None or g[strong]]
        wl = [sum(g[key] == x for g in sel) for x in "WLP"]
        return {"w": wl[0], "l": wl[1], "p": wl[2], "pct": wl[0] / (wl[0] + wl[1]) if wl[0] + wl[1] else None}
    bets = [b for w in weeks for b in w["bets"]]
    dec = [g for w in weeks for g in w["games"] if g["pick_ok"] is not None]
    totals = {"weeks": len(weeks), "games": sum(w["n"] for w in weeks), "decided": len(dec),
              "winners": sum(g["pick_ok"] for g in dec), "line_winners": sum(bool(g["line_ok"]) for g in dec),
              "ats": rec("ats"), "ats_strong": rec("ats", "ats_strong"), "ou": rec("ou"), "ou_strong": rec("ou", "ou_strong"),
              "n_bets": len(bets), "staked": sum(b["cost"] for b in bets), "pnl": sum(b["pnl"] for b in bets),
              "won": sum(b["won"] for b in bets)}
    by_kind = {}
    for b in bets:
        k = by_kind.setdefault(b["kind"], {"n": 0, "staked": 0.0, "pnl": 0.0})
        k["n"], k["staked"], k["pnl"] = k["n"] + 1, k["staked"] + b["cost"], k["pnl"] + b["pnl"]
    w = lstm.weights()
    return render_template("lstm.html", upcoming=upcoming, weeks=weeks, totals=totals, by_kind=by_kind,
                           bt_ts=bt.get("ts"), model=(w or {}).get("meta") or {}, last_train=db.get_meta("lstm_last_train"),
                           pred_ts=(db.get_meta("lstm_predictions") or {}).get("ts"), torch=lstm.torch_available(),
                           rerun=db.get_meta("lstm_rerun") or {})


def _background(key, label, fn):
    """Run a long job (training, backtests) in a thread; its progress is kept in meta `key` for the page."""
    cur = db.get_meta(key) or {}
    if cur.get("state") == "running":
        flash(f"{label} is already running (started {cur.get('started', '')}).")
        return

    def go():
        db.set_meta(key, {"state": "running", "started": db.utcnow(), "msg": f"{label} started"})
        lines = []

        def logf(msg):
            lines.append(str(msg))
            db.set_meta(key, {"state": "running", "started": db.get_meta(key).get("started"), "msg": str(msg)[:300]})
        try:
            fn(logf)
            db.set_meta(key, {"state": "done", "ts": db.utcnow(), "msg": (lines[-1] if lines else "done")[:300]})
        except Exception as e:  # noqa: BLE001
            db.set_meta(key, {"state": "error", "ts": db.utcnow(), "msg": f"{type(e).__name__}: {e}"[:300]})
    threading.Thread(target=go, daemon=True, name=key).start()
    flash(f"{label} started; this page shows its progress.")


@bp.route("/lstm/rerun", methods=["POST"])
def lstm_rerun():
    """Re-run the LSTM now: add any new finished week to the weekly backtest, then retrain the live model."""
    from ..model import lstm
    if not lstm.torch_available():
        flash("The LSTM can't be retrained here: torch is not installed (pip install -r requirements-train.txt).")
        return redirect(url_for("main.lstm_page"))

    def job(logf):
        lstm.backtest_weeks(log=logf)
        lstm.train(log=logf)
    _background("lstm_rerun", "LSTM rerun (weekly backtest + retrain)", job)
    return redirect(url_for("main.lstm_page"))


@bp.route("/inplay")
def inplay_page():
    from ..model import inplay
    from ..trading import strategies
    allcfg = strategies.settings()
    models = []
    for sid, m in inplay.MODELS.items():
        bt = db.get_meta(inplay.mkey(sid, "backtest"))
        chosen = next((o for o in (bt or {}).get("options", []) if o["option"] == bt["chosen"]), None) if bt else None
        models.append({"id": sid, **{k: v for k, v in m.items() if k != "file"}, "cfg": allcfg[sid],
                       "policy": inplay.policy(allcfg[sid], sid), "trained": bool(inplay.current(m["file"])),
                       "can_train": inplay.can_train(sid), "bt": bt, "chosen": chosen})
    sel = request.args.get("m") if request.args.get("m") in inplay.MODELS else "inplay"
    return render_template("inplay.html", live=db.get_meta("inplay_live") or {}, models=models,
                           sel=next(m for m in models if m["id"] == sel),
                           status=db.get_meta("inplay_rerun") or {}, state_trained=bool(inplay.current(inplay.STATE_W)),
                           can_rerun=any(m["can_train"] for m in models),
                           auto=__import__("nflbet.trading.engine", fromlist=["x"]).ENGINE.settings()["auto"])


@bp.route("/inplay/refresh", methods=["POST"])
def inplay_refresh():
    """Re-read the live games, re-run the simulations and decisions now."""
    from ..model import inplay
    try:
        flash(f"In-game refresh: {inplay.live_step()}.")
    except Exception as e:  # noqa: BLE001
        flash(f"In-game refresh failed: {type(e).__name__}: {e}")
    return redirect(url_for("main.inplay_page"))


@bp.route("/inplay/rerun", methods=["POST"])
def inplay_rerun():
    """Download any new in-game prices, retrain, redo the Monte Carlo policy search and the 2026 backtest."""
    from ..model import inplay, lstm
    if not any(inplay.can_train(m) for m in inplay.MODELS) or (inplay.current(inplay.STATE_W) is None and not lstm.torch_available()):
        flash("The in-game models can't be retrained here: install requirements-train.txt (torch, scikit-learn).")
        return redirect(url_for("main.inplay_page"))

    def job(logf):
        inplay.collect_ticks(log_fn=logf)
        if inplay.current(inplay.STATE_W) is None:
            inplay.train_state(2025, log_fn=logf)
        inplay.run_backtest(log_fn=logf)
    _background("inplay_rerun", "In-game rerun (prices, network and trees, Monte Carlo, backtest)", job)
    return redirect(url_for("main.inplay_page"))


@bp.route("/news")
def news_page():
    from ..sources import social
    hours = request.args.get("hours", 48, type=int)
    hours = hours if hours in (12, 24, 48, 96, 168) else 48
    team = (request.args.get("team") or "").upper()
    team = team if team in TEAMS else ""
    news_only = request.args.get("news") == "1"
    posts = social.recent(hours=hours, team=team or None, news_only=news_only, limit=300)
    gids = {g for p in posts for g in (p["game_ids"] or "").split(",") if g}
    games = {g["id"]: g for g in db.query(f"SELECT id, home, away FROM games WHERE id IN ({','.join('?' * len(gids))})",
                                          tuple(gids))} if gids else {}
    return render_template("news.html", posts=posts, games=games, teams=list(TEAMS), team=team, hours=hours,
                           news_only=news_only, x_on=social.x_enabled(), threads_on=social.threads_enabled(),
                           interval=Config.SOCIAL_INTERVAL_MINUTES, last=db.get_meta("last_social_pull"))


@bp.post("/news/pull")
def pull_social_now():
    from ..sources import social
    try:
        flash("Insider posts: " + social.pull())
    except Exception as e:  # noqa: BLE001
        flash(f"Insider posts failed: {type(e).__name__}: {e}")
    return redirect(request.referrer or url_for("main.news_page"))


@bp.post("/settings/social")
def set_social():
    from ..sources import social
    tok = request.form.get("x_token", "").strip()
    key, secret = request.form.get("x_key", "").strip(), request.form.get("x_secret", "").strip()
    th = request.form.get("threads_token", "").strip()
    if request.form.get("threads_clear"):
        Config.set_env("THREADS_ACCESS_TOKEN", "")
        db.set_meta("threads_error", "")
        flash("Threads access token removed.")
    elif th:
        Config.set_env("THREADS_ACCESS_TOKEN", th)
        db.set_meta("last_threads_pull", None)
        flash("Threads access token saved to .env. The next insider pull reads Threads.")
    if request.form.get("x_clear"):
        for name in ("X_BEARER_TOKEN", "X_API_KEY", "X_API_SECRET"):
            Config.set_env(name, "")
        flash("X API credentials removed.")
    elif key and secret:
        Config.set_env("X_API_KEY", key)
        Config.set_env("X_API_SECRET", secret)
        try:
            social.x_token(force=True)
            flash("X API key and secret saved to .env and exchanged for a bearer token.")
        except Exception as e:  # noqa: BLE001
            flash(f"X API key and secret saved, but X refused them: {e}")
    elif tok:
        Config.set_env("X_BEARER_TOKEN", tok)
        flash("X API token saved to .env.")
    if "accounts" in request.form:
        n = len(social.save_accounts(request.form["accounts"]))
        flash(f"{n} insider accounts saved.")
    return redirect(url_for("main.settings") + "#social")


@bp.post("/settings/odds-key")
def set_key():
    key = request.form.get("key", "").strip()
    if key:
        Config.set_odds_key(key)
        flash("Odds API key saved to .env.")
    for name in ("ODDS_API_REGIONS", "ODDS_API_INTERVAL_MINUTES"):
        v = request.form.get(name, "").strip()
        if v:
            if name.endswith("MINUTES"):
                v = str(max(30, int(v)))
            Config.set_env(name, v if name == "ODDS_API_REGIONS" else int(v))
    return redirect(request.referrer or url_for("main.settings"))


def _drop_client(env):
    try:
        from ..trading.engine import ENGINE
        ENGINE._client.pop(env, None)
    except Exception:  # noqa: BLE001
        pass


@bp.post("/settings/kalshi/<env>")
def set_kalshi(env):
    from cryptography.hazmat.primitives import serialization
    if env not in ENVS:
        abort(404)
    tag = ENVS[env]
    key_id = request.form.get("key_id", "").strip()
    pem = request.form.get("pem_text", "").strip().encode()
    f = request.files.get("pem_file")
    if f and f.filename:
        pem = f.read().strip()
    if pem:
        try:
            serialization.load_pem_private_key(pem, password=None)
        except Exception as e:  # noqa: BLE001
            flash(f"Private key not saved: it isn't a valid unencrypted PEM private key ({type(e).__name__}).")
            return redirect(url_for("main.settings"))
        KEY_DIR.mkdir(exist_ok=True)
        path = KEY_DIR / f"kalshi_{env}.pem"
        path.write_bytes(pem + b"\n")
        Config.set_env(f"KALSHI_{tag}_PRIVATE_KEY_PATH", str(path))
    if key_id:
        Config.set_env(f"KALSHI_{tag}_KEY_ID", key_id)
    _drop_client(env)
    flash(f"Kalshi {env} credentials saved." if (pem or key_id) else "Nothing to save.")
    return redirect(url_for("main.settings"))


@bp.post("/settings/kalshi/<env>/test")
def test_kalshi(env):
    from ..trading.client import KalshiClient
    if env not in ENVS:
        abort(404)
    st = _kalshi_status(env)
    try:
        bal = KalshiClient(env, st["key_id"], st["path"]).balance()
        cash = bal.get("balance_dollars") or (bal.get("balance", 0) / 100)
        flash(f"Kalshi {env}: connected. Available balance ${float(cash):,.2f}.")
    except Exception as e:  # noqa: BLE001
        flash(f"Kalshi {env}: connection failed - {e}")
    return redirect(url_for("main.settings"))


@bp.post("/settings/kalshi/<env>/clear")
def clear_kalshi(env):
    if env not in ENVS:
        abort(404)
    tag = ENVS[env]
    path = getattr(Config, f"KALSHI_{tag}_PRIVATE_KEY_PATH", "")
    if path and Path(path).exists() and Path(path).parent == KEY_DIR:
        Path(path).unlink()
    Config.set_env(f"KALSHI_{tag}_KEY_ID", "")
    Config.set_env(f"KALSHI_{tag}_PRIVATE_KEY_PATH", "")
    if env == "live":
        Config.set_env("KALSHI_ALLOW_LIVE", False)
    _drop_client(env)
    flash(f"Kalshi {env} credentials removed.")
    return redirect(url_for("main.settings"))


@bp.post("/settings/mode")
def set_trading_mode():
    from flask import current_app
    if not current_app.config.get("TRADING_ENABLED"):
        flash("Trading mode can only be changed in the trading version (run_trading.bat).")
        return redirect(url_for("main.settings"))
    from ..trading.engine import ENGINE
    mode = request.form.get("mode", "paper")
    confirm = request.form.get("confirm", "")
    try:
        if mode == "live":
            if confirm.strip() != "LIVE":
                raise ValueError("type LIVE to confirm real-money trading")
            Config.set_env("KALSHI_ALLOW_LIVE", True)
        ENGINE.set_mode(mode, confirm)
        if mode != "live":
            Config.set_env("KALSHI_ALLOW_LIVE", False)
        flash(f"Trading mode: {mode.upper()}. Auto-trading is OFF until you turn it on in Live trading.")
    except Exception as e:  # noqa: BLE001
        if mode == "live":
            Config.set_env("KALSHI_ALLOW_LIVE", False)
        flash(f"Mode not changed: {e}")
    return redirect(url_for("main.settings"))


@bp.post("/game/<gid>/expert")
def add_expert(gid):
    g = db.query_one("SELECT * FROM games WHERE id=?", (gid,))
    team = request.form.get("pick_team")
    if not g or team not in (g["home"], g["away"]):
        abort(400)
    line = request.form.get("line", type=float)
    db.execute("""INSERT INTO expert_picks(game_id, source, expert, pick_team, pick_type, line, manual, fetched_at)
                  VALUES(?,?,?,?,?,?,1,?) ON CONFLICT(game_id, source, expert, pick_type) DO UPDATE SET
                  pick_team=excluded.pick_team, line=excluded.line, manual=1, fetched_at=excluded.fetched_at""",
               (gid, request.form.get("source") or "Manual", request.form.get("expert") or "Me", team,
                "ats" if line is not None else "su", line, db.utcnow()))
    threading.Thread(target=refresh._step, args=("Predictions", refresh.run_predictions), daemon=True).start()
    flash("Pick added; prediction updating.")
    return redirect(url_for("main.game", gid=gid))


@bp.post("/expert/<int:pid>/delete")
def del_expert(pid):
    row = db.query_one("SELECT game_id FROM expert_picks WHERE id=?", (pid,))
    db.execute("DELETE FROM expert_picks WHERE id=?", (pid,))
    return redirect(url_for("main.game", gid=row["game_id"]) if row else url_for("main.index"))


@bp.app_template_global()
def phi(price):
    return payout(price)


# ------------------------------------------------------------------ sports lead-lag (sportsbooks vs Kalshi)
SPORTS_DEFAULT = ["NFL", "NBA", "NHL", "College football", "College basketball (men)"]
_sports_job = {"running": False, "result": None, "params": None, "error": None, "at": None}


def _sports_view(a):
    """The analysis as plain rows for the template."""
    if a is None:
        return None
    out = {"notes": list(a.notes[:5]), "summary": [], "columns": [], "test": [], "trades": [], "events": len(a.events)}
    if len(a.summary):
        out["columns"] = list(a.summary.columns)
        out["summary"] = a.summary.astype(object).where(a.summary.notna(), None).to_dict("records")
    t = a.trades
    if len(t):
        for col in [c for c in t.columns if c.startswith("pnl_")]:
            x = t[col].dropna()
            if len(x):
                out["test"].append({"exit": col.replace("pnl_", "after ").replace("after result", "at the result"),
                                    "trades": len(x), "avg_cents": round(float(x.mean()) * 100, 2),
                                    "win": round(float((x > 0).mean()) * 100, 1), "total": round(float(x.sum()), 2)})
        out["trades_n"] = len(t)
    return out


@bp.route("/sports")
def sports_page():
    from .. import sports
    col = sports.collector()
    key = Config.ODDS_API_KEY
    if key and sports.resume(key):
        flash("Sports collector started again (it was running when the app last closed).")
    chosen = (col.cfg.leagues if col.cfg else None) or sports.read_json(sports.STATE_FILE).get("leagues") \
        or SPORTS_DEFAULT
    job = {**_sports_job, "view": _sports_view(_sports_job["result"])}
    return render_template("sports.html", leagues=list(sports.LEAGUES), chosen=chosen, has_key=bool(key),
                           job=job, status=_sports_status())


def _sports_status():
    from .. import sports
    s = sports.collector().state
    try:
        n = sports.counts()
    except Exception as e:  # noqa: BLE001 - e.g. the database is busy
        n = {"snapshots": "?", "games": "?", "matched": "?", "error": str(e)}
    nxt = {lg: datetime.fromtimestamp(t).strftime("%a %H:%M") for lg, t in s.get("next", {}).items()}
    return {"running": s["running"], "credits": (s.get("quota") or {}).get("remaining"), "counts": n,
            "error": s.get("error"), "next": nxt if s["running"] else {}, "log": s["log"][:80],
            "analysing": _sports_job["running"]}


@bp.route("/api/sports/status")
def sports_status():
    return jsonify(_sports_status())


@bp.post("/sports/start")
def sports_start():
    from .. import sports
    leagues = [lg for lg in request.form.getlist("leagues") if lg in sports.LEAGUES]
    if not Config.ODDS_API_KEY:
        flash("Add your Odds API key on the Settings page first.")
    elif not leagues:
        flash("Pick at least one league.")
    else:
        sports.collector().start(sports.CollectConfig(key=Config.ODDS_API_KEY, leagues=leagues))
    return redirect(url_for("main.sports_page"))


@bp.post("/sports/stop")
def sports_stop():
    from .. import sports
    sports.collector().stop()
    return redirect(url_for("main.sports_page"))


@bp.post("/sports/snapshot")
def sports_snapshot():
    from .. import sports
    leagues = [lg for lg in request.form.getlist("leagues") if lg in sports.LEAGUES]
    if not Config.ODDS_API_KEY or not leagues:
        flash("Needs the Odds API key and at least one league.")
        return redirect(url_for("main.sports_page"))
    col = sports.collector()

    def work():
        col.cfg = col.cfg or sports.CollectConfig(key=Config.ODDS_API_KEY, leagues=leagues)
        for lg in leagues:
            try:
                col.log(col.snapshot(lg))
            except Exception as e:  # noqa: BLE001
                col.log(f"{lg}: {e}")
    threading.Thread(target=work, daemon=True, name="sports-snapshot").start()
    flash(f"Taking a snapshot of {', '.join(leagues)} (1 credit each) - see the log below.")
    return redirect(url_for("main.sports_page"))


@bp.post("/sports/analyse")
def sports_analyse():
    from .. import sports
    if _sports_job["running"]:
        flash("An analysis is already running.")
        return redirect(url_for("main.sports_page"))
    lg = request.form.get("league") or "All"
    window = min(max(int(float(request.form.get("window") or 30)), 5), 120)
    gap = min(max(float(request.form.get("gap") or 3), 1), 20)
    _sports_job.update(running=True, error=None, params={"league": lg, "window": window, "gap": gap})

    def work():
        try:
            _sports_job["result"] = sports.analyse(None if lg == "All" else lg, window=window, min_gap=gap / 100)
        except Exception as e:  # noqa: BLE001
            _sports_job["error"] = f"{type(e).__name__}: {e}"
        finally:
            _sports_job.update(running=False, at=datetime.now().strftime("%a %H:%M"))
    threading.Thread(target=work, daemon=True, name="sports-analyse").start()
    return redirect(url_for("main.sports_page"))


def _social_text():
    from ..sources import social
    return social.accounts_text()
