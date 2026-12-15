"""Personnel matchup model: how far the result should land from the market's spread and total.

Every number is built from games played BEFORE the one being priced (no look-ahead), from the nflverse tables
(sources/nflread.py):

Unit ratings per team (last UNIT_GAMES games, each game back weighted DECAY, last season's games x CARRY):
    pass offence  EPA per dropback          pass defence  EPA per dropback allowed
    rush offence  EPA per carry             rush defence  EPA per carry allowed
    sack rate allowed (per dropback)        sack rate generated
    giveaways per play                      takeaways per play
    plays per game (pace)
Each offence is set against the opposing defence, e.g. home pass matchup = home pass offence + away pass defence
allowed; the spread features are home matchup minus away matchup, the total features their sum.

Personnel:
    QB      the starting QB's own EPA per play (dropbacks + runs) over his last games on any team, shrunk toward a
            replacement level, minus the same rating of the QBs who started the team's recent games. Zero while
            the usual starter plays; it moves when a backup starts or a QB returns.
    lost    production of players ruled Out / Doubtful: skill players' receiving + rushing EPA per game (offence),
            sacks + interceptions per game (defence), from their recent games.
    rest    days of rest, home minus away.

The target is the market miss: result - closing spread, and total points - closing total. A ridge regression on
the features is fit season by season on earlier seasons only, so its out-of-sample predictions are exactly what
the strategy would have known. If the features carry no information the market lacks, the fit shrinks toward
zero and the strategy finds no trades. backtest() reports how it did against the closing line and at real
Kalshi prices held to settlement.
"""
import bisect
import math
import threading
import time
from collections import defaultdict

import numpy as np

from .. import db

UNIT_GAMES, DECAY, CARRY, MIN_GAMES = 16, 0.92, 0.6, 3
QB_GAMES, QB_PRIOR, QB_K = 24, -0.05, 150.0       # replacement-level EPA/play and its weight (plays)
PLAYER_GAMES = 8
OUT_STATUSES = ("out", "doubtful", "injured reserve", "ir", "suspension", "pup")
OFF_POS = {"WR", "TE", "RB", "FB"}
FIRST_SEASON, FIRST_TEST = 2011, 2014
ALPHAS = (1.0, 10.0, 30.0, 100.0, 300.0, 1000.0)

SPREAD_FEATS = ("hfa", "pass", "rush", "sack", "to", "qb", "lost_off", "lost_def", "rest")
TOTAL_FEATS = ("pass", "rush", "sack", "to", "pace", "qb", "lost_off", "lost_def", "wind", "precip", "cold")
FEAT_NAMES = {"hfa": "home field", "pass": "pass matchup (EPA/dropback)", "rush": "rush matchup (EPA/carry)",
              "sack": "sack matchup (rate)", "to": "turnover matchup (per play)", "qb": "starting QB vs usual",
              "lost_off": "skill players out (EPA/game)", "lost_def": "defenders out (sacks+INT/game)",
              "rest": "rest days", "pace": "pace (plays/game)", "wind": "wind (per 10 mph)",
              "precip": "rain / snow (per 0.25 in)", "cold": "cold (per 20 F below 40)"}


# ---------------------------------------------------------------- unit ratings
def _team_rows():
    rows = db.query("SELECT season, week, team, opponent, game_id, plays, pass_att, sacks, carries, pass_epa, "
                    "rush_epa, interceptions, fumbles_lost FROM nflv_team_week WHERE plays > 0 ORDER BY season, week")
    by_game = defaultdict(dict)
    for r in rows:
        by_game[r["game_id"]][r["team"]] = r
    out = defaultdict(list)
    for r in rows:
        o = by_game[r["game_id"]].get(r["opponent"])
        if not o:
            continue
        out[r["team"]].append({
            "season": r["season"], "week": r["week"], "game_id": r["game_id"],
            "pe": r["pass_epa"] or 0, "db": (r["pass_att"] or 0) + (r["sacks"] or 0), "re": r["rush_epa"] or 0,
            "car": r["carries"] or 0, "sk": r["sacks"] or 0, "to": (r["interceptions"] or 0) + (r["fumbles_lost"] or 0),
            "pl": r["plays"] or 0,
            "ope": o["pass_epa"] or 0, "odb": (o["pass_att"] or 0) + (o["sacks"] or 0), "ore": o["rush_epa"] or 0,
            "ocar": o["carries"] or 0, "osk": o["sacks"] or 0,
            "oto": (o["interceptions"] or 0) + (o["fumbles_lost"] or 0), "opl": o["plays"] or 0})
    return out


def _unit(hist, season):
    sel = [h for h in hist if h["season"] >= season - 1][-UNIT_GAMES:]
    if len(sel) < MIN_GAMES:
        return None
    acc = defaultdict(float)
    for k, h in enumerate(reversed(sel)):
        w = DECAY ** k * (CARRY if h["season"] < season else 1.0)
        acc["w"] += w
        for f in ("pe", "db", "re", "car", "sk", "to", "pl", "ope", "odb", "ore", "ocar", "osk", "oto", "opl"):
            acc[f] += w * h[f]
    d = lambda a, b: acc[a] / acc[b] if acc[b] > 0 else 0.0  # noqa: E731
    return {"po": d("pe", "db"), "pd": d("ope", "odb"), "ro": d("re", "car"), "rd": d("ore", "ocar"),
            "so": d("sk", "db"), "sd": d("osk", "odb"), "go": d("to", "pl"), "gd": d("oto", "opl"),
            "pace": acc["pl"] / acc["w"], "n": len(sel)}


# ---------------------------------------------------------------- players
class Players:
    """Per-player game logs for QB ratings and injured players' production."""

    def __init__(self):
        self.log = defaultdict(list)       # player id -> [((season, week), qb_epa, qb_plays, off_epa, def_val)]
        self.names = {}                    # (team, lower name) -> player id (latest)
        for r in db.query("SELECT player_id, name, position, team, season, week, attempts, sacks, carries, pass_epa, "
                          "rush_epa, rec_epa, def_sacks, def_interceptions FROM nflv_player_week "
                          "ORDER BY season, week"):
            qb = r["position"] == "QB"
            self.log[r["player_id"]].append((
                (r["season"], r["week"]),
                ((r["pass_epa"] or 0) + (r["rush_epa"] or 0)) if qb else 0.0,
                ((r["attempts"] or 0) + (r["sacks"] or 0) + (r["carries"] or 0)) if qb else 0.0,
                (r["rec_epa"] or 0) + (r["rush_epa"] or 0) if r["position"] in OFF_POS else 0.0,
                (r["def_sacks"] or 0) + (r["def_interceptions"] or 0)))
            if r["name"]:
                self.names[(r["team"], r["name"].lower())] = r["player_id"]
        self.keys = {pid: [x[0] for x in v] for pid, v in self.log.items()}

    def _before(self, pid, when, n):
        if pid not in self.log:
            return []
        i = bisect.bisect_left(self.keys[pid], when)
        return self.log[pid][max(0, i - n):i]

    def qb(self, pid, when):
        """Shrunk EPA per play of a QB before `when` = (season, week)."""
        num, den = QB_K * QB_PRIOR, QB_K
        for k, x in enumerate(reversed(self._before(pid, when, QB_GAMES))):
            w = DECAY ** k * (CARRY if x[0][0] < when[0] else 1.0)
            num, den = num + w * x[1], den + w * x[2]
        return num / den

    def production(self, pid, when):
        """(offence EPA per game, defence sacks+INT per game) over the player's recent games."""
        got = self._before(pid, when, PLAYER_GAMES)
        if not got:
            return 0.0, 0.0
        w = [DECAY ** k for k in range(len(got))][::-1]
        sw = sum(w)
        return (max(sum(a * x[3] for a, x in zip(w, got)) / sw, 0.0),
                max(sum(a * x[4] for a, x in zip(w, got)) / sw, 0.0))


# ---------------------------------------------------------------- the model
class Matchup:
    def __init__(self, games):
        self.games = games
        self.team = _team_rows()
        self.players = Players()
        self.unit_pre = {}
        for team, hist in self.team.items():
            for i, h in enumerate(hist):
                u = _unit(hist[:i], h["season"])
                if u:
                    self.unit_pre.setdefault(h["game_id"], {})[team] = u
        self.last_season = max((h["season"] for v in self.team.values() for h in v), default=None)
        self.inj = defaultdict(list)       # (season, week, team) -> [player ids out]
        for r in db.query("SELECT season, week, team, gsis_id, position, report_status FROM nflv_injuries "
                          "WHERE report_status IN ('Out', 'Doubtful')"):
            self.inj[(r["season"], r["week"], r["team"])].append((r["gsis_id"], r["position"]))
        self.starters = defaultdict(list)  # team -> [((season, week), qb id)] chronological
        for g in games:
            if g["result"] is None:
                continue
            for side in ("home", "away"):
                if g.get(f"{side}_qb_id"):
                    self.starters[g[side]].append(((g["season"], g["week"]), g[f"{side}_qb_id"]))
        self.fits = {}

    # ---- features
    def _qb_adj(self, team, qb_id, when):
        if not qb_id:
            return 0.0
        prev = [x for x in self.starters.get(team, []) if x[0] < when][-UNIT_GAMES:]
        if not prev:
            return 0.0
        now = self.players.qb(qb_id, when)
        num = den = 0.0
        for k, (_, pid) in enumerate(reversed(prev)):
            w = DECAY ** k
            num, den = num + w * self.players.qb(pid, when), den + w
        return now - num / den

    def _lost(self, out, when):
        lo = ld = 0.0
        for pid, pos in out:
            o, d = self.players.production(pid, when)
            if pos in OFF_POS:
                lo += o
            elif pos != "QB":
                ld += d
        return lo, ld

    def features(self, g, units=None, qbs=None, outs=None):
        """g: nflverse game dict. units/qbs/outs override the historical lookups for an upcoming game."""
        when = (g["season"], g["week"] or 0)
        u = units or self.unit_pre.get(g["game_id"]) or {}
        h, a = u.get(g["home"]), u.get(g["away"])
        if not h or not a:
            return None
        qh, qa = (qbs or {}).get("home", g.get("home_qb_id")), (qbs or {}).get("away", g.get("away_qb_id"))
        oh = (outs or {}).get("home", self.inj.get((g["season"], g["week"], g["home"]), []))
        oa = (outs or {}).get("away", self.inj.get((g["season"], g["week"], g["away"]), []))
        loh, ldh = self._lost(oh, when)
        loa, lda = self._lost(oa, when)
        adj_h, adj_a = self._qb_adj(g["home"], qh, when), self._qb_adj(g["away"], qa, when)
        hm = {"pass": h["po"] + a["pd"], "rush": h["ro"] + a["rd"], "sack": h["so"] + a["sd"], "to": h["go"] + a["gd"]}
        am = {"pass": a["po"] + h["pd"], "rush": a["ro"] + h["rd"], "sack": a["so"] + h["sd"], "to": a["go"] + h["gd"]}
        rest = (g.get("home_rest") or 7) - (g.get("away_rest") or 7)
        spread = {"hfa": 0.0 if g.get("location") == "Neutral" else 1.0, **{k: hm[k] - am[k] for k in hm},
                  "qb": adj_h - adj_a, "lost_off": loh - loa, "lost_def": ldh - lda, "rest": max(min(rest, 7), -7)}
        from . import wx
        dome, temp, wind, precip = wx.raw(g, wx.live_row(g.get("espn")) if g.get("result") is None else None)
        total = {**{k: hm[k] + am[k] for k in hm}, "pace": h["pace"] + a["pace"], "qb": adj_h + adj_a,
                 "lost_off": loh + loa, "lost_def": ldh + lda, "wind": 0.0 if dome else (wind or 0) / 10,
                 "precip": 0.0 if dome else min((precip or 0) / 0.25, 2.0),
                 "cold": 0.0 if dome else max(0.0, (40 - (temp if temp is not None else 60)) / 20)}
        return {"spread": spread, "total": total,
                "detail": {"home": h, "away": a, "qb_home": adj_h, "qb_away": adj_a,
                           "lost_home": (loh, ldh), "lost_away": (loa, lda)}}

    # ---- fitting
    def samples(self, seasons):
        X = {"spread": [], "total": []}
        Y = {"spread": [], "total": []}
        ids = {"spread": [], "total": []}
        for g in self.games:
            if g["season"] not in seasons or g["result"] is None:
                continue
            f = self.features(g)
            if not f:
                continue
            if g["spread_line"] is not None:
                X["spread"].append([f["spread"][k] for k in SPREAD_FEATS])
                Y["spread"].append(g["result"] - g["spread_line"])
                ids["spread"].append(g["game_id"])
            if g["total_line"] is not None and g["total"] is not None:
                X["total"].append([f["total"][k] for k in TOTAL_FEATS])
                Y["total"].append(g["total"] - g["total_line"])
                ids["total"].append(g["game_id"])
        return ({k: np.array(v, dtype=float) for k, v in X.items()}, {k: np.array(v, dtype=float) for k, v in Y.items()},
                ids)

    @staticmethod
    def ridge(X, y, alpha):
        mu, sd = X.mean(0), X.std(0)
        sd[sd == 0] = 1.0
        Z = (X - mu) / sd
        b = np.linalg.solve(Z.T @ Z + alpha * np.eye(Z.shape[1]), Z.T @ (y - y.mean()))
        return {"mu": mu, "sd": sd, "b": b, "c": float(y.mean()), "alpha": alpha, "n": len(y)}

    @staticmethod
    def apply(fit, x):
        return fit["c"] + float(((np.asarray(x, dtype=float) - fit["mu"]) / fit["sd"]) @ fit["b"])

    def fit_until(self, last_season):
        """Ridge per market; alpha chosen on the last training season held out."""
        if last_season in self.fits:
            return self.fits[last_season]
        X, Y, _ = self.samples(set(range(FIRST_SEASON, last_season + 1)))
        Xv, Yv, _ = self.samples({last_season})
        Xt, Yt, _ = self.samples(set(range(FIRST_SEASON, last_season)))
        out = {}
        for k in ("spread", "total"):
            if len(Y[k]) < 300:
                return None
            best = min(ALPHAS, key=lambda a: float(np.mean((Yv[k] - np.array(
                [self.apply(self.ridge(Xt[k], Yt[k], a), x) for x in Xv[k]])) ** 2)) if len(Yv[k]) else 0.0)
            out[k] = self.ridge(X[k], Y[k], best)
        self.fits[last_season] = out
        return out

    def predict(self, f, fit):
        return (self.apply(fit["spread"], [f["spread"][k] for k in SPREAD_FEATS]),
                self.apply(fit["total"], [f["total"][k] for k in TOTAL_FEATS]))

    def contributions(self, f, fit, kind):
        """Points each feature adds to the predicted miss, for the explanation text."""
        feats = SPREAD_FEATS if kind == "spread" else TOTAL_FEATS
        m = fit[kind]
        return {k: float((f[kind][k] - m["mu"][i]) / m["sd"][i] * m["b"][i]) for i, k in enumerate(feats)}

    # ---- out of sample
    def oos(self, first_test=FIRST_TEST):
        """game_id -> (pred spread miss, actual spread miss, pred total miss, actual total miss) for every
        test season, each predicted by a fit on earlier seasons only."""
        out = {}
        seasons = sorted({g["season"] for g in self.games if g["result"] is not None and g["season"] >= first_test})
        for s in seasons:
            fit = self.fit_until(s - 1)
            if not fit:
                continue
            for g in self.games:
                if g["season"] != s or g["result"] is None:
                    continue
                f = self.features(g)
                if not f:
                    continue
                ps, pt = self.predict(f, fit)
                out[g["game_id"]] = {
                    "season": s, "ps": ps, "pt": pt,
                    "as": g["result"] - g["spread_line"] if g["spread_line"] is not None else None,
                    "at": g["total"] - g["total_line"] if g["total_line"] is not None and g["total"] is not None else None}
        return out


# ---------------------------------------------------------------- live use
_CACHE = {"m": None, "t": 0.0, "fit": None, "season": None}
_LOCK = threading.Lock()
REBUILD_S = 3600


def get(games):
    """The model with its fit on every completed season, rebuilt at most hourly."""
    with _LOCK:
        if _CACHE["m"] is None or time.time() - _CACHE["t"] > REBUILD_S:
            m = Matchup(games)
            done = sorted({g["season"] for g in games if g["result"] is not None})
            # the current season counts once it has enough games; else fit through last season
            fit = m.fit_until(done[-1]) if done else None
            _CACHE.update(m=m, t=time.time(), fit=fit, season=done[-1] if done else None)
        return _CACHE["m"], _CACHE["fit"]


def upcoming_features(m, g, injuries, depth):
    """Features for a game not played yet: current unit ratings, today's starter and today's injury list.
    injuries: [{team, player, position, status}] (ESPN merged with insider reports); depth: team -> [QB ids]."""
    season = g["season"]
    units = {}
    for t in (g["home"], g["away"]):
        u = _unit(m.team.get(t, []), season)
        if not u:
            return None
        units[t] = u
    outs = {"home": [], "away": []}
    qbs = {}
    for side in ("home", "away"):
        team = g[side]
        out_ids = []
        for inj in injuries:
            if inj["team"] != team or not any(s in (inj.get("status") or "").lower() for s in OUT_STATUSES):
                continue
            pid = m.players.names.get((team, (inj.get("player") or "").lower()))
            if pid:
                out_ids.append(pid)
                outs[side].append((pid, (inj.get("position") or "").upper()))
        starter = g.get(f"{side}_qb_id")
        if not starter or starter in out_ids:     # the scheduled starter is ruled out (ESPN or an insider)
            starter = next((q for q in depth.get(team, []) if q not in out_ids), None)
        qbs[side] = starter
    return m.features(g, units=units, qbs=qbs, outs=outs)


def _phi(z):
    return 0.5 * (1 + math.erf(z / math.sqrt(2)))
