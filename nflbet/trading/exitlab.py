"""Exit lab: test take-profit / stop-loss levels on real Kalshi NFL prices, with a Monte Carlo bootstrap.

Data: one-minute Kalshi bid/ask for every game's moneyline, main spread and main total, from 15 minutes before
kickoff to the end of the game, with the result (inplay_ticks / inplay_contracts, collected by the in-game
backtest; 2025-26). The engine's own scans (kalshi_ticks, with their archive in data/history) fill in the path
before that for the app's own trades.

Each trade is replayed minute by minute exactly as the engine's exits work (engine.exit_status / run_exits):
  return = (contracts x bid - taker exit fee) / (contracts x entry price + entry fee) - 1
  a level fires once it has held for `confirm` minutes in a row; the position sells at the bid `delay` minutes
  later (the market order after the confirming scan); stop loss wins a tie; no exit = held to settlement (no fee).
Every pair on the grid (TP_GRID x SL_GRID; 0 = off) is scored on the same trades.

Entries (none of them is a strategy's own signal, which has no price history to replay):
  pregame  every contract, YES and NO, at the first quote 15 minutes before kickoff (or later, see entry_min)
  ingame   every contract, YES and NO, at `draws` random minutes in the first 150 minutes after kickoff
  orders   the app's own filled opening orders in one mode, where the price path after the fill is stored
So a result says what an exit rule does to an average entry at those prices, not to a strategy with an edge.

Monte Carlo: games are resampled with replacement (`boot` draws); each draw re-scores every pair on the same
games, giving the 10th / 50th / 90th percentile of the return and how often a pair beat holding to settlement.
Levels are chosen on 2025 and reported on 2026, which the choice never saw.
"""
import logging
import threading
from datetime import datetime, timezone

import numpy as np

from .. import db

log = logging.getLogger("nflbet.exitlab")

TP_GRID = (0, 5, 10, 15, 20, 25, 30, 40, 50, 75, 100)
SL_GRID = (0, 5, 10, 15, 20, 25, 30, 40, 50)
META, STATUS = "exit_lab", "exit_lab_status"
FIT, TEST = 2025, 2026
DEFAULTS = {"entry": "pregame", "entry_min": 15, "draws": 3, "kinds": ["game", "spread", "total"], "side": "both",
            "min_price": 0.05, "max_price": 0.95, "taker": 1, "count": 10, "confirm": 2, "delay": 1,
            "boot": 1000, "pick": "p10", "mode": "demo", "seed": 7}
ENTRIES = ("pregame", "ingame", "orders")
PICKS = {"p10": "10th percentile return (Monte Carlo)", "roi": "average return", "beat": "chance of beating hold"}
_LOCK = threading.Lock()


# ------------------------------------------------------------------ data
def _fee(count, price, rate):
    """Kalshi fee for `count` contracts at `price` (vectorised markets.fee: rounded up to the cent)."""
    return np.ceil(rate * count * price * (1 - price) * 100 - 1e-9) / 100


def ensure_schema():
    """The in-game price tables (made by the in-game backtest; empty until it has downloaded prices)."""
    from ..model import inplay
    inplay._schema()


def load_paths():
    """ticker -> {game_id, season, kind, result, kickoff (unix s), ts, bid, ask} from the in-game price store."""
    ensure_schema()
    out = {}
    for c in db.query("SELECT * FROM inplay_contracts WHERE result IN (0, 1)"):
        out[c["ticker"]] = {**c, "kickoff": int(datetime.fromisoformat(c["kickoff"]).timestamp()),
                            "ts": [], "bid": [], "ask": []}
    for r in db.query("SELECT ticker, ts, bid, ask FROM inplay_ticks ORDER BY ticker, ts"):
        p = out.get(r["ticker"])
        if p is not None and r["bid"] is not None and r["ask"] is not None:
            p["ts"].append(r["ts"]), p["bid"].append(r["bid"]), p["ask"].append(r["ask"])
    for p in out.values():
        p["ts"], p["bid"], p["ask"] = (np.asarray(p[k], dtype=float) for k in ("ts", "bid", "ask"))
    return {k: v for k, v in out.items() if len(v["ts"]) >= 2}


def _side(p, side):
    """(ts, buy price path, sell price path, payout) for one side of a contract."""
    if side == "YES":
        return p["ts"], p["ask"], p["bid"], float(p["result"])
    return p["ts"], 1 - p["bid"], 1 - p["ask"], 1.0 - p["result"]


def entries(paths, cfg, rng):
    """-> list of trades {game, season, kind, side, ticker, i (entry index), price, ts, sell, payout}."""
    sides = ("YES", "NO") if cfg["side"] == "both" else (cfg["side"],)
    out = []

    def add(p, side, i, price, ts, sell, payout):
        if cfg["min_price"] <= price <= cfg["max_price"] and i < len(ts) - 1:
            out.append({"game": p["game_id"], "season": p["season"], "kind": p["kind"], "side": side,
                        "ticker": p["ticker"], "i": i, "price": float(price), "ts": ts, "sell": sell, "payout": payout})

    if cfg["entry"] == "orders":
        return _order_entries(paths, cfg)
    for p in paths.values():
        if p["kind"] not in cfg["kinds"]:
            continue
        for side in sides:
            ts, buy, sell, pay = _side(p, side)
            px = buy if cfg["taker"] else sell           # maker: rest at the bid and assume it fills
            if cfg["entry"] == "pregame":
                i = int(np.searchsorted(ts, p["kickoff"] - 60 * cfg["entry_min"]))
                if i < len(ts) and ts[i] < p["kickoff"]:
                    add(p, side, i, px[i], ts, sell, pay)
            else:
                ok = np.flatnonzero((ts >= p["kickoff"]) & (ts < p["kickoff"] + 150 * 60))
                for i in (rng.choice(ok, size=min(int(cfg["draws"]), len(ok)), replace=False) if len(ok) else ()):
                    add(p, side, int(i), px[i], ts, sell, pay)
    return out


def _scans(ticker, since):
    """The engine's own quotes for a contract from `since` on: the price archive (data/history) plus the database."""
    from .. import history
    rows = {x["ts"]: x for x in db.query("SELECT ts, bid, ask FROM kalshi_ticks WHERE ticker=? AND ts>=?", (ticker, since))}
    try:
        con = history.connect()
        try:
            if "kalshi_ticks" in {t[0] for t in con.execute("SHOW TABLES").fetchall()}:
                for ts, bid, ask in con.execute("SELECT ts, bid, ask FROM kalshi_ticks WHERE ticker=? AND ts>=?",
                                                [ticker, since]).fetchall():
                    rows.setdefault(ts, {"ts": ts, "bid": bid, "ask": ask})
        finally:
            con.close()
    except Exception:  # noqa: BLE001 - the archive is optional here
        log.debug("archive read failed for %s", ticker, exc_info=True)
    return [rows[k] for k in sorted(rows)]


def _order_entries(paths, cfg):
    """The app's own filled opening orders whose contract has a stored path from (about) the fill onwards."""
    out = []
    rows = db.query("SELECT ts, ticker, side, price, avg_price, fill_count FROM trade_orders WHERE mode=? "
                    "AND fill_count>0 AND description NOT LIKE 'CLOSE %'", (cfg["mode"],))
    for r in rows:
        p = paths.get(r["ticker"])
        if not p or p["kind"] not in cfg["kinds"] or (cfg["side"] != "both" and r["side"] != cfg["side"]):
            continue
        t0 = datetime.fromisoformat(r["ts"]).timestamp()
        ts, bid, ask = p["ts"], p["bid"], p["ask"]
        extra = _scans(r["ticker"], r["ts"])
        if extra:   # recent scans fill the path before the in-game store starts
            et = np.array([datetime.fromisoformat(x["ts"]).timestamp() for x in extra if x["bid"] and x["ask"]])
            eb = np.array([x["bid"] for x in extra if x["bid"] and x["ask"]])
            ea = np.array([x["ask"] for x in extra if x["bid"] and x["ask"]])
            keep = et < (ts[0] if len(ts) else np.inf)
            ts, bid, ask = np.concatenate([et[keep], ts]), np.concatenate([eb[keep], bid]), np.concatenate([ea[keep], ask])
        i = int(np.searchsorted(ts, t0))
        if i >= len(ts) - 1 or ts[i] - t0 > 30 * 60:        # no price within 30 minutes of the fill
            continue
        q = {**p, "ts": ts, "bid": bid, "ask": ask}
        tss, _, sell, pay = _side(q, r["side"])
        price = float(r["avg_price"] or r["price"])
        if cfg["min_price"] <= price <= cfg["max_price"]:
            out.append({"game": p["game_id"], "season": p["season"], "kind": p["kind"], "side": r["side"],
                        "ticker": r["ticker"], "i": i, "price": price, "ts": tss, "sell": sell, "payout": pay})
    return out


# ------------------------------------------------------------------ replay
def _first(hit, k):
    """First index where `hit` has held k values in a row (the confirming index), or None."""
    if k <= 1:
        j = np.flatnonzero(hit)
        return int(j[0]) if len(j) else None
    run = np.convolve(hit.astype(int), np.ones(int(k), dtype=int), "valid")
    j = np.flatnonzero(run == k)
    return int(j[0]) + int(k) - 1 if len(j) else None


def replay(trades, cfg, fee_take, fee_make):
    """-> (ret [pairs x trades], how [pairs x trades]: 0 settle / 1 TP / 2 SL, minutes held, cost per trade)."""
    n = len(trades)
    pairs = [(tp, sl) for tp in TP_GRID for sl in SL_GRID]
    ret = np.zeros((len(pairs), n))
    how = np.zeros((len(pairs), n), dtype=np.int8)
    held = np.zeros((len(pairs), n))
    cost = np.zeros(n)
    cnt, k, delay = int(cfg["count"]), int(cfg["confirm"]), int(cfg["delay"])
    for t, tr in enumerate(trades):
        e = tr["price"]
        c = cnt * e + float(_fee(cnt, e, fee_take if cfg["taker"] else fee_make))
        cost[t] = c
        sell, ts = tr["sell"][tr["i"] + 1:], tr["ts"][tr["i"] + 1:]
        r = (cnt * sell - _fee(cnt, sell, fee_take)) / c - 1
        settle = cnt * tr["payout"] / c - 1
        hit_tp = {tp: _first(r >= tp / 100 - 1e-12, k) for tp in TP_GRID if tp}
        hit_sl = {sl: _first(r <= -sl / 100 + 1e-12, k) for sl in SL_GRID if sl}
        for j, (tp, sl) in enumerate(pairs):
            a, b = hit_tp.get(tp), hit_sl.get(sl)
            if b is not None and (a is None or b <= a):
                x, kind = b, 2
            elif a is not None:
                x, kind = a, 1
            else:
                ret[j, t], held[j, t] = settle, (ts[-1] - tr["ts"][tr["i"]]) / 60
                continue
            x = min(x + delay, len(r) - 1)
            ret[j, t], how[j, t], held[j, t] = r[x], kind, (ts[x] - tr["ts"][tr["i"]]) / 60
    return pairs, ret, how, held, cost


def score(pairs, ret, how, held, cost, games, boot, rng):
    """Per pair: return on money in, Monte Carlo percentiles over resampled games, chance of beating hold."""
    if not len(cost):
        return None
    gid, g_idx = np.unique(games, return_inverse=True)
    G = len(gid)
    pnl_g = np.zeros((len(pairs), G))
    np.add.at(pnl_g.T, g_idx, (ret * cost).T)
    cost_g = np.bincount(g_idx, weights=cost, minlength=G)
    W = rng.multinomial(G, np.full(G, 1 / G), size=int(boot)).astype(float)      # boot x G
    roi_b = (pnl_g @ W.T) / (W @ cost_g)                                          # pairs x boot
    hold = pairs.index((0, 0))
    out = []
    for j, (tp, sl) in enumerate(pairs):
        out.append({"tp": tp, "sl": sl, "roi": float(pnl_g[j].sum() / cost_g.sum()),
                    "p10": float(np.percentile(roi_b[j], 10)), "p50": float(np.percentile(roi_b[j], 50)),
                    "p90": float(np.percentile(roi_b[j], 90)),
                    "beat": None if j == hold else float(np.mean(roi_b[j] > roi_b[hold] + 1e-12)),
                    "tp_n": int((how[j] == 1).sum()), "sl_n": int((how[j] == 2).sum()),
                    "held_min": float(np.mean(held[j]))})
    return {"trades": int(len(cost)), "games": int(G), "pairs": out}


def run(cfg=None, fee_take=None, fee_make=None):
    """Run the whole test and save it (meta exit_lab). -> the saved result."""
    from ..model import tuning
    cfg = {**DEFAULTS, **(cfg or {})}
    t = tuning.get()
    fee_take = t["kalshi_fee_rate"] if fee_take is None else fee_take
    fee_make = t["kalshi_maker_fee_rate"] if fee_make is None else fee_make
    rng = np.random.default_rng(int(cfg["seed"]))
    paths = load_paths()
    trades = entries(paths, cfg, rng)
    if not trades:
        raise ValueError("no trades match these settings (no stored prices, or the filters leave none)")
    pairs, ret, how, held, cost = replay(trades, cfg, fee_take, fee_make)
    games = np.array([tr["game"] for tr in trades])
    season = np.array([tr["season"] for tr in trades])
    res = {"ts": datetime.now(timezone.utc).isoformat(), "cfg": cfg, "fee_take": fee_take, "fee_make": fee_make,
           "tp_grid": TP_GRID, "sl_grid": SL_GRID, "scopes": {}}
    for name, m in (("all", np.ones(len(trades), bool)), (str(FIT), season == FIT), (str(TEST), season == TEST)):
        if m.any():
            res["scopes"][name] = score(pairs, ret[:, m], how[:, m], held[:, m], cost[m], games[m], cfg["boot"], rng)
    res["best"] = choose(res, cfg["pick"])
    db.set_meta(META, res)
    return res


def choose(res, pick):
    """Best pair on the fit season (all seasons when there is no fit season), and its result on the test season."""
    fit = res["scopes"].get(str(FIT)) or res["scopes"].get("all")
    if not fit:
        return None
    key = {"p10": lambda r: r["p10"], "roi": lambda r: r["roi"], "beat": lambda r: r["beat"] or 0}[pick]
    b = max(fit["pairs"], key=key)
    test = res["scopes"].get(str(TEST))
    tb = next((r for r in test["pairs"] if (r["tp"], r["sl"]) == (b["tp"], b["sl"])), None) if test else None
    th = next((r for r in test["pairs"] if (r["tp"], r["sl"]) == (0, 0)), None) if test else None
    return {"tp": b["tp"], "sl": b["sl"], "pick": pick, "fit": b,
            "fit_hold": next(r for r in fit["pairs"] if (r["tp"], r["sl"]) == (0, 0)), "test": tb, "test_hold": th}


def status():
    """Run status; a "running" left behind by a run that was cut off (app closed) reads as interrupted after 10 min."""
    st = db.get_meta(STATUS) or {}
    if st.get("state") == "running" and not _LOCK.locked():
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(st["ts"])).total_seconds()
        if age > 600:
            return {**st, "state": "error", "msg": "the last run was interrupted (the app closed while it ran)"}
    return st


def start_background(cfg):
    """Run in a thread; progress in meta exit_lab_status. -> False if a run is already going."""
    if not _LOCK.acquire(blocking=False):
        return False

    db.set_meta(STATUS, {"state": "running", "msg": "replaying trades", "ts": datetime.now(timezone.utc).isoformat()})

    def go():
        try:
            res = run(cfg)
            db.set_meta(STATUS, {"state": "done", "msg": f"{res['scopes']['all']['trades']} trades",
                                 "ts": datetime.now(timezone.utc).isoformat()})
        except Exception as e:  # noqa: BLE001
            log.exception("exit lab failed")
            db.set_meta(STATUS, {"state": "error", "msg": f"{type(e).__name__}: {e}",
                                 "ts": datetime.now(timezone.utc).isoformat()})
        finally:
            _LOCK.release()
    threading.Thread(target=go, daemon=True, name="exit-lab").start()
    return True


def parse(form):
    """Form fields -> a clamped config (unknown values fall back to the defaults)."""
    d = dict(DEFAULTS)

    def num(k, lo, hi, cast=float):
        try:
            d[k] = cast(min(max(float(form.get(k, d[k])), lo), hi))
        except (TypeError, ValueError):
            pass
    d["entry"] = form.get("entry") if form.get("entry") in ENTRIES else d["entry"]
    d["side"] = form.get("side") if form.get("side") in ("both", "YES", "NO") else d["side"]
    d["pick"] = form.get("pick") if form.get("pick") in PICKS else d["pick"]
    d["mode"] = form.get("mode") if form.get("mode") in ("paper", "demo", "live") else d["mode"]
    kinds = form.getlist("kinds") if hasattr(form, "getlist") else form.get("kinds")
    d["kinds"] = [k for k in (kinds or []) if k in ("game", "spread", "total")] or d["kinds"]
    num("entry_min", 1, 15, int)
    num("draws", 1, 20, int)
    num("min_price", 0.01, 0.99)
    num("max_price", 0.01, 0.99)
    num("count", 1, 1000, int)
    num("confirm", 1, 10, int)
    num("delay", 0, 10, int)
    num("boot", 100, 5000, int)
    num("seed", 0, 10 ** 6, int)
    d["taker"] = 1 if str(form.get("taker", d["taker"])) in ("1", "on", "true") else 0
    d["max_price"] = max(d["max_price"], d["min_price"])
    return d
