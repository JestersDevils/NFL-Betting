import unittest

import numpy as np

from nflbet.model import lstm


class LstmTests(unittest.TestCase):
    def test_numpy_forward_matches_a_hand_computed_step(self):
        rng = np.random.default_rng(0)
        n_in, hid = 3, 2
        w = {"n_layers": np.array(1), "l0_wi": rng.normal(size=(4 * hid, n_in)),
             "l0_wh": rng.normal(size=(4 * hid, hid)), "l0_b": rng.normal(size=4 * hid),
             "head_w": rng.normal(size=(2, hid)), "head_b": np.array([0.5, -0.5])}
        x = rng.normal(size=(1, 1, n_in))
        z = w["l0_wi"] @ x[0, 0] + w["l0_b"]
        i, f, g, o = np.split(z, 4)
        sig = lambda v: 1 / (1 + np.exp(-v))  # noqa: E731
        h = sig(o) * np.tanh(sig(i) * np.tanh(g))
        np.testing.assert_allclose(lstm.forward(w, x)[0], w["head_w"] @ h + w["head_b"])

    def test_kalshi_ticker_strikes(self):
        self.assertEqual(lstm._contract({"kind": "spread", "ticker": "KXNFLSPREAD-25SEP04DALPHI-PHI9"}),
                         {"kind": "spread", "team": "PHI", "strike": 9.5})
        self.assertEqual(lstm._contract({"kind": "total", "ticker": "KXNFLTOTAL-25SEP04DALPHI-45"})["strike"], 45.5)

    def test_trained_weights_ship_with_the_app(self):
        w = lstm.weights()
        self.assertIsNotNone(w)
        self.assertEqual(len(w["meta"]["mean"]), w["l0_wi"].shape[1])


if __name__ == "__main__":
    unittest.main()
