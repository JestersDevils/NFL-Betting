"""LSTM game model: the winner, the expected spread (home margin) and the expected total, from each team's recent
games, player and team stats, trends and the personnel matchup.

The network is the stacked-LSTM regressor from the Trading_Strategies repo (strategy_app/lstm_model.py: HLModel and
build(), copied below as _build), trained the way strategy_app/train_lstm.py trains it: the oldest 80% of samples
train it, the next 10% pick the stopping epoch and the best of several seeds, the newest 10% is only scored; AdamW,
L1 loss, inputs standardised on the training rows and clipped at +-6. There one time step is an hourly stock bar.
Here time step k holds the home team's and the away team's k-th most recent game (oldest first) plus the inputs for
the game being priced:

  each team game   points for / against, margin, margin vs the closing spread (covering trend), total vs the closing
                   total (over/under trend), the closing spread and total, home / away / neutral, rest, offence and
                   defence EPA per dropback and per carry, sacks taken / made per dropback, giveaways / takeaways per
                   play, pace, a change of starting QB, win, same season as the game priced, step present
  game priced      the spread and total (closing in training; the current sportsbook consensus live), the personnel
                   matchup features (model/matchup.py: unit-vs-unit EPA, the starting QB against the QBs behind the
                   team's recent numbers, production of players ruled out, rest, home field), division game, dome

The targets are the market misses, (result - spread line) / 14 and (total - total line) / 14: the network starts
from the market and must learn where it is wrong. Its outputs become contract probabilities with the paper's
line-conditional distribution shifted by the predicted miss (as the matchup strategy does).

The app runs the trained network in numpy (forward()) from weights/nfl_lstm.npz, so the app and its packaged
builds need no torch. Training (python manage.py train-lstm) needs torch.
"""
import bisect
import json
import logging
import math
import threading
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from .. import db

log = logging.getLogger("nflbet.lstm")

WEIGHTS = Path(__file__).resolve().parent / "weights" / "nfl_lstm.npz"
LOOKBACK, MIN_PRIOR, SCALE = 10, 3, 14.0
FIRST_SEASON = 2003                 # nflverse team stats start in 1999: a few seasons of history first
UNITS = [64, 32]

TEAM_FEATS = ("pf", "pa", "margin", "cover", "line", "tot_miss", "tot_line", "home", "rest", "pass_off", "rush_off",
              "pass_def", "rush_def", "sack_off", "sack_def", "give", "take", "pace", "qb_change", "win", "has_stats")
STEP_FEATS = ("same_season", "present")
NT = len(TEAM_FEATS) + len(STEP_FEATS)


# ---------------------------------------------------------------- network (from Trading_Strategies)
def _build(cfg):
    """Trading_Strategies strategy_app/lstm_model.py build(): stacked LSTMs; the last time step gives 2 outputs."""
    from torch import nn

    class HLModel(nn.Module):
        def __init__(self):
            super().__init__()
            sizes = [cfg["n_features"], *cfg["units"]]
            self.lstms = nn.ModuleList(nn.LSTM(a, b, batch_first=True) for a, b in zip(sizes, sizes[1:]))
            self.head = nn.Linear(sizes[-1], 2)

        def forward(self, x):
            for lstm in self.lstms:
                x, _ = lstm(x)
            return self.head(x[:, -1, :])

    return HLModel()


def _sig(x):
    return 1.0 / (1.0 + np.exp(-x))


def forward(w, x):
    """The same network in numpy (torch nn.LSTM gate order i, f, g, o). x: (N, LOOKBACK, features), standardised."""
    seq = x
    for i in range(int(w["n_layers"])):
        wi, wh, b = w[f"l{i}_wi"], w[f"l{i}_wh"], w[f"l{i}_b"]
        n, t_len, _ = seq.shape
        hid = wh.shape[1]
        h, c = np.zeros((n, hid)), np.zeros((n, hid))
        out = np.empty((n, t_len, hid))
        pre = seq @ wi.T + b
        for t in range(t_len):
            z = pre[:, t] + h @ wh.T
            ig, fg, gg, og = np.split(z, 4, axis=1)
            c = _sig(fg) * c + _sig(ig) * np.tanh(gg)
            h = _sig(og) * np.tanh(c)
            out[:, t] = h
        seq = out
    return seq[:, -1] @ w["head_w"].T + w["head_b"]


# ---------------------------------------------------------------- inputs
def _rate(a, b):
    return a / b if b else 0.0


class History:
    """team -> its completed games as feature vectors, oldest first (games: nflverse rows sorted by date)."""

    def __init__(self, games):
        tw = defaultdict(dict)
        for r in db.query("SELECT game_id, team, plays, pass_att, sacks, carries, pass_epa, rush_epa, interceptions, "
                          "fumbles_lost FROM nflv_team_week WHERE plays > 0"):
            tw[r["game_id"]][r["team"]] = r
        self.dates, self.rows, last_qb = defaultdict(list), defaultdict(list), {}
        for g in games:
            if g["result"] is None or g["total"] is None:
                continue
            for side, other in (("home", "away"), ("away", "home")):
                t, sg = g[side], 1.0 if side == "home" else -1.0
                m = sg * g["result"]
                line, tl = g["spread_line"], g["total_line"]
                s, o = tw.get(g["game_id"], {}).get(t), tw.get(g["game_id"], {}).get(g[other])
                v = {"pf": (g["total"] + m) / 2 / 30, "pa": (g["total"] - m) / 2 / 30, "margin": m / SCALE,
                     "cover": (m - sg * line) / SCALE if line is not None else 0.0,
                     "line": sg * line / SCALE if line is not None else 0.0,
                     "tot_miss": (g["total"] - tl) / SCALE if tl is not None else 0.0,
                     "tot_line": tl / 45 - 1 if tl is not None else 0.0,
                     "home": 0.5 if g.get("location") == "Neutral" else float(side == "home"),
                     "rest": (g.get(f"{side}_rest") or 7) / 7 - 1, "win": float(m > 0) - float(m < 0),
                     "has_stats": float(bool(s and o))}
                if s and o:
                    db_s, db_o = (s["pass_att"] or 0) + (s["sacks"] or 0), (o["pass_att"] or 0) + (o["sacks"] or 0)
                    v.update(pass_off=_rate(s["pass_epa"] or 0, db_s), rush_off=_rate(s["rush_epa"] or 0, s["carries"]),
                             pass_def=_rate(o["pass_epa"] or 0, db_o), rush_def=_rate(o["rush_epa"] or 0, o["carries"]),
                             sack_off=_rate(s["sacks"] or 0, db_s), sack_def=_rate(o["sacks"] or 0, db_o),
                             give=_rate((s["interceptions"] or 0) + (s["fumbles_lost"] or 0), s["plays"]) * 10,
                             take=_rate((o["interceptions"] or 0) + (o["fumbles_lost"] or 0), o["plays"]) * 10,
                             pace=(s["plays"] or 0) / 65 - 1)
                qb = g.get(f"{side}_qb_id")
                v["qb_change"] = float(bool(qb and last_qb.get(t) and qb != last_qb[t]))
                if qb:
                    last_qb[t] = qb
                self.dates[t].append(g["gameday"])
                self.rows[t].append((g["season"], np.array([v.get(k, 0.0) for k in TEAM_FEATS], dtype=float)))

    def window(self, team, before, season):
        """(LOOKBACK, NT): the team's last games before this date, oldest first, zero-padded at the front."""
        i = bisect.bisect_left(self.dates.get(team, []), before)
        h = self.rows.get(team, [])[max(0, i - LOOKBACK):i]
        if len(h) < MIN_PRIOR:
            return None
        out = np.zeros((LOOKBACK, NT))
        for k, (s, v) in enumerate(h):
            r = LOOKBACK - len(h) + k
            out[r, :len(TEAM_FEATS)] = v
            out[r, -2:] = (float(s == season), 1.0)
        return out


def _static(g, line, total, f):
    from .matchup import SPREAD_FEATS, TOTAL_FEATS
    from . import wx
    vals = [line / SCALE, total / 45 - 1, float(bool(g.get("div_game"))),
            float((g.get("roof") or "").lower() in ("dome", "closed"))]
    # weather: archive for past games, the app's forecast (in-game: rest-of-game forecast) for upcoming ones
    vals += list(wx.vector(g, wx.live_row(g.get("espn")) if g.get("result") is None else None)[1:])
    if f:
        vals += [f["spread"][k] for k in SPREAD_FEATS] + [f["total"][k] for k in TOTAL_FEATS] + [1.0]
    else:
        vals += [0.0] * (len(SPREAD_FEATS) + len(TOTAL_FEATS) + 1)
    return np.array(vals, dtype=float)


def sample(hist, g, line, total, f):
    """Network input (LOOKBACK, features) for game g at this spread (nflverse sign: + = home favoured) and total."""
    a, b = hist.window(g["home"], g["gameday"], g["season"]), hist.window(g["away"], g["gameday"], g["season"])
    if a is None or b is None or line is None or total is None:
        return None
    return np.concatenate([a, b, np.tile(_static(g, line, total, f), (LOOKBACK, 1))], axis=1)


def dataset(games, m):
    """Every completed game with closing lines from FIRST_SEASON: X, Y (misses / SCALE), the games, oldest first."""
    hist = History(games)
    X, Y, rows = [], [], []
    for g in games:
        if g["season"] < FIRST_SEASON or g["result"] is None or g["total"] is None or \
                g["spread_line"] is None or g["total_line"] is None:
            continue
        x = sample(hist, g, g["spread_line"], g["total_line"], m.features(g) if m else None)
        if x is None:
            continue
        X.append(x)
        Y.append([(g["result"] - g["spread_line"]) / SCALE, (g["total"] - g["total_line"]) / SCALE])
        rows.append(g)
    return np.array(X), np.array(Y), rows


# ---------------------------------------------------------------- saved model
_W = {"w": None, "mtime": None}


def weights():
    """The trained network (numpy arrays + meta), reloaded when the file changes; None if not trained yet."""
    if not WEIGHTS.exists():
        return None
    mt = WEIGHTS.stat().st_mtime_ns
    if _W["mtime"] != mt:
        with np.load(WEIGHTS, allow_pickle=False) as z:
            w = {k: z[k] for k in z.files}
        w["meta"] = json.loads(str(w["meta"]))
        _W.update(w=w, mtime=mt)
    return _W["w"]


def predict_raw(w, x):
    """Predicted (margin miss, total miss) in points for inputs x (N, LOOKBACK, features)."""
    mean, std = np.asarray(w["meta"]["mean"]), np.asarray(w["meta"]["std"])
    z = np.clip((x - mean) / std, -6, 6)
    return forward(w, z) * SCALE


# ---------------------------------------------------------------- live use
_CACHE = {"hist": None, "t": 0.0}
_LOCK = threading.Lock()


def upcoming(gctxs, ctx, market):
    """game_id (ESPN) -> prediction for each upcoming game, at the current sportsbook line:
    {d_margin, d_total, margin, total, home_win_p, line, total_line, winner, why}."""
    w = weights()
    if not w:
        return {}
    from . import matchup
    with _LOCK:
        if _CACHE["hist"] is None or time.time() - _CACHE["t"] > 3600:
            _CACHE.update(hist=History(ctx["games"]), t=time.time())
        hist = _CACHE["hist"]
    m, _ = matchup.get(ctx["games"])
    depth = {}
    for r in db.query("SELECT team, gsis_id FROM nflv_depth WHERE pos='QB' ORDER BY team, rank"):
        depth.setdefault(r["team"], []).append(r["gsis_id"])
    from . import predictor, tuning
    T = tuning.get()
    xs, keys = [], []
    for gid, gctx in gctxs.items():
        nv, mk = ctx["by_espn"].get(gid), market.get(gid) or {}
        line = mk.get("s") if mk.get("s") is not None else (nv or {}).get("spread_line")
        tot = mk.get("tau") if mk.get("tau") is not None else (nv or {}).get("total_line")
        if not nv or line is None or tot is None:
            continue
        # The network prices the game from the official report (what it was trained on: nflverse official injury
        # reports). Statuses the insiders report differently (social.merge_injuries) then move the margin by the
        # app's tuned injury values (Tuning page: starting QB out, other positions), as the main model does.
        official = db.query("SELECT team, player, position, status FROM injuries WHERE game_id=?", (gid,))
        merged = gctx.get("injuries") or official
        x = sample(hist, nv, line, tot, matchup.upcoming_features(m, nv, official, depth) if m else None)
        if x is None:
            continue
        qbs = gctx.get("starter_qbs") or {}
        pts = lambda inj, team: predictor.injury_points(inj, team, qbs.get(team), T)[0]  # noqa: E731
        adj = (pts(merged, nv["away"]) - pts(official, nv["away"])) - (pts(merged, nv["home"]) - pts(official, nv["home"]))
        xs.append(x)
        keys.append((gid, nv, line, tot, mk, adj, [i for i in merged if i.get("via")]))
    if not xs:
        return {}
    if len(w["meta"]["mean"]) != xs[0].shape[-1]:     # weights from before an input change: wait for the retrain
        log.warning("LSTM weights expect %d inputs, now %d: retrain needed", len(w["meta"]["mean"]), xs[0].shape[-1])
        return {}
    pred = predict_raw(w, np.array(xs))
    out = {}
    for (gid, nv, line, tot, mk, adj, via), (dm0, dt) in zip(keys, pred):
        sm = mk.get("sm") or ctx["spread_model"]
        dm = float(dm0) + adj
        p_home, p0 = 1 - sm.cdf(0, line, dm), 1 - sm.cdf(0, line, float(dm0))
        out[gid] = {"d_margin": dm, "d_total": float(dt), "margin": line + dm, "total": tot + float(dt),
                    "home_win_p": p_home, "line": line, "total_line": tot,
                    "winner": nv["home"] if p_home >= 0.5 else nv["away"], "home": nv["home"], "away": nv["away"],
                    "lstm_margin_miss": float(dm0),
                    # how much the insiders' reports moved the prediction vs ESPN's official report alone
                    "insider_margin": adj, "insider_total": 0.0, "insider_p": float(p_home - p0),
                    "insider_notes": [f"{i['team']} {i['player']}: {i.get('status')} (per {i['via']})" for i in via][:8],
                    "model_trained": w["meta"].get("trained_on"), "model_data_end": w["meta"].get("data_end")}
    return out


def save_predictions(preds):
    """Keep the latest predictions for the pages (the engine computes them every scan)."""
    db.set_meta("lstm_predictions", {"ts": db.utcnow(), "games": {
        gid: {k: (round(v, 4) if isinstance(v, float) else v) for k, v in p.items()} for gid, p in preds.items()}})


def saved_predictions():
    return (db.get_meta("lstm_predictions") or {}).get("games") or {}


# ---------------------------------------------------------------- training
def _kalshi_game_index(games):
    idx = {}
    for g in games:
        if g["result"] is not None:
            idx[(g["gameday"], frozenset((g["home"], g["away"])))] = g
    return idx


def _kalshi_game(idx, event):
    from ..teams import team_abbr
    tail = event.rsplit("-", 1)[-1]
    try:
        day = datetime.strptime(tail[:7], "%y%b%d").strftime("%Y-%m-%d")
    except ValueError:
        return None
    t = tail[7:]
    for i in (2, 3, 4):
        a, b = team_abbr(t[:i]), team_abbr(t[i:])
        if a and b and a != b:
            return idx.get((day, frozenset((a, b))))
    return None


def _contract(r):
    """calib_obs row -> contract dict as the engine sees it (Kalshi ticker N = the N + 0.5 line)."""
    import re

    from ..teams import team_abbr
    suf = r["ticker"].rsplit("-", 1)[-1]
    if r["kind"] == "game":
        return {"kind": "game", "team": team_abbr(suf), "strike": None}
    if r["kind"] == "spread":
        mm = re.match(r"([A-Z]+)(\d+)$", suf)
        return {"kind": "spread", "team": team_abbr(mm.group(1)), "strike": int(mm.group(2)) + 0.5} if mm else None
    try:
        return {"kind": "total", "team": None, "strike": float(suf) + 0.5}
    except ValueError:
        return None


def kalshi_bets(preds, games, sm, tm, horizon, min_edge=0.03, min_ev=0.03, lo=0.2, hi=0.8,
               min_spread_gap=1.0, min_total_gap=1.0, model_edge_only=True, rows=None):
    """The strategy's buys at real Kalshi prices `horizon` hours before kickoff, held to settlement (one contract
    each). preds: nflverse game_id -> (margin miss, total miss) predicted out of sample."""
    from ..model import tuning
    from ..trading import markets
    rate = tuning.get()["kalshi_fee_rate"]
    idx = _kalshi_game_index(games)
    bets = []
    for r in rows if rows is not None else db.query("SELECT * FROM calib_obs WHERE horizon=?", (horizon,)):
        g = _kalshi_game(idx, r["event"])
        c = _contract(r)
        if not g or not c or (c["kind"] != "total" and not c["team"]) or g["game_id"] not in preds:
            continue
        if g["spread_line"] is None or g["total_line"] is None:
            continue
        dm, dt = preds[g["game_id"]]
        tot = c["kind"] == "total"
        if abs(dt if tot else dm) < (min_total_gap if tot else min_spread_gap):
            continue
        s, tau = g["spread_line"], g["total_line"]
        p = markets.yes_probability(c, g["home"], lambda x: sm.cdf(x, s, dm), lambda x: tm.cdf(x, tau, dt))
        p0 = markets.yes_probability(c, g["home"], lambda x: sm.cdf(x, s), lambda x: tm.cdf(x, tau))
        if p is None or p0 is None:
            continue
        for side, price, ps, p0s in (("YES", r["ask"], p, p0), ("NO", 1 - r["bid"] if r["bid"] else None, 1 - p, 1 - p0)):
            if not price or not lo <= price <= hi or ps <= p0s:
                continue
            k = price + markets.fee(100, price, rate) / 100
            if ps - k < min_edge or ps / k - 1 < min_ev or (model_edge_only and p0s - k >= min_edge):
                continue
            won = r["result"] if side == "YES" else 1 - r["result"]
            from ..trading.markets import describe
            bets.append({"game": g["game_id"], "kind": c["kind"], "ret": won / k - 1, "cost": round(k, 4),
                         "pnl": round(won - k, 4), "won": int(won), "side": side, "price": round(price, 4),
                         "p": round(ps, 4), "what": describe(c, g["home"], g["away"]), "ticker": r["ticker"]})
    return bets


def kalshi_backtest(preds, games, sm, tm, horizon, **kw):
    """Summary of kalshi_bets: return per $1, its standard error (games as the unit), by contract type."""
    bets = kalshi_bets(preds, games, sm, tm, horizon, **kw)
    if not bets:
        return {"horizon": horizon, "n": 0}
    ret = np.array([b["ret"] for b in bets])
    by_game = defaultdict(list)
    for b in bets:
        by_game[b["game"]].append(b["ret"])
    gm = np.array([np.mean(v) for v in by_game.values()])
    return {"horizon": horizon, "n": len(bets), "games": len(by_game), "roi": float(ret.mean()),
            "roi_se": float(gm.std(ddof=1) / math.sqrt(len(gm))) if len(gm) > 1 else None,
            "win_rate": float((ret > 0).mean()),
            "by_kind": {k: {"n": int(sum(1 for b in bets if b["kind"] == k)),
                            "roi": float(np.mean([b["ret"] for b in bets if b["kind"] == k]))}
                        for k in ("game", "spread", "total") if any(b["kind"] == k for b in bets)}}


def _corr(a, b):
    return float(np.corrcoef(a, b)[0, 1]) if np.std(a) > 0 and np.std(b) > 0 else 0.0


def _score(pred, Y, rows):
    """Test-set report: forecast errors vs the closing line, winner picks, against-the-spread hit rates."""
    pm, pt = pred[:, 0], pred[:, 1]
    am, at = Y[:, 0] * SCALE, Y[:, 1] * SCALE
    line = np.array([g["spread_line"] for g in rows])
    res = np.array([g["result"] for g in rows])
    out = {"n": len(rows),
           "margin_mae": float(np.abs(am - pm).mean()), "margin_mae_line": float(np.abs(am).mean()),
           "total_mae": float(np.abs(at - pt).mean()), "total_mae_line": float(np.abs(at).mean()),
           "margin_corr": _corr(pm, am), "total_corr": _corr(pt, at)}
    decided = res != 0
    out["winner_acc"] = float((np.sign(line + pm)[decided] == np.sign(res)[decided]).mean())
    fav = line != 0
    out["winner_acc_line"] = float((np.sign(line)[decided & fav] == np.sign(res)[decided & fav]).mean())
    out["ats"], out["ou"] = {}, {}
    for t in (0.0, 1.0, 2.0, 3.0):
        for key, p, a in (("ats", pm, am), ("ou", pt, at)):
            sel = (np.abs(p) >= t) & (a != 0) & (p != 0)
            if sel.sum():
                out[key][str(t)] = {"n": int(sel.sum()), "hit": float((np.sign(p[sel]) == np.sign(a[sel])).mean())}
    return out


def _week_start(rows, i):
    """Move index i forward to the first game of a new week, so no week is split between segments."""
    while 0 < i < len(rows) and (rows[i]["season"], rows[i]["week"]) == (rows[i - 1]["season"], rows[i - 1]["week"]):
        i += 1
    return i


def _data():
    from ..services import context
    from . import matchup
    ctx = context.get()
    m, _ = matchup.get(ctx["games"])
    X, Y, rows = dataset(ctx["games"], m)
    return ctx, X, Y, rows


def fit(X, Y, b1, b2, seeds=3, epochs=80, log=print):
    """Train on X[:b1], pick the epoch and seed on X[b1:b2] (the Trading_Strategies recipe). -> numpy weights."""
    import copy

    from . import gpu
    torch, dev = gpu.torch(), gpu.device()
    feat = X.shape[2]
    flat = X[:b1].reshape(-1, feat)
    mean, std = flat.mean(0), flat.std(0) + 1e-9
    z = np.clip((X[:b2] - mean) / std, -6, 6).astype(np.float32)
    xt, yt = torch.tensor(z[:b1], device=dev), torch.tensor(Y[:b1], dtype=torch.float32, device=dev)
    xv, yv = torch.tensor(z[b1:b2], device=dev), torch.tensor(Y[b1:b2], dtype=torch.float32, device=dev)
    log(f"training on {gpu.describe()}")
    cfg = {"lookback": LOOKBACK, "n_features": feat, "units": UNITS}
    best, best_val, vals = None, np.inf, []
    base_val = float(np.abs(Y[b1:b2]).mean())
    for seed in range(seeds):
        torch.manual_seed(seed)
        net = _build(cfg).to(dev)
        opt = torch.optim.AdamW(net.parameters(), lr=1e-3, weight_decay=1e-2)
        wait, seed_best = 0, np.inf
        for _ in range(epochs):
            net.train()
            for ix in torch.randperm(len(xt), device=dev).split(128):
                opt.zero_grad()
                (net(xt[ix]) - yt[ix]).abs().mean().backward()
                torch.nn.utils.clip_grad_norm_(net.parameters(), 1.0)
                opt.step()
            net.eval()
            with torch.inference_mode():
                v = (net(xv) - yv).abs().mean().item()
            if v < seed_best:
                seed_best, wait = v, 0
                if v < best_val:
                    best_val, best = v, copy.deepcopy(net.state_dict())
            else:
                wait += 1
                if wait >= 10:
                    break
        vals.append(round(seed_best, 4))
        log(f"training run {seed + 1} of {seeds}: tuning error {seed_best:.4f} (line alone {base_val:.4f})")
    sd = {k: v.cpu().numpy().astype(np.float64) for k, v in best.items()}
    w = {"n_layers": np.array(len(UNITS)), "head_w": sd["head.weight"], "head_b": sd["head.bias"]}
    for i in range(len(UNITS)):
        w[f"l{i}_wi"], w[f"l{i}_wh"] = sd[f"lstms.{i}.weight_ih_l0"], sd[f"lstms.{i}.weight_hh_l0"]
        w[f"l{i}_b"] = sd[f"lstms.{i}.bias_ih_l0"] + sd[f"lstms.{i}.bias_hh_l0"]
    w["meta"] = {"mean": mean.tolist(), "std": std.tolist(), "config": cfg, "tuning_errors": vals,
                 "tuning_baseline": base_val}
    return w


def _save(w):
    WEIGHTS.parent.mkdir(parents=True, exist_ok=True)
    tmp = WEIGHTS.with_suffix(".tmp.npz")
    np.savez(tmp, **{k: v for k, v in w.items() if k != "meta"}, meta=np.array(json.dumps(w["meta"])))
    tmp.replace(WEIGHTS)


def torch_available():
    from importlib.util import find_spec
    return find_spec("torch") is not None


def train(seeds=3, epochs=80, log=print):
    """Live model: every completed game; the newest 10% picks the stopping point. Saves weights/nfl_lstm.npz."""
    ctx, X, Y, rows = _data()
    n = len(X)
    b1 = _week_start(rows, int(n * 0.9))
    log(f"{n:,} games ({rows[0]['season']}-{rows[-1]['gameday']}); train {b1:,} | stopping point {n - b1:,} "
        f"(from {rows[b1]['gameday']})")
    w = fit(X, Y, b1, n, seeds, epochs, log)
    w["meta"].update(trained_on=datetime.now(timezone.utc).isoformat(timespec="seconds"), n=n,
                     data_end=rows[-1]["gameday"], train_end=rows[b1 - 1]["gameday"])
    _save(w)
    db.set_meta("lstm_last_train", {"ts": db.utcnow(), "n": n, "data_end": rows[-1]["gameday"]})
    log(f"saved {WEIGHTS.name}: data through {rows[-1]['gameday']}")
    return w["meta"]


def holdout(seeds=3, epochs=80, log=print):
    """The one-off study: oldest 80% train, next 10% stopping point, newest 10% scored. Nothing is saved."""
    ctx, X, Y, rows = _data()
    n = len(X)
    b1, b2 = _week_start(rows, int(n * 0.8)), _week_start(rows, int(n * 0.9))
    w = fit(X, Y, b1, b2, seeds, epochs, log)
    pred = predict_raw(w, X[b2:])
    test = _score(pred, Y[b2:], rows[b2:])
    preds = {g["game_id"]: (float(a), float(b)) for g, (a, b) in zip(rows[b2:], pred)}
    kalshi = [kalshi_backtest(preds, ctx["games"], ctx["spread_model"], ctx["total_model"], h) for h in (0.5, 2.0)]
    out = {"test": test, "kalshi": kalshi, "test_from": rows[b2]["gameday"]}
    db.set_meta("lstm_holdout", out)
    log(json.dumps(out, indent=1))
    return out


def _settings():
    from ..trading import strategies
    c = strategies.settings()["lstm"]
    return {k: c[k] for k in ("min_edge", "min_ev", "min_spread_gap", "min_total_gap")} | {
        "lo": c["min_price"], "hi": c["max_price"], "model_edge_only": bool(c["model_edge_only"])}


def _outcome(pick, actual):
    return "P" if actual == 0 else ("W" if (pick > 0) == (actual > 0) else "L")


def backtest_weeks(seasons=(2025, 2026), seeds=1, epochs=60, log=print, redo=False):
    """Walk forward week by week: retrain on every game before the week (nothing from the week itself), predict it,
    then score the winner, spread and total picks and the strategy's Kalshi buys (prices 30 min before kickoff,
    the closest stored to the 10-minute entry, held to settlement). Weeks already done are kept."""
    ctx, X, Y, rows = _data()
    sm, tm = ctx["spread_model"], ctx["total_model"]
    cfg = _settings()
    obs = db.query("SELECT * FROM calib_obs WHERE horizon=0.5")
    store = {} if redo else ((db.get_meta("lstm_weekly") or {}).get("weeks") or {})
    weeks = sorted({(g["season"], g["week"]) for g in rows if g["season"] in seasons})
    for season, week in weeks:
        key = f"{season}-{week:02d}"
        if key in store:
            continue
        idx = [i for i, g in enumerate(rows) if (g["season"], g["week"]) == (season, week)]
        first_day = min(rows[i]["gameday"] for i in idx)
        b2 = sum(1 for g in rows if g["gameday"] < first_day)
        b1 = _week_start(rows, int(b2 * 0.9))
        w = fit(X[:b2], Y[:b2], b1, b2, seeds, epochs, log=lambda *_: None)
        pred = predict_raw(w, X[idx])
        games, preds = [], {}
        for i, (dm, dt) in zip(idx, pred):
            g = rows[i]
            preds[g["game_id"]] = (float(dm), float(dt))
            p_home = 1 - sm.cdf(0, g["spread_line"], float(dm))
            pick = g["home"] if p_home >= 0.5 else g["away"]
            line_pick = g["home"] if g["spread_line"] > 0 else g["away"] if g["spread_line"] < 0 else None
            winner = g["home"] if g["result"] > 0 else g["away"] if g["result"] < 0 else None
            games.append({
                "game_id": g["game_id"], "gameday": g["gameday"], "home": g["home"], "away": g["away"],
                "home_score": g["home_score"], "away_score": g["away_score"],
                "line": g["spread_line"], "total_line": g["total_line"], "d_margin": round(float(dm), 2),
                "d_total": round(float(dt), 2), "home_win_p": round(float(p_home), 3), "pick": pick,
                "pick_ok": None if winner is None else pick == winner,
                "line_ok": None if winner is None or line_pick is None else line_pick == winner,
                "ats_side": g["home"] if float(dm) > 0 else g["away"], "ats": _outcome(dm, g["result"] - g["spread_line"]),
                "ats_strong": bool(abs(dm) >= cfg["min_spread_gap"]),
                "ou_side": "over" if dt > 0 else "under", "ou": _outcome(dt, g["total"] - g["total_line"]),
                "ou_strong": bool(abs(dt) >= cfg["min_total_gap"])})
        bets = kalshi_bets(preds, ctx["games"], sm, tm, 0.5, rows=obs, **cfg)
        store[key] = {"season": season, "week": week, "from": first_day, "trained_through": rows[b2 - 1]["gameday"],
                      "games": games, "bets": bets, **_week_summary(games, bets)}
        db.set_meta("lstm_weekly", {"ts": db.utcnow(), "weeks": store})
        s = store[key]
        log(f"{key}: winners {s['winners']}/{s['decided']} (line {s['line_winners']}), ATS {s['ats']}, "
            f"O/U {s['ou']}, Kalshi {s['n_bets']} buys P&L {s['pnl']:+.2f} on {s['staked']:.2f}")
    return store


def _week_summary(games, bets):
    def rec(key, strong=None):
        sel = [g for g in games if strong is None or g[strong]]
        return f"{sum(g[key] == 'W' for g in sel)}-{sum(g[key] == 'L' for g in sel)}-{sum(g[key] == 'P' for g in sel)}"
    dec = [g for g in games if g["pick_ok"] is not None]
    return {"n": len(games), "decided": len(dec), "winners": sum(g["pick_ok"] for g in dec),
            "line_winners": sum(bool(g["line_ok"]) for g in dec),
            "ats": rec("ats"), "ats_strong": rec("ats", "ats_strong"), "ou": rec("ou"), "ou_strong": rec("ou", "ou_strong"),
            "n_bets": len(bets), "staked": round(sum(b["cost"] for b in bets), 2),
            "pnl": round(sum(b["pnl"] for b in bets), 2)}


def daily(log=print):
    """Scheduled every hour; once a day: add the newest finished week(s) to the backtest, then retrain the live
    model on every game played. Needs torch (the packaged app keeps the weights it shipped with)."""
    last = db.get_meta("lstm_last_train") or {}
    today = datetime.now(timezone.utc).date().isoformat()
    if (last.get("ts") or "")[:10] >= today and (db.get_meta("lstm_weekly") or {}).get("weeks"):
        return "LSTM: already retrained today"
    if not torch_available():
        return "LSTM: torch not installed, using the shipped weights (pip install torch to retrain daily)"
    backtest_weeks(log=log)
    meta = train(log=log)
    return f"LSTM retrained on {meta['n']:,} games through {meta['data_end']}"
