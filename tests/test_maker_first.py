"""Opening orders rest as the maker first (at least 60 s), then take at the market only if still profitable after
the taker fee; closing orders go at the market.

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
from nflbet.trading import engine, markets, strategies  # noqa: E402

KO = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=5)
T = "KXNFLGAME-TEST-KC"


def opp(p=0.60, side="YES"):
    price = 0.50 if side == "YES" else 0.52
    return {"game_id": "g1", "ticker": T, "kind": "game", "description": "KC to win", "side": side, "price": price,
            "p": p, "ev": p / price - 1, "edge": p - price, "strategy": "ev_model", "why": "test", "mid": 0.49,
            "book_side": "bid" if side == "YES" else "ask", "api_price": price if side == "YES" else 0.48,
            "signals": None, "kickoff": KO.isoformat()}


class MakerFirstTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = mock.patch.object(Config, "DB_PATH", Path(self.tmp.name) / "nfl.db")
        self.patch.start()
        db.init_db()
        db.execute("INSERT INTO games(id, home, away, kickoff, status) VALUES('g1','KC','BUF',?,'pre')",
                   (KO.isoformat(),))
        self.e = engine.Engine()
        self.e.games = {"g1": {"id": "g1", "home": "KC", "away": "BUF", "kickoff": KO.isoformat()}}
        self.e.contracts = {T: {"ticker": T, "kind": "game", "team": "KC", "strike": None, "yes_bid": 0.48,
                                "yes_ask": 0.50, "volume": 1000}}
        self.e.save_settings(auto=True)
        strategies.set_enabled("ev_model", True)

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def make_due(self):
        past = (datetime.now(timezone.utc) - timedelta(seconds=1)).replace(microsecond=0).isoformat()
        db.execute("UPDATE paper_orders SET taker_after=?", (past,))
        db.execute("UPDATE trade_orders SET taker_after=? WHERE taker_after IS NOT NULL", (past,))

    def test_wait_is_at_least_60s(self):
        self.e.save_settings(maker_first_sec=0)
        self.assertEqual(self.e.settings()["maker_first_sec"], 60)
        self.e.update_limits({"maker_first_sec": "5000"})
        self.assertEqual(self.e.settings()["maker_first_sec"], 600)

    def test_paper_opening_rests_inside_spread(self):
        rec = self.e.execute(opp(), 10, "auto")
        self.assertEqual(rec["status"], "resting")
        self.assertEqual(rec["order_type"], "make")
        self.assertAlmostEqual(rec["price"], 0.49)            # one cent inside: bid 48 -> 49, ask 50
        self.assertEqual(db.query("SELECT * FROM paper_positions"), [])
        due = datetime.fromisoformat(rec["taker_after"]) - datetime.fromisoformat(rec["ts"])
        self.assertGreaterEqual(due.total_seconds(), 60)
        # not due yet: nothing happens
        self.e.run_maker_fallbacks(self.e.settings())
        self.assertEqual(len(self.e.resting()), 1)

    def test_paper_maker_fill_pays_maker_fee(self):
        self.e.execute(opp(), 10, "auto")
        self.e.contracts[T].update(yes_bid=0.47, yes_ask=0.49)    # the ask came down to our bid
        self.e.fill_paper_orders()
        pos = db.query("SELECT * FROM paper_positions")
        self.assertEqual(len(pos), 1)
        self.assertAlmostEqual(pos[0]["cost"], 4.90)
        self.assertAlmostEqual(pos[0]["fees"], markets.fee(10, 0.49, self.e.fee_rates()[1]))

    def test_unfilled_then_taken_when_still_profitable(self):
        self.e.execute(opp(p=0.60), 10, "auto")
        self.make_due()
        self.e.run_maker_fallbacks(self.e.settings())
        self.assertEqual(self.e.resting(), [])
        pos = db.query("SELECT * FROM paper_positions")
        self.assertEqual(len(pos), 1)
        self.assertAlmostEqual(pos[0]["cost"], 5.00)              # 10 at the 50c ask
        self.assertAlmostEqual(pos[0]["fees"], markets.fee(10, 0.50, self.e.fee_rates()[0]))
        rows = db.query("SELECT * FROM trade_orders ORDER BY id")
        self.assertEqual([r["status"] for r in rows], ["cancelled", "filled"])
        self.assertEqual(rows[1]["order_type"], "take")
        self.assertEqual(rows[1]["strategy"], "ev_model")

    def test_unfilled_not_taken_when_fee_kills_the_edge(self):
        self.e.execute(opp(p=0.51), 10, "auto")       # 51% at 50c + 1.75c fee: negative after the taker fee
        self.make_due()
        self.e.run_maker_fallbacks(self.e.settings())
        self.assertEqual(db.query("SELECT * FROM paper_positions"), [])
        rows = db.query("SELECT * FROM trade_orders")
        self.assertEqual(len(rows), 1)
        self.assertIn("no taker step", rows[0]["error"])

    def test_no_taker_with_auto_off(self):
        self.e.execute(opp(p=0.70), 10, "auto")
        self.e.save_settings(auto=False)
        self.make_due()
        self.e.run_maker_fallbacks(self.e.settings())
        self.assertEqual(db.query("SELECT * FROM paper_positions"), [])

    def test_demo_post_only_then_partial_taker(self):
        self.e.save_settings(mode="demo")
        cl = mock.Mock()
        cl.markets.return_value = {T: {"yes_bid_dollars": "0.48", "yes_ask_dollars": "0.50"}}
        cl.create_order.side_effect = [({"order_id": "m1", "fill_count": 0, "status": "resting"}, "c1"),
                                       ({"order_id": "t1", "fill_count": 6, "average_fill_price": "0.50",
                                         "average_fee_paid": "0.0175"}, "c2")]
        cl.get_order.return_value = {"status": "canceled", "fill_count": 4}
        with mock.patch.object(self.e, "client", return_value=cl):
            rec = self.e.execute(opp(p=0.60), 10, "auto")
            self.assertEqual(rec["status"], "resting")
            args, kw = cl.create_order.call_args
            self.assertEqual(args[:4], (T, "bid", 10, 0.49))
            self.assertTrue(kw["post_only"])
            self.assertEqual(kw["time_in_force"], "good_till_canceled")
            self.make_due()
            self.e.run_maker_fallbacks(self.e.settings())
        cl.cancel_order.assert_called_once_with("m1", T)
        args, kw = cl.create_order.call_args
        self.assertEqual(args[:4], (T, "bid", 6, 0.50))             # the 6 not filled as the maker, at the ask
        self.assertEqual(kw["time_in_force"], "immediate_or_cancel")
        rows = db.query("SELECT * FROM trade_orders ORDER BY id")
        self.assertEqual((rows[0]["status"], rows[0]["maker_fill"]), ("partial", 4))
        self.assertEqual((rows[1]["status"], rows[1]["fill_count"]), ("filled", 6))

    def scanned(self, p, side="YES", min_ev=0.03, min_edge=0.03):
        o = {**opp(p=p, side=side), "min_ev": min_ev, "min_edge": min_edge}
        self.e.opps = [o]

    def test_signal_unchanged_keeps_order(self):
        self.e.execute(opp(p=0.60), 10, "auto")
        self.scanned(0.58)                     # still clears 3% EV / 3c edge at the 49c resting price
        self.e.run_maker_fallbacks(self.e.settings())
        self.assertEqual(len(self.e.resting()), 1)

    def test_signal_change_cancels_before_fill(self):
        self.e.execute(opp(p=0.60), 10, "auto")
        self.scanned(0.50)                     # the model moved: no longer worth 49c
        self.e.run_maker_fallbacks(self.e.settings())
        self.assertEqual(self.e.resting(), [])
        rows = db.query("SELECT * FROM trade_orders")
        self.assertEqual(len(rows), 1)         # cancelled, and no taker order follows
        self.assertEqual(rows[0]["status"], "cancelled")
        self.assertIn("cancelled before a fill", rows[0]["error"])

    def test_signal_flip_to_other_side_cancels(self):
        self.e.execute(opp(p=0.60), 10, "auto")
        self.scanned(0.60, side="NO")          # strategy now lists only the NO side
        self.e.run_maker_fallbacks(self.e.settings())
        self.assertEqual(self.e.resting(), [])
        self.assertIn("other side", db.query("SELECT error FROM trade_orders")[0]["error"])

    def test_no_cancel_when_strategy_errored(self):
        self.e.execute(opp(p=0.60), 10, "auto")
        self.scanned(0.40)
        self.e.strategy_errors = {"ev_model": "boom"}
        self.e.run_maker_fallbacks(self.e.settings())
        self.assertEqual(len(self.e.resting()), 1)

    def test_inplay_model_flip_cancels(self):
        o = {**opp(p=0.60), "strategy": "inplay"}
        self.e.execute(o, 10, "auto")
        db.set_meta("inplay_live", {"games": [{"contracts": [
            {"ticker": T, "models": {"inplay": {"p": 0.30, "action": "open", "side": "NO"}}}]}]})
        self.e.run_maker_fallbacks(self.e.settings())
        self.assertEqual(self.e.resting(), [])

    def test_order_log_final_pnl(self):
        self.e.execute(opp(p=0.60), 6, "auto", maker_first=False)        # 6 at 50c
        self.e.execute(opp(p=0.60), 4, "manual", maker_first=False)      # 4 more, same position
        port = self.e.portfolio()
        rows = self.e.orders_with_pnl("paper", self.e.closed_trades(), port)
        self.assertEqual({r["pnl_role"] for r in rows}, {"open"})
        self.e.contracts[T].update(yes_bid=0.60, yes_ask=0.62)
        self.e.close_position(port["positions"][0], "take-profit")
        closed = self.e.closed_trades()
        self.assertEqual(len(closed), 1)
        rows = {r["source"]: r for r in self.e.orders_with_pnl("paper", closed, self.e.portfolio())}
        total = closed[0]["pnl"]
        self.assertAlmostEqual(rows["take-profit"]["pnl"], total)
        self.assertEqual(rows["take-profit"]["pnl_role"], "close")
        self.assertAlmostEqual(rows["auto"]["pnl"], total * 0.6)
        self.assertAlmostEqual(rows["manual"]["pnl"], total * 0.4)

    def test_export_page_and_csvs(self):
        import csv
        import io

        from nflbet import create_app
        from nflbet.trading import web
        self.e.execute(opp(p=0.60), 10, "auto", maker_first=False)
        self.e.contracts[T].update(yes_bid=0.60, yes_ask=0.62)
        self.e.close_position(self.e.portfolio()["positions"][0], "take-profit")
        self.e.execute({**opp(p=0.60), "description": "=HYPERLINK(\"x\")"}, 3, "manual", maker_first=False)
        app = create_app(trading=True)
        with mock.patch.object(web, "ENGINE", self.e), app.test_client() as c:
            page = c.get("/trading/export?mode=paper")
            self.assertEqual(page.status_code, 200)
            self.assertIn(b"Download orders CSV", page.data)
            files = {}
            for kind in ("orders", "trades", "open"):
                r = c.get(f"/trading/export/{kind}.csv?mode=paper")
                self.assertEqual(r.status_code, 200)
                self.assertIn("attachment", r.headers["Content-Disposition"])
                files[kind] = list(csv.DictReader(io.StringIO(r.data.decode("utf-8-sig"))))
            self.assertEqual(c.get("/trading/export/nope.csv").status_code, 404)
        self.assertEqual(len(files["orders"]), 3)
        self.assertEqual(len(files["trades"]), 1)
        self.assertEqual(len(files["open"]), 1)
        trade_pnl = float(files["trades"][0]["pnl"])
        close = next(r for r in files["orders"] if r["source"] == "take-profit")
        self.assertAlmostEqual(float(close["pnl"]), trade_pnl, places=4)
        self.assertEqual(files["trades"][0]["result"], "take-profit")
        self.assertTrue(next(r for r in files["orders"] if r["source"] == "manual")["contract"].startswith("'="))

    def test_demo_close_goes_at_the_market(self):
        self.e.save_settings(mode="demo")
        cl = mock.Mock()
        cl.create_order.return_value = ({"order_id": "x", "fill_count": 5, "average_fill_price": "0.46"}, "c")
        with mock.patch.object(self.e, "client", return_value=cl):
            rec = self.e.close_position({"ticker": T, "side": "YES", "count": 5, "game_id": "g1",
                                         "book": {"yes_bid": 0.48, "yes_ask": 0.50}})
        args, kw = cl.create_order.call_args
        self.assertEqual(args[:4], (T, "ask", 5, 0.01))           # sell YES, sweeping the bids
        self.assertTrue(kw["reduce_only"])
        self.assertEqual(rec["status"], "filled")
        self.assertAlmostEqual(rec["avg_price"], 0.46)


if __name__ == "__main__":
    unittest.main()
