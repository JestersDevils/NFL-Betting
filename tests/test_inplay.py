import unittest

import numpy as np

from nflbet.model import inplay, trees

TH = {"enter_edge": 0.05, "close_edge": 0.02, "reverse_edge": 0.08, "cooldown_min": 0, "max_actions": 3,
      "min_left_open_min": 0, "max_spread": 0.1, "close": True, "reverse": True, "kinds": inplay.KINDS}


class InPlay(unittest.TestCase):
    def test_decide_open_close_reverse(self):
        # flat, model 70% vs ask 55c: buy YES
        a, side, e, _ = inplay.decide(0, 0.70, 0.53, 0.55, 1800, TH, 0.07, 0, 0, 1e9)
        assert (a, side) == ("open", "YES") and e > 0.05
        # holding YES, model drops to 30% with bid 50c: the NO side is worth more than 8c -> reverse
        a, side, _, _ = inplay.decide(1, 0.30, 0.50, 0.52, 1800, TH, 0.07, 1, 0, 1e9)
        assert (a, side) == ("reverse", "NO")
        # same without reversing allowed: sell
        a, _, _, _ = inplay.decide(1, 0.30, 0.50, 0.52, 1800, TH | {"reverse": False}, 0.07, 1, 0, 1e9)
        assert a == "close"
        # wide quote: wait
        assert inplay.decide(0, 0.9, 0.2, 0.5, 1800, TH, 0.07, 0, 0, 1e9)[0] == "wait"

    def test_simulate_game_settles_and_closes(self):
        n = 5
        c = {"kind": "game", "result": 1, "sl": np.linspace(3000, 0, n), "bid": np.full(n, 0.48), "ask": np.full(n, 0.50),
             "p": np.full(n, 0.70)}
        pnl, staked = inplay.simulate_game({"game_id": "g", "contracts": [c]}, TH, 0.0)
        self.assertAlmostEqual(staked, 0.50)
        self.assertAlmostEqual(pnl, 0.50)      # bought at 50c, paid 1
        c2 = dict(c, p=np.array([0.70, 0.70, 0.10, 0.10, 0.10]), result=0)
        trades = []
        pnl, _ = inplay.simulate_game({"game_id": "g", "contracts": [c2]}, TH | {"reverse": False}, 0.0, trades)
        # sells YES at 48c, then (no reversing, but flat again) buys NO at 52c, which pays 1
        self.assertEqual([t[3] for t in trades], ["open YES", "close", "open NO"])
        self.assertAlmostEqual(pnl, -0.50 + 0.48 - 0.52 + 1.0)

    def test_policy_uses_tuning_values_without_mc(self):
        cfg = {k: v for k, v in TH.items() if k in inplay.THETA_RANGES} | {"use_mc": 0, "allow_close": 1, "allow_reverse": 0}
        th = inplay.policy(cfg, "inplay_rf")
        assert th["source"] == "Tuning page" and th["reverse"] is False and th["enter_edge"] == 0.05

    @unittest.skipUnless(trees.sklearn_available(), "scikit-learn not installed")
    def test_tree_export_matches_sklearn(self):
        from sklearn.ensemble import GradientBoostingClassifier, RandomForestRegressor
        from sklearn.tree import DecisionTreeRegressor
        rng = np.random.default_rng(0)
        X = rng.normal(size=(800, 5))
        y = (X[:, 0] + rng.normal(size=800) > 0).astype(float)
        g = GradientBoostingClassifier(init="zero", n_estimators=20, max_depth=3, learning_rate=0.1).fit(X, y)
        assert np.allclose(trees.predict(trees.export(g.estimators_[:, 0], "gbt", 0.1), X), g.predict_proba(X)[:, 1])
        r = RandomForestRegressor(n_estimators=10, max_depth=5, random_state=0).fit(X, y)
        assert np.allclose(trees.predict(trees.export(r.estimators_, "rf"), X), r.predict(X))
        d = DecisionTreeRegressor(max_depth=4).fit(X, y)
        assert np.allclose(trees.predict(trees.export([d], "tree"), X), d.predict(X))

    def test_every_inplay_strategy_registered(self):
        from nflbet.trading import strategies
        for sid in inplay.MODELS:
            assert sid in strategies.STRATEGIES and strategies.hold_to_settle(sid)

    def test_every_strategy_has_bet_type_switches(self):
        from nflbet.trading import strategies
        for sid, spec in strategies.STRATEGIES.items():
            for k in ("game", "spread", "total"):
                self.assertIn(f"kind_{k}", spec["params"], sid)
        self.assertFalse(strategies.kind_on({"kind_spread": 0}, "spread"))
        self.assertTrue(strategies.kind_on({"kind_spread": 0}, "total"))


if __name__ == "__main__":
    unittest.main()
