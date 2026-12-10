"""Team reference data and name matching across sources (ESPN, Odds API, Kalshi, nflverse, article text).

Canonical key = ESPN abbreviation.
"""
import re

# abbr, city/region, nickname, stadium lat, lon, roof (open / dome / retractable), extra aliases
_TEAMS = [
    ("ARI", "Arizona", "Cardinals", 33.5276, -112.2626, "retractable", ["ARZ"]),
    ("ATL", "Atlanta", "Falcons", 33.7554, -84.4008, "retractable", []),
    ("BAL", "Baltimore", "Ravens", 39.2780, -76.6227, "open", []),
    ("BUF", "Buffalo", "Bills", 42.7738, -78.7870, "open", []),
    ("CAR", "Carolina", "Panthers", 35.2258, -80.8528, "open", []),
    ("CHI", "Chicago", "Bears", 41.8623, -87.6167, "open", []),
    ("CIN", "Cincinnati", "Bengals", 39.0955, -84.5161, "open", []),
    ("CLE", "Cleveland", "Browns", 41.5061, -81.6995, "open", []),
    ("DAL", "Dallas", "Cowboys", 32.7473, -97.0945, "retractable", []),
    ("DEN", "Denver", "Broncos", 39.7439, -105.0201, "open", []),
    ("DET", "Detroit", "Lions", 42.3400, -83.0456, "dome", []),
    ("GB", "Green Bay", "Packers", 44.5013, -88.0622, "open", ["GNB"]),
    ("HOU", "Houston", "Texans", 29.6847, -95.4107, "retractable", []),
    ("IND", "Indianapolis", "Colts", 39.7601, -86.1639, "retractable", []),
    ("JAX", "Jacksonville", "Jaguars", 30.3239, -81.6373, "open", ["JAC"]),
    ("KC", "Kansas City", "Chiefs", 39.0489, -94.4839, "open", ["KAN"]),
    ("LV", "Las Vegas", "Raiders", 36.0909, -115.1833, "dome", ["OAK", "LVR"]),
    ("LAC", "Los Angeles C", "Chargers", 33.9535, -118.3392, "dome", ["SD", "SDG", "LA Chargers"]),
    ("LAR", "Los Angeles R", "Rams", 33.9535, -118.3392, "dome", ["LA", "STL", "LA Rams"]),
    ("MIA", "Miami", "Dolphins", 25.9580, -80.2389, "open", []),
    ("MIN", "Minnesota", "Vikings", 44.9737, -93.2577, "dome", []),
    ("NE", "New England", "Patriots", 42.0909, -71.2643, "open", ["NWE"]),
    ("NO", "New Orleans", "Saints", 29.9511, -90.0812, "dome", ["NOR"]),
    ("NYG", "New York G", "Giants", 40.8135, -74.0745, "open", ["NY Giants"]),
    ("NYJ", "New York J", "Jets", 40.8135, -74.0745, "open", ["NY Jets"]),
    ("PHI", "Philadelphia", "Eagles", 39.9008, -75.1675, "open", []),
    ("PIT", "Pittsburgh", "Steelers", 40.4468, -80.0158, "open", []),
    ("SF", "San Francisco", "49ers", 37.4030, -121.9700, "open", ["SFO", "Niners"]),
    ("SEA", "Seattle", "Seahawks", 47.5952, -122.3316, "open", []),
    ("TB", "Tampa Bay", "Buccaneers", 27.9759, -82.5033, "open", ["TAM", "Bucs"]),
    ("TEN", "Tennessee", "Titans", 36.1665, -86.7713, "open", []),
    ("WSH", "Washington", "Commanders", 38.9077, -76.8645, "open", ["WAS"]),
]

FULL_CITY = {"LAC": "Los Angeles", "LAR": "Los Angeles", "NYG": "New York", "NYJ": "New York"}

TEAMS = {}
for abbr, city, nick, lat, lon, roof, aliases in _TEAMS:
    full_city = FULL_CITY.get(abbr, city)
    TEAMS[abbr] = {
        "abbr": abbr, "city": full_city, "nickname": nick, "name": f"{full_city} {nick}",
        "lat": lat, "lon": lon, "roof": roof, "aliases": aliases, "kalshi_city": city,
    }


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", (s or "").lower()).strip()


_LOOKUP = {}
for t in TEAMS.values():
    keys = {t["abbr"], t["name"], t["nickname"], t["kalshi_city"], f"{t['kalshi_city']} {t['nickname']}"}
    if t["abbr"] not in FULL_CITY:
        keys.add(t["city"])
    keys.update(t["aliases"])
    for k in keys:
        _LOOKUP[_norm(k)] = t["abbr"]
# historical full names that still show up in old data
_LOOKUP[_norm("Washington Football Team")] = "WSH"
_LOOKUP[_norm("Washington Redskins")] = "WSH"
_LOOKUP[_norm("Oakland Raiders")] = "LV"
_LOOKUP[_norm("San Diego Chargers")] = "LAC"
_LOOKUP[_norm("St. Louis Rams")] = "LAR"


def team_abbr(name: str):
    """Map any team label (full name, abbreviation, nickname, Kalshi label) to the canonical abbreviation."""
    n = _norm(name)
    if not n:
        return None
    if n in _LOOKUP:
        return _LOOKUP[n]
    # e.g. "kansas city chiefs ml" / "los angeles c" prefixes
    for k in sorted(_LOOKUP, key=len, reverse=True):
        if len(k) >= 4 and (n.startswith(k + " ") or n.endswith(" " + k)):
            return _LOOKUP[k]
    return None


# Words that identify a team in free article text. Ambiguous cities (LA / NY) and short
# abbreviations are excluded to avoid false positives.
def text_patterns():
    pats = {}
    for t in TEAMS.values():
        words = [t["nickname"]]
        if t["abbr"] not in FULL_CITY:
            words.append(t["city"])
        if t["abbr"] == "SF":
            words.append("Niners")
        if t["abbr"] == "TB":
            words.append("Bucs")
        pats[t["abbr"]] = re.compile(r"\b(" + "|".join(re.escape(w) for w in words) + r")\b", re.I)
    return pats


def name(abbr):
    return TEAMS.get(abbr, {}).get("name", abbr)


def nickname(abbr):
    return TEAMS.get(abbr, {}).get("nickname", abbr)
