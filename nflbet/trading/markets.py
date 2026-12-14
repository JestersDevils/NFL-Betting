"""Kalshi NFL contracts priced with the model.

Contract -> event in the paper's terms (m = home - away margin, t = total):
  KXNFLGAME   "<Team> wins"                    home: P(m > 0)       away: P(m < 0)
  KXNFLSPREAD "<Team> wins by over X points"   home: P(m > X)       away: P(m < -X)
  KXNFLTOTAL  "over X points scored"           P(t > X)

A contract bought at price c with fee f per contract pays $1 if it wins, so the paper's payout is
phi = (1 - c - f) / (c + f) and expected profit per $1 staked is Eq. 3: phi - F(1 + phi), with F = 1 - p.
"""
import math
import re
from datetime import datetime, timezone

from ..http import get_json
from ..model.distribution import ev_home
from ..teams import team_abbr

PUBLIC = "https://api.elections.kalshi.com/trade-api/v2"
SERIES = {"game": "KXNFLGAME", "spread": "KXNFLSPREAD", "total": "KXNFLTOTAL"}

# Kalshi fee schedule for "quadratic_with_maker_fees" series (NFL series report fee_multiplier = 1):
# taker fee = round_up_to_cent(rate * C * P * (1 - P)). Rates configurable in .env; verify against
# Kalshi's current fee schedule - actual fees on fills are recorded from the API.
TAKER_RATE = 0.07


def fee(count, price, rate=TAKER_RATE):
    return math.ceil(rate * count * price * (1 - price) * 100 - 1e-9) / 100


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _px(m, field):
    v = _f(m.get(f"{field}_dollars"))
    if v is None and m.get(field) is not None:
        v = _f(m.get(field)) / 100
    return v


def fetch_contracts(kinds=("game", "spread", "total")):
    """Open NFL contracts: from the live feed (feed.py) when it is fresh, else straight from Kalshi."""
    from .feed import FEED
    if FEED.fresh(10):
        return FEED.contracts(kinds)
    return fetch_contracts_api(kinds)


def fetch_contracts_api(kinds=("game", "spread", "total")):
    out = []
    for kind in kinds:
        cursor = None
        for _ in range(10):
            params = {"series_ticker": SERIES[kind], "status": "open", "limit": 1000}
            if cursor:
                params["cursor"] = cursor
            d, _ = get_json(f"{PUBLIC}/markets", params)
            for m in d.get("markets", []):
                m["_kind"] = kind
                out.append(m)
            cursor = d.get("cursor")
            if not cursor:
                break
    return out


def fetch_trades(ticker, min_ts, max_pages=5):
    """Public trade prints since min_ts (unix seconds) -> [{count, yes_price, taker_side, ts}]."""
    out, cursor = [], None
    for _ in range(max_pages):
        params = {"ticker": ticker, "min_ts": int(min_ts), "limit": 1000}
        if cursor:
            params["cursor"] = cursor
        d, _ = get_json(f"{PUBLIC}/markets/trades", params)
        for t in d.get("trades", []):
            n = _f(t.get("count_fp"))
            if n is None:
                n = _f(t.get("count")) or 0
            out.append({"count": n, "yes_price": _px(t, "yes_price"),
                        "taker_side": (t.get("taker_side") or "").lower(), "ts": t.get("created_time")})
        cursor = d.get("cursor")
        if not cursor:
            break
    return out


def parse_contract(m):
    """-> dict(kind, ticker, event_ticker, team, strike, yes_bid, yes_ask, sizes, time) or None."""
    kind = m["_kind"]
    suffix = m["ticker"].rsplit("-", 1)[-1]
    team, strike = None, None
    if kind == "game":
        team = team_abbr(m.get("yes_sub_title") or "") or team_abbr(suffix)
    elif kind == "spread":
        mm = re.match(r"([A-Z]+)\d+$", suffix)
        team = team_abbr(mm.group(1)) if mm else None
        if not team:
            team = team_abbr((m.get("yes_sub_title") or "").split(" wins")[0])
        strike = _f(m.get("floor_strike"))
    else:
        strike = _f(m.get("floor_strike"))
    if (kind != "total" and not team) or (kind != "game" and strike is None):
        return None
    t = m.get("occurrence_datetime") or m.get("expected_expiration_time")
    # teams in the event: from the event ticker tail, e.g. KXNFLSPREAD-26DEC14PITJAC -> PIT, JAC
    tail = m.get("event_ticker", "").rsplit("-", 1)[-1][7:]
    pair = None
    for i in (2, 3, 4):
        a, b = team_abbr(tail[:i]), team_abbr(tail[i:])
        if a and b and a != b:
            pair = (a, b)
            break
    return {
        "kind": kind, "ticker": m["ticker"], "event_ticker": m.get("event_ticker"), "title": m.get("title"),
        "team": team, "strike": strike, "pair": pair,
        "yes_bid": _px(m, "yes_bid"), "yes_ask": _px(m, "yes_ask"), "last": _px(m, "last_price"),
        "yes_bid_size": _f(m.get("yes_bid_size_fp")), "yes_ask_size": _f(m.get("yes_ask_size_fp")),
        "time": datetime.fromisoformat(t.replace("Z", "+00:00")) if t else None,
        "volume": _f(m.get("volume_fp")) or 0,
    }


def yes_probability(c, home, F, Ft):
    """Model probability the contract resolves YES."""
    if c["kind"] == "game":
        return 1 - F(0) if c["team"] == home else F(0)
    if c["kind"] == "spread":
        x = c["strike"]
        return 1 - F(x) if c["team"] == home else F(-x)
    if Ft is None:
        return None
    return 1 - Ft(c["strike"])


def describe(c, home, away):
    if c["kind"] == "game":
        return f"{c['team']} to win"
    if c["kind"] == "spread":
        return f"{c['team']} wins by {c['strike'] + 0.5:g}+"
    return f"Total over {c['strike']:g}"


def price_sides(c, p_yes, fee_rate=TAKER_RATE):
    """Both ways to trade a contract at the touch: buy YES at the ask, buy NO at 1 - yes_bid."""
    sides = []
    if c["yes_ask"] and 0 < c["yes_ask"] < 1:
        sides.append(("YES", c["yes_ask"], p_yes, "bid", c["yes_ask"], c["yes_ask_size"]))
    if c["yes_bid"] and 0 < c["yes_bid"] < 1:
        sides.append(("NO", round(1 - c["yes_bid"], 4), 1 - p_yes, "ask", c["yes_bid"], c["yes_bid_size"]))
    out = []
    for side, price, p, book_side, api_price, size in sides:
        k = price + fee(100, price, fee_rate) / 100        # per-contract cost incl. fee (100-lot estimate)
        phi = (1 - k) / k
        out.append({"side": side, "price": price, "p": p, "phi": phi, "ev": ev_home(1 - p, phi),
                    "edge": p - k, "book_side": book_side, "api_price": api_price, "size": size})
    return out


def now_utc():
    return datetime.now(timezone.utc)
