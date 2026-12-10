"""Polymarket NFL game markets (Gamma API) - MARKET DATA AND PRICING ONLY. Nothing here trades.

Each NFL game is an event in the NFL series with markets typed by `sportsMarketType`:
  moneyline  outcomes [team A, team B]           -> P(team A wins)
  spreads    "Spread: Lions (-9.5)", [Lions, ...] -> P(Lions win by more than 9.5)
  totals     "... O/U 54.5", [Over, Under]        -> P(total > 54.5)
These map one-to-one onto Kalshi's KXNFLGAME / KXNFLSPREAD / KXNFLTOTAL contracts (same half-point
strikes), so the two venues can be compared contract by contract.
"""
import json
import re

from ..http import get_json
from ..teams import team_abbr

GAMMA = "https://gamma-api.polymarket.com"
NFL_SERIES = "12185"
GAME_SLUG = re.compile(r"^nfl-[a-z]+-[a-z]+-\d{4}-\d{2}-\d{2}$")   # main game event (not props / first-TD)
MAX_SPREAD = 0.10   # wider than this, the mid isn't a usable price (thin book)


def fetch_events():
    out = []
    for offset in range(0, 1000, 100):
        page, _ = get_json(f"{GAMMA}/events", {"series_id": NFL_SERIES, "closed": "false", "limit": 100,
                                              "offset": offset})
        out += [e for e in page if GAME_SLUG.match(e.get("slug") or "")]
        if len(page) < 100:
            break
    return out


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _quote(m, first=True):
    """(bid, ask, mid, last) for the market's first outcome; second outcome = 1 - mirror."""
    bid, ask, last = _f(m.get("bestBid")), _f(m.get("bestAsk")), _f(m.get("lastTradePrice"))
    if not first:
        bid, ask = (1 - ask if ask is not None else None), (1 - bid if bid is not None else None)
        last = 1 - last if last is not None else None
    mid = (bid + ask) / 2 if bid is not None and ask is not None and 0 <= ask - bid <= MAX_SPREAD else None
    return bid, ask, mid, last


def parse_event(e):
    """-> dict(slug, teams (a, b) as in the title 'A vs. B' (A = away), start, quotes[...])."""
    slug = e.get("slug") or ""
    parts = slug.split("-")
    title = e.get("title") or ""
    names = [x.strip() for x in title.split(" vs. ")] if " vs. " in title else []
    a = team_abbr(names[0]) if names else None
    b = team_abbr(names[1]) if len(names) > 1 else None
    if not (a and b) and len(parts) >= 3:
        a, b = team_abbr(parts[1]), team_abbr(parts[2])
    quotes = []
    for m in e.get("markets", []):
        typ = m.get("sportsMarketType")
        if typ not in ("moneyline", "spreads", "totals") or m.get("closed"):
            continue
        try:
            outcomes = json.loads(m.get("outcomes") or "[]")
        except ValueError:
            continue
        vol, liq = _f(m.get("volume")) or 0, _f(m.get("liquidity")) or 0
        if typ == "moneyline" and len(outcomes) == 2:
            for i, name in enumerate(outcomes):
                t = team_abbr(name)
                if t:
                    bid, ask, mid, last = _quote(m, i == 0)
                    quotes.append({"kind": "game", "team": t, "strike": None, "bid": bid, "ask": ask, "mid": mid,
                                   "last": last, "volume": vol, "liquidity": liq})
        elif typ == "spreads" and outcomes:
            line = _f(m.get("line"))
            mm = re.match(r"Spread:\s*(.+?)\s*\(", m.get("question") or "")
            t = team_abbr(mm.group(1)) if mm else team_abbr(outcomes[0])
            if t and line is not None and line < 0:
                bid, ask, mid, last = _quote(m, True)
                quotes.append({"kind": "spread", "team": t, "strike": -line, "bid": bid, "ask": ask, "mid": mid,
                               "last": last, "volume": vol, "liquidity": liq})
        elif typ == "totals" and outcomes and str(outcomes[0]).lower() == "over":
            line = _f(m.get("line"))
            if line is not None:
                bid, ask, mid, last = _quote(m, True)
                quotes.append({"kind": "total", "team": None, "strike": line, "bid": bid, "ask": ask, "mid": mid,
                               "last": last, "volume": vol, "liquidity": liq})
    return {"slug": slug, "teams": (a, b), "start": e.get("startTime") or e.get("endDate"), "quotes": quotes,
            "volume": _f(e.get("volume")) or 0}
