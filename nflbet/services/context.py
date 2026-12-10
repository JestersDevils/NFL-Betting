"""Loads (and caches) the slow-to-build pieces: nflverse games, the paper's line-conditional
distributions, Elo ratings and starting QBs."""
import pickle
import threading

from ..config import Config, DATA_DIR
from ..model import elo
from ..model.distribution import LineConditionalModel
from ..sources import nflverse

_lock = threading.Lock()
_cache = {"key": None, "ctx": None}
MODEL_CACHE = DATA_DIR / "distributions.pkl"


def get(force_download=False):
    with _lock:
        games = nflverse.load_games(force=force_download)
        key = Config.NFLVERSE_CACHE.stat().st_mtime
        if _cache["key"] == key and _cache["ctx"]:
            return _cache["ctx"]

        # distributions only change when new completed games arrive; cache on disk by completed count
        n_done = sum(1 for g in games if g["result"] is not None)
        spread_m = total_m = None
        if MODEL_CACHE.exists():
            try:
                saved = pickle.loads(MODEL_CACHE.read_bytes())
                if saved.get("n_done") == n_done:
                    spread_m, total_m = saved["spread"], saved["total"]
            except Exception:
                pass
        if spread_m is None:
            spread_m = LineConditionalModel("spread").fit(games)
            total_m = LineConditionalModel("total").fit(games)
            MODEL_CACHE.write_bytes(pickle.dumps({"n_done": n_done, "spread": spread_m, "total": total_m}))

        ratings, pre_game = elo.build(games, Config.ELO_START_SEASON)
        ctx = {
            "games": games,
            "by_espn": nflverse.by_espn_id(games),
            "spread_model": spread_m,
            "total_model": total_m,
            "ratings": ratings,
            "pre_game": pre_game,
            "starter_qbs": nflverse.starting_qbs(games),
        }
        _cache.update(key=key, ctx=ctx)
        return ctx
