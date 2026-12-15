"""ESPN public site API: schedule/scores, DraftKings open+current lines, FPI matchup predictor,
injuries, forecast weather. No key required."""
from ..http import get_json
from ..teams import team_abbr

SCOREBOARD = "https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard"
SUMMARY = "https://site.api.espn.com/apis/site/v2/sports/football/nfl/summary"


def num(v):
    """'+4.5' / 'o39.5' / 'u39.5' / 'PK' / 'EVEN' / 4.5 -> float."""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().lower().lstrip("ou")
    if s in ("pk", "pick", "even", "ev"):
        return 0.0 if s.startswith("p") else 100.0
    try:
        return float(s.replace("+", ""))
    except ValueError:
        return None


def fetch_scoreboard(season=None, season_type=None, week=None):
    params = {}
    if season:
        params["dates"] = season
    if season_type:
        params["seasontype"] = season_type
    if week:
        params["week"] = week
    data, _ = get_json(SCOREBOARD, params or None)
    return data


def current_week(data):
    return {
        "season": data.get("season", {}).get("year"),
        "season_type": data.get("season", {}).get("type"),
        "week": (data.get("week") or {}).get("number"),
    }


def calendar_weeks(data):
    """[(season_type, week), ...] in order from the scoreboard's calendar (preseason, regular, postseason)."""
    out = []
    for sec in ((data.get("leagues") or [{}])[0].get("calendar") or []):
        for e in sec.get("entries") or []:
            try:
                out.append((int(sec["value"]), int(e["value"])))
            except (KeyError, TypeError, ValueError):
                pass
    return out


def adjacent_week(data, wk, step):
    """The week `step` places after (1) or before (-1) wk on the calendar, crossing into the next or
    previous season type (week 18 -> Wild Card); None at either end."""
    seq = calendar_weeks(data)
    try:
        i = seq.index((int(wk.get("season_type")), int(wk.get("week")))) + step
    except (TypeError, ValueError):
        return None
    if not 0 <= i < len(seq):
        return None
    return {"season": wk.get("season"), "season_type": seq[i][0], "week": seq[i][1]}


def _dig(d, *path):
    for p in path:
        if not isinstance(d, dict):
            return None
        d = d.get(p)
    return d


def parse_odds(odds):
    """ESPN odds block -> home-perspective spread (standard sign: negative = home favored), total, MLs, opens."""
    if not odds:
        return {}
    out = {
        "provider": _dig(odds, "provider", "name"),
        "home_spread": num(odds.get("spread")),
        "total": num(odds.get("overUnder")),
        "open_home_spread": num(_dig(odds, "pointSpread", "home", "open", "line")),
        "close_home_spread": num(_dig(odds, "pointSpread", "home", "close", "line")),
        "home_spread_odds": num(_dig(odds, "pointSpread", "home", "close", "odds")),
        "away_spread_odds": num(_dig(odds, "pointSpread", "away", "close", "odds")),
        "open_total": num(_dig(odds, "total", "over", "open", "line")),
        "close_total": num(_dig(odds, "total", "over", "close", "line")),
        "over_odds": num(_dig(odds, "total", "over", "close", "odds")),
        "under_odds": num(_dig(odds, "total", "under", "close", "odds")),
        "home_ml": num(_dig(odds, "moneyline", "home", "close", "odds")),
        "away_ml": num(_dig(odds, "moneyline", "away", "close", "odds")),
    }
    if out["close_home_spread"] is not None:
        out["home_spread"] = out["close_home_spread"]
    if out["close_total"] is not None:
        out["total"] = out["close_total"]
    return out


def parse_events(data):
    games = []
    for ev in data.get("events", []):
        comp = (ev.get("competitions") or [{}])[0]
        teams = {c.get("homeAway"): c for c in comp.get("competitors", [])}
        if "home" not in teams or "away" not in teams:
            continue
        h, a = teams["home"], teams["away"]
        status = _dig(comp, "status", "type") or _dig(ev, "status", "type") or {}
        venue = comp.get("venue") or {}
        w = ev.get("weather") or {}

        def rec(c):
            for r in c.get("records") or []:
                if r.get("type") == "total" or r.get("name") == "overall":
                    return r.get("summary")
            return None

        def score(c):
            try:
                return int(c.get("score"))
            except (TypeError, ValueError):
                return None

        games.append({
            "id": str(ev["id"]),
            "season": _dig(ev, "season", "year"),
            "season_type": _dig(ev, "season", "type"),
            "week": _dig(ev, "week", "number"),
            "kickoff": ev.get("date"),
            "home": team_abbr(_dig(h, "team", "abbreviation")) or _dig(h, "team", "abbreviation"),
            "away": team_abbr(_dig(a, "team", "abbreviation")) or _dig(a, "team", "abbreviation"),
            "home_record": rec(h), "away_record": rec(a),
            "venue": venue.get("fullName"),
            "indoor": 1 if venue.get("indoor") else 0,
            "neutral": 1 if comp.get("neutralSite") else 0,
            "status": status.get("state"),
            "status_detail": status.get("shortDetail") or status.get("detail"),
            "home_score": score(h) if status.get("state") != "pre" else None,
            "away_score": score(a) if status.get("state") != "pre" else None,
            "odds": parse_odds((comp.get("odds") or [None])[0]),
            "weather": {"temp_f": w.get("temperature"), "description": w.get("displayValue")} if w else None,
        })
    return games


def fetch_summary(event_id):
    data, _ = get_json(SUMMARY, {"event": event_id})
    return data


def parse_summary(s):
    out = {"fpi_home_prob": None, "injuries": [], "weather": None, "pickcenter": None}
    pred = s.get("predictor") or {}
    hp = num(_dig(pred, "homeTeam", "gameProjection"))
    ap = num(_dig(pred, "awayTeam", "gameProjection"))
    if hp is not None and ap is not None and hp + ap > 0:
        out["fpi_home_prob"] = hp / (hp + ap)
    for block in s.get("injuries") or []:
        team = team_abbr(_dig(block, "team", "abbreviation"))
        for inj in block.get("injuries") or []:
            ath = inj.get("athlete") or {}
            det = inj.get("details") or {}
            detail = " ".join(str(x) for x in (det.get("side"), det.get("type"), det.get("detail")) if x)
            out["injuries"].append({
                "team": team,
                "player": ath.get("displayName"),
                "position": _dig(ath, "position", "abbreviation"),
                "status": inj.get("status") or _dig(inj, "type", "description"),
                "detail": detail,
            })
    w = _dig(s, "gameInfo", "weather")
    if w:
        out["weather"] = {
            "temp_f": num(w.get("temperature")), "gust_mph": num(w.get("gust")),
            "precip_prob": num(w.get("precipitation")), "description": w.get("displayValue"),
        }
    pc = s.get("pickcenter") or []
    if pc:
        out["pickcenter"] = parse_odds(pc[0])
    return out
