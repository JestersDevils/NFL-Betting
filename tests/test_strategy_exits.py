"""Per-strategy take profit / stop loss: Expected Value closes at +20% return, every other strategy at +25%, no stop
loss by default (a strategy can set one); a rule set on the position wins, and 0 falls back to the global rule (or none when held to settlement).

    .venv\\Scripts\\python -m unittest discover tests
"""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from nflbet import db  # noqa: E402
from nflbet.config import Config  # noqa: E402
from nflbet.trading import engine, strategies  # noqa: E402

T = "KXNFLGAME-TEST-KC"


def pos(strategy, mark, cost=50.0, count=100):
    """A held position bought for `cost` (fees 0) now bid at `mark`."""
    return {"ticker": T, "side": "YES", "strategy": strategy, "count": count, "cost": cost, "fees": 0.0,
            "held_fees": 0.0, "mark": mark}


class StrategyExitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = mock.patch.object(Config, "DB_PATH", Path(self.tmp.name) / "nfl.db")
        self.patch.start()
        db.init_db()
        self.e = engine.Engine()
        self.e.save_settings(tp_type="pct", tp_value=75.0, sl_type="off")
        self.s = self.e.settings()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_defaults(self):
        st = strategies.settings()
        self.assertEqual((st["ev_model"]["tp_pct"], st["ev_model"]["sl_pct"]), (20.0, 0.0))
        for sid in strategies.STRATEGIES:
            if sid != "ev_model":
                self.assertEqual((st[sid]["tp_pct"], st[sid]["sl_pct"]), (25.0, 0.0), sid)

    def test_no_stop_by_default(self):
        r = self.e.exit_rule(self.s, pos("ev_model", 0.5))
        self.assertEqual(r["sl"], ("off", self.s["sl_value"], "global"))   # falls back to the global stop: off here
        r = self.e.exit_rule(self.s, pos("lstm", 0.5))
        self.assertEqual(r["sl"][2], "settle")                             # held to settlement
        self.assertFalse(self.e.exit_status(self.s, pos("combo", 0.10), self.e.exit_rule(self.s, pos("combo", 0.10)))["sl_hit"])

    def test_rule_sources(self):
        for sid in strategies.STRATEGIES:
            strategies.set_params(sid, sl_pct=10)
        r = self.e.exit_rule(self.s, pos("ev_model", 0.5))
        self.assertEqual((r["tp"], r["sl"]), (("pct", 20.0, "strategy"), ("pct", 10.0, "strategy")))
        r = self.e.exit_rule(self.s, pos("lstm", 0.5))          # held to settlement, still gets the strategy rule
        self.assertEqual((r["tp"], r["sl"]), (("pct", 25.0, "strategy"), ("pct", 10.0, "strategy")))
        r = self.e.exit_rule(self.s, pos(None, 0.5))            # manual: global rule
        self.assertEqual((r["tp"], r["sl"]), (("pct", 75.0, "global"), ("off", self.s["sl_value"], "global")))

    def test_zero_falls_back(self):
        strategies.save("lstm", {"tp_pct": "0", "sl_pct": "0", "enabled": "1"})
        strategies.save("maker", {"tp_pct": "0", "sl_pct": "0"})
        r = self.e.exit_rule(self.s, pos("lstm", 0.5))
        self.assertEqual((r["tp"][2], r["sl"][2]), ("settle", "settle"))
        r = self.e.exit_rule(self.s, pos("maker", 0.5))
        self.assertEqual(r["tp"], ("pct", 75.0, "global"))

    def test_position_rule_wins(self):
        strategies.set_params("ev_model", sl_pct=10)
        db.execute("INSERT INTO exit_rules(mode, ticker, side, tp_type, tp_value, sl_type, sl_value) "
                   "VALUES(?,?,?,?,?,?,?)", (self.s["mode"], T, "YES", "pct", 40.0, "global", None))
        r = self.e.exit_rule(self.s, pos("ev_model", 0.5))
        self.assertEqual(r["tp"], ("pct", 40.0, "position"))
        self.assertEqual(r["sl"], ("pct", 10.0, "strategy"))

    def test_triggers(self):
        # bought 100 at 50c ($50): the bid must cover the exit fee too
        hit = lambda sid, m: self.e.exit_status(self.s, pos(sid, m), self.e.exit_rule(self.s, pos(sid, m)))  # noqa: E731
        st = hit("ev_model", 0.61)                               # 61c less the exit fee is under +20%
        self.assertLess(st["pct"], 20)
        self.assertFalse(st["tp_hit"])
        st = hit("ev_model", 0.64)
        self.assertTrue(st["tp_hit"])                            # +20% EV, not +25%
        self.assertFalse(hit("maker", 0.64)["tp_hit"])           # others need +25%
        self.assertTrue(hit("maker", 0.66)["tp_hit"])
        strategies.set_params("combo", sl_pct=10)
        self.assertTrue(hit("combo", 0.44)["sl_hit"])            # -10%: 44c - fee < 45c
        self.assertFalse(hit("combo", 0.47)["sl_hit"])

    def test_run_exits_closes(self):
        p = pos("ev_model", 0.70)
        with mock.patch.object(self.e, "close_position", return_value={"status": "filled"}) as close:
            for _ in range(self.s.get("exit_confirm", 2)):
                self.e.run_exits(self.s, {"positions": [p]})
        close.assert_called_once_with(p, "take-profit")


if __name__ == "__main__":
    unittest.main()
