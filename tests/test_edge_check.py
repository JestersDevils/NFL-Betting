"""Edge check (edgecheck.py), Polymarket's missing vote in Combined signals, and exchange-side order expiry.

    .venv\\Scripts\\python -m unittest tests.test_edge_check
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
from nflbet.trading import edgecheck, engine, strategies  # noqa: E402
from nflbet.trading.client import KalshiClient  # noqa: E402

NOW = datetime.now(timezone.utc).replace(microsecond=0)


def contract(kind="spread", **kw):
    return {"ticker": f"T-{kind}", "kind": kind, "game_id": "g1", "team": "KC", "strike": 3.5, "volume": 5000,
            "yes_bid": 0.48, "yes_ask": 0.50, "yes_bid_size": 500, "yes_ask_size": 500, **kw}


def env(c, p, hours=1, table=None):
    return {"contracts": {c["ticker"]: c}, "model_p": {c["ticker"]: p}, "market": {}, "fee_take": 0.07, "fee_make": 0.0175,
            "games": {"g1": {"id": "g1", "home": "KC", "away": "BUF",
                             "kickoff": (NOW + timedelta(hours=hours)).isoformat()}},
            **({"_edge": table} if table else {})}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = mock.patch.object(Config, "DB_PATH", Path(self.tmp.name) / "nfl.db")
        self.patch.start()
        db.init_db()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()


class WeightTest(Base):
    def test_interpolates_and_clamps(self):
        t = {"game": [(6, 0.8), (0.5, 0.2)]}
        self.assertAlmostEqual(edgecheck.weight("game", 0.1, t), 0.2)
        self.assertAlmostEqual(edgecheck.weight("game", 200, t), 0.8)
        self.assertTrue(0.2 < edgecheck.weight("game", 2, t) < 0.8)
        self.assertEqual(edgecheck.weight("spread", 2, t), 0.0)       # not measured: nothing is counted

    def test_strike_numbering_by_season(self):
        self.assertEqual(edgecheck._strike("KXNFLTOTAL-25NOV02KCBUF-45", "total", 2025), 45.5)
        self.assertEqual(edgecheck._strike("KXNFLSPREAD-26SEP24ATLGB-GB4", "spread", 2026), 3.5)
        self.assertEqual(edgecheck._team("KXNFLSPREAD-26SEP24ATLGB-GB4"), "GB")

    def test_slope_recovers_the_real_share(self):
        rows = []
        for i in range(400):            # Kalshi 50c, books 60c; YES wins 55% -> half of the gap is real
            rows.append(("game", 2, 2025, f"g{i}", 0.49, 0.51, 1.0 if i % 20 < 11 else 0.0, 0.60))
        lam, se, n = edgecheck.slope(rows)
        self.assertAlmostEqual(lam, 0.5, places=6)
        self.assertEqual(n, 400)
        self.assertAlmostEqual(edgecheck.proven((lam, se, n)), lam - se)
        self.assertEqual(edgecheck.proven((-0.3, 0.1, 400)), 0.0)

    def test_same_game_contracts_do_not_add_certainty(self):
        one = [("game", 2, 2025, f"g{i}", 0.49, 0.51, 1.0 if i % 20 < 11 else 0.0, 0.60) for i in range(400)]
        self.assertAlmostEqual(edgecheck.slope(one)[1], edgecheck.slope(one * 5)[1], places=6)

    def test_weights_from_study_replace_the_shipped_ones(self):
        self.assertEqual(edgecheck.load()["spread"][-1], (0.5, 0.0))
        db.set_meta(edgecheck.META, {"kinds": {"spread": [{"h": 2, "weight": 0.4}]}})
        self.assertAlmostEqual(edgecheck.weight("spread", 2), 0.4)


class StrategyTest(Base):
    def cfg(self, sid, **kw):
        return {**strategies.settings()[sid], **kw}

    def test_unproven_spread_edge_is_gone(self):
        c = contract()
        off = {o["side"]: o for o in strategies.run_ev_model(self.cfg("ev_model", edge_check=0), env(c, 0.60))}
        on = {o["side"]: o for o in strategies.run_ev_model(self.cfg("ev_model"), env(c, 0.60))}
        self.assertGreater(off["YES"]["edge"], 0.03)
        self.assertLess(on["YES"]["edge"], 0)
        self.assertAlmostEqual(on["YES"]["p"], 0.49)              # Kalshi's mid
        self.assertAlmostEqual(on["YES"]["p"] + on["NO"]["p"], 1)
        self.assertIn("edge check", on["YES"]["why"])

    def test_partial_weight_keeps_that_share(self):
        o = strategies.run_ev_model(self.cfg("ev_model"), env(contract("game"), 0.59, table={"game": [(1, 0.5)]}))[0]
        self.assertAlmostEqual(o["p"], 0.49 + 0.5 * 0.10)

    def test_maker_applies_it_once(self):
        c = contract("game", yes_bid=0.40, yes_ask=0.50)
        cfg = self.cfg("maker", pre_kick_pause_min=0, min_edge=0.02)
        o = next(x for x in strategies.run_maker(cfg, env(c, 0.65, hours=5, table={"game": [(5, 0.5)]}))
                 if x["side"] == "YES")
        self.assertAlmostEqual(o["p"], 0.45 + 0.5 * 0.20)         # once: 55c, not 50c
        self.assertEqual(o["why"].count("edge check"), 1)

    def test_longshot_and_inplay_are_not_touched(self):
        for sid in ("longshot", "inplay"):
            self.assertNotIn("edge_check", strategies.settings()[sid])

    def test_polymarket_does_not_veto_combo(self):
        c = contract("game", book_p=0.62, poly_p=0.49, poly_at=NOW.isoformat())
        e = env(c, 0.62, table={"game": [(1, 1.0)]})
        e["market"] = {"g1": {"fetched_at": NOW.isoformat()}}
        out = strategies.run_combo(self.cfg("combo"), e)
        self.assertEqual([o["side"] for o in out], ["YES"])       # model and books agree; Polymarket = Kalshi's price
        self.assertIn("poly", out[0]["why"])                      # still pooled


class ExpiryTest(Base):
    def setUp(self):
        super().setUp()
        self.e = engine.Engine()

    def game(self, minutes):
        ko = (NOW + timedelta(minutes=minutes)).isoformat()
        db.execute("INSERT OR REPLACE INTO games(id, home, away, kickoff, status) VALUES('g1','KC','BUF',?,'pre')", (ko,))
        self.e.games = {"g1": {"id": "g1", "home": "KC", "away": "BUF", "kickoff": ko}}

    def test_never_later_than_kickoff_for_pregame(self):
        self.game(2)
        self.assertEqual(self.e._expires("lstm", "g1", 600), int((NOW + timedelta(minutes=2)).timestamp()))
        self.assertGreater(self.e._expires("inplay", "g1", 600), int((NOW + timedelta(minutes=2)).timestamp()))

    def test_after_the_app_would_have_cancelled(self):
        self.game(600)
        now = datetime.now(timezone.utc).timestamp()             # not NOW: the suite may reach this test minutes later
        left = self.e._expires("ev_model", "g1", 60) - now
        self.assertGreater(left, 60)
        self.assertLess(left, 60 + self.e.EXPIRY_GRACE_SEC + 5)

    def test_client_sends_it_only_on_resting_orders(self):
        cl = KalshiClient.__new__(KalshiClient)
        cl._req = mock.Mock(return_value={})
        cl.create_order("T", "bid", 1, 0.5, time_in_force="good_till_canceled", expires=123)
        self.assertEqual(cl._req.call_args.kwargs["body"]["expiration_time"], 123)
        cl.create_order("T", "bid", 1, 0.5, expires=123)
        self.assertNotIn("expiration_time", cl._req.call_args.kwargs["body"])

    def test_demo_orders_carry_an_expiry(self):
        self.game(600)
        self.e.save_settings(mode="demo")
        cl = mock.Mock()
        cl.create_order.return_value = ({"order_id": "o1", "fill_count": "0"}, "c1")
        self.e._client["demo"] = cl
        o = {"game_id": "g1", "ticker": "T", "kind": "game", "description": "KC", "side": "YES", "price": 0.5, "p": 0.6,
             "ev": 0.2, "edge": 0.1, "book_side": "bid", "api_price": 0.5, "kickoff": self.e.games["g1"]["kickoff"]}
        with mock.patch.object(self.e, "_book", return_value=(0.48, 0.50)):
            self.e.execute({**o, "strategy": "ev_model"}, 1, "auto")
        self.e.execute({**o, "strategy": "maker", "order": "make"}, 1, "auto")
        first, second = [c.kwargs["expires"] - NOW.timestamp() for c in cl.create_order.call_args_list]
        self.assertLess(first, 300)
        self.assertTrue(3600 < second < 3600 + 300)               # the maker's 60-minute time-to-live

    def test_pregame_order_is_cancelled_at_kickoff_not_taken(self):
        self.game(5)
        self.e.contracts = {"T": {"ticker": "T", "kind": "game", "team": "KC", "strike": None, "yes_bid": 0.48,
                                  "yes_ask": 0.50, "volume": 1000}}
        self.e.save_settings(auto=True)
        self.e.execute({"game_id": "g1", "ticker": "T", "kind": "game", "description": "KC", "side": "YES", "price": 0.5,
                        "p": 0.7, "ev": 0.4, "edge": 0.2, "strategy": "ev_model", "book_side": "bid", "api_price": 0.5},
                       5, "auto")
        self.assertEqual(len(self.e.resting()), 1)
        self.game(-1)
        self.e.games = {}                                         # dropped from the pre-game list
        self.e.run_maker_fallbacks(self.e.settings())
        self.assertEqual(self.e.resting(), [])
        self.assertEqual(db.query("SELECT * FROM paper_positions"), [])
        self.assertIn("game started", db.query_one("SELECT error FROM trade_orders")["error"])


if __name__ == "__main__":
    unittest.main()
