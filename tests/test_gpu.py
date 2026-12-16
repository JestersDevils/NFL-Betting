"""GPU paths give the same answers as the CPU (skipped without a usable CUDA GPU).

    .venv\\Scripts\\python -m unittest discover tests
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from nflbet.model import gpu, inplay  # noqa: E402


class GpuTest(unittest.TestCase):
    def test_describe_never_fails(self):
        self.assertTrue(gpu.describe())

    @unittest.skipUnless(gpu.on(), "no usable CUDA GPU")
    def test_monte_carlo_matches_cpu(self):
        rng = np.random.default_rng(3)
        k = 300
        params = (rng.uniform(0, 20, k), rng.uniform(0, 20, k), rng.uniform(1, 10, k), rng.uniform(1, 10, k),
                  rng.uniform(-0.5, 0.5, k))
        hs, as_ = rng.integers(0, 35, k).astype(float), rng.integers(0, 35, k).astype(float)
        specs = [[("game", 1, None), ("game", -1, None), ("spread", 1, 3.5), ("spread", -1, -6.5),
                  ("total", 1, 44.5)][: 1 + i % 5] for i in range(k)]
        with mock.patch.object(inplay, "GPU_MC_MIN", 10 ** 12):
            cpu = inplay.mc_probs(params, hs, as_, specs, n=4000)
        with mock.patch.object(inplay, "GPU_MC_MIN", 0):
            gpu_ = inplay.mc_probs(params, hs, as_, specs, n=4000)
        for a, b in zip(cpu, gpu_):
            np.testing.assert_allclose(a, b, atol=1e-3)

    @unittest.skipUnless(gpu.on(), "no usable CUDA GPU")
    def test_training_runs_on_gpu(self):
        rng = np.random.default_rng(0)
        X = rng.normal(size=(400, 19))
        y = (X[:, 0] + rng.normal(size=400) > 0).astype(float)
        eps = [{"rows": None}]
        with mock.patch.object(inplay, "split_rows", return_value=((X[:300], y[:300]), (X[300:], y[300:]))), \
                mock.patch.object(inplay, "_baselines", return_value={"state_mc": 0.25, "kalshi_mid": 0.25}), \
                mock.patch.object(inplay, "_save"):
            w = inplay.train_meta(eps, log_fn=lambda *_: None)
        self.assertLess(w["meta"]["brier"]["meta"], 0.25)


if __name__ == "__main__":
    unittest.main()
