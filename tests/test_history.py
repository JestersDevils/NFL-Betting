"""Price history archive (nflbet/history.py): Parquet export with DuckDB, compaction, restore, tick pruning.

    .venv\\Scripts\\python -m unittest tests.test_history
"""
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from nflbet import db, history  # noqa: E402
from nflbet.config import Config  # noqa: E402
from nflbet.trading import engine, exitlab  # noqa: E402


NOW = datetime.now(timezone.utc).replace(microsecond=0)


def iso(minutes_ago):
    return (NOW - timedelta(minutes=minutes_ago)).isoformat()


class HistoryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = mock.patch.object(Config, "DB_PATH", Path(self.tmp.name) / "nfl.db")
        self.patch.start()
        db.init_db()
        exitlab.ensure_schema()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def ticks(self, *minutes_ago):
        with db.connect() as cx:
            cx.executemany("INSERT INTO kalshi_ticks(ts, ticker, bid, ask, book_p, poly_p) VALUES(?,?,?,?,?,?)",
                           [(iso(m), "T", 0.4, 0.42, None, 0.41) for m in minutes_ago])

    def test_archive_lives_next_to_the_database(self):
        self.assertEqual(history.root(), Path(self.tmp.name) / "history")

    def test_append_only_tables_export_new_rows_once(self):
        self.ticks(30, 20)
        self.assertEqual(history.export_table("kalshi_ticks"), 2)
        self.assertEqual(history.export_table("kalshi_ticks"), 0)
        self.ticks(10)
        self.assertEqual(history.export_table("kalshi_ticks"), 1)
        con = history.connect()
        rows = con.execute("SELECT ts, ticker, bid, ask, book_p, poly_p FROM kalshi_ticks ORDER BY ts").fetchall()
        con.close()
        self.assertEqual([r[0] for r in rows], [iso(30), iso(20), iso(10)])
        self.assertEqual(rows[0][1:], ("T", 0.4, 0.42, None, 0.41))           # NULLs and types survive
        self.assertEqual(history.mark("kalshi_ticks"), iso(10))
        files = list((history.root() / "kalshi_ticks").glob("month=*/*.parquet"))
        self.assertEqual(len(files), 2)
        self.assertTrue(all(f.parent.name == "month=" + iso(10)[:7] for f in files))

    def test_keyed_tables_export_changes_and_restore(self):
        db.execute("INSERT INTO inplay_contracts VALUES('A','g1',2025,1,'game','KC',NULL,NULL,'2025-10-01T17:00:00+00:00')")
        db.execute("INSERT INTO inplay_ticks VALUES('A', 1759338000, 0.5, 0.51)")
        db.execute("INSERT INTO inplay_ticks VALUES('A', 1759338060, NULL, NULL)")
        self.assertEqual(history.export_table("inplay_contracts"), 1)
        self.assertEqual(history.export_table("inplay_ticks"), 2)
        self.assertEqual(history.export_table("inplay_ticks"), 0)
        db.execute("UPDATE inplay_contracts SET result=1 WHERE ticker='A'")        # settled later: a new version
        self.assertEqual(history.export_table("inplay_contracts"), 1)
        # a new install: the database is empty, the archive is not
        db.execute("DELETE FROM inplay_ticks")
        db.execute("DELETE FROM inplay_contracts")
        out = history.restore(("inplay_contracts", "inplay_ticks"))
        self.assertEqual(out, {"inplay_contracts": 1, "inplay_ticks": 2})
        self.assertEqual(db.query_one("SELECT count(*) n FROM inplay_ticks")["n"], 2)
        self.assertEqual(history.restore(("inplay_contracts", "inplay_ticks")), {})   # nothing missing: no work

    def test_id_tables_and_compaction(self):
        for i in range(3):
            db.execute("INSERT INTO consensus(game_id, fetched_at, source, home_spread, total, home_prob, home_ml, "
                       "away_ml, books) VALUES('g', ?, 'odds_api', -3.5, 44.5, 0.6, -150, 130, 8)", (iso(10 - i),))
            history.export_table("consensus")
        month = next((history.root() / "consensus").glob("month=*"))
        self.assertEqual(len(list(month.glob("*.parquet"))), 3)
        self.assertEqual(history.compact(), {"consensus": 3})
        self.assertEqual(len(list(month.glob("*.parquet"))), 1)
        con = history.connect()
        self.assertEqual(con.execute("SELECT count(*), count(DISTINCT id) FROM consensus").fetchone(), (3, 3))
        con.close()
        db.execute("DELETE FROM consensus WHERE id=2")
        self.assertEqual(history.restore(("consensus",)), {"consensus": 1})
        self.assertEqual(db.query_one("SELECT home_ml FROM consensus WHERE id=2")["home_ml"], -150)

    def test_export_all_and_summary(self):
        self.ticks(5)
        out = history.export_all()
        self.assertEqual(out["kalshi_ticks"], 1)
        s = {r["table"]: r for r in history.summary()}
        self.assertEqual(s["kalshi_ticks"]["rows"], 1)
        self.assertEqual(s["odds_snapshots"]["rows"], 0)

    def test_scans_leave_the_database_only_once_archived(self):
        days = 24 * 60
        self.ticks(6 * days, 5 * days, 3 * days)
        engine.Engine._record_ticks({})                     # prunes: nothing archived yet, so 14 days are kept
        self.assertEqual(db.query_one("SELECT count(*) n FROM kalshi_ticks")["n"], 3)
        history.export_table("kalshi_ticks")
        engine.Engine._record_ticks({})                     # archived: older than 4 days may go
        self.assertEqual(db.query_one("SELECT count(*) n FROM kalshi_ticks")["n"], 1)
        self.ticks(20 * days)
        engine.Engine._record_ticks({})                     # older than 14 days goes regardless
        self.assertEqual(db.query_one("SELECT count(*) n FROM kalshi_ticks")["n"], 1)


if __name__ == "__main__":
    unittest.main()
