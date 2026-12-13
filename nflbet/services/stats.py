"""Matchup stats for the game page, from the nflverse tables (sources/nflread.py). Read-only; empty when not synced."""
from .. import db

POST_TYPES = ("POST", "WC", "DIV", "CON", "SB")


def _season_rows(season):
    """This season's regular-season team games with the opponent's offence as this team's defence."""
    rows = db.query("SELECT t.*, o.plays AS d_plays, o.pass_epa AS d_pass_epa, o.rush_epa AS d_rush_epa, "
                    "o.pass_yards AS d_pass_yards, o.rush_yards AS d_rush_yards, "
                    "o.interceptions AS d_int, o.fumbles_lost AS d_fum, o.sacks AS d_sacks "
                    "FROM nflv_team_week t JOIN nflv_team_week o ON o.game_id = t.game_id AND o.team = t.opponent "
                    "WHERE t.season = ? AND t.season_type = 'REG'", (season,))
    out = {}
    for r in rows:
        out.setdefault(r["team"], []).append(r)
    return out


def _team_line(games):
    n = len(games)
    plays = sum(g["plays"] or 0 for g in games)
    d_plays = sum(g["d_plays"] or 0 for g in games)
    s = lambda k: sum(g[k] or 0 for g in games)            # noqa: E731
    return {
        "games": n,
        "off_epa": (s("pass_epa") + s("rush_epa")) / plays if plays else None,
        "def_epa": (s("d_pass_epa") + s("d_rush_epa")) / d_plays if d_plays else None,
        "pass_yds": s("pass_yards") / n, "rush_yds": s("rush_yards") / n,
        "d_pass_yds": s("d_pass_yards") / n, "d_rush_yds": s("d_rush_yards") / n,
        "giveaways": (s("interceptions") + s("fumbles_lost")) / n, "takeaways": (s("d_int") + s("d_fum")) / n,
        "sacks_allowed": s("sacks") / n, "sacks": s("d_sacks") / n,
    }


def _rank(lines, key, team, low_is_good=False):
    vals = sorted((v[key] for v in lines.values() if v.get(key) is not None), reverse=not low_is_good)
    v = lines.get(team, {}).get(key)
    return vals.index(v) + 1 if v is not None and v in vals else None


def _qb(team, season):
    """The starting QB (depth chart, else most pass attempts lately) and his last three games."""
    d = db.query_one("SELECT name, gsis_id FROM nflv_depth WHERE team=? AND pos='QB' ORDER BY rank LIMIT 1", (team,))
    pid = d["gsis_id"] if d and d["gsis_id"] else None
    if not pid:
        r = db.query_one("SELECT player_id FROM nflv_player_week WHERE team=? AND season=? AND attempts > 0 "
                         "ORDER BY week DESC, attempts DESC LIMIT 1", (team, season))
        pid = r["player_id"] if r else None
    if not pid:
        return None
    games = db.query("SELECT * FROM nflv_player_week WHERE player_id=? AND season=? AND attempts > 0 "
                     "ORDER BY week DESC LIMIT 3", (pid, season))
    tot = db.query_one("SELECT name, COUNT(*) AS g, SUM(completions) AS cmp, SUM(attempts) AS att, "
                       "SUM(pass_yards) AS yds, SUM(pass_tds) AS td, SUM(interceptions) AS ints, "
                       "SUM(pass_epa) AS epa, SUM(sacks) AS sacks, AVG(cpoe) AS cpoe FROM nflv_player_week "
                       "WHERE player_id=? AND season=? AND season_type='REG' AND attempts > 0", (pid, season))
    name = (d["name"] if d else None) or (games[0]["name"] if games else None) or (tot or {}).get("name")
    for g in games:
        db_ = (g["attempts"] or 0) + (g["sacks"] or 0)
        g["epa_db"] = (g["pass_epa"] or 0) / db_ if db_ else None
    season_line = None
    if tot and tot["g"]:
        db_ = (tot["att"] or 0) + (tot["sacks"] or 0)
        season_line = {**tot, "epa_db": (tot["epa"] or 0) / db_ if db_ else None}
    return {"name": name, "season": season_line, "recent": games}


def _leaders(team, season):
    rush = db.query("SELECT name, position, COUNT(*) AS g, SUM(carries) AS car, SUM(rush_yards) AS yds, "
                    "SUM(rush_tds) AS td FROM nflv_player_week WHERE team=? AND season=? AND season_type='REG' "
                    "GROUP BY player_id HAVING SUM(carries) > 0 ORDER BY yds DESC LIMIT 2", (team, season))
    rec = db.query("SELECT name, position, COUNT(*) AS g, SUM(targets) AS tgt, SUM(receptions) AS rec, "
                   "SUM(rec_yards) AS yds, SUM(rec_tds) AS td, AVG(target_share) AS share FROM nflv_player_week "
                   "WHERE team=? AND season=? AND season_type='REG' GROUP BY player_id HAVING SUM(targets) > 0 "
                   "ORDER BY yds DESC LIMIT 3", (team, season))
    dfn = db.query("SELECT name, position, SUM(def_sacks) AS sacks, SUM(def_interceptions) AS ints, "
                   "SUM(def_tackles) AS tkl FROM nflv_player_week WHERE team=? AND season=? AND season_type='REG' "
                   "GROUP BY player_id HAVING SUM(def_sacks) > 0 ORDER BY sacks DESC LIMIT 2", (team, season))
    return {"rush": rush, "rec": rec, "def": dfn}


def matchup(g):
    """Everything the game page shows for both teams, or None before the first nflverse sync."""
    if not db.query_one("SELECT 1 AS x FROM nflv_team_week LIMIT 1"):
        return None
    season = g.get("season")
    if season is None:
        return None
    lines = {t: _team_line(v) for t, v in _season_rows(season).items()}
    week_type = "REG" if g.get("season_type") == 2 else None
    out = {"season": season, "teams": []}
    for team in (g["away"], g["home"]):
        line = lines.get(team)
        inj = db.query("SELECT name, position, report_status, injury, practice_status FROM nflv_injuries "
                       "WHERE season=? AND week=? AND team=? AND season_type='REG' "
                       "AND report_status IS NOT NULL AND report_status <> 'Note' ORDER BY report_status, position",
                       (season, g.get("week"), team)) if week_type else []
        depth = db.query("SELECT pos, rank, name FROM nflv_depth WHERE team=? AND pos IN ('QB','RB','WR','TE') "
                         "AND rank = 1 ORDER BY CASE pos WHEN 'QB' THEN 0 WHEN 'RB' THEN 1 WHEN 'WR' THEN 2 ELSE 3 END",
                         (team,))
        out["teams"].append({
            "team": team, "line": line,
            "rank_off": _rank(lines, "off_epa", team), "rank_def": _rank(lines, "def_epa", team, low_is_good=True),
            "qb": _qb(team, season), "leaders": _leaders(team, season), "injuries": inj, "depth": depth,
        })
    return out
