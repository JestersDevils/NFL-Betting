"""Sports lead-lag: do the sportsbooks lead Kalshi, or does Kalshi lead the sportsbooks? (the Sports lead-lag page)

Data
  * Sportsbook odds from The Odds API (free key: 500 credits a month; one call = one league's moneyline odds at every US
    bookmaker = 1 credit). Each bookmaker's price comes with the time that bookmaker last changed it.
  * Kalshi game-winner markets from Kalshi's public API (free, no login): the bid / ask at the same moment, and later
    1-minute price history for the analysis.
  Snapshots are saved in data/sports/sports.duckdb, so the analysis grows as games are played. The Odds API key and
  its monthly credits are the ones this app uses for its own odds pulls; the collector paces itself on what is left.

Who leads (three ways, see `analyse`)
  1. Gap closing: when the books' fair price and Kalshi disagree, which one moves toward the other before the next
     snapshot? The leader is the side that does NOT have to move.
  2. Event study: when a bookmaker changes its price, had Kalshi already moved that way before (Kalshi leads), or does
     it only move afterwards (the books lead)? Uses Kalshi's 1-minute history around the bookmaker's change time.
  3. Trading test (no orders): buy the cheaper side on Kalshi when the gap is larger than a threshold, sell some
     minutes later or hold to the result, after Kalshi's taker fee.

Nothing here sends orders or touches Flask.
"""
from __future__ import annotations

import json
import math
import os
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import requests

from .config import DATA_DIR

FOLDER = DATA_DIR / "sports"
ODDS_URL = "https://api.the-odds-api.com/v4"
KALSHI_URL = "https://api.elections.kalshi.com/trade-api/v2"
NY = "America/New_York"
# league: (The Odds API sport key, Kalshi game series)
LEAGUES = {"NFL": ("americanfootball_nfl", "KXNFLGAME"), "NBA": ("basketball_nba", "KXNBAGAME"),
           "NHL": ("icehockey_nhl", "KXNHLGAME"), "MLB": ("baseball_mlb", "KXMLBGAME"),
           "College football": ("americanfootball_ncaaf", "KXNCAAFGAME"),
           "College basketball (men)": ("basketball_ncaab", "KXNCAAMBGAME"),
           "WNBA": ("basketball_wnba", "KXWNBAGAME")}
MIN_GAP_MINUTES = 15          # never poll one league more often than this
LOOK_AHEAD_HOURS = 24         # only spend credits on leagues with a game starting within this, or in progress
GAME_HOURS = 4                # a game counts as in progress for this long after its start
UA = {"User-Agent": "nfl-lines-lab-sports/1.0"}
STATE_FILE = "collector.json"
_lock = threading.RLock()
last_error = ""


# ---------------------------------------------------------------------- prices
def fair_probs(decimal_prices: list[float]) -> list[float]:
    """A bookmaker's decimal odds for every outcome of a game -> win chances without its margin (they add up to 1)."""
    raw = [1.0 / p if p and p > 1 else np.nan for p in decimal_prices]
    total = np.nansum(raw)
    return [r / total if total > 0 and not np.isnan(r) else np.nan for r in raw]


def kalshi_fee(price: float, contracts: float = 1.0) -> float:
    """Kalshi's taker fee in dollars for `contracts` at `price` (0-1): 0.07 x C x P x (1 - P), rounded up to the cent.
    Kalshi's fee schedule is the authority; some series use a different multiplier."""
    return math.ceil(0.07 * contracts * price * (1 - price) * 100 - 1e-9) / 100


# ---------------------------------------------------------------------- names
def norm(name: str) -> list[str]:
    """Lower case, no accents or punctuation; 'St.' first = Saint ('St. Louis'), later = State ('Ohio St.')."""
    import unicodedata
    s = unicodedata.normalize("NFKD", str(name)).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"[^a-z0-9 ]+", " ", s.replace("&", " and ").replace("'", ""))
    words = s.split()
    return [("saint" if i == 0 else "state") if w == "st" else w for i, w in enumerate(words)]


def same_team(kalshi_name: str, odds_name: str) -> bool:
    """Kalshi names teams by city or school ('Milwaukee', 'Los Angeles L', 'South Carolina St.'); the books use the full
    name ('Milwaukee Bucks', 'Los Angeles Lakers', 'South Carolina State Bulldogs')."""
    k, o = norm(kalshi_name), norm(odds_name)
    if not k or not o:
        return False
    if len(k) >= 2 and len(k[-1]) == 1:                                   # 'Los Angeles L' -> Lakers
        city = k[:-1]
        return o[:len(city)] == city and len(o) > len(city) and o[len(city)].startswith(k[-1])
    return o[:len(k)] == k and len(o) >= len(k)


def kalshi_date(event_ticker: str):
    """'KXNBAGAME-26DEC12MILMEM' -> 2026-12-12 (the game's US date)."""
    m = re.search(r"-(\d{2})([A-Z]{3})(\d{2})", event_ticker)
    if not m:
        return None
    try:
        return datetime.strptime(f"{m.group(1)}{m.group(2)}{m.group(3)}", "%y%b%d").date()
    except ValueError:
        return None


def match_games(odds_events: list[dict], kalshi_events: list[dict]) -> dict:
    """{(odds event id, team name): kalshi market ticker} for games found on both."""
    out = {}
    for e in odds_events:
        day = pd.Timestamp(e["commence_time"]).tz_convert(NY).date()
        teams = [e["home_team"], e["away_team"]]
        for k in kalshi_events:
            kd = kalshi_date(k["event_ticker"])
            if kd is None or abs((kd - day).days) > 1:
                continue
            found = {}
            for t in teams:
                for m in k.get("markets") or []:
                    if same_team(m.get("yes_sub_title") or "", t):
                        found[t] = m["ticker"]
            if len(found) == 2:
                for t, tk in found.items():
                    out[(e["id"], t)] = tk
                break
    return out


# ---------------------------------------------------------------------- web
def get_json(url, params=None, tries=3):
    for i in range(tries):
        r = requests.get(url, params=params, headers=UA, timeout=30)
        if r.status_code == 429 and i < tries - 1:
            time.sleep(2 ** (i + 1))
            continue
        if r.status_code >= 400:
            raise RuntimeError(f"{url.split('?')[0]} answered HTTP {r.status_code}: {r.text[:300]}")
        return r.json(), r.headers
    raise RuntimeError(f"{url} kept answering 'too many requests'")


def odds_events(key: str, sport: str) -> list[dict]:
    """The league's upcoming and live games (free: no credits)."""
    data, _ = get_json(f"{ODDS_URL}/sports/{sport}/events", {"apiKey": key})
    return data


def odds_snapshot(key: str, sport: str) -> tuple[list[dict], dict]:
    """Moneyline odds of every US bookmaker for the league (1 credit). Returns (games, quota)."""
    data, h = get_json(f"{ODDS_URL}/sports/{sport}/odds", {"apiKey": key, "regions": "us", "markets": "h2h",
                                                          "oddsFormat": "decimal", "dateFormat": "iso"})
    quota = {k: h.get(f"x-requests-{k}") for k in ("remaining", "used", "last")}
    return data, quota


def kalshi_events(series: str) -> list[dict]:
    """Open Kalshi games of a series, with their markets (free)."""
    out, cursor = [], ""
    for _ in range(10):
        p = {"series_ticker": series, "status": "open", "with_nested_markets": "true", "limit": 200}
        if cursor:
            p["cursor"] = cursor
        data, _ = get_json(f"{KALSHI_URL}/events", p)
        out += data.get("events") or []
        cursor = data.get("cursor") or ""
        if not cursor:
            break
    return out


def kalshi_candles(series: str, ticker: str, start: datetime, end: datetime) -> pd.DataFrame:
    """1-minute Kalshi bars (bid / ask / last, 0-1) between start and end, at most 3.4 days per request."""
    rows, t0 = [], int(start.timestamp())
    stop = int(end.timestamp())
    while t0 < stop:
        t1 = min(stop, t0 + 4900 * 60)
        data, _ = get_json(f"{KALSHI_URL}/series/{series}/markets/{ticker}/candlesticks",
                           {"start_ts": t0, "end_ts": t1, "period_interval": 1})
        for c in data.get("candlesticks") or []:
            f = lambda d, k="close_dollars": float(d[k]) if d and d.get(k) not in (None, "") else np.nan  # noqa
            rows.append({"ts": pd.Timestamp(c["end_period_ts"], unit="s", tz="UTC"), "bid": f(c.get("yes_bid")),
                         "ask": f(c.get("yes_ask")), "price": f(c.get("price"))})
        t0 = t1
    return pd.DataFrame(rows, columns=["ts", "bid", "ask", "price"])


def kalshi_results(tickers: list[str]) -> dict:
    """{ticker: 1.0 if YES won, 0.0 if NO won} for settled markets."""
    out = {}
    for i in range(0, len(tickers), 100):
        data, _ = get_json(f"{KALSHI_URL}/markets", {"tickers": ",".join(tickers[i:i + 100]), "limit": 1000})
        for m in data.get("markets") or []:
            if m.get("result") in ("yes", "no"):
                out[m["ticker"]] = 1.0 if m["result"] == "yes" else 0.0
    return out


# ---------------------------------------------------------------------- storage
def db_path() -> Path:
    return FOLDER / "sports.duckdb"


def connect():
    import duckdb
    FOLDER.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(str(db_path()))
    con.execute("""CREATE TABLE IF NOT EXISTS odds (snap_ts TIMESTAMPTZ, league VARCHAR, event_id VARCHAR,
                   commence TIMESTAMPTZ, home VARCHAR, away VARCHAR, book VARCHAR, team VARCHAR, price DOUBLE,
                   fair DOUBLE, changed_at TIMESTAMPTZ)""")
    con.execute("""CREATE TABLE IF NOT EXISTS kalshi (snap_ts TIMESTAMPTZ, league VARCHAR, event_id VARCHAR,
                   team VARCHAR, ticker VARCHAR, series VARCHAR, bid DOUBLE, ask DOUBLE, last DOUBLE)""")
    con.execute("""CREATE TABLE IF NOT EXISTS candles (ticker VARCHAR, ts TIMESTAMPTZ, bid DOUBLE, ask DOUBLE,
                   price DOUBLE)""")
    con.execute("CREATE TABLE IF NOT EXISTS fetched (ticker VARCHAR, start_ts TIMESTAMPTZ, end_ts TIMESTAMPTZ)")
    con.execute("CREATE TABLE IF NOT EXISTS results (ticker VARCHAR, yes_won DOUBLE)")
    return con


def save_snapshot(league: str, games: list[dict], kal: list[dict], when: datetime) -> tuple[int, int]:
    """Store one odds snapshot and Kalshi's prices for the matched games. Returns (odds rows, matched teams)."""
    _, series = LEAGUES[league]
    matched = match_games(games, kal)
    by_ticker = {m["ticker"]: m for k in kal for m in k.get("markets") or []}
    odds_rows, k_rows = [], []
    for g in games:
        for b in g.get("bookmakers") or []:
            for mk in b.get("markets") or []:
                if mk.get("key") != "h2h":
                    continue
                outs = mk.get("outcomes") or []
                fair = fair_probs([o.get("price") for o in outs])
                changed = mk.get("last_update") or b.get("last_update")
                for o, f in zip(outs, fair):
                    odds_rows.append((when, league, g["id"], pd.Timestamp(g["commence_time"]), g["home_team"],
                                      g["away_team"], b["key"], o["name"], float(o["price"]), f,
                                      pd.Timestamp(changed) if changed else None))
        for t in (g["home_team"], g["away_team"]):
            tk = matched.get((g["id"], t))
            m = by_ticker.get(tk) if tk else None
            if m:
                num = lambda k: float(m[k]) if m.get(k) not in (None, "") else np.nan  # noqa: E731
                k_rows.append((when, league, g["id"], t, tk, series, num("yes_bid_dollars"), num("yes_ask_dollars"),
                               num("last_price_dollars")))
    with _lock:
        con = connect()
        try:
            if odds_rows:
                con.executemany("INSERT INTO odds VALUES (?,?,?,?,?,?,?,?,?,?,?)", odds_rows)
            if k_rows:
                con.executemany("INSERT INTO kalshi VALUES (?,?,?,?,?,?,?,?,?)", k_rows)
        finally:
            con.close()
    return len(odds_rows), len(k_rows)


def read(sql: str, params=None) -> pd.DataFrame:
    with _lock:
        con = connect()
        try:
            return con.execute(sql, params or []).df()
        finally:
            con.close()


def counts() -> dict:
    if not db_path().exists():
        return {"snapshots": 0, "games": 0, "matched": 0, "odds_rows": 0}
    d = read("""SELECT (SELECT count(DISTINCT snap_ts) FROM odds) s, (SELECT count(DISTINCT event_id) FROM odds) g,
                (SELECT count(DISTINCT event_id) FROM kalshi) m, (SELECT count(*) FROM odds) r""").iloc[0]
    return {"snapshots": int(d.s), "games": int(d.g), "matched": int(d.m), "odds_rows": int(d.r)}


# ---------------------------------------------------------------------- small state file (collector on/off)
def read_json(name: str) -> dict:
    try:
        return json.loads((FOLDER / name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def write_json(name: str, data: dict):
    """Write atomically, so a crash never leaves half a file."""
    FOLDER.mkdir(parents=True, exist_ok=True)
    tmp = FOLDER / f"{name}.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    os.replace(tmp, FOLDER / name)


# ---------------------------------------------------------------------- Kalshi history (cached)
def minute_prices(series: str, ticker: str, start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
    """1-minute Kalshi prices for one market, from the cache when it has them. Columns bid, ask, mid."""
    start, end = start.floor("min"), end.ceil("min")
    now = pd.Timestamp.now(tz="UTC")
    with _lock:
        con = connect()
        try:
            have = con.execute("SELECT min(start_ts), max(end_ts) FROM fetched WHERE ticker = ?", [ticker]).fetchone()
            # refetch when the cached range does not cover the request, or ended within 3 hours of 'now' back then
            if have[0] is None or pd.Timestamp(have[0]) > start or pd.Timestamp(have[1]) < min(end, now - pd.Timedelta(hours=3)):
                df = kalshi_candles(series, ticker, start.to_pydatetime(), min(end, now).to_pydatetime())
                con.execute("DELETE FROM candles WHERE ticker = ? AND ts BETWEEN ? AND ?", [ticker, start, end])
                if len(df):
                    df.insert(0, "ticker", ticker)
                    con.register("new_candles", df)
                    con.execute("INSERT INTO candles SELECT ticker, ts, bid, ask, price FROM new_candles")
                    con.unregister("new_candles")
                con.execute("INSERT INTO fetched VALUES (?,?,?)", [ticker, start, min(end, now)])
            df = con.execute("SELECT ts, bid, ask, price FROM candles WHERE ticker = ? AND ts BETWEEN ? AND ? ORDER BY ts",
                             [ticker, start, end]).df()
        finally:
            con.close()
    if df.empty:
        return pd.DataFrame(columns=["bid", "ask", "mid"])
    df["ts"] = pd.to_datetime(df.ts, utc=True)
    df = df.drop_duplicates("ts").set_index("ts")
    df = df.reindex(pd.date_range(start, end, freq="min", tz="UTC")).ffill()
    ok = (df.bid > 0) & (df.ask > 0) & (df.ask >= df.bid) & (df.ask - df.bid <= 0.10)
    df["mid"] = np.where(ok, (df.bid + df.ask) / 2, df.price)
    return df[["bid", "ask", "mid"]]


def results_for(tickers: list[str]) -> dict:
    with _lock:
        con = connect()
        try:
            known = dict(con.execute("SELECT ticker, yes_won FROM results").fetchall())
            todo = [t for t in tickers if t not in known]
            if todo:
                new = kalshi_results(todo)
                if new:
                    con.executemany("INSERT INTO results VALUES (?,?)", list(new.items()))
                known.update(new)
        finally:
            con.close()
    return known


# ---------------------------------------------------------------------- the analysis
@dataclass
class Analysis:
    pairs: pd.DataFrame = field(default_factory=pd.DataFrame)      # consecutive snapshots: who closed the gap
    events: pd.DataFrame = field(default_factory=pd.DataFrame)     # bookmaker changes: did Kalshi move before or after
    trades: pd.DataFrame = field(default_factory=pd.DataFrame)     # the trading test
    summary: pd.DataFrame = field(default_factory=pd.DataFrame)
    notes: list = field(default_factory=list)


def consensus() -> pd.DataFrame:
    """Per snapshot and team: the books' median fair win chance next to Kalshi's bid / ask at the same moment."""
    if not db_path().exists():
        return pd.DataFrame()
    return read("""
        WITH books AS (SELECT snap_ts, league, event_id, team, any_value(commence) commence, median(fair) fair,
                              count(*) books FROM odds WHERE fair IS NOT NULL GROUP BY ALL)
        SELECT b.*, k.ticker, k.series, k.bid, k.ask, k.last FROM books b
        JOIN kalshi k USING (snap_ts, event_id, team) ORDER BY event_id, team, snap_ts""")


def analyse(league: str | None = None, horizons=(5, 15, 30, 60), window: int = 30, min_gap: float = 0.03,
            fetch: bool = True) -> Analysis:
    a = Analysis()
    c = consensus()
    if league:
        c = c[c.league == league]
    if c.empty:
        a.notes.append("No matched snapshots yet. Start collecting and come back after some games.")
        return a
    c["snap_ts"] = pd.to_datetime(c.snap_ts, utc=True)
    c["commence"] = pd.to_datetime(c.commence, utc=True)
    ok = (c.bid > 0) & (c.ask > 0) & (c.ask >= c.bid) & (c.ask - c.bid <= 0.10)
    c["kal"] = np.where(ok, (c.bid + c.ask) / 2, c["last"])
    c["gap"] = c.fair - c.kal                                     # > 0: the books think the team is more likely
    c["live"] = c.snap_ts >= c.commence

    # 1. gap closing between consecutive snapshots (one team per game, so each game counts once)
    first_team = c.groupby("event_id").team.transform("min")
    g = c[c.team == first_team].sort_values(["event_id", "snap_ts"]).copy()
    nxt = g.groupby("event_id")[["snap_ts", "fair", "kal", "live"]].shift(-1)
    g["minutes"] = (nxt.snap_ts - g.snap_ts).dt.total_seconds() / 60
    g["books_move"] = nxt.fair - g.fair
    g["kalshi_move"] = nxt.kal - g.kal
    g = g[g.minutes.notna() & (g.live == nxt.live)]
    a.pairs = g

    # 2 and 3 need Kalshi's 1-minute history
    hist = {}
    if fetch:
        for (series, ticker), grp in c.groupby(["series", "ticker"]):
            try:
                hist[ticker] = minute_prices(series, ticker, grp.snap_ts.min() - pd.Timedelta(minutes=window + 5),
                                             grp.snap_ts.max() + pd.Timedelta(minutes=max(max(horizons), window) + 5))
            except Exception as e:
                a.notes.append(f"Kalshi history for {ticker} could not be read: {e}")

    def at(ticker, ts, col="mid"):
        h = hist.get(ticker)
        if h is None or h.empty:
            return np.nan
        i = h.index.searchsorted(ts.floor("min"), side="right") - 1
        return float(h[col].iloc[i]) if 0 <= i < len(h) else np.nan

    # Kalshi's own follow-through after each snapshot, h minutes later
    for h in horizons:
        c[f"kal_{h}"] = [at(t, s + pd.Timedelta(minutes=h)) - k for t, s, k in zip(c.ticker, c.snap_ts, c.kal)]

    # 2. event study around each bookmaker price change
    o = read("SELECT snap_ts, league, event_id, team, book, fair, changed_at, commence FROM odds "
             "WHERE fair IS NOT NULL ORDER BY event_id, team, book, snap_ts")
    if league:
        o = o[o.league == league]
    if len(o):
        for col in ("snap_ts", "changed_at", "commence"):
            o[col] = pd.to_datetime(o[col], utc=True)
        o["prev"] = o.groupby(["event_id", "team", "book"]).fair.shift()
        o["prev_changed"] = o.groupby(["event_id", "team", "book"]).changed_at.shift()
        ev = o[(o.prev.notna()) & ((o.fair - o.prev).abs() >= 0.005) & (o.changed_at != o.prev_changed)].copy()
        tick = c.drop_duplicates(["event_id", "team"]).set_index(["event_id", "team"]).ticker
        ev["ticker"] = [tick.get((e, t)) for e, t in zip(ev.event_id, ev.team)]
        ev = ev[ev.ticker.notna()]
        if fetch and len(ev):
            w = pd.Timedelta(minutes=window)
            ev["move"] = ev.fair - ev.prev
            d = np.sign(ev.move)
            k0 = np.array([at(t, u - w) for t, u in zip(ev.ticker, ev.changed_at)])
            k1 = np.array([at(t, u) for t, u in zip(ev.ticker, ev.changed_at)])
            k2 = np.array([at(t, u + w) for t, u in zip(ev.ticker, ev.changed_at)])
            ev["kalshi_before"] = (k1 - k0) * d                    # > 0: Kalshi had already moved the same way
            ev["kalshi_after"] = (k2 - k1) * d                     # > 0: Kalshi followed afterwards
            ev["live"] = ev.changed_at >= ev.commence
            a.events = ev.dropna(subset=["kalshi_before", "kalshi_after"])

    # 3. trading test: buy the cheaper side on Kalshi at the snapshot, sell h minutes later or hold to the result
    res = results_for(sorted(c.ticker.unique())) if fetch else {}
    rows = []
    for r in c.itertuples():
        if not (r.bid > 0 and r.ask > 0 and r.ask - r.bid <= 0.10):
            continue
        if r.fair - r.ask >= min_gap:
            side, entry = "YES", r.ask                             # the books think YES is worth more
        elif r.bid - r.fair >= min_gap:
            side, entry = "NO", 1 - r.bid                          # ... or less
        else:
            continue
        row = {"snap_ts": r.snap_ts, "league": r.league, "event_id": r.event_id, "team": r.team, "ticker": r.ticker,
               "side": side, "entry": entry, "gap": abs(r.gap), "live": r.live}
        fee_in = kalshi_fee(entry)
        for h in horizons:
            b = at(r.ticker, r.snap_ts + pd.Timedelta(minutes=h), "bid")
            k = at(r.ticker, r.snap_ts + pd.Timedelta(minutes=h), "ask")
            exit_ = b if side == "YES" else (1 - k if k == k else np.nan)
            row[f"pnl_{h}m"] = exit_ - entry - fee_in - kalshi_fee(exit_) if exit_ == exit_ else np.nan
        won = res.get(r.ticker)
        row["pnl_result"] = ((won if side == "YES" else 1 - won) - entry - fee_in) if won is not None else np.nan
        rows.append(row)
    a.trades = pd.DataFrame(rows)
    a.summary = summarise(a, c, horizons)
    return a


def summarise(a: Analysis, c: pd.DataFrame, horizons) -> pd.DataFrame:
    """One row per league and phase (before the game / in play) with the three answers."""
    out = []
    for (league, live), grp in c.groupby(["league", "live"]):
        phase = "in play" if live else "before the game"
        row = {"League": league, "Phase": phase, "Snapshots": int(grp.snap_ts.nunique()),
               "Games": int(grp.event_id.nunique()), "Avg gap (cents)": round(grp.gap.abs().mean() * 100, 2)}
        p = a.pairs[(a.pairs.league == league) & (a.pairs.live == live)] if len(a.pairs) else pd.DataFrame()
        p = p[p.gap.abs() >= 0.01] if len(p) else p
        if len(p) >= 5:
            gap = p.gap.to_numpy()
            k_share = float(np.sum(p.kalshi_move * gap) / np.sum(gap * gap))      # share of the gap Kalshi closed
            b_share = float(np.sum(-p.books_move * gap) / np.sum(gap * gap))      # ... and the books closed
            row.update({"Gap pairs": len(p), "Minutes between": round(float(p.minutes.median()), 1),
                        "Kalshi closed %": round(k_share * 100), "Books closed %": round(b_share * 100)})
        e = a.events[(a.events.league == league) & (a.events.live == live)] if len(a.events) else pd.DataFrame()
        if len(e) >= 5:
            before, after = e.kalshi_before.mean(), e.kalshi_after.mean()
            row.update({"Book changes": len(e), "Kalshi moved before (cents)": round(before * 100, 2),
                        "Kalshi moved after (cents)": round(after * 100, 2)})
        for h in horizons[:2]:
            col = f"kal_{h}"
            q = grp[grp.gap.abs() >= 0.01].dropna(subset=[col]) if col in grp else pd.DataFrame()
            if len(q) >= 5:
                row[f"Kalshi closes in {h} min %"] = round(float(np.sum(q[col] * q.gap) / np.sum(q.gap ** 2)) * 100)
        row["Leader"] = verdict(row)
        out.append(row)
    return pd.DataFrame(out)


def verdict(row: dict) -> str:
    k, b = row.get("Kalshi closed %"), row.get("Books closed %")
    before, after = row.get("Kalshi moved before (cents)"), row.get("Kalshi moved after (cents)")
    votes = []
    if k is not None and b is not None and abs(k - b) >= 10:
        votes.append("books" if k > b else "kalshi")
    if before is not None and after is not None and abs(before - after) >= 0.2:
        votes.append("books" if after > before else "kalshi")
    if not votes:
        return "not clear yet"
    if len(set(votes)) > 1:
        return "mixed"
    return "Sportsbooks lead" if votes[0] == "books" else "Kalshi leads"


# ---------------------------------------------------------------------- the collector (a background thread)
@dataclass
class CollectConfig:
    key: str
    leagues: list
    reserve: int = 20              # credits to keep unspent at the end of the month


class Collector:
    """Polls the books and Kalshi in the app's server, like live trading, so it keeps going without the page."""

    def __init__(self):
        self.lock = threading.RLock()
        self.wake = threading.Event()
        self.thread = None
        self.cfg: CollectConfig | None = None
        self.state = {"running": False, "log": [], "quota": {}, "next": {}, "last": {}, "error": "", "saved": 0}

    def log(self, msg):
        self.state["log"].insert(0, f"{datetime.now():%m-%d %H:%M:%S}  {msg}")
        del self.state["log"][300:]

    def start(self, cfg: CollectConfig):
        with self.lock:
            self.cfg = cfg
            self.state.update(running=True, error="")
            self.log(f"Collecting {', '.join(cfg.leagues)}")
            remember(True, cfg.leagues)
        if self.thread is None or not self.thread.is_alive():
            self.thread = threading.Thread(target=self._loop, daemon=True, name="sports-collector")
            self.thread.start()
        self.wake.set()

    def stop(self):
        with self.lock:
            self.state["running"] = False
            self.log("Stopped")
            remember(False, self.cfg.leagues if self.cfg else [])
        self.wake.set()

    def interval(self, active: int) -> float:
        """Seconds between snapshots of one league so the free credits last until the month ends."""
        q = self.state.get("quota") or {}
        try:
            left = float(q.get("remaining")) - (self.cfg.reserve if self.cfg else 0)
        except (TypeError, ValueError):
            left = 400.0
        now = datetime.now(timezone.utc)
        month_end = (now.replace(day=28) + timedelta(days=4)).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        seconds_left = max((month_end - now).total_seconds(), 3600)
        if left <= 0:
            return seconds_left
        # an even pace over the rest of the month; credits not spent (no games) raise the pace later
        return max(MIN_GAP_MINUTES * 60, seconds_left * max(active, 1) / left)

    def due_leagues(self) -> list[str]:
        """Leagues with a game starting within LOOK_AHEAD_HOURS or in progress (free calls)."""
        cfg, now = self.cfg, pd.Timestamp.now(tz="UTC")
        due = []
        for lg in cfg.leagues:
            try:
                evs = odds_events(cfg.key, LEAGUES[lg][0])
            except Exception as e:
                self.log(f"{lg}: could not list games: {e}")
                continue
            soon = [e for e in evs if -GAME_HOURS * 3600 <= (pd.Timestamp(e["commence_time"]) - now).total_seconds()
                    <= LOOK_AHEAD_HOURS * 3600]
            if soon:
                due.append(lg)
        return due

    def snapshot(self, league: str) -> str:
        sport, series = LEAGUES[league]
        games, quota = odds_snapshot(self.cfg.key, sport)
        kal = kalshi_events(series)
        when = datetime.now(timezone.utc)
        n_odds, n_kal = save_snapshot(league, games, kal, when)
        self.state["quota"] = quota
        self.state["saved"] += 1
        return (f"{league}: {len(games)} games, {n_odds} book prices, {n_kal // 2} games matched on Kalshi · "
                f"{quota.get('remaining')} credits left")

    def _loop(self):
        while self.state["running"]:
            try:
                with self.lock:
                    due = self.due_leagues()
                    gap = self.interval(len(due))
                    now = time.time()
                    for lg in due:
                        if now >= self.state["next"].get(lg, 0):
                            self.log(self.snapshot(lg))
                            self.state["last"][lg] = now
                            self.state["next"][lg] = now + gap
                    for lg in self.cfg.leagues:
                        if lg not in due:
                            self.state["next"][lg] = now + 1800          # look again in 30 minutes
                    self.state["error"] = ""
            except Exception as e:
                self.state["error"] = str(e)[:500]
                self.log(f"Error: {e}")
            self.wake.clear()
            nxt = min([t for lg, t in self.state["next"].items() if lg in (self.cfg.leagues if self.cfg else [])]
                      or [time.time() + 600])
            self.wake.wait(max(30.0, min(nxt - time.time(), 1800.0)))


def remember(running: bool, leagues: list):
    """Keep the collector's on/off state, so it starts again by itself after the app restarts."""
    try:
        write_json(STATE_FILE, {"running": running, "leagues": list(leagues)})
    except OSError:
        pass


def resume(key: str) -> bool:
    """Start the collector again if it was running when the app last stopped. True when it was started."""
    want = read_json(STATE_FILE)
    col = collector()
    if not key or not want.get("running") or col.state["running"]:
        return False
    leagues = [lg for lg in want.get("leagues") or [] if lg in LEAGUES]
    if not leagues:
        return False
    col.start(CollectConfig(key=key, leagues=leagues))
    col.log("Started again after the app restarted")
    return True


_collector = None


def collector() -> Collector:
    global _collector
    if _collector is None:
        _collector = Collector()
    return _collector
