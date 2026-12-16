"""Optional GPU for the heavy number crunching: model training (LSTM, in-game networks) and the in-game backtest's
Monte Carlo. Uses torch with CUDA when it is installed and a CUDA GPU is present; otherwise everything runs on the
CPU as before. NFLBET_GPU=0 in .env forces the CPU.

The live per-scan work (small numpy networks, a few thousand Monte Carlo draws) stays on the CPU: copying it to the
GPU and back would cost more than it saves.

Torch on the CPU is limited to half the cores (TORCH_CPU_THREADS overrides), so a retrain never starves the trading
loop, the web server and the in-game strategies of CPU."""
import logging
import os
from importlib.util import find_spec

log = logging.getLogger(__name__)
_STATE = {}


def torch():
    """The torch module, configured (CPU thread cap), or None when it is not installed."""
    if "torch" not in _STATE:
        mod = None
        if find_spec("torch") is not None:
            import torch as mod
            n = int(os.getenv("TORCH_CPU_THREADS", "0") or 0) or max(1, (os.cpu_count() or 2) // 2)
            try:
                mod.set_num_threads(n)
            except RuntimeError:  # already set after parallel work started
                pass
        _STATE["torch"] = mod
    return _STATE["torch"]


def device():
    """'cuda' when a CUDA GPU can be used, else 'cpu'."""
    if "device" not in _STATE:
        dev = "cpu"
        t = torch()
        if t is not None and os.getenv("NFLBET_GPU", "1") != "0":
            try:
                if t.cuda.is_available():
                    t.zeros(1, device="cuda")          # fail here, not mid-training, if the GPU is unusable
                    dev = "cuda"
            except Exception as e:  # noqa: BLE001
                log.warning("CUDA present but unusable, using the CPU: %s", e)
        _STATE["device"] = dev
    return _STATE["device"]


def on():
    return device() == "cuda"


def describe():
    """Short text for logs and the UI, e.g. 'GPU: NVIDIA GeForce GTX 1650' or 'CPU (torch not installed)'."""
    t = torch()
    if t is None:
        return "CPU (torch not installed)"
    if on():
        return f"GPU: {t.cuda.get_device_name(0)}"
    return f"CPU ({t.get_num_threads()} torch threads; no usable CUDA GPU)"
