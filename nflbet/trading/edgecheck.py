"""Edge check: how much of a disagreement with Kalshi has been real, per bet type and time to kickoff.

The strategies that price contracts from the sportsbook line (the paper's F at the consensus spread / total, the
de-vigged moneyline, and the models that shift them) claim an edge whenever their probability differs from Kalshi's.
This measures, on every settled contract of the calibration study, how much of that difference showed up in results:

    result - kalshi mid  =  L * (sportsbook probability - kalshi mid) + noise          (least squares, no intercept)

L = 1: the sportsbook probability was right and Kalshi wrong; L = 0: the difference was worth nothing; L < 0: Kalshi
was right and then some. Contracts of one game share an outcome, so the standard error is clustered by game.

    weight = L - 1 standard error, kept within 0..1

is the part that is proven rather than guessed, and strategies price at  mid + weight * (p - mid).

Out of sample:
  * the distributions are fit only on seasons before the first Kalshi season in the study;
  * view() also reports the weight each season would have given the other one, and what trading at that weight did.
Known flattering bias: past sportsbook prices are nflverse CLOSING lines, not known yet days before kickoff, so the
longer horizons overstate the sportsbook side. Weights beyond CAP_H hours are therefore capped at the CAP_H weight.
"""
import logging
import math
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from .. import db
from ..model import tuning
from ..model.distribution import LineConditionalModel
from . import markets

log = logging.getLogger("nflbet.edgecheck")
ET = ZoneInfo("America/New_York")
META = "edge_check"
KINDS = ("game", "spread", "total")
HORIZONS = (168, 72, 24, 6, 2, 0.5)
BAND = (0.10, 0.90)          # contracts priced outside this are left out (tails carry little information here)
CAP_H = 6
MIN_GAMES = 100              # fewer games than this at a horizon: not measured
TRADE_EDGES = (0.0, 0.03)    # edges after the taker fee shown in the trading test

# December 2026 study (493 games, 2025-26), used until the app has run its own.
DEFAULT = {
    "game": [(168, 0.57), (72, 0.74), (24, 0.47), (6, 0.90), (2, 0.64), (0.5, 0.45)],
    "spread": [(72, 0.0), (24, 0.0), (6, 0.0), (2, 0.0), (0.5, 0.0)],
    "total": [(72, 0.23), (24, 0.23), (6, 0.23), (2, 0.03), (0.5, 0.0)],
}


def _implied(american):
    return 100 / (american + 100) if american > 0 else -american / (-american + 100)


def _strike(ticker, kind, season):
    """Half-point strike from the ticker's number. Kalshi numbered 2025 contracts by the points below the strike
    (45 = over 45.5) and has numbered them by the points needed since 2026 (45 = 45 or more, over 44.5)."""
    if kind == "game":
        return None
    m = re.search(r"(\d+)$", ticker)
    if not m:
        return None
    return int(m.group(1)) + (0.5 if season <= 2025 else -0.5)


def _teams(event):
    from ..teams import team_abbr
    tail = event.rsplit("-", 1)[-1][7:]
    for i in (2, 3, 4):
        a, b = team_abbr(tail[:i]), team_abbr(tail[i:])
        if a and b and a != b:
            return a, b
    return None


def _team(ticker):
    from ..teams import team_abbr
    return team_abbr(re.sub(r"\d+$", "", ticker.rsplit("-", 1)[-1]))


def observations(games):
    """[(kind, horizon, season, game_id, bid, ask, result, sportsbook p)] for every contract that can be matched."""
    obs = db.query("SELECT * FROM calib_obs WHERE result IS NOT NULL AND bid IS NOT NULL AND ask IS NOT NULL")
    if not obs:
        return []
    first = min(r["season"] for r in obs)
    t = tuning.get()
    kw = dict(bandwidth=float(t["kde_bandwidth"]), min_stratum=int(t["min_stratum"]),
              first_season=int(t["first_season"]), ci_gate=bool(t["ci_gate"]))
    train = [g for g in games if g["season"] < first and g["result"] is not None]
    sm = LineConditionalModel("spread", **kw).fit(train)
    tm = LineConditionalModel("total", **kw).fit(train)
    if not sm.fitted or not tm.fitted:
        return []
    idx = {(g["gameday"], frozenset((g["home"], g["away"]))): g for g in games if g["season"] >= first}
    out, cache = [], {}
    for r in obs:
        key = r["ticker"]
        if key not in cache:
            cache[key] = None
            pair = _teams(r["event"])
            day = datetime.fromisoformat(r["kickoff"]).astimezone(ET).date().isoformat()
            g = idx.get((day, frozenset(pair))) if pair else None
            if g:
                p = None
                if r["kind"] == "game":
                    if g["home_moneyline"] and g["away_moneyline"]:
                        h, a = _implied(g["home_moneyline"]), _implied(g["away_moneyline"])
                        p = h / (h + a) if _team(key) == g["home"] else a / (h + a)
                elif g["spread_line"] is not None and g["total_line"] is not None:
                    c = {"kind": r["kind"], "team": _team(key), "strike": _strike(key, r["kind"], r["season"])}
                    if c["strike"] is not None and (c["team"] or r["kind"] == "total"):
                        p = markets.yes_probability(c, g["home"], lambda x: sm.cdf(x, g["spread_line"]),
                                                    lambda x: tm.cdf(x, g["total_line"]))
                if p is not None:
                    cache[key] = (g["game_id"], p)
        if cache[key]:
            gid, p = cache[key]
            if BAND[0] <= (r["bid"] + r["ask"]) / 2 <= BAND[1]:
                out.append((r["kind"], r["horizon"], r["season"], gid, r["bid"], r["ask"], float(r["result"]), p))
    return out


def slope(rows):
    """-> (L, clustered standard error, games) or None."""
    pts = [(gid, p - (b + a) / 2, y - (b + a) / 2) for _, _, _, gid, b, a, y, p in rows]
    n, d = len({g for g, _, _ in pts}), sum(x * x for _, x, _ in pts)
    if n < 2 or d <= 0:
        return None
    lam = sum(x * y for _, x, y in pts) / d
    cl = {}
    for g, x, y in pts:
        cl[g] = cl.get(g, 0.0) + x * (y - lam * x)
    return lam, math.sqrt(sum(v * v for v in cl.values()) * n / (n - 1)) / d, n


def proven(fit):
    """The share of a claimed edge to count: the slope less one standard error, within 0..1."""
    return 0.0 if fit is None else min(max(fit[0] - fit[1], 0.0), 1.0)


def trades(rows, weight, min_edge, rate):
    """Buy every side whose (weighted) edge after the taker fee beats min_edge, hold to settlement.
    -> {n, games, pnl per contract, se} (se clustered by game)."""
    res = []
    for _, _, season, gid, b, a, y, p in rows:
        m = (a + b) / 2
        q = m + (weight[season] if isinstance(weight, dict) else weight) * (p - m)
        fa, fb = rate * a * (1 - a), rate * b * (1 - b)
        if q - a - fa > min_edge:
            res.append((gid, y - a - fa))
        if b - q - fb > min_edge:
            res.append((gid, b - y - fb))
    n = len({g for g, _ in res})
    if n < 2:
        return {"n": len(res), "games": n, "pnl": None, "se": None}
    mu = sum(x for _, x in res) / len(res)
    cl = {}
    for g, x in res:
        cl[g] = cl.get(g, 0.0) + x - mu
    return {"n": len(res), "games": n, "pnl": mu, "se": math.sqrt(sum(v * v for v in cl.values()) * n / (n - 1)) / len(res)}


def study(games=None):
    """Measure, store and return the weights. Run after every calibration study."""
    if games is None:
        from ..services import context
        games = context.get()["games"]
    obs = observations(games)
    if not obs:
        return None
    rate = tuning.get()["kalshi_fee_rate"]
    seasons = sorted({r[2] for r in obs})
    out = {"ts": db.utcnow(), "games": len({r[3] for r in obs}), "n": len(obs), "seasons": seasons, "kinds": {}}
    for kind in KINDS:
        lines = []
        for h in HORIZONS:
            rows = [r for r in obs if r[0] == kind and r[1] == h]
            f = slope(rows)
            if f is None or f[2] < MIN_GAMES:
                continue
            item = {"h": h, "slope": f[0], "se": f[1], "games": f[2], "weight": proven(f), "tests": []}
            # each season traded with the weight measured on the other seasons only
            other = {s: proven(slope([r for r in rows if r[2] != s])) for s in seasons}
            for e in TRADE_EDGES:
                item["tests"].append({"edge": e, "raw": trades(rows, 1.0, e, rate),
                                      "checked": trades(rows, other, e, rate) if len(seasons) > 1 else None})
            lines.append(item)
        cap = next((x["weight"] for x in lines if x["h"] == CAP_H), 0.0)
        for x in lines:
            if x["h"] > CAP_H:
                x["weight"] = min(x["weight"], cap)
        out["kinds"][kind] = lines
    db.set_meta(META, out)
    return out


def load():
    """{kind: [(hours, weight)]} from the app's own study, else the shipped one."""
    r = db.get_meta(META)
    if r and r.get("kinds"):
        return {k: [(x["h"], x["weight"]) for x in v] for k, v in r["kinds"].items()}
    return {k: list(v) for k, v in DEFAULT.items()}


def weight(kind, hours, table=None):
    """Share of a claimed edge to count (0..1), interpolated on log hours. 0 when the bet type is not measured."""
    pts = sorted((table if table is not None else load()).get(kind) or [])
    if not pts:
        return 0.0
    x = math.log(max(hours, 0.25))
    pts = [(math.log(h), w) for h, w in pts]
    if x <= pts[0][0]:
        return pts[0][1]
    for (x0, w0), (x1, w1) in zip(pts, pts[1:]):
        if x <= x1:
            return w0 + (w1 - w0) * (x - x0) / (x1 - x0)
    return pts[-1][1]


def view():
    """For the Tuning page: the stored study, or the shipped weights when none has run."""
    r = db.get_meta(META)
    if r and r.get("kinds"):
        return r
    return {"ts": None, "kinds": {k: [{"h": h, "weight": w} for h, w in v] for k, v in DEFAULT.items()}}
