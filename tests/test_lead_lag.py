"""The Measured lead-lag strategy: the measurement from the scan history, the trading gate and the holding-time exits.

    .venv\\Scripts\\python -m unittest discover tests
"""
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from nflbet import db  # noqa: E402
from nflbet.config import Config  # noqa: E402
from nflbet.trading import engine, leadlag, strategies  # noqa: E402

NOW = datetime.now(timezone.utc).replace(second=0, microsecond=0)
KO = NOW + timedelta(hours=5)
CODE = KO.strftime("%y%b%d").upper() + "BUFKC"
KC, BUF = f"KXNFLGAME-{CODE}-KC", f"KXNFLGAME-{CODE}-BUF"


def iso(minutes_ago):
    return (NOW - timedelta(minutes=minutes_ago)).isoformat()


def contract(ticker, team, bid, ask, book_p=None):
    return {"ticker": ticker, "kind": "game", "team": team, "strike": None, "volume": 5000, "yes_bid": bid,
            "yes_ask": ask, "yes_bid_size": 500, "yes_ask_size": 500, "game_id": "g1", "pair": ("KC", "BUF"),
            "time": None, "book_p": book_p}


class LeadLagTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = mock.patch.object(Config, "DB_PATH", Path(self.tmp.name) / "nfl.db")
        self.patch.start()
        db.init_db()
        self.games = {"g1": {"id": "g1", "home": "KC", "away": "BUF", "kickoff": KO.isoformat()}}
        db.execute("INSERT INTO games(id, home, away, kickoff, status) VALUES('g1','KC','BUF',?,'pre')", (KO.isoformat(),))

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def cfg(self, **over):
        return {**strategies.settings()["lead_lag"], "enabled": True, **over}

    def ticks(self, kalshi_delay_min):
        """KC's books jump 6 points up or down every 3 hours; Kalshi's mid follows `kalshi_delay_min` later
        (negative: Kalshi moves first). One tick a minute for 36 hours, bid/ask 1 cent wide."""
        rows = []
        start = NOW - timedelta(hours=37)
        for i in range(36 * 60):
            t = start + timedelta(minutes=i)
            step = lambda m: 0.06 if (m // 180) % 2 else 0.0            # noqa: E731
            book = 0.50 + step(i)
            mid = 0.50 + step(i - kalshi_delay_min) if i - kalshi_delay_min >= 0 else 0.50
            rows.append((t.isoformat(), KC, round(mid - 0.005, 4), round(mid + 0.005, 4), book))
        with db.connect() as cx:
            cx.executemany("INSERT INTO kalshi_ticks(ts, ticker, bid, ask, book_p) VALUES(?,?,?,?,?)", rows)

    def test_measures_books_leading(self):
        self.ticks(10)
        v = leadlag.measure(self.cfg(), 0.07)["kinds"]["game"]
        self.assertEqual(v["leader"], leadlag.BOOKS_LEAD)
        self.assertEqual((v["kalshi_before"], v["kalshi_after"]), (0.0, 1.0))
        self.assertEqual(v["games"], 1)
        self.assertLess(v["test"]["5"]["avg_cents"], 0)             # Kalshi has not moved yet after 5 min
        self.assertGreater(v["test"]["15"]["avg_cents"], 0)          # it has after 15: the gap paid after fees
        self.assertGreaterEqual(v["test"]["15"]["trades"], 10)
        self.assertIn(v["best_hold_min"], (15, 30, 60, 120))

    def test_measures_kalshi_leading(self):
        self.ticks(-30)
        v = leadlag.measure(self.cfg(), 0.07)["kinds"]["game"]
        self.assertEqual(v["leader"], leadlag.KALSHI_LEADS)
        self.assertIsNone(v["best_hold_min"])

    def store(self, leader=leadlag.BOOKS_LEAD, best=15):
        c = self.cfg()
        db.set_meta(leadlag.META, {"computed_at": NOW.isoformat(), "rate": 0.07,
                                   "settings": {k: c[k] for k in ("min_move", "min_edge", "max_age_min", "min_trades")},
                                   "kinds": {"game": {"leader": leader, "updates": 20, "games": 4, "kalshi_before": 0.1,
                                                      "kalshi_after": 0.8, "best_hold_min": best,
                                                      "test": {"15": {"trades": 12, "avg_cents": 1.2, "win_share": 0.6}}}}})

    def env(self, contracts, updated_min_ago=5):
        hist = {c["ticker"]: [(NOW - timedelta(minutes=90), 0.5, 0.5),
                              (NOW - timedelta(minutes=updated_min_ago), c["book_p"], 0.5),
                              (NOW, c["book_p"], 0.5)] for c in contracts}
        return {"contracts": {c["ticker"]: c for c in contracts}, "games": self.games, "model_p": {}, "market": {},
                "fee_take": 0.07, "fee_make": 0.0175, "news": {}, "hist": hist}

    def test_buys_the_cheap_side_only_while_books_lead(self):
        self.store()
        kc = contract(KC, "KC", 0.53, 0.54, book_p=0.60)          # books 60c, Kalshi asks 54c -> buy YES
        buf = contract(BUF, "BUF", 0.45, 0.46, book_p=0.40)       # books 40c, Kalshi bid 45c -> buy NO
        self.assertEqual(leadlag.book_age_min(kc, self.env([kc]), NOW), 5)
        out = strategies.run_lead_lag(self.cfg(), self.env([kc, buf]))
        sides = {(o["ticker"], o["side"]) for o in out if o["edge"] >= o["min_edge"]}
        self.assertEqual(sides, {(KC, "YES"), (BUF, "NO")})
        self.assertTrue(all(o["hold_min"] == 15 and not o["needs_model"] for o in out))
        self.assertEqual(strategies.run_lead_lag(self.cfg(), self.env([kc, buf], updated_min_ago=60)), [])  # stale
        self.store(leader=leadlag.KALSHI_LEADS)
        self.assertEqual(strategies.run_lead_lag(self.cfg(), self.env([kc, buf])), [])
        self.assertTrue(strategies.run_lead_lag(self.cfg(require_lead=0), self.env([kc, buf])))
        self.store(best=None)                                        # books lead, but the gap never paid
        self.assertEqual(strategies.run_lead_lag(self.cfg(), self.env([kc, buf])), [])

    def test_hold_exits_in_paper(self):
        self.store(best=30)
        eng = engine.Engine()
        eng.games = self.games
        eng.contracts = {c["ticker"]: c for c in (contract("T-OLD", "KC", 0.55, 0.56, 0.60),
                                                  contract("T-NEW", "KC", 0.55, 0.56, 0.60),
                                                  contract("T-CAUGHT", "KC", 0.60, 0.62, 0.60))}
        with db.connect() as cx:
            for t, mins in (("T-OLD", 40), ("T-NEW", 5), ("T-CAUGHT", 5)):
                cx.execute("INSERT INTO paper_positions(ticker, side, game_id, kind, team, strike, description, count, "
                           "cost, fees, opened_at, strategy) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                           (t, "YES", "g1", "game", "KC", None, t, 10, 5.4, 0.2, iso(mins), "lead_lag"))
        s = eng.settings()
        self.assertEqual(s["mode"], "paper")
        done = eng.run_hold_exits(s, eng.portfolio())
        self.assertEqual({r["ticker"] for r in done}, {"T-OLD", "T-CAUGHT"})   # 40 > 30 min; mid 61c >= books 60c
        whys = [r["why"] for r in db.query("SELECT why FROM trade_orders WHERE description LIKE 'CLOSE %' ORDER BY id")]
        self.assertTrue(any("hold of 30 min" in w for w in whys))
        self.assertTrue(any("caught up" in w for w in whys))
        self.assertEqual({p["ticker"] for p in eng.portfolio()["positions"]}, {"T-NEW"})

    def test_status_line(self):
        self.store()
        line = leadlag.status(self.cfg())
        self.assertIn("Game winners: Sportsbooks lead", line)
        self.assertIn("best hold 15 min", line)
        self.assertIn("→ trades", line)


if __name__ == "__main__":
    unittest.main()
