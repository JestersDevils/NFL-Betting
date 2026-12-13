"""nflverse data through nflreadpy (the nflverse project's Python package): back data and stats.

Copied into SQLite so the pages and the model read plain tables and never need polars at request time:
  nflv_team_week     team offence per game since 1999: plays, yards, passing / rushing EPA, turnovers
                     (a team's defence is its opponent's row of the same game)
  nflv_player_week   player stats per game since 2010: passing (EPA, CPOE), rushing, receiving, defence
  nflv_injuries      the official weekly injury reports since 2010 (game status and practice status)
  nflv_rosters       season rosters since 2010
  nflv_depth         the current depth chart (latest snapshot only; nflverse keeps a daily history)
Past seasons are copied once; the current season is re-read every sync (nflverse updates it during the week).

nflreadpy is optional: without it the sync step reports that it is missing and everything else keeps working.
nfl_data_py (the older package) needs numpy < 2 and pandas < 2, which do not install on current Python, so this
module uses nflreadpy, which reads the same nflverse files.
"""
import logging
from datetime import datetime, timezone

from .. import db
from ..teams import team_abbr

log = logging.getLogger("nflbet.nflread")

FIRST = {"team": 1999, "player": 2010, "injuries": 2010, "rosters": 2010}
SYNCED = "nflread_synced"        # meta: {dataset: [past seasons copied]}
STAMP = "nflread_synced_at"      # meta: time of the last successful sync (invalidates the model cache)

_abbr = {}


def abbr(x):
    if x not in _abbr:
        _abbr[x] = team_abbr(x) if x else None
    return _abbr[x]


def available():
    try:
        import nflreadpy  # noqa: F401
        return True
    except ImportError:
        return False


def _nfl():
    try:
        import nflreadpy as nfl
        from nflreadpy.config import update_config
    except ImportError as e:
        raise RuntimeError("nflreadpy is not installed: run  pip install nflreadpy") from e
    update_config(cache_mode="off", timeout=120)      # everything is kept in SQLite instead
    return nfl


def _rows(df, cols):
    """Rows of the named columns as dicts; a column nflverse does not have (older seasons) comes back None."""
    have = set(df.columns)
    return [{c: r.get(c) if c in have else None for c in cols}
            for r in df.select([c for c in cols if c in have]).iter_rows(named=True)]


def _n(v):
    return 0 if v is None else v


# ---------------------------------------------------------------- per dataset
def _team(nfl, seasons):
    df = nfl.load_team_stats(seasons, summary_level="week")
    rows = []
    for r in _rows(df, ["season", "week", "season_type", "team", "opponent_team", "game_id", "attempts",
                        "sacks_suffered", "carries", "passing_yards", "rushing_yards", "passing_epa", "rushing_epa",
                        "passing_tds", "rushing_tds", "passing_interceptions", "sack_fumbles_lost",
                        "rushing_fumbles_lost", "receiving_fumbles_lost", "passing_first_downs",
                        "rushing_first_downs", "penalty_yards"]):
        t = abbr(r["team"])
        if not t:
            continue
        plays = _n(r["attempts"]) + _n(r["sacks_suffered"]) + _n(r["carries"])
        rows.append((r["season"], r["week"], r["season_type"], t, abbr(r["opponent_team"]), r["game_id"], plays,
                     r["attempts"], r["sacks_suffered"], r["carries"], r["passing_yards"], r["rushing_yards"],
                     r["passing_epa"], r["rushing_epa"], r["passing_tds"], r["rushing_tds"],
                     r["passing_interceptions"],
                     _n(r["sack_fumbles_lost"]) + _n(r["rushing_fumbles_lost"]) + _n(r["receiving_fumbles_lost"]),
                     _n(r["passing_first_downs"]) + _n(r["rushing_first_downs"]), r["penalty_yards"]))
    with db.connect() as cx:
        cx.executemany("INSERT OR REPLACE INTO nflv_team_week VALUES (" + ",".join("?" * 20) + ")", rows)
    return len(rows)


def _player(nfl, seasons):
    n = 0
    for s in seasons:                                     # one season at a time keeps memory low
        df = nfl.load_player_stats([s], summary_level="week")
        rows = []
        for r in _rows(df, ["player_id", "player_display_name", "position", "team", "opponent_team", "season", "week",
                            "season_type", "completions", "attempts", "passing_yards", "passing_tds",
                            "passing_interceptions", "sacks_suffered", "passing_epa", "passing_cpoe", "carries",
                            "rushing_yards", "rushing_tds", "rushing_epa", "targets", "receptions", "receiving_yards",
                            "receiving_tds", "receiving_epa", "target_share", "def_tackles_solo",
                            "def_tackle_assists", "def_sacks", "def_interceptions", "fantasy_points_ppr"]):
            if not r["player_id"]:
                continue
            tackles = None if r["def_tackles_solo"] is None else _n(r["def_tackles_solo"]) + _n(r["def_tackle_assists"])
            rows.append((r["player_id"], r["player_display_name"], r["position"], abbr(r["team"]),
                         abbr(r["opponent_team"]), r["season"], r["week"], r["season_type"], r["completions"],
                         r["attempts"], r["passing_yards"], r["passing_tds"], r["passing_interceptions"],
                         r["sacks_suffered"], r["passing_epa"], r["passing_cpoe"], r["carries"], r["rushing_yards"],
                         r["rushing_tds"], r["rushing_epa"], r["targets"], r["receptions"], r["receiving_yards"],
                         r["receiving_tds"], r["receiving_epa"], r["target_share"], tackles, r["def_sacks"],
                         r["def_interceptions"], r["fantasy_points_ppr"]))
        with db.connect() as cx:
            cx.executemany("INSERT OR REPLACE INTO nflv_player_week VALUES (" + ",".join("?" * 30) + ")", rows)
        n += len(rows)
    return n


def _injuries(nfl, seasons):
    df = nfl.load_injuries(seasons)
    rows = []
    for r in _rows(df, ["season", "week", "season_type", "game_type", "team", "gsis_id", "full_name", "position",
                        "report_status", "report_primary_injury", "practice_status"]):
        t = abbr(r["team"])
        if t and (r["gsis_id"] or r["full_name"]):
            rows.append((r["season"], r["week"], r["season_type"] or r["game_type"], t, r["gsis_id"] or r["full_name"],
                         r["full_name"], r["position"], r["report_status"], r["report_primary_injury"],
                         r["practice_status"]))
    with db.connect() as cx:
        cx.executemany("INSERT OR REPLACE INTO nflv_injuries VALUES (" + ",".join("?" * 10) + ")", rows)
    return len(rows)


def _rosters(nfl, seasons):
    df = nfl.load_rosters(seasons)
    rows = []
    for r in _rows(df, ["season", "team", "gsis_id", "full_name", "position", "depth_chart_position", "jersey_number",
                        "status", "years_exp"]):
        t = abbr(r["team"])
        if t and r["gsis_id"]:
            rows.append((r["season"], t, r["gsis_id"], r["full_name"], r["position"], r["depth_chart_position"],
                         r["jersey_number"], r["status"], r["years_exp"]))
    with db.connect() as cx:
        cx.executemany("INSERT OR REPLACE INTO nflv_rosters VALUES (" + ",".join("?" * 9) + ")", rows)
    return len(rows)


def _depth(nfl, season):
    """The latest depth chart snapshot per team (2025+ format: one row per player per position per day)."""
    df = nfl.load_depth_charts([season])
    if "dt" not in df.columns:
        return 0
    latest = {}
    rows = _rows(df, ["dt", "team", "player_name", "gsis_id", "pos_abb", "pos_rank"])
    for r in rows:
        t = abbr(r["team"])
        if t and (t not in latest or r["dt"] > latest[t]):
            latest[t] = r["dt"]
    keep = [(abbr(r["team"]), r["pos_abb"], r["pos_rank"], r["player_name"], r["gsis_id"], r["dt"]) for r in rows
            if abbr(r["team"]) and r["dt"] == latest[abbr(r["team"])]]
    with db.connect() as cx:
        cx.execute("DELETE FROM nflv_depth")
        cx.executemany("INSERT INTO nflv_depth VALUES (?,?,?,?,?,?)", keep)
    return len(keep)


# ---------------------------------------------------------------- sync
def sync(force=False):
    """Copy what is missing (past seasons once, the current season every time). Returns a one-line summary."""
    nfl = _nfl()
    current = nfl.get_current_season()
    done = db.get_meta(SYNCED) or {}
    counts, errors = {}, []
    for name, fn in (("team", _team), ("player", _player), ("injuries", _injuries), ("rosters", _rosters)):
        have = set(done.get(name) or [])
        seasons = [s for s in range(FIRST[name], current + 1) if force or s == current or s not in have]
        try:
            counts[name] = fn(nfl, seasons)
            done[name] = sorted(have | {s for s in seasons if s < current})
            db.set_meta(SYNCED, done)
        except Exception as e:  # noqa: BLE001 - one dataset failing does not stop the others
            log.warning("nflverse %s failed: %s", name, e)
            errors.append(f"{name}: {type(e).__name__}: {e}")
    try:
        counts["depth"] = _depth(nfl, current)
    except Exception as e:  # noqa: BLE001
        errors.append(f"depth chart: {type(e).__name__}: {e}")
    if counts:
        db.set_meta(STAMP, datetime.now(timezone.utc).isoformat())
    msg = (f"season {current}: " + ", ".join(f"{k} {v:,} rows" for k, v in counts.items()))
    if errors:
        raise RuntimeError(msg + " | failed: " + "; ".join(errors))
    return msg
