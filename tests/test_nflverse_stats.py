"""nflverse data through nflreadpy: copying into SQLite, the team-efficiency ratings and fit, and the matchup stats.
Offline: nflreadpy's loaders are replaced by small polars tables.

    .venv\\Scripts\\python -m unittest discover tests
"""
import random
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import polars as pl

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from nflbet import db  # noqa: E402
from nflbet.config import Config  # noqa: E402
from nflbet.model import efficiency  # noqa: E402
from nflbet.services import stats  # noqa: E402
from nflbet.sources import nflread  # noqa: E402

TEAMS = ["KC", "BUF", "CIN", "BAL"]
STRENGTH = {"KC": 0.15, "BUF": 0.08, "CIN": -0.02, "BAL": -0.12}    # true EPA/play edge per team


def schedule(seasons=range(2004, 2024), seed=3):
    """Every pair plays twice a season; the better team gains more EPA and wins by more."""
    rnd = random.Random(seed)
    team_rows, games = [], []
    for s in seasons:
        week = 0
        for _ in range(2):
            for i, h in enumerate(TEAMS):
                for a in TEAMS[i + 1:]:
                    week += 1
                    gid = f"{s}_{week:02d}_{a}_{h}"
                    eh = STRENGTH[h] - STRENGTH[a] + rnd.gauss(0, 0.08)
                    margin = 2.5 + 40 * (STRENGTH[h] - STRENGTH[a]) + rnd.gauss(0, 10)
                    for team, opp, epa in ((h, a, eh), (a, h, -eh)):
                        team_rows.append({"season": s, "week": week, "season_type": "REG", "team": team,
                                          "opponent_team": opp, "game_id": gid, "attempts": 35, "sacks_suffered": 2,
                                          "carries": 25, "passing_yards": 250.0, "rushing_yards": 110.0,
                                          "passing_epa": epa * 37, "rushing_epa": epa * 25, "passing_tds": 2,
                                          "rushing_tds": 1, "passing_interceptions": 1, "sack_fumbles_lost": 0,
                                          "rushing_fumbles_lost": 0, "receiving_fumbles_lost": 0,
                                          "passing_first_downs": 12, "rushing_first_downs": 6, "penalty_yards": 50.0})
                    games.append({"game_id": gid, "season": s, "home": h, "away": a, "result": round(margin),
                                  "location": "Home", "spread_line": round(margin), "week": week})
    return pl.DataFrame(team_rows), games


class FakeNfl:
    def __init__(self, team_df):
        self.team_df = team_df

    def load_team_stats(self, seasons, summary_level="week"):
        return self.team_df.filter(pl.col("season").is_in(list(seasons)))

    def load_player_stats(self, seasons, summary_level="week"):
        return pl.DataFrame([{"player_id": "QB1", "player_display_name": "Pat Passer", "position": "QB", "team": "KC",
                              "opponent_team": "BUF", "season": s, "week": 1, "season_type": "REG",
                              "completions": 25, "attempts": 35, "passing_yards": 300.0, "passing_tds": 3,
                              "passing_interceptions": 0, "sacks_suffered": 1, "passing_epa": 12.0,
                              "passing_cpoe": 4.0} for s in seasons])

    def load_injuries(self, seasons):
        return pl.DataFrame([{"season": 2023, "week": 1, "season_type": "REG", "game_type": "REG", "team": "BUF",
                              "gsis_id": "X1", "full_name": "Wide Out", "position": "WR", "report_status": "Out",
                              "report_primary_injury": "Hamstring", "practice_status": "Did Not Participate"}])

    def load_rosters(self, seasons):
        return pl.DataFrame([{"season": 2023, "team": "KC", "gsis_id": "QB1", "full_name": "Pat Passer",
                              "position": "QB", "depth_chart_position": "QB", "jersey_number": 15, "status": "ACT",
                              "years_exp": 9}])

    def load_depth_charts(self, seasons):
        return pl.DataFrame([{"dt": d, "team": "KC", "player_name": n, "gsis_id": "QB1" if n == "Pat Passer" else "Q2",
                              "pos_abb": "QB", "pos_rank": 1} for d, n in (("2023-09-01", "Old Starter"),
                                                                           ("2023-09-08", "Pat Passer"))])

    def get_current_season(self):
        return 2023


class NflverseTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = mock.patch.object(Config, "DB_PATH", Path(self.tmp.name) / "nfl.db")
        self.patch.start()
        db.init_db()
        self.team_df, self.games = schedule()
        self.fake = FakeNfl(self.team_df)

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def sync(self):
        with mock.patch.object(nflread, "_nfl", return_value=self.fake), \
                mock.patch.dict(nflread.FIRST, {"team": 2004, "player": 2022, "injuries": 2023, "rosters": 2023}):
            return nflread.sync()

    def test_sync_copies_every_dataset_and_past_seasons_once(self):
        msg = self.sync()
        self.assertIn("team", msg)
        self.assertEqual(db.query_one("SELECT COUNT(*) n FROM nflv_team_week")["n"], len(self.team_df))
        self.assertEqual(db.query_one("SELECT COUNT(*) n FROM nflv_player_week")["n"], 2)
        self.assertEqual(db.query_one("SELECT name FROM nflv_depth")["name"], "Pat Passer")   # latest snapshot only
        self.assertEqual(db.query_one("SELECT COUNT(*) n FROM nflv_depth")["n"], 1)
        done = db.get_meta(nflread.SYNCED)
        self.assertEqual(done["team"], list(range(2004, 2023)))      # the current season is re-read every time
        self.assertIsNotNone(db.get_meta(nflread.STAMP))
        with mock.patch.object(self.fake, "load_team_stats", wraps=self.fake.load_team_stats) as load:
            self.sync()
            self.assertEqual(list(load.call_args[0][0]), [2023])

    def test_ratings_use_earlier_games_only_and_fit_the_margin(self):
        self.sync()
        T = {"epa_games": 16, "epa_decay": 0.92, "epa_carry": 0.6, "epa_min_games": 3}
        eff = efficiency.build(self.games, T)
        first = self.games[0]
        self.assertNotIn(first["game_id"], eff.pre)                   # no earlier games, no rating
        self.assertGreater(eff.fit["slope"], 0)
        self.assertAlmostEqual(eff.fit["hfa"], 2.5, delta=2.0)
        mu, detail = efficiency.for_game(eff, None, "KC", "BAL", 2023)  # a game still to come uses current ratings
        self.assertGreater(mu, 5)
        self.assertIn("KC off", detail)
        rows = {r["name"]: r for r in efficiency.backtest(self.games, {g["game_id"]: (1500, 1500, 40) for g in self.games},
                                                           T, first_test=2022, weights=(0.0, 0.1))}
        self.assertLess(rows["EPA factor"]["mae"], rows["Elo"]["mae"])   # here EPA carries the real signal

    def test_matchup_stats(self):
        self.sync()
        m = stats.matchup({"season": 2023, "season_type": 2, "week": 1, "home": "BUF", "away": "KC"})
        kc, buf = m["teams"]
        self.assertEqual((kc["team"], buf["team"]), ("KC", "BUF"))
        self.assertEqual(kc["rank_off"], 1)
        self.assertEqual(kc["qb"]["name"], "Pat Passer")
        self.assertEqual(buf["injuries"][0]["report_status"], "Out")
        self.assertEqual(kc["line"]["games"], 6)

    def test_nothing_before_the_first_sync(self):
        self.assertIsNone(stats.matchup({"season": 2023, "home": "BUF", "away": "KC"}))


if __name__ == "__main__":
    unittest.main()
