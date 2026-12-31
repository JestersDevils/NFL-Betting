"""In-game neural-network strategy: moneyline, spread and total contracts traded while the game is on.

Three layers, every one trained only on data from before what it is tested on:

1. State network (play-by-play). From nflverse play-by-play (every snap since 2012: score, clock, possession, down,
   distance, field position, timeouts, the pregame spread and total) an MLP predicts the points each team still
   scores: a mean and spread for the home and away team and their correlation. A Monte Carlo simulation (MC_DRAWS
   draws of the rest of the game, rounded to whole points) turns that into the probability that each contract pays:
   home team wins, a team covers a spread strike, the total goes over a strike.

2. Meta network ("reviews the other strategies"). A second MLP takes, for one contract at one moment: the state
   network's simulated probability, the live Kalshi price and its move over the last 5 minutes, the bid/ask spread,
   time left, and the pregame signals of the other strategies (the LSTM's and the personnel matchup's predicted
   misses, the sportsbook line's probability for the contract, the Kalshi price at kickoff). It outputs the
   probability the contract pays, trained on the 2025 season's games minute by minute at real Kalshi prices.

3. Policy. Every update, for each game's three contracts (home team to win, the spread strike nearest the
   pregame line, the total strike nearest the pregame total) it compares that probability with the prices:
   open (buy YES or NO when the edge after fees clears `enter_edge`), close (sell when holding is worth less than
   the exit price by `close_edge`), reverse (close and buy the other side when that side's edge clears
   `reverse_edge`), or hold. Its settings come from a Monte Carlo policy search: random settings, each scored on
   bootstrap resamples of the 2025 games, keep the one with the best lower-percentile profit. Then it is
   backtested on the 2026 season.

Kalshi in-game prices: one-minute candlesticks from the public API (stored in inplay_ticks). Play times come
from nflverse's wall-clock time of each snap, so every minute's price is paired with the game state then.
The app runs both networks in numpy (weights/inplay_*.npz); training needs torch.

Three more strategies swap layer 2 for tree models (model/trees.py): gradient boosted trees (inplay_gbt), a random
forest (inplay_rf) and one regression tree (inplay_tree). Same inputs, same episodes, each with its own Monte Carlo
policy search and 2026 backtest, and the same live loop and order path. Training those needs scikit-learn.
"""
import json
import logging
import math
import threading
import time
from bisect import bisect_right
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np

from .. import db

log = logging.getLogger("nflbet.inplay")
WDIR = Path(__file__).resolve().parent / "weights"
STATE_W, META_W = WDIR / "inplay_state.npz", WDIR / "inplay_meta.npz"
PBP_FIRST = 2012
MC_DRAWS = 4000
GAME_S = 3600.0
STEP_S = 60                      # backtest decision interval (Kalshi candles are one minute)
OOF_FOLDS = 5                    # the policy search on 2025 uses out-of-fold predictions

# strategy id -> the model in layer 2 (each reads the same 14 inputs, each with its own policy and backtest)
MODELS = {
    "inplay": {"name": "Neural network", "short": "NN", "file": META_W, "kind": "nn"},
    "inplay_gbt": {"name": "Gradient boosted trees", "short": "GBT", "file": WDIR / "inplay_gbt.npz", "kind": "gbt"},
    "inplay_rf": {"name": "Random forest", "short": "RF", "file": WDIR / "inplay_rf.npz", "kind": "rf"},
    "inplay_tree": {"name": "Decision tree", "short": "Tree", "file": WDIR / "inplay_tree.npz", "kind": "tree"},
}


def mkey(sid, what):
    """Meta keys per model: inplay_backtest / inplay_policy for the network, inplay_gbt_backtest ... for trees."""
    return f"{sid}_{what}"


def can_train(sid):
    from . import trees
    from .lstm import torch_available
    return torch_available() if MODELS[sid]["kind"] == "nn" else trees.sklearn_available()

SCHEMA = """
CREATE TABLE IF NOT EXISTS inplay_contracts (
  ticker TEXT PRIMARY KEY, game_id TEXT, season INTEGER, week INTEGER, kind TEXT, team TEXT, strike REAL,
  result INTEGER, kickoff TEXT);
CREATE TABLE IF NOT EXISTS inplay_ticks (
  ticker TEXT, ts INTEGER, bid REAL, ask REAL, PRIMARY KEY (ticker, ts));
"""


def _schema():
    with db.connect() as cx:
        cx.executescript(SCHEMA)


# ================================================================ Kalshi in-game prices
def _contracts_for_seasons(seasons):
    """The three contracts per game (home to win, spread strike nearest the line, total strike nearest the line),
    from the calibration study's settled tickers, matched to nflverse games."""
    from ..services import context
    from . import lstm
    games = context.get()["games"]
    idx = lstm._kalshi_game_index(games)
    rows = db.query("SELECT DISTINCT ticker, event, kind, result, kickoff, season FROM calib_obs WHERE season IN (%s)"
                    % ",".join("?" * len(seasons)), tuple(seasons))
    per = defaultdict(list)
    for r in rows:
        g = lstm._kalshi_game(idx, r["event"])
        c = lstm._contract(r)
        if g and c and g["spread_line"] is not None and g["total_line"] is not None:
            per[g["game_id"]].append((r, c, g))
    out = []
    for gid, items in per.items():
        g = items[0][2]
        fav = g["home"] if g["spread_line"] > 0 else g["away"]
        picks = {}
        for r, c, _ in items:
            if c["kind"] == "game" and c["team"] == g["home"]:
                picks["game"] = (0, r, c)
            elif c["kind"] == "spread" and c["team"] == fav:
                d = abs(c["strike"] - abs(g["spread_line"]))
                if "spread" not in picks or d < picks["spread"][0]:
                    picks["spread"] = (d, r, c)
            elif c["kind"] == "total":
                d = abs(c["strike"] - g["total_line"])
                if "total" not in picks or d < picks["total"][0]:
                    picks["total"] = (d, r, c)
        for kind, (_, r, c) in picks.items():
            out.append({"ticker": r["ticker"], "game_id": gid, "season": g["season"], "week": g["week"], "kind": kind,
                        "team": c["team"], "strike": c["strike"], "result": r["result"], "kickoff": r["kickoff"]})
    return out


def collect_ticks(seasons=(2025, 2026), log_fn=print):
    """Download one-minute Kalshi candles from 15 min before kickoff to 5 h after for each game's three contracts."""
    from .. import history
    from ..trading import calibration
    _schema()
    history.restore(("inplay_contracts", "inplay_ticks"))     # anything archived is not downloaded again
    cons = _contracts_for_seasons(seasons)
    have = {r["ticker"] for r in db.query("SELECT DISTINCT ticker FROM inplay_ticks")}
    with db.connect() as cx:
        cx.executemany("INSERT OR REPLACE INTO inplay_contracts VALUES(?,?,?,?,?,?,?,?,?)",
                       [(c["ticker"], c["game_id"], c["season"], c["week"], c["kind"], c["team"], c["strike"],
                         c["result"], c["kickoff"]) for c in cons])
    todo = [c for c in cons if c["ticker"] not in have]
    log_fn(f"{len(cons)} contracts in {len({c['game_id'] for c in cons})} games; downloading {len(todo)}")
    for i, c in enumerate(todo):
        k = int(datetime.fromisoformat(c["kickoff"]).timestamp())
        p = {"start_ts": k - 900, "end_ts": k + 5 * 3600, "period_interval": 1}
        candles = []
        for path, params in ((f"/markets/candlesticks", {**p, "market_tickers": c["ticker"]}),
                             (f"/historical/markets/{c['ticker']}/candlesticks", p)):
            try:
                d = calibration._get(path, params)
            except Exception as e:  # noqa: BLE001
                log.debug("candles %s %s: %s", c["ticker"], path, e)
                continue
            candles = (d.get("markets") or [{}])[0].get("candlesticks", []) if "markets" in d else d.get("candlesticks", [])
            if candles:
                break
        rows = []
        for cd in candles:
            bid = calibration._px(cd.get("yes_bid"), "close_dollars")
            ask = calibration._px(cd.get("yes_ask"), "close_dollars")
            if bid is not None and ask is not None and 0 <= bid < ask <= 1:
                rows.append((c["ticker"], int(cd["end_period_ts"]), bid, ask))
        if not rows:
            rows = [(c["ticker"], 0, None, None)]          # marker: tried, nothing there
        with db.connect() as cx:
            cx.executemany("INSERT OR REPLACE INTO inplay_ticks VALUES(?,?,?,?)", rows)
        if i % 25 == 0:
            log_fn(f"  {i + 1}/{len(todo)} {c['ticker']}: {len(rows)} minutes")
        time.sleep(0.12)
    return len(todo)


# ================================================================ play-by-play game states
PBP_COLS = ("game_id", "home_team", "away_team", "posteam", "qtr", "game_seconds_remaining", "total_home_score",
            "total_away_score", "down", "ydstogo", "yardline_100", "home_timeouts_remaining",
            "away_timeouts_remaining", "spread_line", "total_line", "result", "total", "time_of_day")


def _cache_dir():
    from ..config import BASE_DIR
    d = Path(BASE_DIR) / "data" / "inplay"
    d.mkdir(parents=True, exist_ok=True)
    return d


def pbp_season(season):
    """One season's snaps as numpy columns (cached in data/inplay; the current season is refreshed daily)."""
    f = _cache_dir() / f"pbp_{season}.npz"
    this_year = datetime.now(timezone.utc).year
    fresh = f.exists() and (season < this_year - 1 or time.time() - f.stat().st_mtime < 86400)
    if not fresh:
        import nflreadpy as nfl
        df = nfl.load_pbp([season]).select(list(PBP_COLS))
        cols = {c: df[c].to_list() for c in PBP_COLS}
        tod = np.array([datetime.fromisoformat(t.replace("Z", "+00:00")).timestamp() if t else np.nan
                        for t in cols.pop("time_of_day")])
        num = {c: np.array([np.nan if v is None else v for v in cols[c]], dtype=float)
               for c in PBP_COLS if c not in ("game_id", "home_team", "away_team", "posteam", "time_of_day")}
        home = np.array(cols["home_team"], dtype=object)
        pos = np.array([0.0 if p is None else (1.0 if p == h else -1.0) for p, h in zip(cols["posteam"], home)])
        np.savez(f, game_id=np.array(cols["game_id"], dtype=str), home=home.astype(str),
                 away=np.array(cols["away_team"], dtype=str), pos=pos, tod=tod, **num)
    with np.load(f, allow_pickle=False) as z:
        return {k: z[k] for k in z.files}


def state_features(sl_raw, hs, as_, pos, ydl, down, togo, toh, toa, line, tline, ot, wxv):
    """Inputs of the state network (all arrays, home perspective). sl_raw = game seconds remaining.
    wxv: (rows, 5) weather inputs (wx.WX_FEATS); wind and rain also enter scaled by the time left."""
    sl = np.clip(sl_raw / GAME_S, 0, 1)
    pos = np.nan_to_num(pos)
    have_ball = np.abs(pos)
    fp = np.where(np.isnan(ydl), 0.0, (100 - np.nan_to_num(ydl, nan=75)) / 100) * pos
    return np.column_stack([
        sl, np.sqrt(sl), (hs - as_) / 14, (hs + as_) / 45, pos, fp,
        np.nan_to_num(down) / 4 * have_ball, np.minimum(np.nan_to_num(togo), 30) / 10 * have_ball,
        np.nan_to_num(toh, nan=3) / 3, np.nan_to_num(toa, nan=3) / 3,
        line / 14, tline / 45 - 1, line / 14 * sl, (tline / 45) * sl, ot,
        wxv, wxv[:, 2] * sl, wxv[:, 3] * sl])


def _game_wx(game_ids):
    """nflverse game ids -> (rows, 5) weather inputs."""
    from ..services import context
    from . import wx
    by = {g["game_id"]: g for g in context.get()["games"]}
    cache = {}
    for gid in set(game_ids.tolist()):
        g = by.get(gid)
        cache[gid] = wx.vector(g) if g else wx.normalise(*wx.DEFAULT)
    return np.array([cache[g] for g in game_ids])


def _pbp_xy(seasons):
    X, Y = [], []
    for s in seasons:
        d = pbp_season(s)
        ok = ~np.isnan(d["game_seconds_remaining"]) & ~np.isnan(d["result"]) & ~np.isnan(d["total"]) & \
             ~np.isnan(d["spread_line"]) & ~np.isnan(d["total_line"]) & ~np.isnan(d["total_home_score"])
        d = {k: v[ok] for k, v in d.items()}
        fh, fa = (d["total"] + d["result"]) / 2, (d["total"] - d["result"]) / 2
        X.append(state_features(d["game_seconds_remaining"], d["total_home_score"], d["total_away_score"], d["pos"],
                                d["yardline_100"], d["down"], d["ydstogo"], d["home_timeouts_remaining"],
                                d["away_timeouts_remaining"], d["spread_line"], d["total_line"],
                                (d["qtr"] >= 5).astype(float), _game_wx(d["game_id"])))
        Y.append(np.column_stack([fh - d["total_home_score"], fa - d["total_away_score"]]))
    return np.concatenate(X), np.concatenate(Y)


# ================================================================ small numpy MLP
def mlp_forward(w, x):
    h = x
    n = int(w["n_layers"])
    for i in range(n):
        h = h @ w[f"w{i}"].T + w[f"b{i}"]
        if i < n - 1:
            h = np.maximum(h, 0.0)
    return h


def _to_numpy(net, n_layers):
    sd = {k: v.detach().cpu().numpy().astype(np.float64) for k, v in net.state_dict().items()}
    w = {"n_layers": np.array(n_layers)}
    lin = [k[:-len(".weight")] for k in sd if k.endswith(".weight")]
    for i, k in enumerate(lin):
        w[f"w{i}"], w[f"b{i}"] = sd[k + ".weight"], sd[k + ".bias"]
    return w


def _mlp(n_in, hidden, n_out):
    from torch import nn
    layers, a = [], n_in
    for h in hidden:
        layers += [nn.Linear(a, h), nn.ReLU()]
        a = h
    layers.append(nn.Linear(a, n_out))
    return nn.Sequential(*layers)


def _save(path, w, meta):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp.npz")
    np.savez(tmp, **w, meta=np.array(json.dumps(meta)))
    tmp.replace(path)


_LOADED = {}


def load(path):
    if not path.exists():
        return None
    mt = path.stat().st_mtime_ns
    if _LOADED.get(path, (None,))[0] != mt:
        with np.load(path, allow_pickle=False) as z:
            w = {k: z[k] for k in z.files}
        w["meta"] = json.loads(str(w["meta"]))
        _LOADED[path] = (mt, w)
    return _LOADED[path][1]


# ================================================================ state network + Monte Carlo
def state_params(w, X):
    """-> (mu_h, mu_a, sd_h, sd_a, rho) of the points each team still scores."""
    m = w["meta"]
    out = mlp_forward(w, (X - np.asarray(m["mean"])) / np.asarray(m["std"]))
    mu = np.logaddexp(0, out[:, :2]) * 10                 # softplus, in points
    sd = np.exp(np.clip(out[:, 2:4], -4, 3)) * 10 + 0.05
    rho = np.tanh(out[:, 4]) * 0.9
    return mu[:, 0], mu[:, 1], sd[:, 0], sd[:, 1], rho


_Z = {}


def _draws(n):
    if n not in _Z:                                        # common random numbers: same draws for every state
        rng = np.random.default_rng(20261215)
        _Z[n] = rng.standard_normal((2, n))
    return _Z[n]


def mc_probs(params, hs, as_, specs, n=MC_DRAWS, chunk=1500):
    """Monte Carlo of the rest of each game. specs: list per state of [(kind, sign, strike), ...] where kind is
    'game' (home team wins if sign=+1, away if -1), 'spread' (team margin > strike; sign +1 home / -1 away) or
    'total' (total > strike). Returns a list of probability arrays, one per state, in spec order.
    Large batches (the backtest) run on the GPU when one is available (gpu.py); live calls are small and stay here."""
    mu_h, mu_a, sd_h, sd_a, rho = params
    if len(mu_h) * n >= GPU_MC_MIN:
        from . import gpu
        if gpu.on():
            return _mc_probs_gpu(params, hs, as_, specs, n)
    z1, z2 = _draws(n)
    out = []
    for a in range(0, len(mu_h), chunk):
        b = min(a + chunk, len(mu_h))
        e1 = z1[None, :]
        e2 = rho[a:b, None] * z1[None, :] + np.sqrt(1 - rho[a:b, None] ** 2) * z2[None, :]
        rh = np.maximum(np.rint(mu_h[a:b, None] + sd_h[a:b, None] * e1), 0)
        ra = np.maximum(np.rint(mu_a[a:b, None] + sd_a[a:b, None] * e2), 0)
        fm = (hs[a:b, None] + rh) - (as_[a:b, None] + ra)
        ft = (hs[a:b, None] + rh) + (as_[a:b, None] + ra)
        for i in range(b - a):
            row = []
            for kind, sign, strike in specs[a + i]:
                if kind == "game":
                    row.append(float(((sign * fm[i]) > 0).mean()))
                elif kind == "spread":
                    row.append(float(((sign * fm[i]) > strike).mean()))
                else:
                    row.append(float((ft[i] > strike).mean()))
            out.append(np.array(row))
    return out


GPU_MC_MIN = 500_000          # states x draws above which mc_probs uses the GPU


def _mc_probs_gpu(params, hs, as_, specs, n, chunk=400):
    """mc_probs on the GPU: the same common random draws and rounding, every contract evaluated at once."""
    from . import gpu
    t, dev = gpu.torch(), gpu.device()
    f = dict(dtype=t.float64, device=dev)
    z1, z2 = (t.tensor(z, **f)[None, :] for z in _draws(n))
    mu_h, mu_a, sd_h, sd_a, rho = (t.tensor(np.asarray(v, dtype=float), **f) for v in params)
    hs_t, as_t = t.tensor(np.asarray(hs, dtype=float), **f), t.tensor(np.asarray(as_, dtype=float), **f)
    sidx, total, sign, strike = [], [], [], []
    for i, sp in enumerate(specs):
        for kind, sg, k in sp:
            sidx.append(i)
            total.append(kind == "total")
            sign.append(1.0 if kind == "total" else float(sg))
            strike.append(0.0 if kind == "game" else float(k))
    sidx = np.asarray(sidx, dtype=np.int64)
    total_t, sign_t, strike_t = t.tensor(total, device=dev), t.tensor(sign, **f), t.tensor(strike, **f)
    probs = np.empty(len(sidx))
    for a in range(0, len(mu_h), chunk):
        b = min(a + chunk, len(mu_h))
        lo, hi = np.searchsorted(sidx, a), np.searchsorted(sidx, b)
        if lo == hi:
            continue
        r = rho[a:b, None]
        e2 = r * z1 + t.sqrt(1 - r ** 2) * z2
        rh = t.clamp(t.round(mu_h[a:b, None] + sd_h[a:b, None] * z1), min=0)
        ra = t.clamp(t.round(mu_a[a:b, None] + sd_a[a:b, None] * e2), min=0)
        fm = (hs_t[a:b, None] + rh) - (as_t[a:b, None] + ra)
        ft = (hs_t[a:b, None] + rh) + (as_t[a:b, None] + ra)
        li = t.tensor(sidx[lo:hi] - a, device=dev)
        v = t.where(total_t[lo:hi, None], ft[li], sign_t[lo:hi, None] * fm[li])
        probs[lo:hi] = (v > strike_t[lo:hi, None]).to(t.float64).mean(1).cpu().numpy()
    out, k = [], 0
    for sp in specs:
        out.append(probs[k:k + len(sp)])
        k += len(sp)
    return out


def train_state(last_season, epochs=6, log_fn=print):
    """Fit the state network on every snap from PBP_FIRST to last_season (bivariate Gaussian likelihood)."""
    from . import gpu
    torch, dev = gpu.torch(), gpu.device()
    X, Y = _pbp_xy(range(PBP_FIRST, last_season + 1))
    rng = np.random.default_rng(0)
    order = rng.permutation(len(X))
    n_val = len(X) // 20
    va, tr = order[:n_val], order[n_val:]
    mean, std = X[tr].mean(0), X[tr].std(0) + 1e-6
    xt = torch.tensor((X - mean) / std, dtype=torch.float32, device=dev)
    yt = torch.tensor(Y / 10, dtype=torch.float32, device=dev)
    log_fn(f"state network on {gpu.describe()}")
    torch.manual_seed(0)
    net = _mlp(X.shape[1], [64, 64], 5).to(dev)
    opt = torch.optim.AdamW(net.parameters(), lr=2e-3, weight_decay=1e-4)

    def nll(out, y):
        mu = torch.nn.functional.softplus(out[:, :2])
        ls = torch.clamp(out[:, 2:4], -4, 3)
        sd = torch.exp(ls) + 0.005
        rho = torch.tanh(out[:, 4]) * 0.9
        z = (y - mu) / sd
        q = (z[:, 0] ** 2 - 2 * rho * z[:, 0] * z[:, 1] + z[:, 1] ** 2) / (1 - rho ** 2)
        return (0.5 * q + torch.log(sd).sum(1) + 0.5 * torch.log(1 - rho ** 2)).mean()
    best, best_v = None, np.inf
    for ep in range(epochs):
        net.train()
        for ix in torch.tensor(tr, device=dev)[torch.randperm(len(tr), device=dev)].split(2048):
            opt.zero_grad()
            nll(net(xt[ix]), yt[ix]).backward()
            opt.step()
        net.eval()
        with torch.inference_mode():
            v = nll(net(xt[torch.tensor(va, device=dev)]), yt[torch.tensor(va, device=dev)]).item()
        log_fn(f"state network epoch {ep + 1}/{epochs}: validation loss {v:.4f} ({len(tr):,} snaps)")
        if v < best_v:
            best_v, best = v, {k: t.clone() for k, t in net.state_dict().items()}
    net.load_state_dict(best)
    w = _to_numpy(net, 3)
    meta = {"mean": mean.tolist(), "std": std.tolist(), "seasons": [PBP_FIRST, last_season], "n": int(len(X)),
            "val_loss": best_v, "trained_on": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    _save(STATE_W, w, meta)
    return {**w, "meta": meta}


# ================================================================ per-minute episodes (backtest data)
KINDS = ("game", "spread", "total")
META_FEATS = ("logit_p_state", "logit_mid", "p_state_minus_mid", "bid_ask", "time_left", "mid_move_5m",
              "p_state_move_5m", "kind_game", "kind_spread", "kind_total", "lstm", "matchup", "logit_p_line",
              "logit_kickoff_mid", "wx_dome", "wx_temp", "wx_wind", "wx_precip", "wx_snow")


def _logit(p):
    p = np.clip(p, 0.005, 0.995)
    return np.log(p / (1 - p))


def _fee(p, rate):
    return rate * p * (1 - p)                 # Kalshi taker fee per contract (100-lot), before rounding


def pregame_signals(seasons):
    """nflverse game_id -> {lstm: (d_margin, d_total), matchup: (d_margin, d_total)}: the other strategies'
    pregame calls, each made without the game's own data (LSTM weekly walk-forward, matchup season by season)."""
    from ..services import context
    from . import matchup
    out = defaultdict(dict)
    for wk in ((db.get_meta("lstm_weekly") or {}).get("weeks") or {}).values():
        for g in wk["games"]:
            out[g["game_id"]]["lstm"] = (g["d_margin"], g["d_total"])
    m, _ = matchup.get(context.get()["games"])
    for gid, r in m.oos(first_test=min(seasons)).items():
        out[gid]["matchup"] = (r["ps"], r["pt"])
    return out


def contract_spec(kind, team, strike, home):
    if kind == "game":
        return ("game", 1 if team == home else -1, 0.0)
    if kind == "spread":
        return ("spread", 1 if team == home else -1, float(strike))
    return ("total", 1, float(strike))


def episodes(seasons, n_draws=1000, log_fn=print):
    """Per game, per contract: minute-by-minute time left, Kalshi bid/ask, the state network's Monte Carlo
    probability and the meta-network inputs, plus the result. Uses play times up to 30 s before each minute."""
    from ..services import context
    from . import wx
    ctx = context.get()
    games = {g["game_id"]: g for g in ctx["games"]}
    sm, tm = ctx["spread_model"], ctx["total_model"]
    sw = current(STATE_W)
    if sw is None:
        raise RuntimeError("state network missing or out of date: run train_state first")
    sig = pregame_signals(seasons)
    cons = defaultdict(list)
    for c in db.query("SELECT * FROM inplay_contracts WHERE season IN (%s)" % ",".join("?" * len(seasons)),
                      tuple(seasons)):
        cons[c["game_id"]].append(c)
    ticks = defaultdict(list)
    for r in db.query("SELECT ticker, ts, bid, ask FROM inplay_ticks WHERE bid IS NOT NULL ORDER BY ticker, ts"):
        ticks[r["ticker"]].append((r["ts"], r["bid"], r["ask"]))
    kick = {r["ticker"]: (r["bid"] + r["ask"]) / 2 for r in db.query(
        "SELECT ticker, bid, ask FROM calib_obs WHERE horizon=0.5")}
    pbp = {s: pbp_season(s) for s in seasons}
    out = []
    for gid, cs in cons.items():
        g = games.get(gid)
        cs = [c for c in cs if ticks.get(c["ticker"])]
        if not g or not cs or g["spread_line"] is None or g["total_line"] is None:
            continue
        d = pbp[g["season"]]
        wxv = wx.vector(g)
        ix = np.flatnonzero((d["game_id"] == gid) & ~np.isnan(d["tod"]) & ~np.isnan(d["game_seconds_remaining"]))
        if len(ix) < 50:
            continue
        ix = ix[np.argsort(d["tod"][ix], kind="stable")]
        tods = d["tod"][ix]
        mins = np.arange(tods[0] - 120, tods[-1] + 60, STEP_S)
        j = np.searchsorted(tods, mins - 30, side="right") - 1
        pre = j < 0
        jj = ix[np.maximum(j, 0)]
        col = lambda k, fill: np.where(pre, fill, d[k][jj])  # noqa: E731
        hs, as_ = col("total_home_score", 0.0), col("total_away_score", 0.0)
        hs, as_ = np.nan_to_num(hs), np.nan_to_num(as_)
        sl = col("game_seconds_remaining", GAME_S)
        X = state_features(sl, hs, as_, col("pos", 0.0), col("yardline_100", np.nan), col("down", np.nan),
                           col("ydstogo", np.nan), col("home_timeouts_remaining", 3.0),
                           col("away_timeouts_remaining", 3.0), np.full(len(mins), g["spread_line"]),
                           np.full(len(mins), g["total_line"]), (col("qtr", 1.0) >= 5).astype(float),
                           np.tile(wxv, (len(mins), 1)))
        P = state_params(sw, X)
        specs = [contract_spec(c["kind"], c["team"], c["strike"], g["home"]) for c in cs]
        ps = np.array(mc_probs(P, hs, as_, [specs] * len(mins), n=n_draws))     # (minutes, contracts)
        s_lstm, s_mu = sig.get(gid, {}).get("lstm", (0.0, 0.0)), sig.get(gid, {}).get("matchup", (0.0, 0.0))
        game_eps = []
        for k, c in enumerate(cs):
            tt = np.array([t for t, _, _ in ticks[c["ticker"]]])
            q = np.searchsorted(tt, mins, side="right") - 1
            fresh = (q >= 0) & (mins - tt[np.maximum(q, 0)] <= 600)
            bid = np.where(fresh, np.array([b for _, b, _ in ticks[c["ticker"]]])[np.maximum(q, 0)], np.nan)
            ask = np.where(fresh, np.array([a for _, _, a in ticks[c["ticker"]]])[np.maximum(q, 0)], np.nan)
            mid = (bid + ask) / 2
            kind, sign, strike = specs[k]
            if kind == "total":
                p_line = 1 - tm.cdf(strike, g["total_line"])
                lstm_s, mu_s = s_lstm[1] / 14, s_mu[1] / 14
            else:
                F = lambda x: sm.cdf(x, g["spread_line"])  # noqa: E731
                p_line = (1 - F(strike) if sign > 0 else F(-strike)) if kind == "spread" else (1 - F(0) if sign > 0 else F(0))
                lstm_s, mu_s = sign * s_lstm[0] / 14, sign * s_mu[0] / 14
            km = kick.get(c["ticker"], np.nan)
            if np.isnan(km):
                km = mid[np.flatnonzero(~np.isnan(mid))[0]] if (~np.isnan(mid)).any() else 0.5
            p = ps[:, k]
            lag = np.maximum(np.arange(len(mins)) - 5, 0)
            midf = np.where(np.isnan(mid), km, mid)
            F = np.column_stack([
                _logit(p), _logit(midf), p - midf, np.nan_to_num(ask - bid, nan=0.1), np.clip(sl / GAME_S, 0, 1),
                _logit(midf) - _logit(midf[lag]), p - p[lag],
                np.full(len(mins), kind == "game", float), np.full(len(mins), kind == "spread", float),
                np.full(len(mins), kind == "total", float), np.full(len(mins), lstm_s), np.full(len(mins), mu_s),
                np.full(len(mins), _logit(np.array(p_line))), np.full(len(mins), _logit(np.array(km))),
                np.tile(wxv, (len(mins), 1))])
            game_eps.append({"ticker": c["ticker"], "kind": kind, "result": int(c["result"]), "sl": sl, "bid": bid,
                             "ask": ask, "p_state": p, "X": F, "team": c["team"], "strike": c["strike"]})
        out.append({"game_id": gid, "season": g["season"], "week": g["week"], "home": g["home"], "away": g["away"],
                    "gameday": g["gameday"], "final": (g["home_score"], g["away_score"]), "contracts": game_eps})
    log_fn(f"{len(out)} games with in-game prices ({', '.join(map(str, seasons))})")
    return sorted(out, key=lambda e: e["gameday"])


# ================================================================ meta network
def meta_rows(sub):
    """(contract, minute) rows with a live quote -> (X, result)."""
    X, y = [], []
    for e in sub:
        for c in e["contracts"]:
            ok = ~np.isnan(c["bid"])
            X.append(c["X"][ok])
            y.append(np.full(ok.sum(), c["result"], float))
    return np.concatenate(X), np.concatenate(y)


def split_rows(eps):
    """Training games and the last 20% (by date) for validation."""
    n_val = max(1, len(eps) // 5)
    return meta_rows(eps[:-n_val]), meta_rows(eps[-n_val:])


def _baselines(Xv, yv):
    ps, pk = 1 / (1 + np.exp(-Xv[:, 0])), 1 / (1 + np.exp(-Xv[:, 1]))
    return {"state_mc": float(((ps - yv) ** 2).mean()), "kalshi_mid": float(((pk - yv) ** 2).mean())}


def train_model(sid, eps, log_fn=print):
    """Fit layer 2 for one strategy on these games and save it."""
    from . import trees
    kind = MODELS[sid]["kind"]
    if kind == "nn":
        return train_meta(eps, log_fn=log_fn)
    (Xt, yt), (Xv, yv) = split_rows(eps)
    w, info = trees.fit(kind, Xt, yt, Xv, yv, log_fn=log_fn)
    if info.get("importance"):
        info["top"] = sorted(zip(META_FEATS, info["importance"]), key=lambda t: -t[1])[:5]
    meta = {"feats": list(META_FEATS), "brier": {"meta": info.pop("val_brier"), **_baselines(Xv, yv)},
            "n": int(len(yt) + len(yv)), "info": info, "trained_on": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    _save(MODELS[sid]["file"], w, meta)
    return {**w, "meta": meta}


def model_p(w, X):
    """Probability a contract pays from any layer-2 model (network or trees)."""
    from . import trees
    if "kind" in w:
        return trees.predict(w, X)
    return meta_p(w, X)


def train_meta(eps, log_fn=print):
    """Logistic-output MLP on (contract, minute) rows with a live quote; the last 20% of games pick the epoch."""
    from . import gpu
    torch, dev = gpu.torch(), gpu.device()
    (Xt, yt), (Xv, yv) = split_rows(eps)
    mean, std = Xt.mean(0), Xt.std(0) + 1e-6
    tx, ty = (torch.tensor((Xt - mean) / std, dtype=torch.float32, device=dev),
              torch.tensor(yt, dtype=torch.float32, device=dev))
    vx, vy = (torch.tensor((Xv - mean) / std, dtype=torch.float32, device=dev),
              torch.tensor(yv, dtype=torch.float32, device=dev))
    loss = torch.nn.BCEWithLogitsLoss()
    best, best_v = None, np.inf
    torch.manual_seed(0)
    net = _mlp(Xt.shape[1], [32, 16], 1).to(dev)
    opt = torch.optim.AdamW(net.parameters(), lr=1e-3, weight_decay=1e-3)
    wait = 0
    for ep in range(60):
        net.train()
        for ix in torch.randperm(len(tx), device=dev).split(1024):
            opt.zero_grad()
            loss(net(tx[ix])[:, 0], ty[ix]).backward()
            opt.step()
        net.eval()
        with torch.inference_mode():
            v = loss(net(vx)[:, 0], vy).item()
        if v < best_v - 1e-5:
            best_v, best, wait = v, {k: t.clone() for k, t in net.state_dict().items()}, 0
        else:
            wait += 1
            if wait >= 6:
                break
    net.load_state_dict(best)
    w = _to_numpy(net, 3)
    with torch.inference_mode():
        pm = torch.sigmoid(net(vx)[:, 0]).cpu().numpy()
    brier = {"meta": float(((pm - yv) ** 2).mean()), **_baselines(Xv, yv)}
    log_fn(f"meta network: validation Brier {brier['meta']:.4f} | state MC {brier['state_mc']:.4f} | "
           f"Kalshi mid {brier['kalshi_mid']:.4f} ({len(yt):,} train rows)")
    meta = {"mean": mean.tolist(), "std": std.tolist(), "feats": list(META_FEATS), "brier": brier, "n": int(len(yt)),
            "trained_on": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    _save(META_W, w, meta)
    return {**w, "meta": meta}


def meta_p(w, X):
    m = w["meta"]
    z = mlp_forward(w, (X - np.asarray(m["mean"])) / np.asarray(m["std"]))[:, 0]
    return 1 / (1 + np.exp(-z))


def attach_meta(eps, w):
    for e in eps:
        for c in e["contracts"]:
            c["p"] = model_p(w, c["X"])


# ================================================================ policy + Monte Carlo search
THETA_RANGES = {"enter_edge": (0.02, 0.15), "close_edge": (0.0, 0.10), "reverse_edge": (0.03, 0.20),
                "cooldown_min": (1, 10), "max_actions": (1, 6), "min_left_open_min": (0, 15), "max_spread": (0.02, 0.10)}
OPTIONS = {     # the ways to run it that the Monte Carlo compares (each with the searched thresholds)
    "full": {"close": True, "reverse": True, "kinds": KINDS},
    "no_reverse": {"close": True, "reverse": False, "kinds": KINDS},
    "hold_to_settle": {"close": False, "reverse": False, "kinds": KINDS},
    "moneyline_only": {"close": True, "reverse": True, "kinds": ("game",)},
    "spread_only": {"close": True, "reverse": True, "kinds": ("spread",)},
    "total_only": {"close": True, "reverse": True, "kinds": ("total",)},
}


def simulate_game(e, th, rate, trades=None):
    """Run the policy through one game's minutes; one contract per position. -> (P&L, cost of every buy)."""
    pnl = staked = 0.0
    for c in e["contracts"]:
        if c["kind"] not in th["kinds"]:
            continue
        pos, last, acts = 0, -10 ** 9, 0
        bid, ask, p, sl = c["bid"], c["ask"], c["p"], c["sl"]
        for i in range(len(p)):
            b, a = bid[i], ask[i]
            if b != b or a - b > th["max_spread"] or i - last < th["cooldown_min"]:
                continue
            pi = p[i]
            buy_y, buy_n = a + _fee(a, rate), (1 - b) + _fee(1 - b, rate)
            if pos == 0:
                if acts >= th["max_actions"] or sl[i] < th["min_left_open_min"] * 60 or not (0.02 <= a and b <= 0.98):
                    continue
                ey, en = pi - buy_y, (1 - pi) - buy_n
                if max(ey, en) >= th["enter_edge"]:
                    pos, cost = (1, buy_y) if ey >= en else (-1, buy_n)
                    pnl, staked, last, acts = pnl - cost, staked + cost, i, acts + 1
                    if trades is not None:
                        trades.append((e["game_id"], c["kind"], i, "open YES" if pos > 0 else "open NO", cost))
                continue
            if pos > 0:
                exit_px, hold, other = b - _fee(b, rate), pi, (1 - pi) - buy_n
            else:
                exit_px, hold, other = (1 - a) - _fee(1 - a, rate), 1 - pi, pi - buy_y
            if th["reverse"] and other >= th["reverse_edge"] and acts < th["max_actions"]:
                new_cost = buy_n if pos > 0 else buy_y
                pnl, staked = pnl + exit_px - new_cost, staked + new_cost
                pos, last, acts = -pos, i, acts + 1
                if trades is not None:
                    trades.append((e["game_id"], c["kind"], i, "reverse to " + ("YES" if pos > 0 else "NO"), exit_px))
            elif th["close"] and exit_px - hold >= th["close_edge"]:
                pnl, pos, last = pnl + exit_px, 0, i
                if trades is not None:
                    trades.append((e["game_id"], c["kind"], i, "close", exit_px))
        if pos:
            pnl += 1.0 if (pos > 0) == bool(c["result"]) else 0.0
    return pnl, staked


def evaluate(eps, th, rate):
    r = [simulate_game(e, th, rate) for e in eps]
    return np.array([x[0] for x in r]), np.array([x[1] for x in r])


def bootstrap(pnl, B=2000, seed=1):
    rng = np.random.default_rng(seed)
    if len(pnl) == 0:
        return {"mean": 0.0, "p5": 0.0, "p95": 0.0, "p_loss": None}
    means = pnl[rng.integers(0, len(pnl), (B, len(pnl)))].mean(1)
    return {"mean": float(pnl.mean()), "p5": float(np.percentile(means, 5)), "p10": float(np.percentile(means, 10)),
            "p95": float(np.percentile(means, 95)), "p_loss": float((means < 0).mean())}


def random_theta(rng):
    th = {}
    for k, (lo, hi) in THETA_RANGES.items():
        v = rng.uniform(lo, hi)
        th[k] = int(round(v)) if k in ("cooldown_min", "max_actions", "min_left_open_min") else round(float(v), 3)
    th["reverse_edge"] = max(th["reverse_edge"], th["enter_edge"])
    return th


def search(train_eps, rate, n_theta=160, log_fn=print):
    """Monte Carlo policy search: random thresholds x each option, scored on 2,000 bootstrap resamples of the
    training games; the objective is the 10th percentile of the mean P&L per game (robust to luck)."""
    rng = np.random.default_rng(7)
    thetas = [random_theta(rng) for _ in range(n_theta)]
    best = {}
    for name, opt in OPTIONS.items():
        scored = []
        for th in thetas:
            full = {**th, **opt}
            pnl, staked = evaluate(train_eps, full, rate)
            bs = bootstrap(pnl, B=500)
            scored.append((bs["p10"], full, bs, float(pnl.sum()), float(staked.sum())))
        scored.sort(key=lambda t: -t[0])
        best[name] = scored[0]
        log_fn(f"option {name}: best 10th-percentile P&L/game {scored[0][0]:+.4f}, mean {scored[0][2]['mean']:+.4f}")
    return best


def _clock(sl):
    sl = max(float(sl), 0.0)
    if sl > GAME_S:
        return "pregame"
    q = min(4, int((GAME_S - sl) // 900) + 1)
    left = sl - (4 - q) * 900
    return f"Q{q} {int(left // 60)}:{int(left % 60):02d}"


def run_backtest(n_theta=160, models=None, log_fn=print):
    """For each layer-2 model (network, boosted trees, forest, tree): train it on 2025, pick its policy by Monte
    Carlo on 2025, backtest every option on 2026. Models whose training library is missing keep their last result."""
    from . import tuning
    models = [m for m in (models or MODELS) if can_train(m)]
    _status(state="running", msg="building minute-by-minute games (2025, 2026)")
    rate = tuning.get()["kalshi_fee_rate"]
    eps25, eps26 = episodes([2025], log_fn=log_fn), episodes([2026], log_fn=log_fn)
    out = {}
    for sid in models:
        name = MODELS[sid]["name"]
        _status(state="running", msg=f"{name}: out-of-fold predictions for 2025")
        oof_attach(sid, eps25, log_fn=log_fn)
        _status(state="running", msg=f"{name}: training on all of 2025")
        w = train_model(sid, eps25, log_fn=log_fn)
        attach_meta(eps26, w)
        _status(state="running", msg=f"{name}: Monte Carlo policy search on 2025")
        out[sid] = _backtest_one(sid, w, eps25, eps26, rate, n_theta, log_fn)
    _status(state="done", msg="; ".join(f"{MODELS[k]['short']}: {v['chosen'].replace('_', ' ')}" for k, v in out.items()))
    return out


def oof_attach(sid, eps, folds=OOF_FOLDS, log_fn=print):
    """Each game's probabilities from a model trained without that game (games split into `folds` by date
    order, interleaved), so the policy search on 2025 sees out-of-sample predictions, as it will live."""
    for k in range(folds):
        test = [e for i, e in enumerate(eps) if i % folds == k]
        train = [e for i, e in enumerate(eps) if i % folds != k]
        w = train_model(sid, train, log_fn=lambda *a: None)
        attach_meta(test, w)
    log_fn(f"{MODELS[sid]['name']}: out-of-fold 2025 predictions from {folds} folds")


def _backtest_one(sid, w, eps25, eps26, rate, n_theta, log_fn):
    best = search(eps25, rate, n_theta=n_theta, log_fn=log_fn)
    chosen = max(best, key=lambda k: best[k][0])
    options = []
    for name, (p10, th, bs_tr, tr_pnl, tr_staked) in best.items():
        pnl, staked = evaluate(eps26, th, rate)
        bs = bootstrap(pnl)
        options.append({"option": name, "theta": th | {"kinds": list(th["kinds"])},
                        "train": {"games": len(eps25), "pnl": tr_pnl, "staked": tr_staked, **bs_tr},
                        "test": {"games": len(eps26), "pnl": float(pnl.sum()), "staked": float(staked.sum()), **bs}})
    th = best[chosen][1]
    weeks = defaultdict(lambda: {"games": [], "pnl": 0.0, "staked": 0.0, "opens": 0, "closes": 0, "reverses": 0})
    for e in eps26:
        trades = []
        pnl, staked = simulate_game(e, th, rate, trades)
        wk = weeks[e["week"]]
        wk["pnl"] += pnl
        wk["staked"] += staked
        sl_of = {c["kind"]: c["sl"] for c in e["contracts"]}
        tl = [{"kind": k, "when": _clock(sl_of[k][i]), "action": a, "price": round(px, 3)} for _, k, i, a, px in trades]
        wk["opens"] += sum(t["action"].startswith("open") for t in tl)
        wk["closes"] += sum(t["action"] == "close" for t in tl)
        wk["reverses"] += sum(t["action"].startswith("reverse") for t in tl)
        wk["games"].append({"game": f"{e['away']} @ {e['home']}", "final": f"{e['final'][1]}-{e['final'][0]}",
                            "pnl": round(pnl, 3), "staked": round(staked, 3), "trades": tl,
                            "results": {c["kind"]: c["result"] for c in e["contracts"]}})
    res = {"ts": db.utcnow(), "model": MODELS[sid]["name"], "chosen": chosen,
           "theta": th | {"kinds": list(th["kinds"])}, "options": options,
           "meta_net": w["meta"]["brier"], "model_info": w["meta"].get("info"), "state_net": load(STATE_W)["meta"],
           "fee_rate": rate, "weeks": [{"week": k, **v} for k, v in sorted(weeks.items())]}
    db.set_meta(mkey(sid, "backtest"), res)
    db.set_meta(mkey(sid, "policy"), {"option": chosen, "theta": res["theta"], "ts": res["ts"]})
    log_fn(f"{MODELS[sid]['name']}: " + json.dumps({k: v for k, v in res.items() if k in ("chosen", "theta")}))
    return res


def _status(**kw):
    s = db.get_meta("inplay_status") or {}
    s.update(kw, ts=db.utcnow())
    db.set_meta("inplay_status", s)


# ================================================================ live
_LIVE = {"hist": defaultdict(list), "acts": {}, "lock": threading.Lock()}
LIVE_DRAWS = 4000


def policy(cfg, sid="inplay"):
    """The thresholds in use: the Monte Carlo choice (use_mc = 1) or the ones set on the Tuning page."""
    pol = (db.get_meta(mkey(sid, "policy")) or {}).get("theta")
    if cfg.get("use_mc", 1) and pol:
        return {**pol, "kinds": tuple(pol["kinds"]), "source": "Monte Carlo choice"}
    return {k: cfg[k] for k in THETA_RANGES} | {"close": bool(cfg["allow_close"]), "reverse": bool(cfg["allow_reverse"]),
                                                "kinds": KINDS, "source": "Tuning page"}


def _espn_live():
    """ESPN scoreboard -> live game states (score, clock, possession, down & distance, field position, timeouts)."""
    import re

    from ..sources import espn
    from ..teams import team_abbr
    out = {}
    for ev in espn.fetch_scoreboard().get("events", []):
        comp = ev["competitions"][0]
        st = comp.get("status") or ev.get("status") or {}
        teams = {c["homeAway"]: c for c in comp.get("competitors", [])}
        if "home" not in teams or "away" not in teams:
            continue
        home, away = team_abbr(teams["home"]["team"]["abbreviation"]), team_abbr(teams["away"]["team"]["abbreviation"])
        side_of = {teams[s]["team"]["id"]: s for s in teams}
        sit = comp.get("situation") or {}
        period, clock = int(st.get("period") or 1), float(st.get("clock") or 0)
        sl = (4 - period) * 900 + clock if period <= 4 else clock
        pos = {"home": 1.0, "away": -1.0}.get(side_of.get(sit.get("possession")), 0.0)
        ydl = np.nan
        m = re.match(r"([A-Z]+)\s+(\d+)", sit.get("possessionText") or "")
        if m and pos:
            have = home if pos > 0 else away
            ydl = 100 - int(m.group(2)) if team_abbr(m.group(1)) == have else int(m.group(2))
        elif (sit.get("possessionText") or "").strip().endswith("50"):
            ydl = 50.0
        out[ev["id"]] = {"state": (st.get("type") or {}).get("state"), "detail": (st.get("type") or {}).get("shortDetail"),
                         "home": home, "away": away, "hs": float(teams["home"].get("score") or 0),
                         "as": float(teams["away"].get("score") or 0), "sl": float(sl), "period": period, "pos": pos,
                         "ydl": float(ydl), "down": float(sit.get("down") or np.nan) if sit.get("down", -1) > 0 else np.nan,
                         "togo": float(sit.get("distance") or np.nan), "toh": float(sit.get("homeTimeouts", 3)),
                         "toa": float(sit.get("awayTimeouts", 3)), "ot": float(period >= 5)}
    return out


def _pregame(gid, g):
    """The pregame calls, frozen once the game starts (saved while it is still upcoming)."""
    snaps = db.get_meta("inplay_pregame") or {}
    if g["status"] == "pre" or gid not in snaps:
        from . import lstm, predictor
        cons = db.query_one("SELECT home_spread, total FROM consensus WHERE game_id=? AND home_spread IS NOT NULL "
                            "AND fetched_at<=? ORDER BY fetched_at DESC LIMIT 1", (gid, g["kickoff"])) or \
            db.query_one("SELECT home_spread, total FROM consensus WHERE game_id=? AND home_spread IS NOT NULL "
                         "ORDER BY fetched_at DESC LIMIT 1", (gid,))
        if not cons or cons["total"] is None:
            return snaps.get(gid)
        lp = lstm.saved_predictions().get(gid) or {}
        prev = snaps.get(gid) or {}
        snaps[gid] = {"line": predictor.to_paper(cons["home_spread"]), "total": cons["total"],
                      "lstm": [lp.get("d_margin", prev.get("lstm", [0, 0])[0]), lp.get("d_total", prev.get("lstm", [0, 0])[1])],
                      "matchup": prev.get("matchup", [0.0, 0.0]), "kick_mid": prev.get("kick_mid", {})}
        db.set_meta("inplay_pregame", snaps)
    return snaps[gid]


def _pick(quotes, home, away, line, total):
    """Same three contracts as in training."""
    fav = home if line > 0 else away
    pick = {}
    for q in quotes:
        if q.get("yes_bid") is None or q.get("yes_ask") is None:
            continue
        if q["kind"] == "game" and q["team"] == home:
            pick["game"] = (0, q)
        elif q["kind"] == "spread" and q["team"] == fav and q.get("strike") is not None:
            d = abs(q["strike"] - abs(line))
            if "spread" not in pick or d < pick["spread"][0]:
                pick["spread"] = (d, q)
        elif q["kind"] == "total" and q.get("strike") is not None:
            d = abs(q["strike"] - total)
            if "total" not in pick or d < pick["total"][0]:
                pick["total"] = (d, q)
    return [pick[k][1] for k in KINDS if k in pick]


def decide(pos, p, bid, ask, sl, th, rate, acts, last_s, now_s):
    """The policy at one moment for one contract. pos: +1 holding YES, -1 holding NO, 0 flat.
    -> (action, side, edge) with action in open / close / reverse / hold / wait."""
    if ask - bid > th["max_spread"]:
        return "wait", None, None, "bid/ask too wide"
    if now_s - last_s < th["cooldown_min"] * 60:
        return "wait", None, None, "cooling down"
    buy_y, buy_n = ask + _fee(ask, rate), (1 - bid) + _fee(1 - bid, rate)
    if pos == 0:
        ey, en = p - buy_y, (1 - p) - buy_n
        side, e = ("YES", ey) if ey >= en else ("NO", en)
        if acts >= th["max_actions"]:
            return "wait", side, e, "max actions reached"
        if sl < th["min_left_open_min"] * 60:
            return "wait", side, e, "too late to open"
        if e >= th["enter_edge"] and 0.02 <= ask and bid <= 0.98:
            return "open", side, e, f"edge {e * 100:.1f}c"
        return "hold", side, e, f"best edge {e * 100:.1f}c < {th['enter_edge'] * 100:.1f}c"
    if pos > 0:
        exit_px, hold, other, other_side = bid - _fee(bid, rate), p, (1 - p) - buy_n, "NO"
    else:
        exit_px, hold, other, other_side = (1 - ask) - _fee(1 - ask, rate), 1 - p, p - buy_y, "YES"
    if th["reverse"] and other >= th["reverse_edge"] and acts < th["max_actions"]:
        return "reverse", other_side, other, f"other side edge {other * 100:.1f}c"
    if th["close"] and exit_px - hold >= th["close_edge"]:
        return "close", None, exit_px - hold, f"selling beats holding by {(exit_px - hold) * 100:.1f}c"
    return "hold", None, exit_px - hold, f"holding worth {hold:.3f} vs exit {exit_px:.3f}"


def live_step(execute=True):
    """One pass over the games in progress (scheduler: every INPLAY_SECONDS). Saves the view for the In-game tab."""
    from ..trading import strategies
    from ..trading.feed import FEED
    from . import tuning
    now = datetime.now(timezone.utc)
    games = db.query("SELECT * FROM games WHERE kickoff>=? AND kickoff<=? ORDER BY kickoff",
                     ((now - timedelta(hours=5)).isoformat(), (now + timedelta(minutes=30)).isoformat()))
    if not games:
        db.set_meta("inplay_live", {"ts": db.utcnow(), "games": [], "note": "no game in progress or about to start"})
        return "no live games"
    for g in games:
        if g["status"] == "pre":
            _pregame(g["id"], g)
    if not any(g["status"] == "in" or datetime.fromisoformat(g["kickoff"].replace("Z", "+00:00")) <= now for g in games):
        db.set_meta("inplay_live", {"ts": db.utcnow(), "games": [], "note": "next kickoff within 30 min"})
        return "waiting for kickoff"
    from . import wx
    sw = current(STATE_W)
    allcfg = strategies.settings()
    rate = tuning.get()["kalshi_fee_rate"]
    mods = {}
    for sid, m in MODELS.items():
        w = current(m["file"])
        if w is not None:
            mods[sid] = {"w": w, "cfg": allcfg[sid], "th": policy(allcfg[sid], sid)}
    if not sw or not mods:
        db.set_meta("inplay_live", {"ts": db.utcnow(), "games": [], "note": "networks not trained yet"})
        return "not trained"
    live = _espn_live()
    engine = _engine()
    held, owner = {}, {}
    if engine:
        try:
            es = engine.settings()
            for p in engine.portfolio()["positions"]:
                held[p["ticker"]] = p
                owner[p["ticker"]] = engine._opened(es, p)[0]
        except Exception as e:  # noqa: BLE001
            log.warning("in-game: portfolio unavailable: %s", e)
    view, now_s = [], now.timestamp()
    ctxm = _models()
    for g in games:
        st = live.get(g["id"])
        if not st or st["state"] != "in":
            continue
        pre = _pregame(g["id"], g)
        if not pre:
            continue
        line, total = pre["line"], pre["total"]
        quotes = _pick([q for q in FEED.quotes.values() if q.get("game_id") == g["id"]], st["home"], st["away"], line, total)
        wxr = _live_wx(g)
        wxv = wx.normalise(*wxr)
        X = state_features(np.array([st["sl"]]), np.array([st["hs"]]), np.array([st["as"]]), np.array([st["pos"]]),
                           np.array([st["ydl"]]), np.array([st["down"]]), np.array([st["togo"]]), np.array([st["toh"]]),
                           np.array([st["toa"]]), np.array([line]), np.array([total]), np.array([st["ot"]]),
                           wxv[None, :])
        P = state_params(sw, X)
        specs = [contract_spec(q["kind"], q["team"], q["strike"], st["home"]) for q in quotes]
        ps = mc_probs(P, np.array([st["hs"]]), np.array([st["as"]]), [specs], n=LIVE_DRAWS)[0] if specs else []
        win = mc_probs(P, np.array([st["hs"]]), np.array([st["as"]]), [[("game", 1, 0.0)]], n=LIVE_DRAWS)[0][0]
        rows = []
        for q, p_state in zip(quotes, ps):
            mid = (q["yes_bid"] + q["yes_ask"]) / 2
            hist = _LIVE["hist"][q["ticker"]]
            hist.append((now_s, mid, p_state))
            while hist and hist[0][0] < now_s - 900:
                hist.pop(0)
            old = next((h for h in hist if h[0] >= now_s - 300), hist[0])
            kind, sign, strike = contract_spec(q["kind"], q["team"], q["strike"], st["home"])
            km = pre["kick_mid"].setdefault(q["ticker"], mid)
            lstm_s = (pre["lstm"][1] if kind == "total" else sign * pre["lstm"][0]) / 14
            mu_s = (pre["matchup"][1] if kind == "total" else sign * pre["matchup"][0]) / 14
            if kind == "total":
                p_line = 1 - ctxm["tm"].cdf(strike, total)
            else:
                F = lambda x: ctxm["sm"].cdf(x, line)  # noqa: E731
                p_line = (1 - F(strike) if sign > 0 else F(-strike)) if kind == "spread" else (1 - F(0) if sign > 0 else F(0))
            f = np.array([[_logit(np.array(p_state)), _logit(np.array(mid)), p_state - mid, q["yes_ask"] - q["yes_bid"],
                           min(max(st["sl"] / GAME_S, 0), 1), _logit(np.array(mid)) - _logit(np.array(old[1])),
                           p_state - old[2], kind == "game", kind == "spread", kind == "total", lstm_s, mu_s,
                           _logit(np.array(p_line)), _logit(np.array(km)), *wxv]], dtype=float)
            per = {}
            for sid, m in mods.items():
                cfg, th = m["cfg"], m["th"]
                p = float(model_p(m["w"], f)[0])
                h, own = held.get(q["ticker"]), owner.get(q["ticker"])
                if h and own != sid:
                    per[sid] = {"p": round(p, 4), "action": "wait", "side": None, "edge": None, "done": None,
                                "why": f"position held by {MODELS[own]['short'] if own in MODELS else (own or 'another strategy')}"}
                    continue
                pos = 0 if not h else (1 if h["side"] == "YES" else -1)
                acts, last_s = _LIVE["acts"].get((sid, q["ticker"]), (0, 0.0))
                action, side, edge, why = decide(pos, p, q["yes_bid"], q["yes_ask"], st["sl"], th, rate, acts, last_s, now_s)
                if action in ("open", "close", "reverse") and kind not in th["kinds"]:
                    action, why = "hold", f"{kind} not traded by the chosen option"
                elif action in ("open", "reverse") and not strategies.kind_on(cfg, kind):
                    action, why = "hold", f"{kind} switched off for this strategy"
                done = None
                if action in ("open", "close", "reverse") and not cfg["enabled"]:
                    why += " (strategy off)"
                elif action in ("open", "close", "reverse") and execute and engine and cfg["execute"]:
                    done = _act(engine, sid, action, side, q, h, p, g, st, th, rate, cfg)
                    if done and done.startswith("placed"):
                        _LIVE["acts"][(sid, q["ticker"])] = (acts + (action != "close"), now_s)
                        if action == "close":
                            held.pop(q["ticker"], None)
                            owner.pop(q["ticker"], None)
                        else:
                            held[q["ticker"]] = {"ticker": q["ticker"], "side": side, "count": done.split(" x")[-1].split(" ")[0]}
                            owner[q["ticker"]] = sid
                per[sid] = {"p": round(p, 4), "action": action, "side": side,
                            "edge": None if edge is None else round(float(edge), 4), "why": why, "done": done}
            from ..trading import markets
            h, own = held.get(q["ticker"]), owner.get(q["ticker"])
            rows.append({"ticker": q["ticker"], "kind": kind, "what": markets.describe(q, st["home"], st["away"]),
                         "bid": q["yes_bid"], "ask": q["yes_ask"], "p_state": round(float(p_state), 4),
                         "position": h and f"{h['side']} x{int(float(h['count']))}" + (
                             f" ({MODELS[own]['short'] if own in MODELS else own})" if own else ""),
                         "models": per})
        db.set_meta("inplay_pregame", {**(db.get_meta("inplay_pregame") or {}), g["id"]: pre})
        view.append({"id": g["id"], "home": st["home"], "away": st["away"], "hs": st["hs"], "as": st["as"],
                     "detail": st["detail"], "win_p": round(float(win), 4), "mu_h": round(float(P[0][0]), 1),
                     "mu_a": round(float(P[1][0]), 1), "line": line, "total": total, "contracts": rows,
                     "weather": wx.describe(wxr), "weather_at": (wx.live_row(g["id"]) or {}).get("fetched_at")})
    db.set_meta("inplay_live", {"ts": db.utcnow(), "games": view,
                                "models": {sid: {"name": MODELS[sid]["name"], "short": MODELS[sid]["short"],
                                                 "execute": bool(m["cfg"]["enabled"] and m["cfg"]["execute"])}
                                           for sid, m in mods.items()},
                                "note": None if view else "no game in progress"})
    return f"{len(view)} live games"


_MODELS = {}
N_STATE = 22                     # state network inputs (15 game state + 5 weather + 2 weather x time left)


def current(path):
    """Saved weights if they match today's inputs (None after an input change, until retrained)."""
    w = load(path)
    if w is None:
        return None
    if "kind" in w:
        return w if w["meta"].get("feats") == list(META_FEATS) else None
    n_in = w["w0"].shape[1]
    return w if n_in == (N_STATE if path == STATE_W else len(META_FEATS)) else None


def _live_wx(g):
    """(dome, temp, wind, precip) for an app game: the weather row (pregame forecast, then the rest-of-game
    forecast every few minutes) with the stadium's roof from nflverse's schedule."""
    from ..services import context
    from . import wx
    nv = context.get()["by_espn"].get(g["id"])
    live = wx.live_row(g["id"])
    if nv:
        return wx.raw({**nv, "result": None}, live)
    if g.get("indoor"):
        return wx.INDOOR
    return (0.0, live["temp_f"], live["wind_mph"], live["precip_in"] or 0.0) if live else wx.DEFAULT


def _models():
    if not _MODELS:
        from ..services import context
        ctx = context.get()
        _MODELS.update(sm=ctx["spread_model"], tm=ctx["total_model"])
    return _MODELS


def _engine():
    try:
        from ..trading.engine import ENGINE
        return ENGINE
    except Exception:  # noqa: BLE001
        return None


def _act(engine, sid, action, side, q, held, p, g, st, th, rate, cfg):
    """Place the action through the engine (its risk limits apply). Returns a short result text."""
    from ..trading import markets
    if not engine.lock.acquire(timeout=10):
        return "skipped: engine busy"
    try:
        s = engine.settings()
        if not s["auto"] or s["killed"]:
            return "not placed: auto-trading off" if not s["auto"] else "not placed: kill switch on"
        if action in ("close", "reverse") and held:
            rec = engine.close_position(held, source=sid)
            if rec.get("status") not in ("filled", "partial"):
                return f"close {rec.get('status')}: {rec.get('error') or ''}"
            if action == "close":
                return "placed: closed"
        if action in ("open", "reverse"):
            price = q["yes_ask"] if side == "YES" else round(1 - q["yes_bid"], 4)
            k = price + _fee(price, rate)
            o = {"strategy": sid, "order": "take", "why": f"in-game {MODELS[sid]['short']}: p {p:.3f} ({st['detail']})",
                 "ticker": q["ticker"], "kind": q["kind"], "game_id": g["id"], "matchup": f"{st['away']} @ {st['home']}",
                 "kickoff": g["kickoff"], "description": markets.describe(q, st["home"], st["away"]),
                 "team": q.get("team"), "strike": q.get("strike"), "volume": q.get("volume"), "side": side,
                 "price": price, "p": p if side == "YES" else 1 - p, "phi": (1 - k) / k,
                 "ev": (p if side == "YES" else 1 - p) / k - 1, "edge": (p if side == "YES" else 1 - p) - k,
                 "book_side": "bid" if side == "YES" else "ask", "api_price": price if side == "YES" else round(1 - price, 4),
                 "size": q.get("yes_ask_size" if side == "YES" else "yes_bid_size"), "fee_rate": rate,
                 "min_ev": 0.0, "min_edge": th["enter_edge"] if action == "open" else th["reverse_edge"],
                 "min_price": 0.02, "max_price": 0.98, "stake_mult": cfg["stake_mult"], "needs_model": False,
                 "mid": (q["yes_bid"] + q["yes_ask"]) / 2, "signals": None, "cutoff_min": -10 ** 6}
            engine.contracts[q["ticker"]] = q
            ok, reason, count, _ = engine.check(o, s, engine.portfolio(), {"_resting": engine.resting(s)})
            if not ok:
                return f"not placed: {reason}"
            rec = engine.execute(o, count, "auto")     # an opening order; the strategy is on the order
            return f"placed: {action} {side} x{count} ({rec.get('status')})"
    except Exception as e:  # noqa: BLE001
        log.exception("in-game order failed")
        return f"error: {type(e).__name__}: {e}"
    finally:
        engine.lock.release()
    return None
