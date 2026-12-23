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
  book_gap     Ng, Peng, Tao & Zhou, "Price Discovery and Trading in Modern Prediction Markets":
               the deeper venue leads and the lagging one catches up. For NFL the sportsbook consensus is
               the deep market, so Kalshi prices that lag it are the trade.
  lead_lag     Book-gap trading gated by this app's own measurement (leadlag.py): only while the sportsbooks have
               been measured to lead Kalshi and buying the gap has paid, sell after the measured holding time.
  flow         Ng et al.: net order imbalance from LARGE trades predicts subsequent returns.
  matchup      Personnel matchup model (model/matchup.py): unit-vs-unit EPA ratings, the starting QB and injured
               players' production predict how far the result lands from the sportsbook spread / total; contracts
               are priced with the paper's line-conditional F shifted by that miss and held to settlement.
  lstm         The Trading_Strategies stacked-LSTM network trained on NFL team / player game sequences
               (model/lstm.py) predicts the miss against the spread and total; entered a set number of minutes
               before kickoff and held to settlement; an execute flag lets it only list trades.
  inplay       In-game networks (model/inplay.py): play-by-play state network + Monte Carlo of the rest of the game,
               a meta network over the live price and the other strategies' calls; opens, closes and reverses
               moneyline / spread / total positions during the game with Monte-Carlo-chosen thresholds.
  inplay_gbt / inplay_rf / inplay_tree   The same in-game loop with gradient boosted trees, a random forest or
               one regression tree in place of the meta network (model/trees.py).
  combo        Combines the signals above: weighted log-odds pooling of the model, sportsbook, Polymarket,
               calibrated-Kalshi and order-flow probabilities, plus a vote (how many independent signals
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
from ..model import tuning
from . import calibration, edgecheck, leadlag, markets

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
        "name": "Model EV (Dmochowski 2023)",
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
    "book_gap": {
        "name": "Sportsbook leads Kalshi",
        "cite": "Ng, Peng, Tao & Zhou (SSRN 5331995)",
        "summary": "Uses only the sportsbook consensus (de-vigged moneyline, or the paper's F(m|s) at the "
                   "consensus line for spreads and totals) as the leading price. Buys on Kalshi when Kalshi "
                   "lags it by more than the gap. Requires fresh sportsbook data and enough Kalshi volume. "
                   "The paper finds lead-lag is strongest when the leading market is liquid.",
        "order": "take", "default_on": False,
        "params": {
            **_c(min_ev=0.02, min_edge=0.03),
            "max_age_min": dict(d=60, lo=5, hi=1440, step=5, label="Sportsbook odds no older than (min)"),
            "min_volume": dict(d=500, lo=0, hi=1e6, step=100, label="Min Kalshi contract volume"),
            "lead_window_min": dict(d=0, lo=0, hi=1440, step=5, label="Lead-lag trigger window (min, 0 = off)",
                                    help="only trade when the sportsbook probability moved within this window and "
                                         "Kalshi has not caught up. Resolution is limited by how often odds refresh"),
            "lead_min_move": dict(d=0.03, lo=0, hi=0.5, step=0.005, label="Lead-lag: min sportsbook move"),
            "lead_catch": dict(d=0.5, lo=0, hi=1, step=0.05, label="Lead-lag: Kalshi moved less than this share of it"),
        },
    },
    "lead_lag": {
        "name": "Measured lead-lag",
        "cite": "Measured on this app's own scan history; Ng, Peng, Tao & Zhou (SSRN 5331995)",
        "summary": "Measures, from the app's own minute-by-minute Kalshi scans next to the sportsbook consensus, "
                   "whether Kalshi follows the sportsbooks after their odds move, and what buying the gap would have "
                   "made after fees at holding times of 5 to 120 minutes (game winners, spreads and totals "
                   "separately, before kickoff, last 4 days). Right after a sportsbook update it buys the Kalshi side "
                   "that is cheaper than the books by at least the minimum edge after fees, then sells after the "
                   "most profitable holding time measured, or as soon as Kalshi has caught up. It trades a kind only "
                   "while the measurement says the sportsbooks lead and the gap has paid.",
        "order": "take", "default_on": False,
        "params": {
            **_c(min_ev=0.02, min_edge=0.03),
            "require_lead": dict(d=1, lo=0, hi=1, step=1, label="Only while measured: sportsbooks lead (1 = yes)",
                                 help="0 = trade the gap whatever the measurement says (to test it in paper)"),
            "max_age_min": dict(d=30, lo=1, hi=720, step=1, label="Sportsbook update no older than (min)"),
            "min_move": dict(d=0.01, lo=0.001, hi=0.2, step=0.001, label="Book move that counts as an update (prob)"),
            "min_trades": dict(d=10, lo=1, hi=1000, step=1, label="Test trades needed for a holding time"),
            "refresh_min": dict(d=60, lo=10, hi=1440, step=5, label="Re-measure every (min)"),
            "hold_min": dict(d=0, lo=0, hi=1440, step=5, label="Hold for (min, 0 = measured best)"),
            "default_hold_min": dict(d=30, lo=1, hi=1440, step=5, label="Hold when nothing is measured yet (min)"),
            "exit_on_catch_up": dict(d=1, lo=0, hi=1, step=1, label="Sell early once Kalshi caught up (1 = yes)"),
            "min_volume": dict(d=0, lo=0, hi=1e6, step=100, label="Min Kalshi contract volume"),
        },
    },
    "flow": {
        "name": "Large-trade order flow",
        "cite": "Ng, Peng, Tao & Zhou (SSRN 5331995)",
        "summary": "Reads recent Kalshi trades. When large prints (at least N contracts) are lopsidedly buying "
                   "one side, it follows them. The paper finds big-trade order imbalance predicts subsequent "
                   "returns. Assumes the price keeps drifting by the given amount. By default it also needs "
                   "the EV model not to disagree.",
        "order": "take", "default_on": False,
        "params": {
            **_c(min_ev=0.01, min_edge=0.01),
            "lookback_min": dict(d=30, lo=5, hi=720, step=5, label="Look back (min)"),
            "big_size": dict(d=250, lo=1, hi=1e5, step=10, label="Large trade = at least (contracts)"),
            "min_imbalance": dict(d=0.6, lo=0.1, hi=1, step=0.05, label="Min imbalance |buy-sell|/total"),
            "min_big_volume": dict(d=1000, lo=0, hi=1e6, step=100, label="Min large-trade volume"),
            "drift": dict(d=0.03, lo=0, hi=0.2, step=0.005, label="Expected follow-through ($)",
                          help="p = mid + drift x imbalance"),
            "max_markets": dict(d=25, lo=1, hi=200, step=1, label="Markets checked per scan (by volume)"),
            "model_agree": dict(d=1, lo=0, hi=1, step=1, label="Require model not to disagree (1 = yes)"),
        },
    },
}

STRATEGIES["matchup"] = {
    "name": "Personnel matchup (hold to settlement)",
    "cite": "nflverse play-by-play EPA via nflreadpy; Dmochowski (2023) line-conditional distribution",
    "summary": "Rates every unit from games already played (pass and rush offence vs the opponent's pass and rush "
               "defence in EPA per play, sack rates, turnovers, pace), the starting QB's own form against the QBs "
               "behind the team's recent numbers, and the production of players ruled out (ESPN and insider "
               "reports). A ridge regression, fit season by season on earlier seasons only, predicts how far the "
               "result lands from the sportsbook spread and total. Contracts are priced with the paper's "
               "line-conditional distribution at the sportsbook line shifted by that miss; it buys only the side "
               "the matchup favours, and only when the predicted miss is at least the minimum gap. Positions are "
               "held to settlement (no take-profit / stop-loss unless you set one on the position). "
               "Backtest (Dec 2026): out of sample 2014-2026 (3,502 games) the predicted miss had no relation to "
               "the real one (correlation -0.02 spreads, -0.01 totals; ATS 47-53% at every threshold vs 52.4% "
               "break-even), and the stats-only margin is a worse forecast than the closing line (MAE 10.3 vs 9.9). "
               "At Kalshi prices held to settlement (2025-26, this rule exactly: |miss| >= 1 pt, the edge created by "
               "the matchup alone) it returned -8.3% per $1 on 600 contracts in 95 games 2 h before kickoff and "
               "-15.3% 24 h before (wide intervals, neither positive). The market already prices this information: "
               "off by default.",
    "order": "take", "default_on": False,
    "params": {
        **_c(min_ev=0.03, min_edge=0.03),
        "min_spread_gap": dict(d=1.0, lo=0, hi=10, step=0.25, label="Min predicted spread miss (points)",
                               help="game-winner and spread contracts: |predicted result - sportsbook line|"),
        "min_total_gap": dict(d=1.0, lo=0, hi=10, step=0.25, label="Min predicted total miss (points)"),
        "book_max_age_min": dict(d=180, lo=5, hi=1440, step=5, label="Sportsbook line no older than (min)",
                                 help="the line the miss is measured from"),
        "hold_to_settle": dict(d=1, lo=0, hi=1, step=1, label="Hold to settlement (1 = yes)",
                               help="1 = the global take-profit / stop-loss is ignored for these positions"),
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
    "cite": "Model + Ng et al. (books, flow) + Polymarket + calibrated Kalshi",
    "summary": "Combines the other strategies' signals for each contract into one probability by weighted "
               "log-odds pooling: model, sportsbook consensus, Polymarket, the calibrated Kalshi mid (an anchor "
               "that pulls toward the market) and, optionally, large-trade order flow. A weight of 0 drops a "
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
        "w_flow": dict(d=0.0, lo=0, hi=5, step=0.1, label="Weight: large-trade order flow",
                       help="uses the order-flow strategy's settings; > 0 fetches recent trades (slower scans)"),
        "book_max_age_min": dict(d=60, lo=5, hi=1440, step=5, label="Sportsbook / Polymarket prices no older than (min)"),
        "min_signals": dict(d=2, lo=1, hi=5, step=1, label="Min signals present (anchor included)"),
        "min_agree": dict(d=2, lo=0, hi=4, step=1, label="Min voting signals showing an edge",
                          help="a signal agrees when its own probability for the side beats the all-in cost"),
        "max_disagree": dict(d=0, lo=0, hi=4, step=1, label="Max voting signals saying overpriced",
                             help="a signal disagrees when its probability is below the price paid"),
    },
}

# strategies whose probability comes from the sportsbook line or a model that shifts it: count only the proven part of
# their disagreement with Kalshi. Not lead_lag (sells within the hour, has its own test), longshot or flow (they start
# from Kalshi's price), nor the in-game models.
EDGE_CHECKED = ("ev_model", "maker", "book_gap", "matchup", "lstm", "combo")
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
                    "enabled": st[sid]["enabled"], "items": items,
                    "status": leadlag.status(st[sid], tuning.get()["kalshi_fee_rate"]) if sid == "lead_lag" else None})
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


SIGNALS = ("model", "books", "poly", "market", "flow")
# market prices pooled as anchors but given no vote. Polymarket's NFL prices sit within about half a cent of Kalshi's
# (550+ games, 2025-26), so like the Kalshi mid it is below the ask nearly always and would veto almost every trade.
ANCHORS = ("market", "poly")
SIGNAL_NAMES = {"model": "EV model", "books": "Sportsbooks", "poly": "Polymarket", "market": "Kalshi (calibrated)",
                "flow": "Order flow"}


def signals(c, env):
    """Every available independent estimate of P(YES) for a contract, cached per scan.
    books needs the sportsbook odds to be fresh; flow only appears once trades were read this scan."""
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
    f = env.get("flow", {}).get(c["ticker"])
    if f:
        out["flow"] = f["p"]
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


def run_book_gap(cfg, env):
    out = []
    now = datetime.now(timezone.utc)
    for c in env["contracts"].values():
        mk = env["market"].get(c["game_id"])
        if not mk or not mk.get("fetched_at") or c["volume"] < cfg["min_volume"]:
            continue
        age = now - datetime.fromisoformat(mk["fetched_at"])
        if age > timedelta(minutes=cfg["max_age_min"]):
            continue
        g = env["games"][c["game_id"]]
        if c["kind"] == "game" and mk.get("home_prob"):
            p = mk["home_prob"] if c["team"] == g["home"] else 1 - mk["home_prob"]
        else:
            p = markets.yes_probability(c, g["home"], mk["F"], mk["Ft"]) if mk.get("F") else None
        if p is None:
            continue
        why = f"sportsbook consensus {p:.3f} ({int(age.total_seconds() // 60)} min old)"
        if cfg["lead_window_min"]:
            # lead-lag (Ng et al.): the books moved within the window and Kalshi has not followed
            hist = [x for x in env.get("hist", {}).get(c["ticker"], [])
                    if x[1] is not None and x[2] is not None and now - x[0] <= timedelta(minutes=cfg["lead_window_min"])]
            m = mid(c)
            if not hist or m is None:
                continue
            d_book, d_kal = p - hist[0][1], m - hist[0][2]
            if abs(d_book) < cfg["lead_min_move"] or d_kal * d_book > cfg["lead_catch"] * d_book * d_book:
                continue
            why += f"; books moved {d_book * 100:+.1f}c, Kalshi {d_kal * 100:+.1f}c"
            for o in take_sides("book_gap", cfg, env, c, p, why):
                if (o["side"] == "YES") == (d_book > 0):    # only in the direction of the move
                    out.append(o)
            continue
        out += take_sides("book_gap", cfg, env, c, p, why)
    return out


def flow_signal(c, cfg, env, since):
    """Large-trade imbalance for one contract over the look-back, cached per scan in env["flow"].
    -> {"imb", "yes", "no", "p"} or None (no data / not enough large volume)."""
    cache = env.setdefault("flow", {})
    if c["ticker"] in cache:
        return cache[c["ticker"]]
    m = mid(c)
    res = None
    if m is not None:
        try:
            trades = markets.fetch_trades(c["ticker"], since)
        except Exception:  # noqa: BLE001 - one market failing should not stop the scan
            trades = None
        if trades is not None:
            buy_yes = sum(t["count"] for t in trades if t["count"] >= cfg["big_size"] and t["taker_side"] == "yes")
            buy_no = sum(t["count"] for t in trades if t["count"] >= cfg["big_size"] and t["taker_side"] == "no")
            tot = buy_yes + buy_no
            if tot >= max(cfg["min_big_volume"], 1e-9):
                imb = (buy_yes - buy_no) / tot
                res = {"imb": imb, "yes": buy_yes, "no": buy_no, "p": min(max(m + cfg["drift"] * imb, 0.01), 0.99)}
    cache[c["ticker"]] = res
    env.get("_signals", {}).pop(c["ticker"], None)   # refresh the signal snapshot to include flow
    return res


def _flow_scan(cfg, env):
    since = int((datetime.now(timezone.utc) - timedelta(minutes=cfg["lookback_min"])).timestamp())
    ranked = sorted(env["contracts"].values(), key=lambda c: -(c["volume"] or 0))[:int(cfg["max_markets"])]
    return [(c, flow_signal(c, cfg, env, since)) for c in ranked]


def run_flow(cfg, env):
    out = []
    for c, f in _flow_scan(cfg, env):
        if not f or abs(f["imb"]) < cfg["min_imbalance"]:
            continue
        imb = f["imb"]
        why = f"large trades {f['yes']:.0f} YES / {f['no']:.0f} NO in {cfg['lookback_min']:.0f} min (imbalance {imb:+.2f})"
        want = "YES" if imb > 0 else "NO"
        mp = env["model_p"].get(c["ticker"])
        for o in take_sides("flow", cfg, env, c, f["p"], why):
            if o["side"] != want:
                continue
            if cfg["model_agree"] and mp is not None:
                mp_side = mp if want == "YES" else 1 - mp
                if mp_side < o["price"]:          # model says this side is overpriced at the ask
                    continue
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
    if weights["flow"] > 0:
        _flow_scan(settings()["flow"], env)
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


def run_matchup(cfg, env):
    """Price each contract at the sportsbook line shifted by the matchup model's predicted miss; buy only the side
    the shift favours (the edge must come from the matchup, not from Kalshi lagging the books)."""
    out = []
    est = env.get("matchup") or {}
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
        why = (f"matchup: total {d:+.1f} pts vs {tau:g} ({mu['why_total']})" if total else
               f"matchup: {g['home']} margin {d:+.1f} pts vs line {s:+g} ({mu['why_spread']})")
        favoured = "YES" if p > p0 else "NO"
        for o in take_sides("matchup", cfg, env, c, p, why):
            p0_side = p0 if o["side"] == "YES" else 1 - p0
            cost = o["p"] - o["edge"]                       # all-in cost per contract
            # the matchup must create the edge: at the sportsbook line alone this side would not clear min edge
            if o["side"] == favoured and p0_side - cost < cfg["min_edge"]:
                out.append(o)
    return out


def run_lstm(cfg, env):
    """LSTM game model: same pricing as matchup (paper's F at the sportsbook line shifted by the predicted miss);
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
    return sid in ("matchup", "lstm") and bool(settings()[sid].get("hold_to_settle", 1))


def run_lead_lag(cfg, env):
    r = leadlag.refresh(cfg, env["fee_take"])        # re-measures in the background when due
    out = []
    for c in env["contracts"].values():
        if c.get("book_p") is None or (c["volume"] or 0) < cfg["min_volume"]:
            continue
        ok, v = leadlag.tradable(c["kind"], cfg, r)
        if not ok:
            continue
        age = leadlag.book_age_min(c, env)
        if age is None or age > cfg["max_age_min"]:
            continue
        hold = leadlag.hold_minutes(cfg, c["kind"], r)
        why = (f"books {c['book_p']:.3f}, updated {age:.0f} min ago; measured: {v['leader'] if v else 'not yet'}; "
               f"hold {hold:g} min")
        for o in take_sides("lead_lag", cfg, env, c, c["book_p"], why):
            o["hold_min"] = hold
            out.append(o)
    return out


RUNNERS = {"ev_model": run_ev_model, "longshot": run_longshot, "maker": run_maker,
           "book_gap": run_book_gap, "lead_lag": run_lead_lag, "flow": run_flow, "matchup": run_matchup,
           "lstm": run_lstm,
           "combo": run_combo}   # combo last: reuses flow reads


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
