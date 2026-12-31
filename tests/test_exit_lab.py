"""Exit lab: take-profit / stop-loss replay on stored one-minute Kalshi prices, Monte Carlo bootstrap, apply.

    .venv\\Scripts\\python -m unittest tests.test_exit_lab
"""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from nflbet import db  # noqa: E402
from nflbet.config import Config  # noqa: E402
from nflbet.trading import exitlab, strategies  # noqa: E402

KO = 1_760_000_000


def add_contract(ticker, game, season, result, bids, spread=0.01, kind="game"):
    """One contract with a bid path starting 15 min before kickoff, one quote a minute."""
    db.execute("INSERT INTO inplay_contracts(ticker, game_id, season, week, kind, team, strike, result, kickoff) "
               "VALUES(?,?,?,1,?, 'KC', NULL, ?, ?)",
               (ticker, game, season, kind, result, "2025-10-09T08:53:20+00:00"))
    for i, b in enumerate(bids):
        db.execute("INSERT INTO inplay_ticks(ticker, ts, bid, ask) VALUES(?,?,?,?)",
                   (ticker, KO - 15 * 60 + 60 * i, b, round(b + spread, 2)))


class ExitLabTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = mock.patch.object(Config, "DB_PATH", Path(self.tmp.name) / "nfl.db")
        self.patch.start()
        db.init_db()
        exitlab.ensure_schema()
        self.cfg = {**exitlab.DEFAULTS, "side": "YES", "boot": 200, "count": 100, "confirm": 2, "delay": 0}

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def run_one(self, bids, result, **over):
        add_contract("T1", "g1", 2025, result, bids)
        paths = exitlab.load_paths()
        trades = exitlab.entries(paths, {**self.cfg, **over}, np.random.default_rng(0))
        self.assertEqual(len(trades), 1)
        pairs, ret, how, held, cost = exitlab.replay(trades, {**self.cfg, **over}, 0.07, 0.0175)
        return {p: (ret[j, 0], how[j, 0]) for j, p in enumerate(pairs)}, cost[0]

    def test_take_profit_needs_the_confirm_count(self):
        # buy at the 50c ask; the bid spikes to 70c for one minute, then sits at 65c, then the contract loses
        out, cost = self.run_one([0.49, 0.70, 0.60, 0.65, 0.65, 0.65, 0.65, 0.30], 0)
        self.assertAlmostEqual(cost, 100 * 0.50 + 1.75)
        r, how = out[(20, 0)]
        self.assertEqual(how, 1)                                    # +20% after two minutes at 65c
        self.assertAlmostEqual(r, (100 * 0.65 - 1.6) / 51.75 - 1)    # 65c less the taker exit fee (1.60)
        r, how = out[(0, 0)]
        self.assertEqual((how, r), (0, -1.0))                       # held: the contract settled at 0
        self.assertEqual(out[(40, 0)][1], 0)                        # the one-minute spike never confirmed

    def test_stop_loss_wins_and_fires_on_the_spread(self):
        # bought at the ask, sold at the bid: an unchanged 1c-wide book is already about -7% after fees
        out, _ = self.run_one([0.49, 0.49, 0.49, 0.49, 0.49, 0.80], 1)
        self.assertEqual(out[(25, 5)][1], 2)                        # -5% stop fires at once
        self.assertEqual(out[(25, 10)][1], 0)                       # -10% does not; held, then settles at 1
        self.assertAlmostEqual(out[(25, 10)][0], 100 / 51.75 - 1)

    def test_maker_entry_and_price_band(self):
        out, cost = self.run_one([0.49, 0.49, 0.49], 1, taker=0)
        self.assertAlmostEqual(cost, 100 * 0.49 + 0.44)             # bought at the bid, maker fee 0.0175
        add_contract("T2", "g2", 2025, 1, [0.05, 0.05, 0.05])
        trades = exitlab.entries(exitlab.load_paths(), {**self.cfg, "min_price": 0.10}, np.random.default_rng(0))
        self.assertEqual([t["ticker"] for t in trades], ["T1"])     # 6c ask is below the band

    def test_run_scores_seasons_and_picks_on_2025(self):
        for g in range(6):
            add_contract(f"A{g}", f"a{g}", 2025, g % 2, [0.49, 0.55, 0.62, 0.62, 0.62, 0.40 + g % 2 * 0.5])
            add_contract(f"B{g}", f"b{g}", 2026, g % 2, [0.49, 0.45, 0.40, 0.40, 0.40, 0.40 + g % 2 * 0.5])
        res = exitlab.run({**self.cfg, "side": "both"}, 0.07, 0.0175)
        self.assertEqual(set(res["scopes"]), {"all", "2025", "2026"})
        self.assertEqual(res["scopes"]["2025"]["trades"], 12)
        b = res["best"]
        fit = {(r["tp"], r["sl"]): r for r in res["scopes"]["2025"]["pairs"]}
        self.assertEqual(fit[(b["tp"], b["sl"])]["p10"], max(r["p10"] for r in fit.values()))
        self.assertIsNotNone(b["test"])
        hold = fit[(0, 0)]
        self.assertTrue(hold["p10"] <= hold["roi"] <= hold["p90"])
        self.assertIsNone(hold["beat"])
        self.assertIsNotNone(db.get_meta(exitlab.META))

    def test_parse_clamps(self):
        d = exitlab.parse({"entry": "nope", "confirm": "99", "min_price": "0.6", "max_price": "0.2", "taker": "0"})
        self.assertEqual((d["entry"], d["confirm"], d["taker"]), ("pregame", 10, 0))
        self.assertEqual(d["max_price"], 0.6)

    def test_set_params_keeps_the_rest(self):
        strategies.set_enabled("maker", True)
        cur = strategies.set_params("maker", tp_pct="30", sl_pct="500")
        self.assertEqual((cur["tp_pct"], cur["sl_pct"], cur["enabled"]), (30.0, 100.0, True))
        with self.assertRaises(ValueError):
            strategies.set_params("maker", nope=1)

    def test_page(self):
        from nflbet import create_app
        add_contract("T1", "g1", 2025, 1, [0.49, 0.55, 0.62, 0.62])
        exitlab.run(self.cfg, 0.07, 0.0175)
        c = create_app(trading=True).test_client()
        r = c.get("/trading/exits?metric=p10")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_data(as_text=True).count('title="take profit'), len(exitlab.TP_GRID) * len(exitlab.SL_GRID))


if __name__ == "__main__":
    unittest.main()
