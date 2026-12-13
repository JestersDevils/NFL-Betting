"""Sports lead-lag: matching games across the books and Kalshi, and telling which market leads.
Made-up prices only; nothing is downloaded.

Run:  .venv\\Scripts\\python -m unittest discover tests
"""
import sys
import unittest
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from nflbet import sports                            # noqa: E402

GAMES = [("Milwaukee Bucks", "Memphis Grizzlies", "Milwaukee", "Memphis", "MILMEM"),
         ("Los Angeles Lakers", "Los Angeles Clippers", "Los Angeles L", "Los Angeles C", "LALLAC"),
         ("Charlotte Hornets", "Washington Wizards", "Charlotte", "Washington", "CHAWAS"),
         ("New York Knicks", "Brooklyn Nets", "New York", "Brooklyn", "NYKBKN"),
         ("Boston Celtics", "Miami Heat", "Boston", "Miami", "BOSMIA"),
         ("Denver Nuggets", "Utah Jazz", "Denver", "Utah", "DENUTA")]


def test_names_and_prices():
    assert sports.same_team("Los Angeles L", "Los Angeles Lakers")
    assert not sports.same_team("Los Angeles L", "Los Angeles Clippers")
    assert sports.same_team("South Carolina St.", "South Carolina State Bulldogs")
    assert sports.same_team("Prairie View A&M", "Prairie View A&M Panthers")
    assert sports.same_team("Montreal", "Montréal Canadiens") and sports.same_team("St. Louis", "St Louis Blues")
    assert sports.same_team("Ohio St.", "Ohio State Buckeyes")
    assert not sports.same_team("Miami", "Memphis Grizzlies")
    assert sports.kalshi_date("KXNBAGAME-26DEC12MILMEM") == datetime(2026, 12, 12).date()
    p = sports.fair_probs([1.5, 2.6])                 # a book with its margin
    assert abs(sum(p) - 1) < 1e-12 and p[0] > p[1]
    assert sports.kalshi_fee(0.5) == 0.02 and sports.kalshi_fee(0.95) == 0.01


def make_world(books_lead: bool, seed=3):
    """Six games; each team's true chance jumps a few times. The leader shows each jump after 1 minute, the
    follower after 20 minutes. Snapshots every hour for 12 hours before the games."""
    rng = np.random.default_rng(seed)
    t0 = pd.Timestamp("2026-11-12 10:00", tz="UTC")       # in the past
    minutes = pd.date_range(t0 - pd.Timedelta(hours=2), t0 + pd.Timedelta(hours=14), freq="min", tz="UTC")
    commence = t0 + pd.Timedelta(hours=13)
    paths, jumps = {}, {}
    for _, _, _, _, code in GAMES:
        js = sorted(t0 + pd.Timedelta(minutes=int(m)) for m in rng.choice(np.arange(30, 700), 6, replace=False))
        level, steps = 0.5, []
        for j in js:
            level = float(np.clip(level + rng.choice([-1, 1]) * rng.uniform(0.04, 0.09), 0.15, 0.85))
            steps.append((j, level))
        jumps[code] = steps

        def path(lag, steps=steps):
            s = pd.Series(0.5, index=minutes)
            for j, lv in steps:
                s[s.index >= j + pd.Timedelta(minutes=lag)] = lv
            return s
        lead, follow = path(1), path(20)
        paths[code] = (lead, follow) if books_lead else (follow, lead)          # (books, kalshi)
    return t0, minutes, commence, paths, jumps


def run_world(books_lead: bool):
    t0, minutes, commence, paths, jumps = make_world(books_lead)

    def kal_series(ticker):
        code, team = ticker.split("-")[1][7:], ticker.split("-")[2]
        home = paths[code][1]
        return home if team == "H" else 1 - home

    def candles(series, ticker, start, end):
        s = kal_series(ticker)
        s = s[(s.index >= pd.Timestamp(start)) & (s.index <= pd.Timestamp(end))]
        return pd.DataFrame({"ts": s.index, "bid": s.values - 0.005, "ask": s.values + 0.005, "price": s.values})

    with tempfile.TemporaryDirectory() as tmp, mock.patch.object(sports, "FOLDER", Path(tmp)), \
            mock.patch.object(sports, "kalshi_candles", candles), \
            mock.patch.object(sports, "kalshi_results", lambda tickers: {t: 1.0 for t in tickers if "-H" in t}):
        for h in range(13):
            snap = t0 + pd.Timedelta(hours=h)
            games, kal = [], []
            for i, (home, away, kh, ka, code) in enumerate(GAMES):
                books = paths[code][0]
                p = float(books[snap])
                changed = max([j + pd.Timedelta(minutes=1 if books_lead else 20) for j, _ in jumps[code]
                               if j + pd.Timedelta(minutes=1 if books_lead else 20) <= snap] or [t0 - pd.Timedelta(hours=3)])
                bms = [{"key": bk, "markets": [{"key": "h2h", "last_update": changed.isoformat(), "outcomes": [
                    {"name": home, "price": round(1 / (p * 1.045), 3)},
                    {"name": away, "price": round(1 / ((1 - p) * 1.045), 3)}]}]} for bk in ("draftkings", "fanduel")]
                games.append({"id": f"g{i}", "commence_time": commence.isoformat(), "home_team": home,
                              "away_team": away, "bookmakers": bms})
                k = float(paths[code][1][snap])
                ev = f"KXNBAGAME-26NOV12{code}"
                kal.append({"event_ticker": ev, "markets": [
                    {"ticker": f"{ev}-H", "yes_sub_title": kh, "yes_bid_dollars": f"{k - 0.005:.4f}",
                     "yes_ask_dollars": f"{k + 0.005:.4f}", "last_price_dollars": f"{k:.4f}"},
                    {"ticker": f"{ev}-A", "yes_sub_title": ka, "yes_bid_dollars": f"{1 - k - 0.005:.4f}",
                     "yes_ask_dollars": f"{1 - k + 0.005:.4f}", "last_price_dollars": f"{1 - k:.4f}"}]})
            n_odds, n_kal = sports.save_snapshot("NBA", games, kal, snap.to_pydatetime())
            assert n_kal == 12, "every game is matched on Kalshi, including the two Los Angeles teams"
        a = sports.analyse("NBA", window=30, min_gap=0.02)
    return a


def test_books_leading_is_found():
    a = run_world(books_lead=True)
    row = a.summary.iloc[0]
    assert row["Leader"] == "Sportsbooks lead", a.summary.to_dict("records")
    assert row["Kalshi closed %"] > row["Books closed %"]
    assert row["Kalshi moved after (cents)"] > row["Kalshi moved before (cents)"]
    # buying the cheap side on Kalshi when the books have already moved makes money 30-60 minutes later
    assert a.trades["pnl_30m"].mean() > 0, a.trades.describe()


def test_kalshi_leading_is_found():
    a = run_world(books_lead=False)
    row = a.summary.iloc[0]
    assert row["Leader"] == "Kalshi leads", a.summary.to_dict("records")
    assert row["Books closed %"] > row["Kalshi closed %"]
    assert row["Kalshi moved before (cents)"] > row["Kalshi moved after (cents)"]


def test_collector_spreads_the_credits_over_the_month():
    c = sports.Collector()
    c.cfg = sports.CollectConfig(key="k", leagues=["NBA", "NFL"])
    c.state["quota"] = {"remaining": "220"}
    gap = c.interval(2)
    assert gap >= sports.MIN_GAP_MINUTES * 60
    now = datetime.now(timezone.utc)
    days_left = ((now.replace(day=28) + pd.Timedelta(days=4)).replace(day=1) - now).total_seconds() / 86400
    used_per_day = 2 * 86400 / gap
    assert used_per_day * days_left <= 220 or gap == sports.MIN_GAP_MINUTES * 60
    c.state["quota"] = {"remaining": "5"}
    assert c.interval(2) > 86400 * 0.5 or days_left < 1, "nearly out of credits: wait"




class SportsTest(unittest.TestCase):
    def test_names_and_prices(self):
        test_names_and_prices()

    def test_books_leading_is_found(self):
        test_books_leading_is_found()

    def test_kalshi_leading_is_found(self):
        test_kalshi_leading_is_found()

    def test_collector_spreads_the_credits_over_the_month(self):
        test_collector_spreads_the_credits_over_the_month()


if __name__ == "__main__":
    unittest.main()
