"""SQLite storage. One connection per call so the scheduler thread and web threads never share one."""
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

from .config import Config

SCHEMA = """
CREATE TABLE IF NOT EXISTS games (
    id TEXT PRIMARY KEY,            -- ESPN event id
    season INTEGER, season_type INTEGER, week INTEGER,
    kickoff TEXT,                   -- ISO UTC
    home TEXT, away TEXT,           -- canonical (ESPN) abbreviations
    venue TEXT, indoor INTEGER, neutral INTEGER,
    status TEXT,                    -- pre / in / post
    status_detail TEXT,
    home_score INTEGER, away_score INTEGER,
    odds_api_id TEXT,
    updated_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_games_week ON games(season, season_type, week);

-- every price from every sportsbook on every pull
CREATE TABLE IF NOT EXISTS odds_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id TEXT, fetched_at TEXT, book TEXT, market TEXT,  -- h2h / spreads / totals
    outcome TEXT,                   -- home / away / over / under
    price INTEGER, point REAL
);
CREATE INDEX IF NOT EXISTS ix_odds_game ON odds_snapshots(game_id, fetched_at);

-- market consensus per pull (drives the line-movement charts)
CREATE TABLE IF NOT EXISTS consensus (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id TEXT, fetched_at TEXT, source TEXT,  -- odds_api / espn
    home_spread REAL, total REAL, home_prob REAL,
    home_ml INTEGER, away_ml INTEGER, books INTEGER
);
CREATE INDEX IF NOT EXISTS ix_cons_game ON consensus(game_id, fetched_at);

CREATE TABLE IF NOT EXISTS espn_info (
    game_id TEXT PRIMARY KEY, fetched_at TEXT,
    fpi_home_prob REAL,
    open_home_spread REAL, open_total REAL,
    espn_home_spread REAL, espn_total REAL,
    home_record TEXT, away_record TEXT
);

CREATE TABLE IF NOT EXISTS kalshi (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id TEXT, fetched_at TEXT,
    home_prob REAL, away_prob REAL, volume INTEGER, tickers TEXT
);
CREATE INDEX IF NOT EXISTS ix_kalshi_game ON kalshi(game_id, fetched_at);

CREATE TABLE IF NOT EXISTS injuries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id TEXT, team TEXT, player TEXT, position TEXT, status TEXT, detail TEXT, fetched_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_inj_game ON injuries(game_id);

CREATE TABLE IF NOT EXISTS weather (
    game_id TEXT PRIMARY KEY, fetched_at TEXT, source TEXT,
    temp_f REAL, wind_mph REAL, gust_mph REAL, precip_prob REAL, precip_in REAL, description TEXT
);

CREATE TABLE IF NOT EXISTS expert_picks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id TEXT, source TEXT, expert TEXT,
    pick_team TEXT, pick_type TEXT,  -- su / ats
    line REAL, url TEXT, snippet TEXT, manual INTEGER DEFAULT 0, fetched_at TEXT,
    UNIQUE(game_id, source, expert, pick_type)
);

CREATE TABLE IF NOT EXISTS predictions (
    game_id TEXT PRIMARY KEY,
    created_at TEXT, updated_at TEXT, locked INTEGER DEFAULT 0, backfill INTEGER DEFAULT 0,
    home_prob REAL, pick_team TEXT, confidence TEXT,
    median_margin REAL, band_lo REAL, band_hi REAL,
    fair_home_spread REAL, market_home_spread REAL,
    ats_pick TEXT, ats_point REAL, ats_price INTEGER, ats_book TEXT, ats_ev REAL,
    market_total REAL, fair_total REAL,
    total_pick TEXT, total_point REAL, total_price INTEGER, total_book TEXT, total_ev REAL,
    ml_pick TEXT, ml_price INTEGER, ml_book TEXT, ml_ev REAL,
    factors TEXT, detail TEXT,
    su_result TEXT, ats_result TEXT, total_result TEXT, ml_units REAL, ats_units REAL, total_units REAL
);

CREATE TABLE IF NOT EXISTS prediction_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id TEXT, ts TEXT, home_prob REAL, fair_home_spread REAL
);
CREATE INDEX IF NOT EXISTS ix_ph_game ON prediction_history(game_id, ts);

CREATE TABLE IF NOT EXISTS source_status (
    source TEXT PRIMARY KEY, last_run TEXT, ok INTEGER, message TEXT
);

CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);

-- v2 trading -------------------------------------------------------------
CREATE TABLE IF NOT EXISTS trade_orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT, mode TEXT, source TEXT,          -- source: auto / manual
    game_id TEXT, ticker TEXT, kind TEXT, description TEXT, side TEXT,  -- side: YES / NO
    count INTEGER, price REAL, model_p REAL, ev REAL,
    status TEXT,                              -- filled / partial / unfilled / rejected / unknown
    order_id TEXT, client_order_id TEXT, fill_count REAL, avg_price REAL, fees REAL, error TEXT
);
CREATE INDEX IF NOT EXISTS ix_to_ts ON trade_orders(ts);

CREATE TABLE IF NOT EXISTS paper_positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker TEXT, side TEXT, game_id TEXT, kind TEXT, team TEXT, strike REAL, description TEXT,
    count INTEGER, cost REAL, fees REAL, opened_at TEXT,
    settled INTEGER DEFAULT 0, payout REAL, settled_at TEXT,
    UNIQUE(ticker, side, settled)
);

CREATE TABLE IF NOT EXISTS equity_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, mode TEXT, cash REAL, exposure REAL, equity REAL
);
CREATE INDEX IF NOT EXISTS ix_eq ON equity_snapshots(mode, ts);

-- Kalshi touch prices seen on each trading scan (belief-volatility estimates for the maker strategy)
CREATE TABLE IF NOT EXISTS kalshi_ticks (ts TEXT, ticker TEXT, bid REAL, ask REAL);
CREATE INDEX IF NOT EXISTS ix_ticks ON kalshi_ticks(ticker, ts);

-- simulated resting (maker) orders in paper mode
CREATE TABLE IF NOT EXISTS paper_orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, strategy TEXT,
    ticker TEXT, side TEXT, book_side TEXT, api_price REAL, price REAL, count INTEGER,
    game_id TEXT, kind TEXT, team TEXT, strike REAL, description TEXT, model_p REAL, fee_rate REAL,
    status TEXT DEFAULT 'resting', closed_at TEXT, trade_order_id INTEGER
);
-- Polymarket NFL quotes (market data / pricing only - never traded)
CREATE TABLE IF NOT EXISTS polymarket (
    id INTEGER PRIMARY KEY AUTOINCREMENT, game_id TEXT, fetched_at TEXT, home_prob REAL, volume REAL, slug TEXT
);
CREATE INDEX IF NOT EXISTS ix_pm ON polymarket(game_id, fetched_at);
CREATE TABLE IF NOT EXISTS polymarket_quotes (     -- latest snapshot per game (replaced on each pull)
    game_id TEXT, fetched_at TEXT, kind TEXT, team TEXT, strike REAL,
    bid REAL, ask REAL, mid REAL, last REAL, volume REAL, liquidity REAL
);
CREATE INDEX IF NOT EXISTS ix_pmq ON polymarket_quotes(game_id);

-- news that should pause resting maker quotes (injury status changes, big sportsbook moves)
CREATE TABLE IF NOT EXISTS social_posts (     -- insider / news posts from Bluesky and X (sources/social.py)
    id TEXT PRIMARY KEY, platform TEXT, account TEXT, handle TEXT, author TEXT, ts TEXT, text TEXT, url TEXT,
    repost INTEGER, teams TEXT, players TEXT, game_ids TEXT, is_news INTEGER, fetched_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_social_ts ON social_posts(ts);
CREATE TABLE IF NOT EXISTS social_status (    -- player availability read from insider posts (overrides ESPN)
    post_id TEXT, game_id TEXT, team TEXT, player TEXT, position TEXT, status TEXT, ts TEXT, account TEXT,
    PRIMARY KEY (post_id, player)
);
CREATE INDEX IF NOT EXISTS ix_social_status ON social_status(game_id, ts);
CREATE TABLE IF NOT EXISTS news_events (id INTEGER PRIMARY KEY AUTOINCREMENT, game_id TEXT, ts TEXT, kind TEXT, note TEXT);
CREATE INDEX IF NOT EXISTS ix_news ON news_events(game_id, ts);

-- calibration study: settled Kalshi NFL contracts priced at fixed horizons before kickoff
CREATE TABLE IF NOT EXISTS calib_obs (
    ticker TEXT, event TEXT, kind TEXT, horizon REAL, price REAL, bid REAL, ask REAL, result INTEGER,
    kickoff TEXT, season INTEGER, PRIMARY KEY (ticker, horizon)
);
-- per-position take-profit / stop-loss overrides (absent = use the global rule)
CREATE TABLE IF NOT EXISTS exit_rules (
    mode TEXT, ticker TEXT, side TEXT,
    tp_type TEXT, tp_value REAL,              -- type: global / off / pct / cents / price
    sl_type TEXT, sl_value REAL,
    updated TEXT, PRIMARY KEY (mode, ticker, side)
);
CREATE TABLE IF NOT EXISTS calib_events (event TEXT PRIMARY KEY, status TEXT, ts TEXT);
-- nflverse data via nflreadpy (sources/nflread.py): team and player stats per game, official injury reports,
-- rosters and the current depth chart
CREATE TABLE IF NOT EXISTS nflv_team_week (
    season INTEGER, week INTEGER, season_type TEXT, team TEXT, opponent TEXT, game_id TEXT,
    plays INTEGER, pass_att INTEGER, sacks INTEGER, carries INTEGER,
    pass_yards REAL, rush_yards REAL, pass_epa REAL, rush_epa REAL, pass_tds INTEGER, rush_tds INTEGER,
    interceptions INTEGER, fumbles_lost INTEGER, first_downs INTEGER, penalty_yards REAL,
    PRIMARY KEY (season, week, season_type, team)
);
CREATE INDEX IF NOT EXISTS ix_nflv_tw_game ON nflv_team_week(game_id);
CREATE TABLE IF NOT EXISTS nflv_player_week (
    player_id TEXT, name TEXT, position TEXT, team TEXT, opponent TEXT,
    season INTEGER, week INTEGER, season_type TEXT,
    completions INTEGER, attempts INTEGER, pass_yards REAL, pass_tds INTEGER, interceptions INTEGER, sacks INTEGER,
    pass_epa REAL, cpoe REAL, carries INTEGER, rush_yards REAL, rush_tds INTEGER, rush_epa REAL,
    targets INTEGER, receptions INTEGER, rec_yards REAL, rec_tds INTEGER, rec_epa REAL, target_share REAL,
    def_tackles REAL, def_sacks REAL, def_interceptions INTEGER, fantasy_ppr REAL,
    PRIMARY KEY (player_id, season, week, season_type)
);
CREATE INDEX IF NOT EXISTS ix_nflv_pw_team ON nflv_player_week(team, season, week);
CREATE TABLE IF NOT EXISTS nflv_injuries (
    season INTEGER, week INTEGER, season_type TEXT, team TEXT, gsis_id TEXT, name TEXT, position TEXT,
    report_status TEXT, injury TEXT, practice_status TEXT,
    PRIMARY KEY (season, week, season_type, team, gsis_id)
);
CREATE TABLE IF NOT EXISTS nflv_rosters (
    season INTEGER, team TEXT, gsis_id TEXT, name TEXT, position TEXT, depth_position TEXT, jersey INTEGER,
    status TEXT, years_exp INTEGER, PRIMARY KEY (season, team, gsis_id)
);
CREATE TABLE IF NOT EXISTS nflv_depth (
    team TEXT, pos TEXT, rank INTEGER, name TEXT, gsis_id TEXT, as_of TEXT
);
CREATE INDEX IF NOT EXISTS ix_nflv_depth ON nflv_depth(team);
"""

MIGRATIONS = [
    ("social_posts", "statuses", "TEXT"),
    ("trade_orders", "strategy", "TEXT"),
    ("trade_orders", "order_type", "TEXT"),   # take / make
    ("trade_orders", "book_side", "TEXT"),
    ("trade_orders", "api_price", "REAL"),
    ("paper_positions", "strategy", "TEXT"),
    ("kalshi_ticks", "book_p", "REAL"),        # sportsbook-only probability of YES at that moment
    ("kalshi_ticks", "poly_p", "REAL"),        # matching Polymarket mid, if any
    ("trade_orders", "close_mid", "REAL"),     # closing-line value: Kalshi mid (bought side) at kickoff
    ("trade_orders", "close_book_p", "REAL"),  # sportsbook probability (bought side) at kickoff
    ("trade_orders", "clv", "REAL"),           # close_mid - entry price  ($ per contract)
    ("trade_orders", "clv_book", "REAL"),      # close_book_p - entry price
    ("trade_orders", "edge", "REAL"),          # expectation at entry: p - all-in cost per contract
    ("trade_orders", "why", "TEXT"),           # the strategy's reason text
    ("trade_orders", "signals", "TEXT"),       # JSON {model, books, poly, market, flow} for the side bought
    ("trade_orders", "entry_mid", "REAL"),     # Kalshi mid (YES) when placed
    ("trade_orders", "maker_fill", "REAL"),    # contracts of a taker order filled first as a maker (maker-first)
    ("trade_orders", "taker_after", "TEXT"),   # maker-first opening order: when the unfilled rest may be taken
    ("paper_orders", "taker_after", "TEXT"),
    ("predictions", "ats_close", "REAL"),      # closing consensus number for the picked ATS side
    ("predictions", "ats_clv", "REAL"),        # points of closing-line value
    ("predictions", "total_close", "REAL"),
    ("predictions", "total_clv", "REAL"),
]


def utcnow() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


@contextmanager
def connect():
    conn = sqlite3.connect(Config.DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db():
    with connect() as c:
        c.executescript(SCHEMA)
        for table, col, typ in MIGRATIONS:
            cols = {r[1] for r in c.execute(f"PRAGMA table_info({table})")}
            if col not in cols:
                c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")


def query(sql, params=()):
    with connect() as c:
        return [dict(r) for r in c.execute(sql, params).fetchall()]


def query_one(sql, params=()):
    rows = query(sql, params)
    return rows[0] if rows else None


def execute(sql, params=()):
    with connect() as c:
        c.execute(sql, params)


def set_meta(key, value):
    execute("INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, json.dumps(value)))


def get_meta(key, default=None):
    row = query_one("SELECT value FROM meta WHERE key=?", (key,))
    return json.loads(row["value"]) if row else default


def set_status(source, ok, message=""):
    execute(
        "INSERT INTO source_status(source, last_run, ok, message) VALUES(?,?,?,?) "
        "ON CONFLICT(source) DO UPDATE SET last_run=excluded.last_run, ok=excluded.ok, message=excluded.message",
        (source, utcnow(), 1 if ok else 0, str(message)[:500]),
    )
