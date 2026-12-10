"""The Odds API (the-odds-api.com) v4: every sportsbook's moneyline, spread and total.

Cost = (#markets x #regions) credits per call. Remaining credits are read from response headers.
"""
from statistics import median

from ..http import get_json
from ..teams import team_abbr

BASE = "https://api.the-odds-api.com/v4/sports/americanfootball_nfl"
MARKETS = "h2h,spreads,totals"


def fetch_odds(api_key, regions="us"):
    data, resp = get_json(f"{BASE}/odds", {
        "apiKey": api_key, "regions": regions, "markets": MARKETS,
        "oddsFormat": "american", "dateFormat": "iso",
    })
    usage = {
        "remaining": resp.headers.get("x-requests-remaining"),
        "used": resp.headers.get("x-requests-used"),
        "last_cost": resp.headers.get("x-requests-last"),
    }
    return data, usage


def parse_event(ev):
    """One Odds API event -> (home, away, commence_time, list of price rows)."""
    home, away = team_abbr(ev["home_team"]), team_abbr(ev["away_team"])
    rows = []
    for bk in ev.get("bookmakers", []):
        for mk in bk.get("markets", []):
            for o in mk.get("outcomes", []):
                if mk["key"] == "totals":
                    side = o["name"].lower()  # over / under
                else:
                    t = team_abbr(o["name"])
                    side = "home" if t == home else "away" if t == away else None
                if side:
                    rows.append({"book": bk.get("title") or bk["key"], "market": mk["key"],
                                 "outcome": side, "price": o.get("price"), "point": o.get("point")})
    return home, away, ev.get("commence_time"), rows


def american_to_prob(price):
    if price is None:
        return None
    return 100 / (price + 100) if price > 0 else -price / (-price + 100)


def american_to_payout(price):
    """Paper's phi: profit per unit staked if the bet wins (-110 -> 0.909)."""
    if price is None:
        return None
    return price / 100 if price > 0 else 100 / -price


def consensus(rows):
    """Median across books (the paper uses the consensus line) + best available price per side."""
    by_book = {}
    for r in rows:
        by_book.setdefault(r["book"], {}).setdefault(r["market"], {})[r["outcome"]] = r
    spreads, totals, probs = [], [], []
    best = {}
    for book, mk in by_book.items():
        sp = mk.get("spreads", {})
        if sp.get("home") and sp["home"].get("point") is not None:
            spreads.append(sp["home"]["point"])
        to = mk.get("totals", {})
        if to.get("over") and to["over"].get("point") is not None:
            totals.append(to["over"]["point"])
        h2h = mk.get("h2h", {})
        if h2h.get("home") and h2h.get("away"):
            ph, pa = american_to_prob(h2h["home"]["price"]), american_to_prob(h2h["away"]["price"])
            probs.append(ph / (ph + pa))  # de-vigged
        for market, sides in mk.items():
            for side, r in sides.items():
                key = (market, side)
                if r.get("price") is None:
                    continue
                cur = best.get(key)
                # best = highest payout; for spreads/totals prefer the better number first
                better = cur is None
                if cur is not None:
                    if market == "spreads" and r["point"] != cur["point"]:
                        better = r["point"] > cur["point"]
                    elif market == "totals" and r["point"] != cur["point"]:
                        better = (r["point"] > cur["point"]) if side == "under" else (r["point"] < cur["point"])
                    else:
                        better = american_to_payout(r["price"]) > american_to_payout(cur["price"])
                if better:
                    best[key] = {"book": book, "price": r["price"], "point": r.get("point")}
    return {
        "home_spread": median(spreads) if spreads else None,
        "total": median(totals) if totals else None,
        "home_prob": median(probs) if probs else None,
        "books": len(by_book),
        "best": best,
        "by_book": by_book,
    }
