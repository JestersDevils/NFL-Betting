"""The Odds API (the-odds-api.com) v4: every sportsbook's moneyline, spread and total.

Cost = (#markets x #regions) credits per call. Remaining credits are read from response headers.
"""
import math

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


# Books that take sharp action and move first (Pinnacle needs the Odds API "eu" region; the US offshore
# low-vig books come with "us"/"us2"). Matched against the Odds API book title, lowercase.
SHARP_BOOKS = ("pinnacle", "circa", "lowvig", "betonline", "bookmaker", "betcris")


def is_sharp(book):
    b = (book or "").lower().replace(" ", "").replace(".", "")
    return any(k in b for k in SHARP_BOOKS)


# ---- removing the bookmaker margin from a two-way price -------------------------------------------
# proportional: divide by the overround (simple; over-weights longshots)
# Shin (1993): assumes a share z of insider money; the solution shrinks longshots more than favourites,
#   which matches the favourite-longshot bias. Strumbelj (2014, IJF) finds it better calibrated.
# power: p_i = pi_i ** k with k chosen so the probabilities sum to 1.
DEVIG_METHODS = {0: "proportional", 1: "shin", 2: "power"}


def devig(implied, method=1):
    """implied: list of raw implied probabilities (with margin) -> fair probabilities summing to 1."""
    s = sum(implied)
    if s <= 0:
        return None
    if method == 0 or s <= 1:
        return [x / s for x in implied]
    if method == 2:
        lo, hi = 1.0, 10.0
        for _ in range(60):
            k = (lo + hi) / 2
            if sum(x ** k for x in implied) > 1:
                lo = k
            else:
                hi = k
        k = (lo + hi) / 2
        return [x ** k for x in implied]

    def shin(z):
        return [(math.sqrt(z * z + 4 * (1 - z) * x * x / s) - z) / (2 * (1 - z)) for x in implied]
    lo, hi = 0.0, 0.5
    for _ in range(60):
        z = (lo + hi) / 2
        if sum(shin(z)) > 1:
            lo = z
        else:
            hi = z
    p = shin((lo + hi) / 2)
    t = sum(p)
    return [x / t for x in p]


def wmedian(pairs):
    """Weighted median of [(value, weight)]."""
    pairs = sorted(p for p in pairs if p[1] > 0)
    if not pairs:
        return None
    half, acc = sum(w for _, w in pairs) / 2, 0.0
    for v, w in pairs:
        acc += w
        if acc >= half - 1e-12:
            return v
    return pairs[-1][0]


def consensus(rows, sharp_weight=1.0, method=1):
    """Consensus across books (the paper uses the consensus line): weighted median of spreads and totals,
    de-vigged moneyline probabilities averaged in log-odds. Sharp books get `sharp_weight` x the weight
    of a retail book. Also the best available price per side."""
    by_book = {}
    for r in rows:
        by_book.setdefault(r["book"], {}).setdefault(r["market"], {})[r["outcome"]] = r
    spreads, totals, probs = [], [], []
    best = {}
    for book, mk in by_book.items():
        w = sharp_weight if is_sharp(book) else 1.0
        sp = mk.get("spreads", {})
        if sp.get("home") and sp["home"].get("point") is not None:
            spreads.append((sp["home"]["point"], w))
        to = mk.get("totals", {})
        if to.get("over") and to["over"].get("point") is not None:
            totals.append((to["over"]["point"], w))
        h2h = mk.get("h2h", {})
        if h2h.get("home") and h2h.get("away"):
            fair = devig([american_to_prob(h2h["home"]["price"]), american_to_prob(h2h["away"]["price"])], method)
            if fair and 0 < fair[0] < 1:
                probs.append((fair[0], w))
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
    home_prob = None
    if probs:
        lw = sum(w for _, w in probs)
        z = sum(w * math.log(p / (1 - p)) for p, w in probs) / lw
        home_prob = 1 / (1 + math.exp(-z))
    return {
        "home_spread": wmedian(spreads),
        "total": wmedian(totals),
        "home_prob": home_prob,
        "books": len(by_book),
        "sharp_books": sum(1 for b in by_book if is_sharp(b)),
        "best": best,
        "by_book": by_book,
    }
