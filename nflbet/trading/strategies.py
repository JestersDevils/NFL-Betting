"""Selectable, tunable trading strategies for Kalshi NFL contracts.

Each strategy turns the current Kalshi book (plus the model and sportsbook data) into candidate orders.
Every candidate carries its own probability estimate `p`, the price, and the thresholds it must pass;
the engine applies the shared risk limits (stake, exposure, kickoff cutoff, kill switch...) on top.

Research behind each one (see README -> Strategies):
  ev_model     Dmochowski (2023) PLoS ONE: line-conditional outcome distribution + Eq. 3/4 expected profit.
  longshot     Burgi, Deng & Whelan, "Makers and Takers: The Economics of the Kalshi Prediction Market"
               (2025/26): Kalshi shows a favorite-longshot bias; cheap contracts win less often than
               their price. Le, "Decomposing Crowd Wisdom" (2026): calibration error depends on the time
               to expiry (horizon effect). Becker (2026): YES takers pay an "optimism tax".
  maker        Burgi-Deng-Whelan and Becker: makers earn far better returns than takers (taker average
               about -32% vs maker about -10% in BDW; maker +2.7% / taker -2.7% at 50c in Becker).
               Quote width scales with belief volatility in logit space, following Dalen,
               "Toward Black-Scholes for Prediction Markets" (2025).
  lstm         The Trading_Strategies stacked-LSTM network trained on NFL team / player game sequences
               (model/lstm.py) predicts the miss against the spread and total; entered a set number of minutes
               before kickoff and held to settlement; an execute flag lets it only list trades.
  inplay       In-game networks (model/inplay.py): play-by-play state network + Monte Carlo of the rest of the game,
               a meta network over the live price and the other strategies' calls; opens, closes and reverses
               moneyline / spread / total positions during the game with Monte-Carlo-chosen thresholds.
  inplay_gbt / inplay_rf / inplay_tree   The same in-game loop with gradient boosted trees, a random forest or
               one regression tree in place of the meta network (model/trees.py).
  combo        Combines the signals above: weighted log-odds pooling of the model, sportsbook, Polymarket
               and calibrated-Kalshi probabilities, plus a vote (how many independent signals
               each show an edge). Pooling log-odds is the standard way to combine probability forecasts;
               requiring agreement guards against one stale or broken input.
Edge check (edgecheck.py), applied to every strategy that prices from the sportsbook line or a model shifting it:
  measured on 493 games (2025-26), disagreeing with Kalshi on a spread was worth nothing (buying those "edges" at
  the ask lost 2-6c a contract), and on totals little close to kickoff. Only the share of a disagreement that has shown up in
  results counts toward the edge.
Risk overlays used by all strategies:
  Diercks, Katz & Wright, "Kalshi and the Rise of Macro Markets" (2026): tails and illiquid markets are
    noisy -> max bid/ask spread and min volume filters.
  Dai, Jia & Yu, "Settlement Manipulation in Prediction Markets" (2026): distortions concentrate right
    before settlement -> no trading inside the kickoff cutoff (model is pre-game only anyway).
  Moshrefi, "Prices, Probabilities, and Parlays" (2026): multi-leg parlays are systematically overpriced
    and price must be read together with time to expiry -> only single-game contracts are ever bought.
  Checked on NFL parlays (24,500 trades, 15 Sundays of 2026): winner-only parlays cost 0.4% too much with 2 legs,
    3.7% with 5-6 and 18% with 10+.
  "Prediction Arena" (2026): frontier AI models trading live on Kalshi lost money -> conservative
    defaults, a drawdown stop and a daily loss limit.
"""
import math
from datetime import datetime, timedelta, timezone

from .. import db
from . import calibration, edgecheck, markets

# ------------------------------------------------------------------ parameter registry
COMMON = {
    "min_ev":    dict(d=0.03, lo=0, hi=1, step=0.005, label="Min expected profit per $1"),
    "min_edge":  dict(d=0.03, lo=0, hi=0.5, step=0.005, label="Min edge (prob - all-in cost)"),
    "min_price": dict(d=0.20, lo=0.01, hi=0.99, step=0.01, label="Min contract price"),
    "max_price": dict(d=0.80, lo=0.01, hi=0.99, step=0.01, label="Max contract price"),
    "stake_mult": dict(d=1.0, lo=0, hi=5, step=0.1, label="Stake multiplier",
                       help="x the global stake per trade on the Live trading page"),
}


def _c(**over):
    """Copy of COMMON with some defaults overridden."""
    out = {k: dict(v) for k, v in COMMON.items()}
    for k, v in over.items():
        out[k]["d"] = v
    return out


STRATEGIES = {
    "ev_model": {
        "name": "Expected Value",
        "cite": "Dmochowski (2023), PLoS ONE",
        "summary": "Prices every contract with the blended model distribution (paper's line-conditional F "
                   "shifted by the other signals) and takes the ask when expected profit after fees clears "
                   "the threshold. The original strategy.",
        "order": "take", "default_on": True,
        "params": _c(),
    },
    "longshot": {
        "name": "Favorite-longshot fade",
        "cite": "Burgi, Deng & Whelan (2026, GWU WP 2026-001); Le (2026); Becker (2026); Moshrefi (2026)",
        "summary": "Model-free. Recalibrates the Kalshi price for the favorite-longshot bias, either with "
                   "p = logistic(slope x logit(price)) or with Burgi, Deng & Whelan's linear Mincer-Zarnowitz "
                   "correction p = price + alpha + psi x price (their all-Kalshi estimate: alpha -1.74c, psi 0.034). "
                   "Cheap contracts are overpriced and favorites underpriced. The bias can be scaled down as kickoff "
                   "approaches (Le's horizon effect; Burgi-Deng-Whelan find instead that it does not fade by day, and "
                   "Moshrefi finds sports prices calibrated until the last minutes of play). The paper finds takers "
                   "lose after fees at every price while makers buying at 50c and over earn about +2.6%, so the "
                   "strategy can rest a bid (maker mode) instead of paying the ask. By default it only buys NO, the "
                   "side Becker finds YES-buyers overpay against.",
        "order": "take", "default_on": False,
        "params": {
            **_c(min_ev=0.01, min_edge=0.01, min_price=0.05, max_price=0.95),
            "slope": dict(d=1.10, lo=1.0, hi=1.6, step=0.01, label="Calibration slope (1 = no bias)",
                          help="1.10 turns a 10c price into ~8.2% and a 90c price into ~91.8%"),
            "horizon_h": dict(d=72, lo=0, hi=336, step=6, label="Full bias at or beyond (hours to kickoff)",
                              help="Closer than this the slope shrinks linearly toward 1. 0 = always full bias"),
            "no_only": dict(d=1, lo=0, hi=1, step=1, label="Buy NO only (1 = yes)"),
            "model_weight": dict(d=0.0, lo=0, hi=1, step=0.05, label="Blend in the EV model (0-1)",
                                 help="0 = purely the recalibrated market price"),
            "use_fit": dict(d=1, lo=0, hi=1, step=1, label="Use the fitted calibration curve (1 = yes)",
                            help="from the calibration study (Tuning page), only where it beats raw prices out of "
                                 "sample; otherwise prices are taken at face value. The slope above is used only "
                                 "until a study has been run, or when this is 0"),
            "form": dict(d=0, lo=0, hi=1, step=1, label="Correction: logistic slope (0) or linear Mincer-Zarnowitz (1)",
                         help="1 = Burgi, Deng & Whelan eq. 3: p = price + alpha + psi x price"),
            "mz_alpha": dict(d=-0.0174, lo=-0.1, hi=0.1, step=0.0005, label="Mincer-Zarnowitz alpha ($)",
                             help="paper Table 4: -1.736c on all Kalshi contracts"),
            "mz_psi": dict(d=0.034, lo=0, hi=0.2, step=0.001, label="Mincer-Zarnowitz psi",
                           help="paper Table 4: 0.034. alpha -0.0174 / psi 0.034: 10c -> 8.6%, 90c -> 91.3%"),
            "make": dict(d=0, lo=0, hi=1, step=1, label="Maker mode: rest a bid instead of taking (1 = yes)",
                         help="Burgi, Deng & Whelan: makers -9.6% vs takers -31.5% on average; makers buying at "
                              "50c+ earn ~+2.6%. Pays the maker fee only if filled; fills are not guaranteed"),
            "improve": dict(d=0.0, lo=0, hi=0.10, step=0.01, label="Maker mode: improve the best bid by ($)",
                            help="0 = join the best bid; never crosses the spread"),
            "ttl_min": dict(d=30, lo=1, hi=1440, step=5, label="Maker mode: cancel unfilled orders after (min)"),
            "requote": dict(d=0.02, lo=0.01, hi=0.20, step=0.01, label="Maker mode: re-price when target moves by ($)"),
        },
    },
    "maker": {
        "name": "Passive maker quotes",
        "cite": "Burgi, Deng & Whelan (2025/26); Becker (2026); Dalen (2025)",
        "summary": "Instead of paying the spread, rests a limit order inside it at a price below the model's "
                   "fair value, and pays the lower maker fee only if filled. The required edge widens with "
                   "the contract's recent belief volatility in logit space over the order's life (Dalen). "
                   "Quoting pauses after a jump. Orders are re-priced when fair value moves, cancelled after "
                   "their time-to-live, and always cancelled before the kickoff cutoff.",
        "order": "make", "default_on": False,
        "params": {
            **_c(min_ev=0.02, min_edge=0.03),
            "improve": dict(d=0.01, lo=0, hi=0.10, step=0.01, label="Improve best bid/ask by ($)",
                            help="0 = join the best price; never crosses the spread"),
            "requote": dict(d=0.02, lo=0.01, hi=0.20, step=0.01, label="Re-price when target moves by ($)"),
            "ttl_min": dict(d=60, lo=1, hi=1440, step=5, label="Cancel unfilled orders after (min)"),
            "max_resting": dict(d=10, lo=0, hi=100, step=1, label="Max resting orders"),
            "vol_mult": dict(d=1.0, lo=0, hi=5, step=0.1, label="Belief-vol edge multiplier",
                             help="extra edge = mult x sigma_logit x p(1-p) x sqrt(TTL hours)"),
            "vol_window_h": dict(d=6, lo=1, hi=72, step=1, label="Belief-vol lookback (hours)"),
            "jump_logit": dict(d=0.5, lo=0.1, hi=3, step=0.1, label="Jump = logit move larger than"),
            "jump_cool_min": dict(d=30, lo=0, hi=600, step=5, label="Pause quoting after a jump (min)"),
            "use_model": dict(d=1, lo=0, hi=1, step=1, label="Fair value = EV model (1) or recalibrated mid (0)"),
            "pre_kick_pause_min": dict(d=100, lo=0, hi=600, step=5, label="Stop quoting this close to kickoff (min)",
                                       help="inactives are announced ~90 min before kickoff: the riskiest time to "
                                            "have stale quotes resting (Bartlett & O'Hara adverse selection)"),
            "news_pause_min": dict(d=45, lo=0, hi=600, step=5, label="Pause a game after injury news (min)"),
            "book_move_pause": dict(d=0.04, lo=0, hi=0.5, step=0.005,
                                    label="Pause when sportsbook prob moved more than",
                                    help="within the news window; sharp moves are news the Kalshi book may not "
                                         "have absorbed yet. 0 = off"),
        },
    },
}

STRATEGIES["lstm"] = {
    "name": "LSTM game model (10 min before kickoff, hold to settlement)",
    "cite": "Trading_Strategies LSTM (strategy_app/lstm_model.py) on nflverse team and player stats; "
            "Dmochowski (2023) line-conditional distribution",
    "summary": "The stacked-LSTM network from the Trading_Strategies repo, trained on NFL games (model/lstm.py): "
               "each team's last 10 games (scores, covers and overs against the closing lines, offence and defence "
               "EPA per dropback and per carry, sacks, turnovers, pace, starting-QB changes, rest) plus the personnel "
               "matchup for the game (unit-vs-unit EPA, the starting QB, production of players ruled out) and the "
               "current line. It predicts the winner, the home margin and the total as a miss against the sportsbook "
               "spread and total; contracts are priced with the paper's line-conditional distribution shifted by "
               "that miss. Candidates show all the time; they are bought only inside the entry window (from "
               "'Enter ... minutes before kickoff' to 'No new entries inside'), only with the execute flag on, and "
               "held to settlement. Retrained daily on every game played; predictions re-run every scan with the current "
               "lines and the insiders' latest injury statuses. Weekly walk-forward results: LSTM model page. "
               "Backtest (Dec 2026, trained on 2003 to Oct 2022, stopping point picked on Oct 2022 to Nov 2024, scored "
               "on 640 later games it never saw): it did not beat the closing line (margin error 9.64 vs 9.57 points, "
               "total 10.55 vs 10.50, winners 67.7% vs 67.9%, against the spread 47-50% vs 52.4% break-even). At real "
               "Kalshi asks 30 min before kickoff, held to settlement, these rules returned -4.7% +- 7.8% per $1 "
               "(1,139 contracts, 168 games; spreads -1.4%, totals -8.4%, winners -9.4%), -2.9% 2 h before. "
               "No evidence of an edge: execute is off by default.",
    "order": "take", "default_on": True,
    "params": {
        **_c(min_ev=0.03, min_edge=0.03),
        "execute": dict(d=0, lo=0, hi=1, step=1, label="Execute trades (1) or only show them (0)",
                        help="0 = the auto-trader lists the trades but never places them"),
        "entry_min": dict(d=10, lo=1, hi=240, step=1, label="Enter this many minutes before kickoff",
                          help="the auto-trader buys from this point on (scans run every minute)"),
        "last_entry_min": dict(d=2, lo=0, hi=60, step=1, label="No new entries inside (min before kickoff)",
                               help="replaces the global kickoff cutoff for this strategy"),
        "min_spread_gap": dict(d=1.0, lo=0, hi=10, step=0.25, label="Min predicted spread miss (points)",
                               help="game-winner and spread contracts: |LSTM margin - sportsbook line|"),
        "min_total_gap": dict(d=1.0, lo=0, hi=10, step=0.25, label="Min predicted total miss (points)"),
        "model_edge_only": dict(d=1, lo=0, hi=1, step=1, label="Edge must come from the LSTM (1 = yes)",
                                help="1 = skip a side that would clear the min edge at the sportsbook line alone "
                                     "(that is Kalshi lagging the books, not the model)"),
        "book_max_age_min": dict(d=180, lo=5, hi=1440, step=5, label="Sportsbook line no older than (min)"),
        "hold_to_settle": dict(d=1, lo=0, hi=1, step=1, label="Hold to settlement (1 = yes)",
                               help="1 = the global take-profit / stop-loss is ignored for these positions"),
    },
}

STRATEGIES["inplay"] = {
    "name": "In-game neural network (moneyline, spread, total)",
    "cite": "nflverse play-by-play; Kalshi one-minute prices; Monte Carlo policy search (model/inplay.py)",
    "summary": "Trades only once a game has started, on three contracts per game: the home team to win, the "
               "spread strike nearest the pregame line and the total strike nearest the pregame total. A state "
               "network trained on every snap since 2012 (score, clock, possession, down, distance, field position, "
               "timeouts, pregame lines) predicts the points each team still scores, and a Monte Carlo simulation "
               "of the rest of the game turns that into each contract's chance. A meta network reviews that with "
               "the live Kalshi price and its recent move and the other strategies' pregame calls (LSTM, personnel "
               "matchup, sportsbook line, the price at kickoff). Every 15 s it decides, for each contract: open, "
               "hold, close (sell when that beats holding) or reverse (close and buy the other side). The thresholds "
               "come from a Monte Carlo search over the ways to run it on the 2025 season and are backtested on "
               "2026: In-game tab. Execute 0 shows the decisions without placing orders.",
    "order": "take", "default_on": True,
    "params": {
        "execute": dict(d=0, lo=0, hi=1, step=1, label="Execute trades (1) or only show them (0)",
                        help="1 also needs auto-trading on (Live trading page); the engine's stake and limits apply"),
        "use_mc": dict(d=1, lo=0, hi=1, step=1, label="Use the Monte Carlo choice (1) or the values below (0)"),
        "enter_edge": dict(d=0.06, lo=0.0, hi=0.5, step=0.005, label="Open: min edge after fees"),
        "close_edge": dict(d=0.02, lo=0.0, hi=0.5, step=0.005, label="Close: selling must beat holding by"),
        "reverse_edge": dict(d=0.08, lo=0.0, hi=0.5, step=0.005, label="Reverse: min edge on the other side"),
        "allow_close": dict(d=1, lo=0, hi=1, step=1, label="Allow closing early (1 = yes)"),
        "allow_reverse": dict(d=1, lo=0, hi=1, step=1, label="Allow reversing (1 = yes)"),
        "cooldown_min": dict(d=3, lo=0, hi=30, step=1, label="Minutes between actions on a contract"),
        "max_actions": dict(d=3, lo=1, hi=10, step=1, label="Max opens / reversals per contract per game"),
        "min_left_open_min": dict(d=5, lo=0, hi=60, step=1, label="No new positions with less than (game minutes)"),
        "max_spread": dict(d=0.06, lo=0.01, hi=0.5, step=0.01, label="Skip quotes with bid/ask wider than"),
        "stake_mult": dict(d=1.0, lo=0, hi=5, step=0.1, label="Stake multiplier",
                           help="x the global stake per trade on the Live trading page"),
    },
}

for _sid, _name, _how in (
        ("inplay_gbt", "In-game gradient boosted trees (moneyline, spread, total)",
         "Gradient boosted trees (300-odd shallow trees, each fixing the last ones' errors)"),
        ("inplay_rf", "In-game random forest (moneyline, spread, total)",
         "A random forest (150 deep trees on random halves of the data, averaged)"),
        ("inplay_tree", "In-game decision tree regression (moneyline, spread, total)",
         "One regression tree (a readable set of if/then splits)")):
    STRATEGIES[_sid] = {
        "name": _name,
        "cite": "Same inputs, prices and execution as the in-game neural network; scikit-learn trees (model/trees.py)",
        "summary": f"{_how} in place of the in-game meta network: the same state network and Monte Carlo of the rest "
                   "of the game, the same live Kalshi price, price move, time left and other strategies' pregame "
                   "calls as inputs, the same contracts (moneyline, spread, total) and the same open / hold / close / "
                   "reverse loop every 15 s after kickoff. Its own thresholds come from its own Monte Carlo search "
                   "on 2025 and it is backtested on 2026: In-game tab. Execute 0 shows the decisions only.",
        "order": "take", "default_on": True,
        "params": {k: dict(v) for k, v in STRATEGIES["inplay"]["params"].items()},
    }
INPLAY_IDS = ("inplay", "inplay_gbt", "inplay_rf", "inplay_tree")

STRATEGIES["combo"] = {
    "name": "Combined signals",
    "cite": "Model + sportsbooks + Polymarket + calibrated Kalshi",
    "summary": "Combines the other strategies' signals for each contract into one probability by weighted "
               "log-odds pooling: model, sportsbook consensus, Polymarket, the calibrated Kalshi mid (an anchor "
               "that pulls toward the market). A weight of 0 drops a "
               "signal. It trades only when enough signals are present and enough of them independently say "
               "the side is underpriced after fees, with no more than the allowed number saying it is "
               "overpriced. The Kalshi and Polymarket prices do not vote: they are nearly the same price, and a mid is "
               "always below the ask.",
    "order": "take", "default_on": False,
    "params": {
        **_c(min_ev=0.02, min_edge=0.02),
        "w_model": dict(d=1.0, lo=0, hi=5, step=0.1, label="Weight: EV model"),
        "w_books": dict(d=1.0, lo=0, hi=5, step=0.1, label="Weight: sportsbook consensus"),
        "w_poly": dict(d=0.5, lo=0, hi=5, step=0.1, label="Weight: Polymarket"),
        "w_market": dict(d=1.0, lo=0, hi=5, step=0.1, label="Weight: calibrated Kalshi mid (anchor)",
                         help="uses the calibration study / longshot settings; higher = stay closer to the market"),
        "book_max_age_min": dict(d=60, lo=5, hi=1440, step=5, label="Sportsbook / Polymarket prices no older than (min)"),
        "min_signals": dict(d=2, lo=1, hi=5, step=1, label="Min signals present (anchor included)"),
        "min_agree": dict(d=2, lo=0, hi=4, step=1, label="Min voting signals showing an edge",
                          help="a signal agrees when its own probability for the side beats the all-in cost"),
        "max_disagree": dict(d=0, lo=0, hi=4, step=1, label="Max voting signals saying overpriced",
                             help="a signal disagrees when its probability is below the price paid"),
    },
}

# strategies whose probability comes from the sportsbook line or a model that shifts it: count only the proven part of
# their disagreement with Kalshi. Not longshot (it starts from Kalshi's price), nor the in-game models.
EDGE_CHECKED = ("ev_model", "maker", "lstm", "combo")
for _sid in EDGE_CHECKED:
    STRATEGIES[_sid]["params"]["edge_check"] = dict(
        d=1, lo=0, hi=1, step=1, label="Edge check: count only the proven part of an edge (1 = yes)",
        help="see the edge check table on the Tuning page. 0 = take the strategy's probability at face value")


OVERLAYS = ("Diercks, Katz & Wright (2026): spread/volume filters; Dai, Jia & Yu (2026): no trading near "
            "settlement; Moshrefi (2026): single-game contracts only, no parlays; Prediction Arena (2026): drawdown stop.")


# every strategy can be limited to some bet types (Live trading page buttons, Tuning page)
KIND_LABELS = {"game": "Moneyline", "spread": "Spread", "total": "Over / under"}
for _spec in STRATEGIES.values():
    for _k, _lab in KIND_LABELS.items():
        _spec["params"].setdefault(f"kind_{_k}", dict(d=1, lo=0, hi=1, step=1, label=f"Trade {_lab.lower()} contracts (1 = yes)",
                                                       help="Off: this strategy opens no new positions of this type"))


# every strategy closes its own positions at a % return on the whole trade (fees in and out included):
# Expected Value at +20%, every other strategy at +25%; no stop loss by default (the exit test found every stop lost
# more than holding to settlement). 0 = off (then the global rule applies,
# or none for strategies held to settlement). A rule set on the position itself still wins.
TP_DEFAULT = {"ev_model": 20.0}
for _sid, _spec in STRATEGIES.items():
    _spec["params"].setdefault("tp_pct", dict(
        d=TP_DEFAULT.get(_sid, 25.0), lo=0, hi=1000, step=0.5, label="Take profit at + this % return (0 = off)",
        help="closes the position once selling it at the bid would return this much on everything paid, fees included"))
    _spec["params"].setdefault("sl_pct", dict(
        d=0.0, lo=0, hi=100, step=0.5, label="Stop loss at - this % return (0 = off)",
        help="closes the position once selling it at the bid would lose this much of everything paid, fees included"))


def kind_on(cfg, kind):
    return bool(cfg.get(f"kind_{kind}", 1)) if kind in KIND_LABELS else True


# ------------------------------------------------------------------ settings
def settings():
    saved = db.get_meta("strategy_settings") or {}
    out = {}
    for sid, spec in STRATEGIES.items():
        sv = saved.get(sid, {})
        cfg = {k: sv.get(k, p["d"]) for k, p in spec["params"].items()}
        cfg["enabled"] = bool(sv.get("enabled", spec["default_on"]))
        out[sid] = cfg
    return out


def save(sid, form):
    if sid not in STRATEGIES:
        raise ValueError("unknown strategy")
    saved = db.get_meta("strategy_settings") or {}
    cur = settings()[sid]
    spec = STRATEGIES[sid]["params"]
    for k, p in spec.items():
        raw = form.get(k)
        if raw in (None, ""):
            continue
        v = min(max(float(raw), p["lo"]), p["hi"])
        cur[k] = int(round(v)) if float(p["step"]).is_integer() and float(p["d"]).is_integer() else v
    if "max_price" in cur and "min_price" in cur:
        cur["max_price"] = max(cur["max_price"], cur["min_price"])
    cur["enabled"] = bool(form.get("enabled"))
    saved[sid] = cur
    db.set_meta("strategy_settings", saved)
    return cur


def set_params(sid, **vals):
    """Change some of a strategy's numeric settings (clamped to their ranges), keeping the rest and its on/off state."""
    if sid not in STRATEGIES:
        raise ValueError("unknown strategy")
    spec = STRATEGIES[sid]["params"]
    cur = settings()[sid]
    for k, v in vals.items():
        if k not in spec:
            raise ValueError(f"unknown setting {k}")
        cur[k] = min(max(float(v), spec[k]["lo"]), spec[k]["hi"])
    saved = db.get_meta("strategy_settings") or {}
    saved[sid] = cur
    db.set_meta("strategy_settings", saved)
    return cur


def set_enabled(sid, on, key="enabled"):
    """Turn one strategy (key "enabled") or one of its bet types (kind_game / kind_spread / kind_total) on or off,
    keeping its other settings."""
    if sid not in STRATEGIES:
        raise ValueError("unknown strategy")
    if key not in ("enabled",) + tuple(f"kind_{k}" for k in KIND_LABELS):
        raise ValueError("unknown switch")
    saved = db.get_meta("strategy_settings") or {}
    saved[sid] = {**settings()[sid], key: bool(on) if key == "enabled" else int(bool(on))}
    db.set_meta("strategy_settings", saved)
    return saved[sid]


def reset(sid):
    saved = db.get_meta("strategy_settings") or {}
    saved.pop(sid, None)
    db.set_meta("strategy_settings", saved)


def migrate_from_limits(trading_settings):
    """First run: carry the old global EV thresholds into the Model EV strategy."""
    saved = db.get_meta("strategy_settings")
    if saved is not None:
        return
    ev = {k: trading_settings[k] for k in ("min_ev", "min_edge", "min_price", "max_price") if k in trading_settings}
    db.set_meta("strategy_settings", {"ev_model": {**ev, "enabled": True}} if ev else {})


def view():
    st = settings()
    out = []
    for sid, spec in STRATEGIES.items():
        items = [{"key": k, **p, "value": st[sid][k], "changed": st[sid][k] != p["d"]}
                 for k, p in spec["params"].items()]
        out.append({"id": sid, **{k: spec[k] for k in ("name", "cite", "summary", "order")},
                    "enabled": st[sid]["enabled"], "items": items, "status": None})
    return out


# ------------------------------------------------------------------ helpers
def logit(p):
    p = min(max(p, 1e-4), 1 - 1e-4)
    return math.log(p / (1 - p))


def sigmoid(x):
    return 1 / (1 + math.exp(-x))


def mid(c):
    if c.get("yes_bid") and c.get("yes_ask"):
        return (c["yes_bid"] + c["yes_ask"]) / 2
    return None


SIGNALS = ("model", "books", "poly", "market")
# market prices pooled as anchors but given no vote. Polymarket's NFL prices sit within about half a cent of Kalshi's
# (550+ games, 2025-26), so like the Kalshi mid it is below the ask nearly always and would veto almost every trade.
ANCHORS = ("market", "poly")
SIGNAL_NAMES = {"model": "EV model", "books": "Sportsbooks", "poly": "Polymarket", "market": "Kalshi (calibrated)"}


def signals(c, env):
    """Every available independent estimate of P(YES) for a contract, cached per scan.
    books needs the sportsbook odds to be fresh."""
    cache = env.setdefault("_signals", {})
    if c["ticker"] in cache:
        return cache[c["ticker"]]
    out = {}
    if env["model_p"].get(c["ticker"]) is not None:
        out["model"] = env["model_p"][c["ticker"]]
    mk = env.get("market", {}).get(c.get("game_id")) or {}
    max_age = env.get("_book_max_age_min", 60)
    if c.get("book_p") is not None and mk.get("fetched_at") and \
            datetime.now(timezone.utc) - datetime.fromisoformat(mk["fetched_at"]) <= timedelta(minutes=max_age):
        out["books"] = c["book_p"]
    if c.get("poly_p") is not None and c.get("poly_at") and \
            datetime.now(timezone.utc) - datetime.fromisoformat(c["poly_at"]) <= timedelta(minutes=max_age):
        out["poly"] = c["poly_p"]
    if c.get("game_id") in env.get("games", {}):
        p_cal, _ = calibrated(c, env, env.get("_longshot_cfg") or settings()["longshot"])
        if p_cal is not None:
            out["market"] = p_cal
    cache[c["ticker"]] = out
    return out


def check_edge(c, p_yes, env, cfg):
    """Move a strategy's P(YES) toward Kalshi's mid, keeping only the proven share of the difference (edgecheck.py).
    -> (p, note), or (p, None) when the check is off or there is no two-sided quote to compare with."""
    m = mid(c)
    if not cfg.get("edge_check") or m is None or p_yes is None:
        return p_yes, None
    if "_edge" not in env:
        env["_edge"] = edgecheck.load()
    w = edgecheck.weight(c["kind"], hours_to(env["games"][c["game_id"]]["kickoff"]), env["_edge"])
    p = m + w * (p_yes - m)
    return p, f"edge check: YES {p_yes * 100:.1f}c vs Kalshi {m * 100:.1f}c, {w * 100:.0f}% counted -> {p * 100:.1f}c"


def candidate(sid, cfg, env, c, side, price, p, fee_rate, order, why, book_side=None, api_price=None, size=None,
              needs_model=False):
    """Uniform candidate order. price = cost per contract of the side bought (YES or NO)."""
    g = env["games"][c["game_id"]]
    p_yes, note = check_edge(c, p if side == "YES" else 1 - p, env, cfg)
    if note:
        p, why = p_yes if side == "YES" else 1 - p_yes, f"{why} · {note}".lstrip(" ·")
    k = price + markets.fee(100, price, fee_rate) / 100     # all-in per contract (100-lot fee estimate)
    phi = (1 - k) / k
    if book_side is None:                                   # taking: YES lifts the ask, NO hits the bid
        book_side = "bid" if side == "YES" else "ask"
        api_price = price if side == "YES" else round(1 - price, 4)
    return {
        "strategy": sid, "order": order, "why": why,
        "ticker": c["ticker"], "kind": c["kind"], "game_id": g["id"],
        "matchup": f"{g['away']} @ {g['home']}", "kickoff": g["kickoff"],
        "description": markets.describe(c, g["home"], g["away"]),
        "team": c["team"], "strike": c["strike"], "volume": c["volume"],
        "side": side, "price": round(price, 4), "p": p, "phi": phi, "ev": p / k - 1, "edge": p - k,
        "book_side": book_side, "api_price": api_price, "size": size, "fee_rate": fee_rate,
        "min_ev": cfg["min_ev"], "min_edge": cfg["min_edge"], "min_price": cfg["min_price"],
        "max_price": cfg["max_price"], "stake_mult": cfg["stake_mult"], "needs_model": needs_model,
        "book_p": c.get("book_p") if side == "YES" else (1 - c["book_p"] if c.get("book_p") is not None else None),
        "poly_p": c.get("poly_p") if side == "YES" else (1 - c["poly_p"] if c.get("poly_p") is not None else None),
        "mid": mid(c),
        # snapshot of every signal for the side bought, stored with the order (expectation at entry)
        "signals": {k: round(v if side == "YES" else 1 - v, 4) for k, v in signals(c, env).items()},
    }


def take_sides(sid, cfg, env, c, p_yes, why, needs_model=False):
    out = []
    if c["yes_ask"] and 0 < c["yes_ask"] < 1:
        out.append(candidate(sid, cfg, env, c, "YES", c["yes_ask"], p_yes, env["fee_take"], "take", why,
                             size=c["yes_ask_size"], needs_model=needs_model))
    if c["yes_bid"] and 0 < c["yes_bid"] < 1:
        out.append(candidate(sid, cfg, env, c, "NO", round(1 - c["yes_bid"], 4), 1 - p_yes, env["fee_take"], "take",
                             why, size=c["yes_bid_size"], needs_model=needs_model))
    return out


def hours_to(kickoff):
    ko = datetime.fromisoformat(kickoff.replace("Z", "+00:00"))
    return max((ko - datetime.now(timezone.utc)).total_seconds() / 3600, 0)


# ------------------------------------------------------------------ strategies
def run_ev_model(cfg, env):
    out = []
    for c in env["contracts"].values():
        p = env["model_p"].get(c["ticker"])
        if p is not None:
            out += take_sides("ev_model", cfg, env, c, p, "model probability", needs_model=True)
    return out


def calibrated(c, env, cfg):
    """-> (p, label). Fitted curve from the calibration study when available and enabled, else the slope."""
    m = mid(c)
    if m is None:
        return None, None
    h = hours_to(env["games"][c["game_id"]]["kickoff"])
    if cfg.get("use_fit", 1):
        ab = calibration.curve(h, c["kind"])
        if ab:
            a, b = ab
            if (a, b) == (0.0, 1.0):
                return m, "study: no bias that holds out of sample"
            return sigmoid(a + b * logit(m)), f"fitted a {a:+.2f} b {b:.2f} @ {h:.0f}h"
    full = cfg["horizon_h"] <= 0 or h >= cfg["horizon_h"]
    scale = 1.0 if full else h / cfg["horizon_h"]
    if cfg.get("form", 0):
        a, psi = scale * cfg.get("mz_alpha", -0.0174), scale * cfg.get("mz_psi", 0.034)
        return calibration.mz_prob(m, a, psi), f"Mincer-Zarnowitz a {a * 100:+.2f}c psi {psi:.3f}"
    slope = 1 + (cfg["slope"] - 1) * scale
    return sigmoid(slope * logit(m)), f"slope {slope:.2f}"


def run_longshot(cfg, env):
    out = []
    for c in env["contracts"].values():
        p_cal, how = calibrated(c, env, cfg)
        if p_cal is None:
            continue
        mp = env["model_p"].get(c["ticker"])
        w = cfg["model_weight"] if mp is not None else 0
        p = (1 - w) * p_cal + w * (mp or 0)
        why = f"mid {mid(c):.2f} -> calibrated {p_cal:.3f} ({how})"
        sides = make_sides("longshot", cfg, env, c, p, why, needs_model=w > 0) if cfg.get("make") else \
            take_sides("longshot", cfg, env, c, p, why, needs_model=w > 0)
        for o in sides:
            if cfg["no_only"] and o["side"] != "NO":
                continue
            out.append(o)
    return out


def make_sides(sid, cfg, env, c, p_yes, why, needs_model=False):
    """Resting (maker) candidates: buy YES with a bid at best bid + improve (below the ask); buy NO with a YES
    ask at best ask - improve (above the bid). Maker fee; the engine cancels / re-prices them like the maker's."""
    out = []
    bid, ask = c.get("yes_bid"), c.get("yes_ask")
    if not bid or not ask or ask - bid < 0.01 - 1e-9:
        return out
    imp = cfg.get("improve", 0)
    yes_px = round(min(bid + imp, ask - 0.01), 2)
    if 0.01 <= yes_px < ask:
        out.append(candidate(sid, cfg, env, c, "YES", yes_px, p_yes, env["fee_make"], "make", why,
                             book_side="bid", api_price=yes_px, needs_model=needs_model))
    ask_px = round(max(ask - imp, bid + 0.01), 2)
    if bid < ask_px <= 0.99:
        out.append(candidate(sid, cfg, env, c, "NO", round(1 - ask_px, 4), 1 - p_yes, env["fee_make"], "make", why,
                             book_side="ask", api_price=ask_px, needs_model=needs_model))
    return out


def logit_vol(ticker, window_h):
    """Realised belief volatility (logit units per sqrt(hour)) and the largest single move, from
    the engine's own scan history (kalshi_ticks)."""
    since = (datetime.now(timezone.utc) - timedelta(hours=window_h)).isoformat()
    rows = db.query("SELECT ts, bid, ask FROM kalshi_ticks WHERE ticker=? AND ts>=? ORDER BY ts", (ticker, since))
    pts = [(datetime.fromisoformat(r["ts"]), logit((r["bid"] + r["ask"]) / 2)) for r in rows if r["bid"] and r["ask"]]
    if len(pts) < 3:
        return None, 0.0, None
    ss, jump, jump_ts = 0.0, 0.0, None
    for (t0, x0), (t1, x1) in zip(pts, pts[1:]):
        d = x1 - x0
        ss += d * d
        if abs(d) > jump:
            jump, jump_ts = abs(d), t1
    hours = max((pts[-1][0] - pts[0][0]).total_seconds() / 3600, 1 / 60)
    return math.sqrt(ss / hours), jump, jump_ts


def maker_pause(gid, ticker, cfg, env):
    """Reason the maker should not quote this game/contract right now, or None."""
    g = env["games"].get(gid)
    if g and hours_to(g["kickoff"]) * 60 <= cfg["pre_kick_pause_min"]:
        return "inactives window"
    win = timedelta(minutes=cfg["news_pause_min"])
    now = datetime.now(timezone.utc)
    news = env.get("news", {}).get(gid)
    if cfg["news_pause_min"] and news and now - news < win:
        return "injury news"
    if cfg["book_move_pause"] and cfg["news_pause_min"]:
        hist = [x for x in env.get("hist", {}).get(ticker, []) if x[1] is not None and now - x[0] <= win]
        if len(hist) >= 2 and max(x[1] for x in hist) - min(x[1] for x in hist) >= cfg["book_move_pause"]:
            return "sportsbook move"
    return None


def run_maker(cfg, env):
    out = []
    lcfg = settings()["longshot"]   # the recalibrated mid uses the longshot strategy's slope settings
    for c in env["contracts"].values():
        bid, ask = c["yes_bid"], c["yes_ask"]
        if not bid or not ask or ask - bid < 0.02:     # need room to rest inside (or at) the spread
            continue
        if cfg["use_model"]:
            fair = env["model_p"].get(c["ticker"])
        else:
            fair, _ = calibrated(c, env, lcfg)
        if fair is None or maker_pause(c["game_id"], c["ticker"], cfg, env):
            continue
        sigma, jump, jump_ts = logit_vol(c["ticker"], cfg["vol_window_h"])
        if jump_ts and jump >= cfg["jump_logit"] and \
                datetime.now(timezone.utc) - jump_ts < timedelta(minutes=cfg["jump_cool_min"]):
            continue
        vol_edge = cfg["vol_mult"] * (sigma or 0) * fair * (1 - fair) * math.sqrt(cfg["ttl_min"] / 60)
        need = cfg["min_edge"] + vol_edge
        note = None
        if cfg["use_model"]:
            fair, note = check_edge(c, fair, env, cfg)      # before quoting: the resting price is set from it
        why = f"fair {fair:.3f}; vol edge {vol_edge * 100:.1f}c" + ("" if sigma is not None else " (no vol history yet)") + \
            (f" · {note}" if note else "")
        # buy YES: rest a bid at most best bid + improve, below the ask, and at least `need` under fair
        quoted = {**cfg, "edge_check": 0}                   # already applied to fair
        yes_px = math.floor(min(bid + cfg["improve"], ask - 0.01, fair - need) * 100 + 1e-9) / 100
        if yes_px >= 0.01 and yes_px >= bid - 1e-9:
            o = candidate("maker", quoted, env, c, "YES", yes_px, fair, env["fee_make"], "make", why,
                          book_side="bid", api_price=yes_px, needs_model=bool(cfg["use_model"]))
            o["min_edge"] = need
            out.append(o)
        # buy NO: rest a YES ask at least best ask - improve, above the bid; NO cost = 1 - that price
        ask_px = math.ceil(max(ask - cfg["improve"], bid + 0.01, fair + need) * 100 - 1e-9) / 100
        if ask_px <= 0.99 and ask_px <= ask + 1e-9:
            o = candidate("maker", quoted, env, c, "NO", round(1 - ask_px, 4), 1 - fair, env["fee_make"], "make", why,
                          book_side="ask", api_price=ask_px, needs_model=bool(cfg["use_model"]))
            o["min_edge"] = need
            out.append(o)
    return out


def pool(sig, weights):
    """Weighted log-odds pooling. -> (p, used {name: (p, w)}) or (None, {})."""
    used = {k: (v, weights[k]) for k, v in sig.items() if weights.get(k, 0) > 0}
    tw = sum(w for _, w in used.values())
    if not used or tw <= 0:
        return None, {}
    return sigmoid(sum(w * logit(v) for v, w in used.values()) / tw), used


def run_combo(cfg, env):
    out = []
    weights = {k: cfg["w_" + k] for k in SIGNALS}
    env["_book_max_age_min"] = cfg["book_max_age_min"]
    env.pop("_signals", None)   # book freshness may differ from the default used by other strategies
    for c in env["contracts"].values():
        sig = signals(c, env)
        p, used = pool(sig, weights)
        if p is None or len(used) < cfg["min_signals"]:
            continue
        brief = ", ".join(f"{k} {v:.3f}" for k, (v, _) in used.items())
        for o in take_sides("combo", cfg, env, c, p, "", needs_model="model" in used or "books" in used):
            k_all = o["price"] + markets.fee(100, o["price"], o["fee_rate"]) / 100
            votes = {k: (v if o["side"] == "YES" else 1 - v) for k, (v, _) in used.items() if k not in ANCHORS}
            agree = sum(1 for v in votes.values() if v > k_all)
            disagree = sum(1 for v in votes.values() if v < o["price"])
            if agree < cfg["min_agree"] or disagree > cfg["max_disagree"]:
                continue
            o["why"] = f"pooled {p:.3f} (YES) from {brief}; {agree}/{len(votes)} agree, {disagree} against"
            out.append(o)
    return out


def run_lstm(cfg, env):
    """LSTM game model: prices with the paper's F at the sportsbook line shifted by the predicted miss);
    every candidate carries the entry window and the execute flag, which the engine's check() enforces."""
    out = []
    est = env.get("lstm") or {}
    for c in env["contracts"].values():
        gid = c["game_id"]
        mu, mk = est.get(gid), env["market"].get(gid) or {}
        if not mu or mk.get("F") is None or not mk.get("fetched_at"):
            continue
        if datetime.now(timezone.utc) - datetime.fromisoformat(mk["fetched_at"]) > timedelta(minutes=cfg["book_max_age_min"]):
            continue
        total = c["kind"] == "total"
        d = mu["d_total"] if total else mu["d_margin"]
        if abs(d) < (cfg["min_total_gap"] if total else cfg["min_spread_gap"]) or (total and mk.get("Ft") is None):
            continue
        g = env["games"][gid]
        sm, tm, s, tau = mk["sm"], mk["tm"], mk["s"], mk["tau"]
        p = markets.yes_probability(c, g["home"], lambda x: sm.cdf(x, s, mu["d_margin"]),
                                    (lambda x: tm.cdf(x, tau, mu["d_total"])) if tau is not None else None)
        p0 = markets.yes_probability(c, g["home"], mk["F"], mk.get("Ft"))
        if p is None or p0 is None or abs(p - p0) < 1e-6:
            continue
        why = (f"LSTM: total {mu['total']:.1f} vs {tau:g} ({d:+.1f})" if total else
               f"LSTM: {g['home']} margin {mu['margin']:+.1f} vs line {s:+g} ({d:+.1f}); "
               f"{mu['winner']} wins {max(mu['home_win_p'], 1 - mu['home_win_p']) * 100:.0f}%")
        favoured = "YES" if p > p0 else "NO"
        for o in take_sides("lstm", cfg, env, c, p, why):
            if o["side"] != favoured:
                continue
            p0_side = p0 if o["side"] == "YES" else 1 - p0
            if cfg["model_edge_only"] and p0_side - (o["p"] - o["edge"]) >= cfg["min_edge"]:
                continue
            o.update(execute=bool(cfg["execute"]), enter_within_min=cfg["entry_min"], cutoff_min=cfg["last_entry_min"])
            out.append(o)
    return out


def hold_to_settle(sid):
    """Strategies whose positions skip the global take-profit / stop-loss."""
    if sid in INPLAY_IDS:     # the in-game loops close and reverse their own positions
        return True
    return sid == "lstm" and bool(settings()[sid].get("hold_to_settle", 1))


RUNNERS = {"ev_model": run_ev_model, "longshot": run_longshot, "maker": run_maker, "lstm": run_lstm,
           "combo": run_combo}

# removed strategies: their past orders and trades keep a readable name
RETIRED = {"book_gap": "Sportsbook leads Kalshi (removed)", "lead_lag": "Measured lead-lag (removed)",
           "flow": "Large-trade order flow (removed)", "matchup": "Personnel matchup (removed)"}


def name(sid):
    """Display name of a strategy id, removed ones included; '' for none."""
    if not sid:
        return ""
    return STRATEGIES.get(sid, {}).get("name") or RETIRED.get(sid, sid)


def generate(env, only_enabled=True):
    st = settings()
    env["_longshot_cfg"] = st["longshot"]
    out, errors = [], {}
    for sid, fn in RUNNERS.items():
        if only_enabled and not st[sid]["enabled"]:
            continue
        try:
            out += fn(st[sid], env)
        except Exception as e:  # noqa: BLE001
            errors[sid] = f"{type(e).__name__}: {e}"
    return out, errors
