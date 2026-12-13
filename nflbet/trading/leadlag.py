"""Measured lead-lag, for the "Measured lead-lag" strategy: after the sportsbooks' number moves, does Kalshi follow?

Everything comes from this app's own scan history (kalshi_ticks): Kalshi's bid / ask on every trading scan (about
once a minute) next to book_p, the sportsbook-only probability of the same contract. No extra data and no API credits.

The sportsbook odds are pulled every few hours, so book_p changes in steps. Each step (a "book update") is one
observation, before kickoff only, per contract kind (game winner / spread / total):
  1. Follow-through: of the books' move, how much had Kalshi already made in the hour before the update, and how much
     did it make in the hour after? Mostly after = the sportsbooks lead. Mostly before = Kalshi leads (or the books
     had moved some time before the pull saw it: the pull times cannot tell those two apart).
  2. Trading test (no orders): within max_age_min of an update, buy the Kalshi side that is cheaper than the books by
     at least the minimum edge after the taker fee, and sell at the bid after each holding time (fee both ways). This
     is the strategy's own entry rule, so the average is what the strategy would have made.
The scan history is kept for 4 days, so the measurement covers the last 4 days. It runs in a background thread at
most every refresh_min minutes, and the result is kept in meta 'lead_lag_measure'.
"""
import bisect
import logging
import threading
from datetime import datetime, timedelta, timezone

from .. import db
from ..teams import team_abbr

log = logging.getLogger("nflbet.leadlag")

HORIZONS = (5, 15, 30, 60, 120)          # holding times tested (minutes)
LOOK_MIN = 60                            # follow-through window before / after an update
TOL_MIN = 10                             # a tick may be this late for "the price N minutes later"
KINDS = {"KXNFLGAME": "game", "KXNFLSPREAD": "spread", "KXNFLTOTAL": "total"}
KIND_NAMES = {"game": "Game winners", "spread": "Spreads", "total": "Totals"}
BOOKS_LEAD, KALSHI_LEADS, UNCLEAR, NO_DATA = "Sportsbooks lead", "Kalshi leads", "No clear leader", "Not enough data"
META = "lead_lag_measure"
MIN_UPDATES = 10                         # book updates needed before naming a leader
MARGIN = 0.10                            # share of the books' move one side must beat the other by

_busy = threading.Lock()


def fee(p, rate):
    """Kalshi's taker fee per contract (before rounding to the cent on the whole order)."""
    return rate * p * (1 - p)


# ---------------------------------------------------------------- tickers -> kickoff
def _event_kickoffs(games):
    """event code (e.g. 26DEC14PITJAC) -> kickoff, for the games given (home, away, kickoff)."""
    cache = {}

    def find(code):
        if code in cache:
            return cache[code]
        ko = None
        try:
            day = datetime.strptime(code[:7].title(), "%y%b%d").date()
        except ValueError:
            day = None
        tail = code[7:]
        pair = None
        for i in (2, 3, 4):
            a, b = team_abbr(tail[:i]), team_abbr(tail[i:])
            if a and b and a != b:
                pair = {a, b}
                break
        if day and pair:
            for g in games:
                k = datetime.fromisoformat(g["kickoff"].replace("Z", "+00:00"))
                if {g["home"], g["away"]} == pair and abs((k.date() - day).days) <= 1:
                    ko = k.timestamp()
                    break
        cache[code] = ko
        return ko
    return find


# ---------------------------------------------------------------- one contract
def _one(t, bid, ask, bp, ko, cfg, rate, upd, trades):
    """Book updates and test trades of one contract's pre-game ticks (lists sorted by time t, unix seconds)."""
    n = len(t)
    tol = TOL_MIN * 60
    mid = [(b + a) / 2 for b, a in zip(bid, ask)]

    def at(when):        # first tick at or after `when` (at most TOL late), before kickoff
        j = bisect.bisect_left(t, when)
        return j if j < n and t[j] - when <= tol and t[j] < ko else None

    def upto(when):      # last tick at or before `when` (at most TOL early)
        j = bisect.bisect_right(t, when) - 1
        return j if j >= 0 and when - t[j] <= tol else None

    changes = [i for i in range(1, n) if abs(bp[i] - bp[i - 1]) > 1e-6]
    for x, i in enumerate(changes):
        d = bp[i] - bp[i - 1]
        if abs(d) >= cfg["min_move"]:
            s = 1 if d > 0 else -1
            j0, j1 = upto(t[i] - LOOK_MIN * 60), at(t[i] + LOOK_MIN * 60)
            if j0 is not None and j1 is not None:
                upd.append((abs(d), (mid[i] - mid[j0]) * s, (mid[j1] - mid[i]) * s))
        # trading test: the first tick within max_age of this update where one side is cheap enough
        stop = min(t[i] + cfg["max_age_min"] * 60, t[changes[x + 1]] if x + 1 < len(changes) else ko, ko)
        k = i
        while k < n and t[k] <= stop:
            yes_edge = bp[k] - ask[k] - fee(ask[k], rate)
            no_price = 1 - bid[k]
            no_edge = (1 - bp[k]) - no_price - fee(no_price, rate)
            if max(yes_edge, no_edge) >= cfg["min_edge"]:
                yes = yes_edge >= no_edge
                entry = ask[k] if yes else no_price
                pnl = {}
                for h in HORIZONS:
                    j = at(t[k] + h * 60)
                    if j is not None:
                        out = bid[j] if yes else 1 - ask[j]
                        pnl[h] = out - entry - fee(entry, rate) - fee(out, rate)
                trades.append(pnl)
                break
            k += 1


# ---------------------------------------------------------------- the measurement
def measure(cfg, rate, days=5):
    """-> {"computed_at", "kinds": {kind: {...}}} from the scan history. cfg needs min_move, min_edge, max_age_min,
    min_trades. Reads the database only."""
    now = datetime.now(timezone.utc)
    since = (now - timedelta(days=days)).isoformat()
    games = db.query("SELECT home, away, kickoff FROM games WHERE kickoff >= ?", ((now - timedelta(days=days + 2)).isoformat(),))
    kickoff = _event_kickoffs(games)
    out = {"computed_at": now.isoformat(), "rate": rate,
           "settings": {k: cfg[k] for k in ("min_move", "min_edge", "max_age_min", "min_trades")}, "kinds": {}}
    with db.connect() as cx:
        for series, kind in KINDS.items():
            upd, trades, events = [], [], set()
            cur = cx.execute("SELECT ticker, ts, bid, ask, book_p FROM kalshi_ticks WHERE ticker > ? AND ticker < ? "
                             "AND ts >= ? AND book_p IS NOT NULL AND bid > 0 AND ask > 0 ORDER BY ticker, ts",
                             (series + "-", series + ".", since))
            tk, rows = None, []

            def flush():
                if not rows:
                    return
                parts = tk.split("-")
                ko = kickoff(parts[1]) if len(parts) >= 3 else None
                if ko is None:
                    return
                pre = [r for r in rows if r[0] < ko]
                if len(pre) < 2:
                    return
                before = (len(upd), len(trades))
                _one([r[0] for r in pre], [r[1] for r in pre], [r[2] for r in pre], [r[3] for r in pre], ko,
                     cfg, rate, upd, trades)
                if (len(upd), len(trades)) != before:
                    events.add(parts[1])

            for r in cur:
                if r[0] != tk:
                    flush()
                    tk, rows = r[0], []
                rows.append((datetime.fromisoformat(r[1]).timestamp(), r[2], r[3], r[4]))
            flush()
            out["kinds"][kind] = summarise(upd, trades, len(events), cfg["min_trades"])
    return out


def summarise(upd, trades, games, min_trades):
    moved = sum(u[0] for u in upd)
    before = sum(u[1] for u in upd) / moved if moved else None
    after = sum(u[2] for u in upd) / moved if moved else None
    if len(upd) < MIN_UPDATES or moved == 0:
        leader = NO_DATA
    elif after - before >= MARGIN and after > MARGIN:
        leader = BOOKS_LEAD
    elif before - after >= MARGIN:
        leader = KALSHI_LEADS
    else:
        leader = UNCLEAR
    test = {}
    for h in HORIZONS:
        v = [p[h] for p in trades if h in p]
        if v:
            test[str(h)] = {"trades": len(v), "avg_cents": round(sum(v) / len(v) * 100, 2),
                            "win_share": round(sum(1 for x in v if x > 0) / len(v), 3)}
    good = [(int(h), x["avg_cents"]) for h, x in test.items() if x["trades"] >= min_trades and x["avg_cents"] > 0]
    return {"leader": leader, "updates": len(upd), "games": games,
            "kalshi_before": None if before is None else round(before, 3),
            "kalshi_after": None if after is None else round(after, 3),
            "test": test, "best_hold_min": max(good, key=lambda x: x[1])[0] if good else None}


# ---------------------------------------------------------------- cached result
def result():
    return db.get_meta(META)


def age_min(r):
    try:
        return (datetime.now(timezone.utc) - datetime.fromisoformat(r["computed_at"])).total_seconds() / 60
    except (KeyError, TypeError, ValueError):
        return None


def refresh(cfg, rate, wait=False):
    """Start a new measurement in the background when the last one is older than refresh_min or used other
    settings. Returns the latest stored result (wait=True: measure now and return the new one)."""
    r = result()
    a = age_min(r) if r else None
    same = r and r.get("settings") == {k: cfg[k] for k in ("min_move", "min_edge", "max_age_min", "min_trades")} \
        and abs((r.get("rate") or 0) - rate) < 1e-9
    if r and same and a is not None and a < cfg["refresh_min"] and not wait:
        return r
    if wait:
        with _busy:
            r = measure(cfg, rate)
            db.set_meta(META, r)
        return r
    if _busy.locked():
        return r

    def run():
        if not _busy.acquire(blocking=False):
            return
        try:
            db.set_meta(META, measure(cfg, rate))
        except Exception:  # noqa: BLE001
            log.exception("lead-lag measurement failed")
        finally:
            _busy.release()
    threading.Thread(target=run, daemon=True, name="lead-lag-measure").start()
    return r


def verdict(kind, r=None):
    """-> that kind's measurement plus age_min, or None when nothing is measured yet."""
    r = r if r is not None else result()
    v = ((r or {}).get("kinds") or {}).get(kind)
    return {**v, "age_min": age_min(r)} if v else None


def tradable(kind, cfg, r=None):
    """(ok, verdict): may the strategy trade this kind? Needs 'Sportsbooks lead' and a profitable holding time
    when require_lead is on."""
    v = verdict(kind, r)
    if not cfg["require_lead"]:
        return True, v
    return bool(v and v["leader"] == BOOKS_LEAD and v.get("best_hold_min")), v


def status(cfg, rate=None):
    """Lines for the Tuning page: what was measured per kind and whether the strategy trades it."""
    r = refresh(cfg, rate) if rate is not None else result()
    if not r:
        return "Measuring the scan history in the background; reload this page in a minute."
    parts = []
    for kind, v in (r.get("kinds") or {}).items():
        best = v.get("best_hold_min")
        t = v["test"].get(str(best)) if best else None
        line = f"{KIND_NAMES[kind]}: {v['leader']} ({v['updates']} book updates, {v['games']} games"
        if v.get("kalshi_after") is not None:
            line += f"; Kalshi made {v['kalshi_before'] * 100:.0f}% of the books' move before and " \
                    f"{v['kalshi_after'] * 100:.0f}% after"
        line += ")"
        line += f"; best hold {best} min, {t['avg_cents']:+.1f}c a trade over {t['trades']}" if t else \
            "; no profitable holding time yet"
        ok, _ = tradable(kind, cfg, r)
        line += " → trades" if ok else " → not trading"
        parts.append(line)
    a = age_min(r)
    return f"Measured {a:.0f} min ago. " + " · ".join(parts) if a is not None else " · ".join(parts)


def hold_minutes(cfg, kind, r=None):
    """Minutes to hold: the setting, else the measured best for the kind, else the default."""
    if cfg.get("hold_min"):
        return cfg["hold_min"]
    v = verdict(kind, r)
    return (v or {}).get("best_hold_min") or cfg["default_hold_min"]


def book_age_min(c, env, now=None):
    """Minutes since the books' probability for this contract last changed (from the scan history), or None when it
    has not changed within the history (12 h): an old number, not a fresh update."""
    cur = c.get("book_p")
    h = (env.get("hist") or {}).get(c["ticker"]) or []
    if cur is None or not h:
        return None
    first = None
    for i in range(len(h) - 1, -1, -1):
        bp = h[i][1]
        if bp is None or abs(bp - cur) > 1e-6:
            break
        first = i
    if first is None or first == 0:
        return None
    now = now or datetime.now(timezone.utc)
    return (now - h[first][0]).total_seconds() / 60
