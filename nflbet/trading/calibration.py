"""Calibration study of Kalshi NFL prices (Le 2026; Burgi, Deng & Whelan): are prices probabilities?

1. collect(): every settled KXNFLGAME / KXNFLSPREAD / KXNFLTOTAL contract (live + archived endpoints),
   matched to its game's kickoff; hourly candlesticks give the bid/ask mid at fixed horizons before
   kickoff (168, 72, 24, 6, 2, 0.5 h). Stored in calib_obs with the YES/NO result. Incremental.
2. fit(): per horizon, logistic recalibration  P(YES) = logistic(a + b * logit(mid)).
     b > 1  prices too compressed toward 50c (favourite-longshot bias: longshots overpriced)
     b < 1  prices too extreme;  a != 0  a YES/NO tilt (e.g. YES overbought)
   Standard errors are cluster-robust by game (ladder contracts of one game are not independent).
   Out-of-sample Brier / log loss use 2-fold cross-validation split by game.
3. curve(hours): (a, b) for a given time to kickoff, interpolated between horizons, for the strategies.
"""
import hashlib
import logging
import math
import threading
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from .. import db
from ..http import get_json
from ..services import context
from . import markets

log = logging.getLogger("nflbet.calibration")
PUBLIC = markets.PUBLIC
HORIZONS = (168, 72, 24, 6, 2, 0.5)
MAX_SPREAD = 0.10
MIN_FIT_N = 150
ET = ZoneInfo("America/New_York")
_lock = threading.Lock()


def _get(path, params, tries=6):
    """GET with backoff on rate limiting (HTTP 429) and transient errors."""
    delay = 1.0
    for i in range(tries):
        try:
            d, _ = get_json(PUBLIC + path, params, timeout=40)
            return d
        except Exception as e:  # noqa: BLE001
            code = getattr(getattr(e, "response", None), "status_code", None)
            if i == tries - 1 or (code is not None and code not in (429, 500, 502, 503, 504)):
                raise
            time.sleep(delay)
            delay = min(delay * 2, 30)


def _status(**kw):
    s = db.get_meta("calibration_status") or {}
    s.update(kw, ts=db.utcnow())
    db.set_meta("calibration_status", s)


# ------------------------------------------------------------------ collection
def _list_markets(series):
    out = []
    for path, extra in (("/markets", {"status": "settled"}), ("/historical/markets", {})):
        cursor = None
        for _ in range(60):
            p = {"series_ticker": series, "limit": 1000, **extra}
            if cursor:
                p["cursor"] = cursor
            d = _get(path, p)
            for m in d.get("markets", []):
                m["_hist"] = path.startswith("/historical")   # archived: candles only via the historical endpoint
            out += d.get("markets", [])
            cursor = d.get("cursor")
            if not cursor or not d.get("markets"):
                break
            time.sleep(0.1)
    seen, uniq = set(), []
    for m in out:
        if m["ticker"] not in seen:
            seen.add(m["ticker"])
            uniq.append(m)
    return uniq


def _kickoffs():
    """(frozenset(teams), date) -> (kickoff datetime UTC, season) from the games table and nflverse."""
    idx = {}
    for g in db.query("SELECT home, away, kickoff, season FROM games"):
        ko = datetime.fromisoformat(g["kickoff"].replace("Z", "+00:00"))
        idx.setdefault(frozenset((g["home"], g["away"])), []).append((ko, g["season"]))
    try:
        for g in context.get()["games"]:
            if not g.get("gameday") or not g.get("home"):
                continue
            hh, mm = (g.get("gametime") or "13:00").split(":")[:2]
            d = datetime.fromisoformat(g["gameday"]).replace(hour=int(hh), minute=int(mm), tzinfo=ET)
            idx.setdefault(frozenset((g["home"], g["away"])), []).append((d.astimezone(timezone.utc), g["season"]))
    except Exception as e:  # noqa: BLE001
        log.warning("nflverse kickoffs unavailable: %s", e)
    return idx


def _find_kickoff(idx, pair, t):
    best = None
    for ko, season in idx.get(frozenset(pair), []):
        if t is None or abs(ko - t) <= timedelta(days=2):
            if best is None or (t and abs(ko - t) < abs(best[0] - t)):
                best = (ko, season)
    return best


def _px(d, key):
    d = d or {}
    v = d.get(key, d.get(key.removesuffix("_dollars")))   # live API: close_dollars; historical: close
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _sample(ticker, candles, evt, ev, kick, k_ts, res):
    """One observation per horizon: the latest hourly candle at or before the target time, if fresh and tight."""
    out = []
    candles = sorted(candles, key=lambda c: c["end_period_ts"])
    for h in HORIZONS:
        target = k_ts - h * 3600
        stale = max(3 * 3600, h * 3600 * 0.25)
        prior = [c for c in candles if target - stale <= c["end_period_ts"] <= target]
        if not prior:
            continue
        c = prior[-1]
        bid, ask = _px(c.get("yes_bid"), "close_dollars"), _px(c.get("yes_ask"), "close_dollars")
        if bid is None or ask is None or not (0 < ask - bid <= MAX_SPREAD + 1e-9):
            continue
        mid = (bid + ask) / 2
        if not (0.01 <= mid <= 0.99):
            continue
        out.append((ticker, evt, ev["kind"], h, mid, bid, ask, res.get(ticker), kick.isoformat(), ev["season"]))
    return out


def collect(max_events=None):
    """Download and store observations; returns number of new events processed."""
    if not _lock.acquire(blocking=False):
        return 0
    try:
        from .. import history
        _status(state="running", msg="reading the price archive")
        history.restore(("calib_obs", "calib_events"))      # anything archived is not downloaded again
        _status(state="running", msg="listing settled markets")
        idx = _kickoffs()
        done = {r["event"] for r in db.query("SELECT event FROM calib_events")}
        events = {}
        for kind, series in markets.SERIES.items():
            for m in _list_markets(series):
                if (m.get("result") or "").lower() not in ("yes", "no"):
                    continue
                m["_kind"] = kind
                c = markets.parse_contract(m)
                if not c or not c["pair"] or m.get("event_ticker") in done:
                    continue
                ko = _find_kickoff(idx, c["pair"], c["time"])
                if not ko:
                    continue
                ev = events.setdefault(m["event_ticker"], {"kind": kind, "kickoff": ko[0], "season": ko[1], "m": []})
                if m.get("_hist") and not float(m.get("volume_fp") or m.get("volume") or 0):
                    continue   # never traded: no quotes to sample, skip the per-ticker request
                ev["m"].append((m["ticker"], 1 if m["result"].lower() == "yes" else 0, bool(m.get("_hist"))))
        todo = sorted(events.items(), key=lambda kv: kv[1]["kickoff"])
        if max_events:
            todo = todo[-max_events:]
        _status(state="running", msg=f"downloading prices for {len(todo)} events", done=0, total=len(todo))
        for i, (evt, ev) in enumerate(todo):
            kick = ev["kickoff"]
            k_ts = int(kick.timestamp())
            rows, ok = [], True
            res = {t: r for t, r, _ in ev["m"]}
            live = [t for t, _, hist in ev["m"] if not hist]
            batches = [("/markets/candlesticks", {"market_tickers": ",".join(live[j:j + 50])})
                       for j in range(0, len(live), 50)]
            batches += [(f"/historical/markets/{t}/candlesticks", {"_t": t}) for t, _, hist in ev["m"] if hist]
            for path, extra in batches:
                tick = extra.pop("_t", None)
                try:
                    d = _get(path, {**extra, "start_ts": k_ts - 170 * 3600, "end_ts": k_ts, "period_interval": 60})
                except Exception as e:  # noqa: BLE001
                    log.warning("candles %s: %s", evt, e)
                    ok = False
                    continue
                series = d.get("markets") if tick is None else [{"market_ticker": tick, "candlesticks": d.get("candlesticks", [])}]
                for mk in series or []:
                    rows += _sample(mk["market_ticker"], mk.get("candlesticks", []), evt, ev, kick, k_ts, res)
                time.sleep(0.15)
            with db.connect() as cx:
                cx.executemany("INSERT OR REPLACE INTO calib_obs(ticker, event, kind, horizon, price, bid, ask, result, "
                               "kickoff, season) VALUES(?,?,?,?,?,?,?,?,?,?)", [r for r in rows if r[7] is not None])
                if ok:   # failed downloads are retried on the next run
                    cx.execute("INSERT OR REPLACE INTO calib_events(event, status, ts) VALUES(?,?,?)",
                               (evt, "ok", db.utcnow()))
            if i % 10 == 0:
                _status(state="running", msg=f"downloading prices: {i + 1}/{len(todo)} events", done=i + 1,
                        total=len(todo))
        fit()
        _status(state="done", msg=f"{len(todo)} new events processed")
        return len(todo)
    except Exception as e:  # noqa: BLE001
        log.exception("calibration collect failed")
        _status(state="error", msg=f"{type(e).__name__}: {e}")
        return 0
    finally:
        _lock.release()


def start_background():
    threading.Thread(target=collect, daemon=True).start()


# ------------------------------------------------------------------ fitting
def logit(p):
    p = min(max(p, 1e-4), 1 - 1e-4)
    return math.log(p / (1 - p))


def sig(x):
    return 1 / (1 + math.exp(-max(min(x, 35), -35)))


def _fit_logistic(xs, ys, iters=25):
    """IRLS for y ~ a + b x. Returns (a, b, XtWX^-1)."""
    a, b = 0.0, 1.0
    for _ in range(iters):
        g0 = g1 = h00 = h01 = h11 = 0.0
        for x, y in zip(xs, ys):
            p = sig(a + b * x)
            w = p * (1 - p)
            r = y - p
            g0 += r
            g1 += r * x
            h00 += w
            h01 += w * x
            h11 += w * x * x
        det = h00 * h11 - h01 * h01
        if det <= 1e-12:
            break
        da = (h11 * g0 - h01 * g1) / det
        db_ = (-h01 * g0 + h00 * g1) / det
        a, b = a + da, b + db_
        if abs(da) + abs(db_) < 1e-9:
            break
    det = h00 * h11 - h01 * h01
    inv = ((h11 / det, -h01 / det), (-h01 / det, h00 / det)) if det > 1e-12 else None
    return a, b, inv


def _cluster_se(xs, ys, groups, a, b, inv):
    """Cluster-robust (by game) standard errors for (a, b)."""
    if inv is None:
        return None, None
    meat = {}
    for x, y, g in zip(xs, ys, groups):
        r = y - sig(a + b * x)
        s = meat.setdefault(g, [0.0, 0.0])
        s[0] += r
        s[1] += r * x
    m00 = sum(s[0] * s[0] for s in meat.values())
    m01 = sum(s[0] * s[1] for s in meat.values())
    m11 = sum(s[1] * s[1] for s in meat.values())
    (i00, i01), (i10, i11) = inv
    # V = inv * M * inv
    t00, t01 = i00 * m00 + i01 * m01, i00 * m01 + i01 * m11
    t10, t11 = i10 * m00 + i11 * m01, i10 * m01 + i11 * m11
    v00 = t00 * i00 + t01 * i10
    v11 = t10 * i01 + t11 * i11
    return math.sqrt(max(v00, 0)), math.sqrt(max(v11, 0))


def _scores(ps, ys):
    n = len(ys)
    brier = sum((p - y) ** 2 for p, y in zip(ps, ys)) / n
    ll = -sum(y * math.log(max(p, 1e-6)) + (1 - y) * math.log(max(1 - p, 1e-6)) for p, y in zip(ps, ys)) / n
    return brier, ll


def _game_key(r):
    # one game = one kickoff + the team pair; all three series of a game share a fold/cluster
    return r["kickoff"] + "|" + "".join(sorted(r["event"].rsplit("-", 1)[-1][7:]))


def _fit_rows(rows):
    xs = [logit(r["price"]) for r in rows]
    ys = [r["result"] for r in rows]
    groups = [_game_key(r) for r in rows]
    a, b, inv = _fit_logistic(xs, ys)
    se_a, se_b = _cluster_se(xs, ys, groups, a, b, inv)
    # 2-fold cross-validation by game
    fold = [int(hashlib.md5(g.encode()).hexdigest(), 16) % 2 for g in groups]
    ps_cv = [None] * len(rows)
    for f in (0, 1):
        tr = [i for i in range(len(rows)) if fold[i] != f]
        if len(tr) < 30:
            ps_cv = None
            break
        fa, fb, _ = _fit_logistic([xs[i] for i in tr], [ys[i] for i in tr])
        for i in range(len(rows)):
            if fold[i] == f:
                ps_cv[i] = sig(fa + fb * xs[i])
    raw_b, raw_ll = _scores([r["price"] for r in rows], ys)
    out = {"n": len(rows), "games": len(set(groups)), "a": a, "b": b, "se_a": se_a, "se_b": se_b,
           "brier_raw": raw_b, "logloss_raw": raw_ll, "yes_rate": sum(ys) / len(ys),
           "avg_price": sum(r["price"] for r in rows) / len(rows)}
    if ps_cv:
        out["brier_cal"], out["logloss_cal"] = _scores(ps_cv, ys)
    out.update(_mz_rows(rows))
    return out


def _solve2(m, v):
    det = m[0][0] * m[1][1] - m[0][1] * m[1][0]
    if abs(det) < 1e-15:
        return None
    return ((m[1][1] * v[0] - m[0][1] * v[1]) / det, (-m[1][0] * v[0] + m[0][0] * v[1]) / det)


def _ols_mz(xs, ys, groups):
    """Mincer-Zarnowitz regression (Burgi, Deng & Whelan eq. 3): y - p = alpha + psi * p, by OLS, with
    cluster-robust (by game) covariance and the Wald test of alpha = psi = 0 (price an unbiased forecast).
    -> (alpha, psi, se_alpha, se_psi, wald_p) or None."""
    n = len(xs)
    sx, sxx = sum(xs), sum(x * x for x in xs)
    d = [y - x for x, y in zip(xs, ys)]
    xtx = ((n, sx), (sx, sxx))
    coef = _solve2(xtx, (sum(d), sum(x * e for x, e in zip(xs, d))))
    if coef is None:
        return None
    al, ps = coef
    det = n * sxx - sx * sx
    inv = ((sxx / det, -sx / det), (-sx / det, n / det))
    meat = {}
    for x, e, g in zip(xs, d, groups):
        r = e - al - ps * x
        s = meat.setdefault(g, [0.0, 0.0])
        s[0] += r
        s[1] += r * x
    m = [[sum(s[i] * s[j] for s in meat.values()) for j in (0, 1)] for i in (0, 1)]
    t = [[sum(inv[i][k] * m[k][j] for k in (0, 1)) for j in (0, 1)] for i in (0, 1)]
    v = [[sum(t[i][k] * inv[k][j] for k in (0, 1)) for j in (0, 1)] for i in (0, 1)]
    w = _solve2(v, (al, ps))
    wald = al * w[0] + ps * w[1] if w else None
    return al, ps, math.sqrt(max(v[0][0], 0)), math.sqrt(max(v[1][1], 0)), \
        (math.exp(-wald / 2) if wald is not None else None)   # chi-square(2) tail


def mz_prob(price, alpha, psi):
    """Price corrected by a Mincer-Zarnowitz fit: P(YES) = p + alpha + psi * p."""
    return min(max(price + alpha + psi * price, 0.005), 0.995)


def _mz_rows(rows):
    xs = [r["price"] for r in rows]
    ys = [r["result"] for r in rows]
    groups = [_game_key(r) for r in rows]
    f = _ols_mz(xs, ys, groups)
    if not f:
        return {}
    out = {"mz_alpha": f[0], "mz_psi": f[1], "mz_se_alpha": f[2], "mz_se_psi": f[3], "mz_p": f[4]}
    fold = [int(hashlib.md5(g.encode()).hexdigest(), 16) % 2 for g in groups]
    ps_cv = [None] * len(rows)
    for k in (0, 1):
        tr = [i for i in range(len(rows)) if fold[i] != k]
        g = _ols_mz([xs[i] for i in tr], [ys[i] for i in tr], [groups[i] for i in tr]) if len(tr) >= 30 else None
        if not g:
            return out
        for i in range(len(rows)):
            if fold[i] == k:
                ps_cv[i] = mz_prob(xs[i], g[0], g[1])
    out["brier_mz"], out["logloss_mz"] = _scores(ps_cv, ys)
    return out


def returns_by_band(rows, taker_rate, maker_rate):
    """Burgi, Deng & Whelan Figures 5-6 on NFL contracts: average return on investment by 10c price band,
    both sides of every quote. Taker buys at the ask and pays the taker fee; the maker line is what a resting
    bid earned IF it was filled at the bid (maker fee charged; adverse selection ignored, so it is an upper
    bound). Return = (Y - P - C) / (P + C), C = the fee per contract on a 100-lot (paper eq. 2).
    Standard errors are clustered by game."""
    def fee1(p, rate):
        return math.ceil(rate * 100 * p * (1 - p) * 100 - 1e-9) / 100 / 100
    bands = {}
    for r in rows:
        if r.get("bid") is None or r.get("ask") is None:
            continue
        g = _game_key(r)
        y = r["result"]
        for who, rate, px_yes, px_no in (("taker", taker_rate, r["ask"], 1 - r["bid"]),
                                         ("maker", maker_rate, r["bid"], 1 - r["ask"])):
            for p, win in ((px_yes, y), (px_no, 1 - y)):
                if not (0.005 < p < 0.995):
                    continue
                c = fee1(p, rate)
                b = min(int((round(p * 100) - 1) // 10), 9)
                bands.setdefault((who, b), []).append(((win - p - c) / (p + c), g))
    out = []
    for b in range(10):
        row = {"band": f"{b * 10 + 1}-{b * 10 + 10}c"}
        for who in ("taker", "maker"):
            obs = bands.get((who, b), [])
            if len(obs) < 20:
                continue
            mean = sum(x for x, _ in obs) / len(obs)
            cl = {}
            for x, g in obs:
                cl[g] = cl.get(g, 0.0) + (x - mean)
            se = math.sqrt(sum(v * v for v in cl.values())) / len(obs)
            row[who] = {"n": len(obs), "roi": mean, "se": se}
        out.append(row)
    return out


def _reliability(rows, bins=10):
    out = []
    for i in range(bins):
        lo, hi = i / bins, (i + 1) / bins
        sub = [r for r in rows if lo <= r["price"] < hi or (i == bins - 1 and r["price"] == 1)]
        if len(sub) < 10:
            continue
        p = sum(r["price"] for r in sub) / len(sub)
        f = sum(r["result"] for r in sub) / len(sub)
        se = math.sqrt(max(f * (1 - f), 1e-6) / len(sub))
        out.append({"lo": lo, "hi": hi, "n": len(sub), "price": p, "freq": f, "se": se})
    return out


def fit():
    rows = db.query("SELECT * FROM calib_obs")
    if not rows:
        db.set_meta("calibration_fit", None)
        return None
    res = {"ts": db.utcnow(), "n": len(rows), "games": len({_game_key(r) for r in rows}),
           "seasons": sorted({r["season"] for r in rows}), "horizons": [], "kinds": [], "reliability": {}}
    for h in HORIZONS:
        sub = [r for r in rows if r["horizon"] == h]
        if len(sub) >= MIN_FIT_N:
            res["horizons"].append({"h": h, **_fit_rows(sub)})
            res["reliability"][str(h)] = _reliability(sub)
    for kind in ("game", "spread", "total"):
        sub = [r for r in rows if r["kind"] == kind]
        if len(sub) >= MIN_FIT_N:
            res["kinds"].append({"kind": kind, **_fit_rows(sub)})
    res["all"] = _fit_rows(rows)
    res["reliability"]["all"] = _reliability(rows)
    from ..model import tuning
    t = tuning.get()
    res["bands"] = returns_by_band(rows, t["kalshi_fee_rate"], t["kalshi_maker_fee_rate"])
    db.set_meta("calibration_fit", res)
    try:
        from . import edgecheck
        edgecheck.study()
    except Exception:  # noqa: BLE001  the calibration result stands on its own
        log.exception("edge check failed")
    return res


def helps(r):
    """A fit is only trusted if it beats the raw prices OUT OF SAMPLE (cross-validated Brier score)."""
    return r.get("brier_cal") is not None and r["brier_cal"] < r["brier_raw"]


def curve(hours, kind=None):
    """(a, b) of the fitted recalibration for this contract type / time to kickoff, or None when there is
    no study yet. Returns the identity (0, 1) - prices taken at face value - when the study exists but
    its fit does not beat raw prices out of sample: an in-sample bias that doesn't validate is noise."""
    f = db.get_meta("calibration_fit")
    if not f or not f.get("all"):
        return None
    if kind:
        k = next((x for x in f.get("kinds", []) if x["kind"] == kind), None)
        if k and helps(k):
            return k["a"], k["b"]
    good = [x for x in f.get("horizons", []) if helps(x)]
    if not good:
        return 0.0, 1.0
    pts = sorted(((math.log(max(x["h"], 0.25)), x["a"], x["b"]) for x in good), key=lambda t: t[0])
    lh = math.log(max(hours, 0.25))
    if lh <= pts[0][0]:
        return pts[0][1], pts[0][2]
    if lh >= pts[-1][0]:
        return pts[-1][1], pts[-1][2]
    for (x0, a0, b0), (x1, a1, b1) in zip(pts, pts[1:]):
        if x0 <= lh <= x1:
            w = (lh - x0) / (x1 - x0) if x1 > x0 else 0
            return a0 + w * (a1 - a0), b0 + w * (b1 - b0)
    return None
