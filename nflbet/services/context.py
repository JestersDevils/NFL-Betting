"""Loads (and caches) the slow-to-build pieces: nflverse games, the paper's line-conditional
distributions, Elo ratings and starting QBs."""
import pickle
import threading

from ..config import Config, DATA_DIR
from .. import db
from ..model import efficiency, elo, tuning
from ..model.distribution import LineConditionalModel
from ..sources import nflread, nflverse

_lock = threading.Lock()
_cache = {"key": None, "ctx": None}
MODEL_CACHE = DATA_DIR / "distributions.pkl"


def get(force_download=False):
    with _lock:
        games = nflverse.load_games(force=force_download)
        T = tuning.get()
        key = (Config.NFLVERSE_CACHE.stat().st_mtime, tuning.fingerprint("dist"), tuning.fingerprint("elo"),
               tuning.fingerprint("epa"), db.get_meta(nflread.STAMP))
        if _cache["key"] == key and _cache["ctx"]:
            return _cache["ctx"]

        # distributions only change when new completed games arrive; cache on disk by completed count
        n_done = sum(1 for g in games if g["result"] is not None)
        spread_m = total_m = None
        if MODEL_CACHE.exists():
            try:
                saved = pickle.loads(MODEL_CACHE.read_bytes())
                if saved.get("n_done") == n_done and saved.get("tuning") == tuning.fingerprint("dist"):
                    spread_m, total_m = saved["spread"], saved["total"]
            except Exception:
                pass
        if spread_m is None:
            kw = dict(bandwidth=float(T["kde_bandwidth"]), min_stratum=int(T["min_stratum"]),
                      first_season=int(T["first_season"]), ci_gate=bool(T["ci_gate"]))
            spread_m = LineConditionalModel("spread", **kw).fit(games)
            total_m = LineConditionalModel("total", **kw).fit(games)
            MODEL_CACHE.write_bytes(pickle.dumps({"n_done": n_done, "tuning": tuning.fingerprint("dist"),
                                                  "spread": spread_m, "total": total_m}))

        ratings, pre_game = elo.build(games, Config.ELO_START_SEASON, k=T["elo_k"],
                                     hfa_pts=T["elo_hfa"], revert=T["elo_revert"])
        eff = None
        if db.query_one("SELECT 1 AS x FROM nflv_team_week LIMIT 1"):
            eff = efficiency.build(games, T)
            db.set_meta("epa_backtest", [r for r in efficiency.backtest(games, pre_game, T, weights=(0.0, 0.1))])
        ctx = {
            "games": games,
            "by_espn": nflverse.by_espn_id(games),
            "spread_model": spread_m,
            "total_model": total_m,
            "ratings": ratings,
            "pre_game": pre_game,
            "starter_qbs": nflverse.starting_qbs(games),
            "efficiency": eff,
        }
        _cache.update(key=key, ctx=ctx)
        return ctx
