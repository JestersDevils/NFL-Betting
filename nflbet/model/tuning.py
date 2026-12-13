"""User-tunable model and trading parameters (Settings → Model tuning).

Each parameter: default, min, max, step, label, help, and `refit` when changing it rebuilds the
line-conditional distributions or Elo (slower, done in the background).
Values are stored in the DB (meta "model_tuning"); anything not overridden uses the default.
"""
import hashlib
import json

from .. import db
from ..config import Config

GROUPS = [
    ("weights", "Signal weights",
     "How much each source moves the model's median margin. Re-normalised over the sources available for a "
     "game, so only the ratios matter. The paper finds the market line is an unbiased median, so the market "
     "usually deserves the largest weight."),
    ("books", "Sportsbook consensus",
     "How the sportsbook prices are combined. Sharp books (Pinnacle, Circa, LowVig, BetOnline, Bookmaker) "
     "take professional money and move first. Pinnacle only comes with the Odds API 'eu' region "
     "(Settings → regions 'us,eu'), which costs one extra credit per pull. Changes re-derive the stored prices; "
     "no API credits are used."),
    ("movement", "Line movement", "Extra lean in the direction the line moved since it opened (not from the paper)."),
    ("injuries", "Injuries & rest", "Applied to the Elo component only, since the market already prices news."),
    ("weather", "Weather (totals)", "Adjustments to the expected total for outdoor games."),
    ("experts", "Expert picks", ""),
    ("efficiency", "Team efficiency (nflverse EPA)",
     "Offence and defence EPA per play from nflverse team stats (nflreadpy), weighted toward recent games, turned "
     "into points by a fit on earlier seasons. Its weight is 0 by default: in an out-of-sample backtest over the "
     "2013-2025 seasons it added nothing on top of the closing line and Elo (see the numbers below). It is still "
     "shown on every game page."),
    ("elo", "Elo ratings", "Margin-of-victory Elo built from nflverse results. Changing these rebuilds the ratings."),
    ("paper", "Paper distributions (Dmochowski 2023)",
     "How the outcome distribution given the line is estimated. Changing these refits every distribution "
     "(about 20 s in the background)."),
    ("bets", "Bet rule & Kalshi pricing", ""),
]

P = {
    # weights
    "w_market":   dict(g="weights", d=0.50, lo=0, hi=1, step=0.01, label="Sportsbook consensus line"),
    "w_kalshi":   dict(g="weights", d=0.12, lo=0, hi=1, step=0.01, label="Kalshi market price"),
    "w_espn_fpi": dict(g="weights", d=0.13, lo=0, hi=1, step=0.01, label="ESPN FPI predictor"),
    "w_elo":      dict(g="weights", d=0.15, lo=0, hi=1, step=0.01, label="Elo + injuries + rest"),
    "w_experts":  dict(g="weights", d=0.10, lo=0, hi=1, step=0.01, label="Expert picks"),
    "w_epa":      dict(g="weights", d=0.0, lo=0, hi=1, step=0.01, label="Team efficiency (nflverse EPA)",
                       help="0 by default: the backtest on Model tuning -> Team efficiency found no gain"),
    "w_polymarket": dict(g="weights", d=0.08, lo=0, hi=1, step=0.01, label="Polymarket price (pricing only)",
                         help="moneyline mid, used only when Polymarket's bid/ask spread is 10c or less"),
    # sportsbook consensus
    "devig_method": dict(g="books", d=1, lo=0, hi=2, step=1, label="De-vig method (0 proportional, 1 Shin, 2 power)",
                         help="Shin (1993) shrinks longshots more, matching the favourite-longshot bias"),
    "sharp_weight": dict(g="books", d=3.0, lo=1, hi=20, step=0.5, label="Sharp-book weight (x a retail book)"),
    # movement
    "momentum":     dict(g="movement", d=0.10, lo=0, hi=1, step=0.01, label="Lean per point of line movement",
                         help="0 = ignore movement; 0.25 = follow a 4-point move by 1 point"),
    "momentum_cap": dict(g="movement", d=0.75, lo=0, hi=5, step=0.25, label="Max movement adjustment (pts)"),
    # injuries / rest
    "inj_qb":        dict(g="injuries", d=5.0, lo=0, hi=12, step=0.5, label="Starting QB out (pts)"),
    "inj_scale":     dict(g="injuries", d=1.0, lo=0, hi=3, step=0.1, label="Other positions: scale factor",
                          help="Multiplies the built-in per-position values (WR 0.6, CB 0.55, OT 0.5, ...)"),
    "inj_cap":       dict(g="injuries", d=4.0, lo=0, hi=12, step=0.5, label="Max non-QB injury impact per team (pts)"),
    "inj_doubtful":  dict(g="injuries", d=0.85, lo=0, hi=1, step=0.05, label="Doubtful counts as"),
    "inj_questionable": dict(g="injuries", d=0.35, lo=0, hi=1, step=0.05, label="Questionable counts as"),
    "rest_per_day":  dict(g="injuries", d=0.15, lo=0, hi=1, step=0.05, label="Rest advantage per extra day (pts)"),
    "rest_cap":      dict(g="injuries", d=1.0, lo=0, hi=4, step=0.25, label="Max rest adjustment (pts)"),
    # weather
    "wind_threshold": dict(g="weather", d=12, lo=0, hi=40, step=1, label="Wind starts to matter at (mph)"),
    "wind_per_mph":   dict(g="weather", d=0.30, lo=0, hi=1, step=0.05, label="Total points per mph above 10"),
    "wind_cap":       dict(g="weather", d=5.0, lo=0, hi=15, step=0.5, label="Max wind adjustment (pts)"),
    "precip_adj":     dict(g="weather", d=1.5, lo=0, hi=8, step=0.5, label="Rain/snow likely (pts off total)"),
    "precip_prob":    dict(g="weather", d=60, lo=0, hi=100, step=5, label="…when precipitation chance ≥ (%)"),
    "cold_temp":      dict(g="weather", d=25, lo=-20, hi=50, step=1, label="Cold game at or below (°F)"),
    "cold_adj":       dict(g="weather", d=1.0, lo=0, hi=6, step=0.5, label="Cold game (pts off total)"),
    # experts
    "expert_ats_scale": dict(g="experts", d=3.0, lo=0, hi=8, step=0.5, label="ATS consensus swing (pts)",
                             help="Shift from all experts on one side ATS vs split evenly"),
    # team efficiency (nflverse)
    "epa_games":     dict(g="efficiency", d=16, lo=3, hi=40, step=1, label="Games in the rating", refit="epa"),
    "epa_decay":     dict(g="efficiency", d=0.92, lo=0.5, hi=1, step=0.01, label="Weight per game further back",
                          refit="epa"),
    "epa_carry":     dict(g="efficiency", d=0.6, lo=0, hi=1, step=0.05, label="Last season's games count as",
                          refit="epa"),
    "epa_min_games": dict(g="efficiency", d=3, lo=1, hi=10, step=1, label="Min games for a rating", refit="epa"),
    # elo
    "elo_k":      dict(g="elo", d=20, lo=1, hi=60, step=1, label="K factor", refit="elo"),
    "elo_hfa":    dict(g="elo", d=40, lo=0, hi=100, step=1, label="Home-field advantage (Elo pts; 25 = 1 pt)", refit="elo"),
    "elo_revert": dict(g="elo", d=0.33, lo=0, hi=1, step=0.01, label="Offseason regression to mean", refit="elo"),
    # paper
    "kde_bandwidth": dict(g="paper", d=2.0, lo=0.5, hi=6, step=0.5, label="KDE bandwidth (paper: 2)", refit="dist"),
    "min_stratum":   dict(g="paper", d=100, lo=30, hi=500, step=10, label="Min games per line stratum (paper: 100)", refit="dist"),
    "first_season":  dict(g="paper", d=2002, lo=1999, hi=2024, step=1, label="First season in sample (paper: 2002)", refit="dist"),
    "ci_gate":       dict(g="paper", d=1, lo=0, hi=1, step=1, label="Bootstrap CI gate (1 = on)", refit="dist",
                          help="On: keep a stratum's historical bias only when the line is outside the 95% CI of "
                               "its median. Off: always use the raw stratum distribution."),
    # bets
    "min_ev_books": dict(g="bets", d=0.0, lo=0, hi=0.5, step=0.005, label="Min EV to recommend a sportsbook bet",
                         help="Paper rule is > 0. Kalshi auto-trading has its own limits on the Live trading page."),
    "kalshi_fee_rate": dict(g="bets", d=Config.KALSHI_TAKER_FEE_RATE, lo=0, hi=0.2, step=0.0025,
                            label="Kalshi taker fee coefficient",
                            help="fee = ceil(rate × contracts × P × (1−P)) to the cent"),
    "kalshi_maker_fee_rate": dict(g="bets", d=0.0175, lo=0, hi=0.2, step=0.0025,
                                  label="Kalshi maker fee coefficient",
                                  help="charged only when a resting order fills; check Kalshi's fee schedule"),
}


def get():
    saved = db.get_meta("model_tuning") or {}
    return {k: saved.get(k, v["d"]) for k, v in P.items()}


def save(form):
    """Validate and store; returns (values, refit_kinds)."""
    old, new = get(), {}
    for k, spec in P.items():
        raw = form.get(k)
        if raw in (None, ""):
            new[k] = old[k]
            continue
        v = float(raw)
        v = min(max(v, spec["lo"]), spec["hi"])
        new[k] = int(round(v)) if float(spec["step"]).is_integer() and float(spec["d"]).is_integer() else v
    if sum(new[k] for k in P if k.startswith("w_")) <= 0:
        raise ValueError("at least one signal weight must be above 0")
    overrides = {k: v for k, v in new.items() if v != P[k]["d"]}
    db.set_meta("model_tuning", overrides)
    refit = {P[k]["refit"] for k in P if P[k].get("refit") and old[k] != new[k]}
    return new, refit


def reset():
    db.set_meta("model_tuning", {})


def fingerprint(kind):
    """Hash of the parameters that define a cached build ('dist' or 'elo')."""
    t = get()
    keys = sorted(k for k, v in P.items() if v.get("refit") == kind)
    return hashlib.md5(json.dumps({k: t[k] for k in keys}).encode()).hexdigest()[:10]


def grouped(values=None):
    values = values or get()
    out = []
    for gid, title, desc in GROUPS:
        items = [{"key": k, **spec, "value": values[k], "changed": values[k] != spec["d"]}
                 for k, spec in P.items() if spec["g"] == gid]
        if gid == "efficiency":
            bt = db.get_meta("epa_backtest") or []
            if bt:
                desc += " Backtest (fit on earlier seasons only): " + "; ".join(
                    f"{r['name']}: miss {r['mae']:.2f} pts, Brier {r['brier']:.4f}" for r in bt) + f" ({bt[0]['games']} games)."
        out.append({"id": gid, "title": title, "desc": desc, "items": items})
    return out
