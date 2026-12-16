"""This week tab: any season and week (the app's own games when it has loaded that week, otherwise the nflverse
schedule with closing lines and results), and any strategy's view of every game: its call, what it would buy now,
its backtest trades for past weeks, the orders it placed and their P&L."""
import threading
import time
from datetime import datetime, timezone

from .. import db

# app (season_type, week) <-> nflverse week; postseason week 4 is the Pro Bowl (no games)
POST_TO_NFLV = {1: 19, 2: 20, 3: 21, 5: 22}
WEEK_CHOICES = [(2, w) for w in range(1, 19)] + [(3, w) for w in (1, 2, 3, 5)]
_CACHE = {}


def _cached(key, fn, ttl=3600):
    hit = _CACHE.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    v = fn()
    _CACHE[key] = (time.time(), v)
    return v


def _ctx():
    from ..services import context
    return context.get()


def seasons():
    return sorted({g["season"] for g in _ctx()["games"]}, reverse=True)


def nflv_week(stype, week):
    return week if stype == 2 else POST_TO_NFLV.get(week) if stype == 3 else None


def nflverse_games(season, stype, week):
    w = nflv_week(stype, week)
    if w is None:
        return []
    return sorted((g for g in _ctx()["games"] if g["season"] == season and g["week"] == w),
                  key=lambda g: (g["gameday"], g.get("gametime") or "", g["game_id"]))


def _ml_prob(home_ml, away_ml):
    def imp(o):
        return 100 / (o + 100) if o > 0 else -o / (-o + 100)
    if home_ml is None or away_ml is None:
        return None
    h, a = imp(home_ml), imp(away_ml)
    return h / (h + a)


def lite_card(nv):
    """A game the app never loaded: nflverse schedule, closing lines, result and archive / forecast weather."""
    from ..model import wx
    ko = wx.kickoff_utc(nv)
    done = nv.get("result") is not None
    live = wx.live_row(nv.get("espn")) if not done else None
    dome, temp, wind, precip = wx.raw(nv, live)
    weather = None if dome else {"temp_f": temp, "wind_mph": wind,
                                 "description": (f"{precip:.2f} in precipitation" if precip else ""), "precip_prob": None}
    line = nv.get("spread_line")
    return {"id": nv.get("espn") or nv["game_id"], "linkable": False, "nv": nv, "home": nv["home"], "away": nv["away"],
            "kickoff": ko.isoformat().replace("+00:00", "Z") if ko else nv["gameday"], "status": "post" if done else "pre",
            "status_detail": None, "home_score": nv.get("home_score"), "away_score": nv.get("away_score"),
            "cons": {"home_spread": None if line is None else -line, "total": nv.get("total_line"),
                     "home_prob": _ml_prob(nv.get("home_moneyline"), nv.get("away_moneyline")), "source": "nflverse"},
            "info": {}, "pred": None, "kalshi": {}, "poly": {}, "weather": weather, "indoor": bool(dome),
            "inj_out": [], "qb_out": [], "n_experts": 0, "open_spread": None, "open_total": None, "lstm": None}


# ---------------------------------------------------------------- strategy views
def _engine():
    from flask import current_app
    if not current_app.config.get("TRADING_ENABLED"):
        return None
    try:
        from ..trading.engine import ENGINE
        return ENGINE
    except Exception:  # noqa: BLE001
        return None


def _wl(x):
    return {"W": "won", "L": "lost", "P": "push"}.get(x, x)


_OOS_LOCK = threading.Lock()


def compute_matchup_oos():
    """The matchup model's out-of-sample calls for every game since 2014 (slow: about a minute), saved daily."""
    from ..model import matchup
    if not _OOS_LOCK.acquire(blocking=False):
        return None
    try:
        m, _ = matchup.get(_ctx()["games"])
        oos = {gid: {"ps": float(r["ps"]), "pt": float(r["pt"])} for gid, r in (m.oos(first_test=2014) if m else {}).items()}
        db.set_meta("matchup_oos", {"day": datetime.now(timezone.utc).date().isoformat(), "oos": oos})
        _CACHE.pop("matchup_oos", None)
        return len(oos)
    finally:
        _OOS_LOCK.release()


def _matchup_oos():
    """Saved out-of-sample calls; refreshed in the background once a day (the page never waits for it)."""
    saved = _cached("matchup_oos", lambda: db.get_meta("matchup_oos") or {}, ttl=300)
    if saved.get("day") != datetime.now(timezone.utc).date().isoformat():
        threading.Thread(target=compute_matchup_oos, daemon=True).start()
    return saved.get("oos") or {}


def _matchup_now(nv):
    """Matchup model's misses for an upcoming game with today's injury report."""
    from ..model import matchup
    m, fit = matchup.get(_ctx()["games"])
    if not m or not fit or not nv.get("espn"):
        return None
    inj = db.query("SELECT team, player, position, status FROM injuries WHERE game_id=?", (nv["espn"],))
    depth = {}
    for r in db.query("SELECT team, gsis_id FROM nflv_depth WHERE pos='QB' ORDER BY team, rank"):
        depth.setdefault(r["team"], []).append(r["gsis_id"])
    f = matchup.upcoming_features(m, nv, inj, depth)
    return None if not f else m.predict(f, fit)


def _calls(sid, c, nv, season, stype, week):
    """What the strategy says about this game (list of short lines)."""
    out = []
    home, away = c["home"], c["away"]
    line, tline = (nv or {}).get("spread_line"), (nv or {}).get("total_line")
    res, tot = (nv or {}).get("result"), (nv or {}).get("total")
    if sid in ("ev_model", "combo", "maker", "longshot") and c.get("pred"):
        p = c["pred"]
        hp = p["home_prob"] if p["pick_team"] == home else 1 - p["home_prob"]
        out.append(f"model: {p['pick_team']} {hp * 100:.0f}%, fair line {home} {p['fair_home_spread']:+.1f}")
    if sid == "lstm":
        g = None
        for wk in ((db.get_meta("lstm_weekly") or {}).get("weeks") or {}).values():
            g = next((x for x in wk["games"] if nv and x["game_id"] == nv["game_id"]), g)
        if g:
            out.append(f"walk-forward: {g['pick']} {max(g['home_win_p'], 1 - g['home_win_p']) * 100:.0f}% "
                       f"({'right' if g['pick_ok'] else 'wrong' if g['pick_ok'] is False else '–'}); "
                       f"ATS {g['ats_side']} {_wl(g['ats'])}; {g['ou_side']} {_wl(g['ou'])}")
            out.append(f"margin {g['d_margin']:+.1f}, total {g['d_total']:+.1f} vs the line")
        elif c.get("lstm"):
            l = c["lstm"]
            out.append(f"{l['winner']} {l['win_p'] * 100:.0f}% · {home} {l['home_spread']:+.1f} · O/U {l['total']:.1f}")
    if sid == "matchup" and nv:
        r = _matchup_oos().get(nv["game_id"])
        ps, pt = (r["ps"], r["pt"]) if r else ((_matchup_now(nv) or (None, None)) if res is None else (None, None))
        if ps is not None:
            side = home if ps > 0 else away
            txt = f"spread miss {ps:+.1f} ({side}), total miss {pt:+.1f} ({'over' if pt > 0 else 'under'})"
            if res is not None and line is not None:
                ats = (res - line) * (1 if ps > 0 else -1)
                ou = (tot - tline) * (1 if pt > 0 else -1) if tot is not None and tline is not None else 0
                txt += f" · ATS {'won' if ats > 0 else 'lost' if ats < 0 else 'push'}, O/U {'won' if ou > 0 else 'lost' if ou < 0 else 'push'}"
            out.append(("out of sample: " if r else "now: ") + txt)
    if sid.startswith("inplay"):
        from ..model import inplay
        bt = db.get_meta(inplay.mkey(sid, "backtest")) or {}
        if nv and season == 2026 and stype == 2:
            wk = next((w for w in bt.get("weeks", []) if w["week"] == week), None)
            g = next((x for x in (wk or {}).get("games", []) if x["game"] == f"{away} @ {home}"), None)
            if g:
                tr = "; ".join(f"{t['when']} {t['kind']} {t['action']} @ {t['price']}" for t in g["trades"]) or "no trades"
                out.append(f"backtest ({bt.get('chosen', '').replace('_', ' ')}): {tr} → {g['pnl']:+.2f}")
        for lg in (db.get_meta("inplay_live") or {}).get("games", []):
            if lg["id"] == c["id"]:
                for k in lg["contracts"]:
                    d = (k.get("models") or {}).get(sid)
                    if d:
                        out.append(f"live {k['what']}: p {d['p'] * 100:.0f}% · {d['action']}{' ' + d['side'] if d['side'] else ''}")
    return out


def strategy_view(sid, cards, season, stype, week):
    """card id -> {calls, cands, orders, pnl}; plus a summary for the week."""
    from ..trading import strategies
    eng = _engine()
    mode = eng.settings()["mode"] if eng else None
    ids = [c["id"] for c in cards]
    orders, closed, cands = {}, {}, {}
    if ids:
        q = ",".join("?" * len(ids))
        for o in db.query(f"SELECT * FROM trade_orders WHERE game_id IN ({q}) AND COALESCE(strategy, 'ev_model')=?"
                          + (" AND mode=?" if mode else "") + " ORDER BY id", (*ids, sid, *((mode,) if mode else ()))):
            orders.setdefault(o["game_id"], []).append(o)
    if eng:
        try:
            for r in eng.closed_trades():
                if r.get("game_id") in ids and (r.get("strategy") or "ev_model") == sid:
                    closed.setdefault(r["game_id"], []).append(r)
        except Exception:  # noqa: BLE001
            pass
        for o in eng.opps:
            if o.get("strategy") == sid and o.get("game_id") in ids:
                cands.setdefault(o["game_id"], []).append(o)
    out, tot = {}, {"orders": 0, "filled": 0, "pnl": 0.0, "closed": 0, "cands": 0}
    for c in cards:
        nv = c.get("nv")
        os_ = orders.get(c["id"], [])
        cl = closed.get(c["id"], [])
        cd = sorted(cands.get(c["id"], []), key=lambda o: -(o.get("ev") or 0))[:4]
        out[c["id"]] = {
            "calls": _calls(sid, c, nv, season, stype, week),
            "cands": [f"{o['side']} {o['description']} @ {o['price']:.2f} · EV {o['ev'] * 100:+.0f}%" for o in cd],
            "orders": [f"{o['side']} {o['description']} x{int(o['fill_count'] or 0)}/{o['count']} @ {o['price'] or 0:.2f} ({o['status']})"
                       for o in os_],
            "pnl": round(sum(r["pnl"] for r in cl), 2) if cl else None}
        tot["orders"] += len(os_)
        tot["filled"] += sum(1 for o in os_ if (o["fill_count"] or 0) > 0)
        tot["closed"] += len(cl)
        tot["pnl"] += sum(r["pnl"] for r in cl)
        tot["cands"] += len(cands.get(c["id"], []))
    spec = strategies.STRATEGIES[sid]
    cfg = strategies.settings()[sid]
    tot.update(name=spec["name"], summary=spec["summary"], enabled=cfg["enabled"], mode=mode,
               kinds=[strategies.KIND_LABELS[k] for k in strategies.KIND_LABELS if strategies.kind_on(cfg, k)],
               week_note=_week_note(sid, season, stype, week))
    return out, tot


def _week_note(sid, season, stype, week):
    """The strategy's backtest result for the whole week, when it has one."""
    if sid == "lstm":
        wk = ((db.get_meta("lstm_weekly") or {}).get("weeks") or {}).get(f"{season}-{week:02d}") if stype == 2 else None
        if wk:
            return (f"walk-forward backtest: winners {wk['winners']}/{wk['decided']} (favourite {wk['line_winners']}), "
                    f"ATS {wk['ats']}, O/U {wk['ou']}, Kalshi {wk['n_bets']} buys {wk['pnl']:+.2f} on {wk['staked']:.2f}")
    if sid.startswith("inplay") and season == 2026 and stype == 2:
        from ..model import inplay
        bt = db.get_meta(inplay.mkey(sid, "backtest")) or {}
        wk = next((w for w in bt.get("weeks", []) if w["week"] == week), None)
        if wk:
            return (f"backtest ({bt['chosen'].replace('_', ' ')}): {wk['opens']} opens, {wk['closes']} closes, "
                    f"{wk['reverses']} reversals, {wk['pnl']:+.2f} on {wk['staked']:.2f}")
    return None
