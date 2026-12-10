"""Kalshi prediction-market game-winner contracts (public market data, no key needed)."""
from datetime import datetime

from ..http import get_json
from ..teams import team_abbr

BASE = "https://api.elections.kalshi.com/trade-api/v2"
SERIES = "KXNFLGAME"


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _price(m, field):
    """Prices come as '<field>_dollars' strings (current API) or integer cents (older API)."""
    v = _f(m.get(f"{field}_dollars"))
    if v is None:
        c = _f(m.get(field))
        v = c / 100 if c is not None else None
    return v


def fetch_markets():
    markets, cursor = [], None
    for _ in range(10):
        params = {"series_ticker": SERIES, "status": "open", "limit": 200}
        if cursor:
            params["cursor"] = cursor
        data, _ = get_json(f"{BASE}/markets", params)
        markets.extend(data.get("markets", []))
        cursor = data.get("cursor")
        if not cursor:
            break
    return markets


def parse_markets(markets):
    """-> list of {teams: {abbr: prob}, time, volume, tickers} per game event."""
    events = {}
    for m in markets:
        team = team_abbr(m.get("yes_sub_title") or "") or team_abbr(m.get("ticker", "").rsplit("-", 1)[-1])
        if not team:
            continue
        bid, ask, last = _price(m, "yes_bid"), _price(m, "yes_ask"), _price(m, "last_price")
        if bid and ask and ask >= bid:
            p = (bid + ask) / 2
        else:
            p = last
        if p is None:
            continue
        ev = events.setdefault(m.get("event_ticker"), {"teams": {}, "volume": 0, "tickers": [], "time": None})
        ev["teams"][team] = p
        ev["volume"] += int(_f(m.get("volume_fp")) or _f(m.get("volume")) or 0)
        ev["tickers"].append(m.get("ticker"))
        t = m.get("occurrence_datetime") or m.get("expected_expiration_time")
        if t:
            ev["time"] = datetime.fromisoformat(t.replace("Z", "+00:00"))
    return [e for e in events.values() if len(e["teams"]) == 2]
