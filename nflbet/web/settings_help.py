"""Explanations for every setting in the app.

One place for the text: `tip()` gives the short hover tooltip shown next to each input, and the /help page
renders the detailed explanation of every setting, grouped by the page it lives on. Labels and defaults are
read from the registries (model tuning, strategies, trading limits) so they cannot drift from the inputs.

Each entry: key -> (tip, detail). `tip` is one sentence; `detail` says what the setting does, how the code
uses it, and what raising or lowering it changes.
"""
from ..model import tuning

# ------------------------------------------------------------------ Live trading: limits & sizing
LIMITS = {
    "stake": ("Most you spend on one trade, fees included. With Kelly sizing this is the cap.",
              "Each order buys as many contracts as fit in this many dollars (price plus Kalshi fee). A strategy's "
              "stake multiplier scales it per strategy. With Kelly sizing the Kelly amount is used instead, but never "
              "more than this. Raise it to trade larger; the per-game and total exposure limits still apply."),
    "sizing": ("Fixed: spend the stake every trade. Kelly: size by edge and current equity.",
               "Fixed spends the stake (× the strategy multiplier) on every qualifying trade, whatever the edge. "
               "Fractional Kelly stakes f* × fraction × equity, where f* = (p − k)/(1 − k) for a contract that costs "
               "k all-in and wins with probability p. Bigger edges get bigger stakes, and stakes shrink as equity "
               "falls. Kelly is only as good as p: an overconfident model over-bets, which is why a fraction is used."),
    "kelly_fraction": ("Share of full Kelly to bet: 0.25 = quarter Kelly.",
                       "Full Kelly maximises long-run growth only if p is exactly right; with estimation error it is "
                       "far too aggressive. Betting a fraction λ of Kelly is the same as full Kelly on a belief "
                       "shrunk toward the market price (Beygelzimer, Langford & Pennock), so λ is how much you trust "
                       "the edge. 0.1–0.3 is typical. Only used when sizing is Kelly."),
    "max_per_game": ("Most money open on one game, across all of its contracts.",
                     "Adds the cost of positions held plus resting maker orders for the game. Outcomes in one game "
                     "are highly correlated (a blowout moves every spread and the total), so this is the main "
                     "concentration limit."),
    "max_total": ("Most money open across all games at once.",
                  "Total cost of open positions plus the money reserved by resting orders. New orders are sized down "
                  "or skipped once this is reached."),
    "daily_loss_limit": ("Auto-trading stops if equity falls this much since the start of the day (ET).",
                         "Equity is cash plus positions marked at the bid. When the drop since midnight Eastern "
                         "reaches this amount, auto-trading switches off and a halt reason is shown. Open positions "
                         "are kept; you can still close them or turn auto back on."),
    "max_drawdown": ("Auto-trading stops if equity falls this far below its peak (0 = off).",
                     "The peak is measured from when auto-trading was last switched on. This catches a slow bleed "
                     "across several days that the daily limit misses. Prediction Arena (2026) found AI traders "
                     "losing steadily on Kalshi, which is why a hard stop is on by default."),
    "max_positions_per_game": ("Most separate contracts held (or resting) on one game.",
                               "Counts held positions, resting orders and orders placed in the same cycle. Stops "
                               "several strategies, or several strikes, from piling onto one game."),
    "max_spread": ("Skip taking a contract whose bid/ask spread is wider than this ($).",
                   "A wide spread means a thin, noisy market and a large cost to get in and out. Diercks, Katz & "
                   "Wright (2026) find Kalshi prices are least reliable in illiquid markets. Applies to orders that "
                   "take liquidity; maker orders rest inside the spread and are exempt."),
    "min_volume": ("Skip contracts that have traded fewer than this many contracts.",
                   "Low-volume contracts have stale or easily moved prices. 0 = no filter. The Sportsbook-leads "
                   "strategy has its own, usually higher, volume minimum."),
    "cutoff_min": ("No new orders this many minutes before kickoff; resting orders are cancelled.",
                   "The model is pre-game only, and prices just before settlement are where distortion and "
                   "manipulation concentrate (Dai, Jia & Yu, 2026). Resting maker orders are cancelled once inside "
                   "this window."),
    "maker_first_sec": ("Every opening order rests as a maker limit order for this long (at least 60 s) before any taker step.",
                        "Every new position, from every strategy and from manual buys, first goes in as a post-only "
                        "limit order one cent inside the spread (never above the price the strategy accepted), so it "
                        "can only fill as the maker: no spread paid and the maker fee instead of the 0.07 taker fee. "
                        "After this many seconds whatever is unfilled is cancelled and bought at the market, only if "
                        "the strategy's probability (re-read now when it still lists the contract) still gives a "
                        "positive expected profit after the taker fee at the current price; otherwise it is left. "
                        "If the strategy's signal changes before a fill (it drops that side, or its probability no "
                        "longer clears its own minimum EV / edge at the resting price; in-game: the model flips side "
                        "or loses its edge), the order is cancelled with no market buy. "
                        "Nothing is taken after kickoff for pre-game strategies, with auto-trading off, the kill "
                        "switch on, or the strategy / bet type switched off. The wait does not hold up other orders "
                        "(it is checked every 10 s). Paper mode simulates the same: a resting order fills once the "
                        "price reaches it. Closing orders never wait: they go at the market at once. Bürgi, Deng & "
                        "Whelan find makers lose far less than takers on Kalshi; on 479 NFL games takers lost 5.0% "
                        "and makers made 1.2%, money-weighted."),
    "max_stale_min": ("Model-based trades need a data refresh within this many minutes.",
                      "If the last full refresh (odds, injuries, weather) is older than this, strategies that use the "
                      "model or sportsbook prices stop trading. Model-free strategies still run."),
    "paper_bankroll": ("Starting cash for paper trading.",
                       "Paper equity = this + realised paper P&L − open cost + open positions at their bid. Changing "
                       "it does not erase paper history."),
    "exits": ("Automatic take-profit and stop-loss on the % return of each whole trade.",
              "Every cycle (about once a minute, and on Scan now) each open position's return is worked out as if "
              "it were closed now: selling every contract at the bid, minus the exit fee, against everything paid "
              "for those contracts including entry fees. When the return reaches the take-profit or falls to the "
              "stop-loss for the confirmation number of scans in a row, the app closes the whole position on its "
              "own: at the bid in paper, and in demo/live with an immediate-or-cancel reduce-only order that "
              "accepts at most the close slippage below the bid. Anything unfilled stays open and is retried next "
              "cycle. Exits run whether or not auto-trading is on, because they only reduce risk; they never run "
              "while the kill switch is on. The global rule applies to every position; any single position can "
              "override either leg, or switch it off, from 'exits' in the Open positions table. A per-position "
              "rule is forgotten once the position is closed."),
    "tp_type": ("On: close the trade when its % return reaches the take-profit level. Off: never.",
                "Return is on the trade as a whole, not per contract: $10 paid (price + fees) that would sell for "
                "$15 after the exit fee is +50%. Several fills in the same contract count as one trade."),
    "tp_value": ("Take-profit level in % return on the trade, e.g. 50 = close at +50%.",
                 "A contract can never be worth more than $1, so the most a trade can return is about "
                 "(1 − price) ÷ price: a 60¢ contract can gain about 66%, a 20¢ contract about 400%. A level above "
                 "that never fires before settlement."),
    "sl_type": ("On: close the trade when its % return falls to the stop-loss level. Off: never.",
                "Same return as take profit. Kalshi NFL prices can gap on injury news or in-game swings, and a stop "
                "sells at the bid after the move, so the realised loss can be well past the level."),
    "sl_value": ("Stop-loss level in % return on the trade, entered as a positive number: 30 = close at −30%.",
                 "At most 100. Tight stops on binary contracts tend to sell at the worst moment, because prices "
                 "wander a lot before the game resolves. Keep it wide, or rely on position size and the exposure "
                 "limits instead."),
    "exit_confirm": ("How many scans in a row the trigger must hold before closing.",
                     "1 = act on the first scan that meets the rule. 2 or more filters a one-tick dip or spike in a "
                     "thin book, at the cost of a minute or so of delay per extra scan."),
    "exit_in_game": ("Keep checking exits after kickoff while Kalshi still quotes the contract.",
                     "Kalshi markets keep trading during games. On: exits are checked in-game too, using Kalshi's "
                     "live bid. Off: exits stop at kickoff and positions ride to settlement. In-game prices move "
                     "fast, so a stop can fill well below its level."),
    "kinds": ("Which Kalshi markets to scan: game winner, spreads, totals.",
              "Unticked market types are not fetched or traded by any strategy. At least one must stay ticked."),
}

# ------------------------------------------------------------------ Strategies (Tuning page)
COMMON = {
    "min_ev": ("Minimum expected profit per $1 staked, after fees.",
               "EV = p / k − 1, where k is the all-in cost per contract including the Kalshi fee. 0.03 means the "
               "strategy expects to make at least 3¢ per dollar. The check is repeated with the exact fee for the "
               "order size before anything is sent."),
    "min_edge": ("Minimum gap between the strategy's probability and the all-in cost per contract.",
                 "Edge = p − k in dollars per contract. EV favours cheap contracts (a 2¢ edge on a 10¢ contract is "
                 "20% EV), while edge is an absolute cushion against error in p. Both must be met."),
    "min_price": ("Never buy a contract cheaper than this.",
                  "Cheap longshots are where Kalshi's favourite-longshot bias and model error are largest. Raising "
                  "this keeps a strategy away from the tails."),
    "max_price": ("Never buy a contract dearer than this.",
                  "Expensive favourites risk a lot to win a little, and the fee is a larger share of the upside."),
    "stake_mult": ("Multiplies the global stake for this strategy's orders.",
                   "1 = the stake on the Live trading page. 0.5 halves it for a strategy you trust less; 0 means it "
                   "never sizes above zero. With Kelly sizing it scales the cap, not the Kelly amount."),
}
EDGE_CHECK = ("1 = count only the part of a disagreement with Kalshi that has shown up in past results.",
              "On every settled contract of the calibration study, the app measures how much of the gap between the "
              "sportsbook-based probability and Kalshi's price came true, by bet type and time to kickoff, less one "
              "standard error. The strategy then prices at Kalshi's mid plus that share of its own difference. On "
              "spreads the share has been 0: those trades lost money, so with the check on the strategy does not "
              "trade them. Set it to 0 to take the strategy's own probability at face value (try that in paper). The "
              "measured shares are in the Edge check table on the Tuning page and update with the calibration study.")

STRATEGY = {
    "longshot": {
        "slope": ("How strongly to correct the price for favourite-longshot bias (1 = none).",
                  "p = logistic(slope × logit(price)). Above 1 pushes cheap contracts down and favourites up. Used "
                  "only when 'Use the fitted calibration curve' is off or no study has been run. The study on "
                  "478 games found a slope of about 1.02 ± 0.08, which is no usable bias."),
        "horizon_h": ("Hours before kickoff at which the full bias applies; closer in it fades toward 1.",
                      "Le (2026) finds calibration improves as expiry nears. Between this and kickoff the slope "
                      "shrinks linearly to 1. 0 = full slope at all times."),
        "no_only": ("1 = only buy NO contracts.",
                    "Becker (2026) finds YES buyers overpay (an 'optimism tax'), so the NO side is where the bias is "
                    "said to pay."),
        "model_weight": ("Blend the EV model into the recalibrated price (0–1).",
                         "p = (1 − w) × calibrated price + w × model p. 0 keeps the strategy model-free."),
        "use_fit": ("1 = use the calibration study's fitted curve instead of the slope.",
                    "The study fits P(YES) = logistic(a + b·logit(mid)) by hours to kickoff and market type, and a "
                    "fit is used only where it beat raw prices on held-out games. Where nothing held up, the price "
                    "is taken at face value and this strategy will rarely trade."),
        "form": ("Which bias correction to use: 0 = logistic slope, 1 = linear Mincer–Zarnowitz.",
                 "Bürgi, Deng & Whelan ('Makers and Takers', GWU WP 2026-001) test prices with the regression "
                 "(won − price) = α + ψ × price. A negative α with a positive ψ is the favourite-longshot pattern: "
                 "cheap contracts win less often than their price, expensive ones more often. 1 uses p = price + α + ψ "
                 "× price. Both corrections are scaled down near kickoff by the horizon setting."),
        "mz_alpha": ("Mincer–Zarnowitz intercept α, in dollars.",
                     "The paper's estimate on 156,986 Kalshi YES prices is −1.736¢ (−0.0174). With ψ 0.034 the "
                     "correction crosses zero near 51¢: a 10¢ contract becomes 8.6%, a 90¢ contract 91.3%. The "
                     "calibration study on the Tuning page reports the NFL estimate. On 479 NFL games (2025–2026, "
                     "329,381 one-minute pre-game prices) it was α −0.49¢, ψ 0.017, Wald p 0.83: NFL pre-game "
                     "prices showed no bias that held up, so takers mostly lose the fee and spread."),
        "mz_psi": ("Mincer–Zarnowitz slope ψ.",
                   "The paper's estimate is 0.034 (Table 4); by year it ranges 0.021–0.048, smallest in 2025 (the bias "
                   "may be fading). 0 with α 0 = no correction."),
        "make": ("1 = rest a limit order at the bid instead of buying at the ask.",
                 "Bürgi, Deng & Whelan find takers average −31.5% and makers −9.6% across Kalshi, and that takers lose "
                 "after fees at every price, while makers buying at 50¢ and over earn about +2.6%. The bias alone is "
                 "smaller than the taker fee plus spread for favourites, so the fade is more likely to pay as a maker. "
                 "Orders are not guaranteed to fill, and fills come more often just before the price moves against "
                 "you. Resting orders get the same pauses as the maker strategy (inactives window, injury news)."),
        "improve": ("Maker mode: how far inside the best bid to rest the order ($).",
                    "0 joins the best price. Never crosses the spread."),
        "ttl_min": ("Maker mode: cancel an unfilled order after this many minutes.",
                    "Every scan also cancels it if the edge is gone or inside the kickoff cutoff."),
        "requote": ("Maker mode: re-price a resting order when the target price moves this much.",
                    "Smaller follows the book more closely but cancels and replaces more often."),
    },
    "maker": {
        "improve": ("How far inside the best bid/ask to rest the order ($).",
                    "0 joins the best price. Improving by a cent gets filled sooner but gives up a cent of edge. "
                    "Orders never cross the spread."),
        "requote": ("Re-price a resting order when its target moves this much.",
                    "Smaller keeps quotes tighter to fair value but cancels and replaces more often."),
        "ttl_min": ("Cancel an unfilled order after this many minutes.",
                    "Longer-lived quotes are more exposed to news. The volatility-based edge requirement grows with "
                    "the square root of this."),
        "max_resting": ("Most maker orders resting at once.", "Caps how much money resting orders reserve."),
        "vol_mult": ("Extra edge required per unit of recent price volatility.",
                     "Required edge = min edge + mult × σ × p(1 − p) × √(TTL hours), with σ the contract's realised "
                     "volatility in logit space (Dalen, 'Toward Black-Scholes for Prediction Markets'). A volatile "
                     "contract is more likely to fill you just before it moves against you. 0 = off."),
        "vol_window_h": ("Hours of price history used to measure volatility.",
                         "Taken from the engine's own scans (kalshi_ticks). Too short is noisy; too long misses "
                         "regime changes."),
        "jump_logit": ("A single move larger than this (in logit units) counts as a jump.",
                       "0.5 logit is roughly 50¢ → 62¢. After a jump the maker stops quoting that contract for the "
                       "cool-down."),
        "jump_cool_min": ("Minutes to stop quoting a contract after a jump.",
                          "Jumps usually mean news; quoting straight after invites traders who know more."),
        "use_model": ("Fair value from the EV model (1) or from the recalibrated Kalshi mid (0).",
                      "With 0 the maker is model-free and only earns the spread and rebate around the market's own "
                      "price."),
        "pre_kick_pause_min": ("Stop quoting this many minutes before kickoff.",
                               "Inactives come out about 90 minutes before kickoff. Resting quotes then are the "
                               "easiest to pick off (adverse selection, Bartlett & O'Hara)."),
        "news_pause_min": ("Stop quoting a game for this long after injury news.",
                           "Triggered by a QB status change or a player newly out, doubtful, questionable, on IR or "
                           "suspended, picked up at each data refresh. 0 = off."),
        "book_move_pause": ("Stop quoting when the sportsbook probability moved more than this within the "
                            "news window.",
                            "A sharp sportsbook move is news the Kalshi book may not have caught up with. 0 = off."),
    },
    "book_gap": {
        "max_age_min": ("Ignore sportsbook prices older than this many minutes.",
                        "Stale odds look like a gap that has already closed. Match this to how often odds refresh "
                        "(Settings → Pull odds every)."),
        "min_volume": ("Only trade Kalshi contracts with at least this much volume.",
                       "Ng, Peng, Tao & Zhou find lead-lag works when both markets are liquid."),
        "lead_window_min": ("Only trade right after the sportsbooks move (minutes; 0 = any gap).",
                            "On: the sportsbook probability must have moved by at least the minimum within this "
                            "window, and Kalshi must have moved less than the catch-up share. Trades only in the "
                            "direction of the move. Off: any gap past the thresholds is traded."),
        "lead_min_move": ("Minimum sportsbook move for the lead-lag trigger.", "In probability, e.g. 0.03 = 3 points."),
        "lead_catch": ("Kalshi must have moved less than this share of the sportsbook move.",
                       "0.5 = Kalshi has covered less than half the move, so there is still room to catch up."),
    },
    "lead_lag": {
        "require_lead": ("1 = trade a kind (game winners, spreads, totals) only while the measurement says the "
                         "sportsbooks lead Kalshi and buying the gap has paid after fees.",
                         "The measurement uses this app's own Kalshi scans next to the sportsbook consensus over the "
                         "last 4 days, before kickoff. 0 trades the gap whatever it says, which is useful only to test "
                         "it in paper."),
        "max_age_min": ("Only buy within this many minutes after the sportsbook probability last changed.",
                        "The lead is short-lived: once Kalshi has had time to react, the gap is usually gone. The "
                        "measurement applies the same rule, so its result is what this setting would have made."),
        "min_move": ("A sportsbook move at least this big (in probability) counts as an update in the who-leads test.",
                     "Smaller moves are mostly rounding in the odds and say little about who leads."),
        "min_trades": ("A holding time needs at least this many test trades before it can be called profitable.", ""),
        "refresh_min": ("How often the measurement is re-run in the background.", "It reads only the database."),
        "hold_min": ("Sell after this many minutes. 0 = use the holding time the measurement found most profitable.",
                     "The measurement tests 5, 15, 30, 60 and 120 minutes, after Kalshi's fees in and out."),
        "default_hold_min": ("Holding time used until the measurement has found a profitable one.", ""),
        "exit_on_catch_up": ("1 = sell early once Kalshi's mid has reached the books' probability.",
                             "The gap has closed, so there is nothing left to wait for."),
        "min_volume": ("Only trade Kalshi contracts with at least this much volume.", ""),
    },
    "flow": {
        "lookback_min": ("Minutes of recent Kalshi trades to read.", "Shorter reacts faster, longer is less noisy."),
        "big_size": ("A trade of at least this many contracts counts as 'large'.",
                     "Ng et al. find the imbalance of large trades, not all trades, predicts returns."),
        "min_imbalance": ("Minimum |buy YES − buy NO| ÷ total among large trades.",
                          "1 = every large trade on one side. Higher is a stronger, rarer signal."),
        "min_big_volume": ("Minimum total large-trade volume before acting.", "Avoids reading a single print as flow."),
        "drift": ("How far the price is expected to keep moving, scaled by imbalance.",
                  "p = mid + drift × imbalance. This is the strategy's whole edge, so set it from your CLV results."),
        "max_markets": ("How many contracts (by volume) to check each scan.",
                        "Each needs a call to Kalshi's trades API, so more makes scans slower."),
        "model_agree": ("1 = skip if the EV model says the side is overpriced.", "Filters flow that fights the model."),
    },
    "combo": {
        "w_model": ("Weight of the EV model in the pooled probability (0 = ignore).",
                    "Signals are combined by averaging log-odds with these weights. Only the ratios matter."),
        "w_books": ("Weight of the de-vigged sportsbook consensus.",
                    "Moneyline probability for game markets; the paper's distribution at the consensus line for "
                    "spreads and totals. Used only if fresher than the age limit below."),
        "w_poly": ("Weight of the matching Polymarket price (pricing only; nothing is traded there).",
                   "Used only when Polymarket's own spread is 10¢ or less and the quote is fresher than the age "
                   "limit."),
        "w_market": ("Weight of the calibrated Kalshi mid, which anchors toward the market.",
                     "Pulls the pooled probability back toward Kalshi's own price, the cautious choice since the "
                     "calibration study found Kalshi prices well calibrated. It never votes (see below)."),
        "w_flow": ("Weight of large-trade order flow (0 = off; on makes scans slower).",
                   "Uses the Order-flow strategy's look-back, size and drift settings."),
        "book_max_age_min": ("Ignore sportsbook and Polymarket prices older than this many minutes.",
                             "Stale inputs disagreeing with a live Kalshi book is the most common false signal."),
        "min_signals": ("Minimum number of signals present, the Kalshi anchor included.",
                        "With fewer, the contract is skipped. A signal is present when its weight is above 0 and it "
                        "has data for the contract."),
        "min_agree": ("Minimum number of voting signals that each show an edge on the side.",
                      "A signal agrees when its own probability for the side beats the all-in cost. Kalshi's and "
                      "Polymarket's prices do not vote: they are nearly identical, and a mid is always below the "
                      "ask, so they would always disagree."),
        "max_disagree": ("Maximum number of voting signals allowed to say the side is overpriced.",
                         "A signal disagrees when its probability is below the price paid. 0 = any dissent blocks "
                         "the trade."),
    },
}

# ------------------------------------------------------------------ Model tuning (Tuning page)
MODEL = {
    "w_market": ("Weight of the sportsbook consensus line in the model's median margin.",
                 "Dmochowski (2023) finds the market spread is an unbiased estimate of the median margin, so it "
                 "deserves the largest weight. Weights are re-normalised over the sources available for each game."),
    "w_kalshi": ("Weight of Kalshi's own game-winner price.",
                 "Converted to a margin through the paper's distribution. Keep it modest when trading Kalshi: a "
                 "large weight pulls the model toward the price it is trying to beat."),
    "w_epa": ("Weight of the team-efficiency factor (offence and defence EPA per play from nflverse).",
              "0 by default. Its backtest (Model tuning -> Team efficiency) fit on earlier seasons only found that it "
              "made the blend of the closing line and Elo slightly worse at every weight: the line already prices "
              "team efficiency. Raise it only if you want the model to lean on recent play anyway."),
    "epa_games": ("How many recent games (this season and last) make up a team's EPA rating.",
                  "More games are steadier; fewer react faster. 16 tested best of the settings tried."),
    "epa_decay": ("Weight of each game relative to the next more recent one.",
                  "0.92 = a game 8 games back counts about half as much as the latest."),
    "epa_carry": ("How much last season's games count compared with this season's.",
                  "Rosters change between seasons, so last season's games count for less."),
    "epa_min_games": ("A team needs at least this many games before it gets a rating.", ""),
    "w_polymarket": ("Weight of Polymarket's moneyline mid (pricing data only).",
                     "Converted to a margin like Kalshi's. Used only when Polymarket's spread is 10¢ or less."),
    "w_espn_fpi": ("Weight of ESPN's FPI win probability.", "A power-rating model independent of betting markets."),
    "w_elo": ("Weight of the app's Elo rating, after injury and rest adjustments.",
              "The only component that reacts to injuries, rest and the tuning below."),
    "w_experts": ("Weight of the expert-pick consensus.", "Public picks; weak on its own, so keep it small."),
    "devig_method": ("How the bookmaker margin is removed: 0 proportional, 1 Shin, 2 power.",
                     "Proportional scales both sides equally. Shin (1993) assumes the margin guards against insider "
                     "money and takes more off longshots; power raises probabilities to a common exponent. Shin and "
                     "power fit the favourite-longshot bias better. On −300/+250 the favourite's probability comes "
                     "out as 72.4%, 73.2% and 73.6%."),
    "sharp_weight": ("How many retail books one sharp book counts as.",
                     "Sharp books (Pinnacle, Circa, LowVig, BetOnline, Bookmaker) take professional money and move "
                     "first. Lines are combined by weighted median, moneylines by weighted log-odds. Pinnacle needs "
                     "the Odds API 'eu' region."),
    "momentum": ("Lean in the direction the line moved since it opened, per point.",
                 "0.10 adds 0.1 points toward the team the line moved to, for every point of movement. The paper "
                 "finds the current line already prices information, so keep this small."),
    "momentum_cap": ("Maximum points the movement lean can add.", "Caps the effect of a big move."),
    "inj_qb": ("Points a team loses when its starting QB is out.",
               "Applied to the Elo component. Scaled by the doubtful/questionable factors below for those statuses."),
    "inj_scale": ("Multiplies the built-in value of non-QB positions.",
                  "Built-in values: WR 0.6, CB 0.55, OT 0.5 and so on. 0 ignores non-QB injuries."),
    "inj_cap": ("Maximum points of non-QB injuries per team.", "Stops long injury lists adding up unrealistically."),
    "inj_doubtful": ("Share of a player's value lost when listed doubtful.", "Doubtful players rarely play."),
    "inj_questionable": ("Share of a player's value lost when listed questionable.",
                         "Most questionable players play, so this is well below 1."),
    "rest_per_day": ("Points per extra day of rest over the opponent.", "e.g. a team off a bye vs one on a short week."),
    "rest_cap": ("Maximum rest adjustment in points.",
                 "Caps the rest edge however many extra days one team has, e.g. a bye vs a Thursday game."),
    "wind_threshold": ("Wind speed (mph) at which the total starts to be reduced.",
                       "Outdoor games only. Below this, wind is ignored."),
    "wind_per_mph": ("Points off the total per mph of wind above 10.",
                     "Applied once the wind reaches the threshold, counted from 10 mph."),
    "wind_cap": ("Most points wind can take off the total.",
                 "Very high winds hurt scoring, but the effect flattens; the cap stops a forecast outlier from "
                 "swinging the total too far."),
    "precip_adj": ("Points off the total when rain or snow is likely.",
                   "Applies when the precipitation chance is at least the threshold below and at least 0.1 inch is "
                   "forecast."),
    "precip_prob": ("Precipitation chance (%) that counts as 'likely'.",
                    "Below this chance the rain/snow adjustment is not applied, even if some precipitation is "
                    "forecast."),
    "cold_temp": ("Temperature (°F) at or below which a game counts as cold.",
                  "Forecast temperature at the stadium around kickoff; domes and closed roofs are skipped."),
    "cold_adj": ("Points off the total for a cold game.",
                 "Applied once, on top of any wind and precipitation adjustments, when the game is at or below the "
                 "cold threshold."),
    "expert_ats_scale": ("Points the experts' ATS consensus can move the median margin.",
                         "All experts on one side moves the margin by half this; an even split moves it by 0."),
    "elo_k": ("How fast Elo ratings react to each result.",
              "Higher reacts faster to recent games but is noisier. Changing it rebuilds the ratings."),
    "elo_hfa": ("Home-field advantage in Elo points (25 Elo ≈ 1 point of spread).",
                "Recent NFL home-field advantage is about 1.5 points, lower than the historical 3."),
    "elo_revert": ("Share of each rating pulled back to average between seasons.",
                   "Rosters turn over, so last season's rating is only partly informative."),
    "kde_bandwidth": ("Smoothing of the margin distributions, in points (paper: 2).",
                      "Larger is smoother and less sensitive to quirks such as key numbers 3 and 7; smaller keeps "
                      "them. Changing it refits every distribution (about 20 s)."),
    "min_stratum": ("Fewest historical games behind each line's distribution (paper: 100).",
                    "Lines with fewer games are pooled with neighbours. Larger is more stable but less specific."),
    "first_season": ("First season of history used (paper: 2002).",
                     "Earlier seasons add data, but the game and its scoring have changed."),
    "ci_gate": ("1 = keep a line's historical bias only when it is statistically significant.",
                "On: a line's historical median is used only when the line falls outside the bootstrap 95% "
                "interval of that median (the paper's test). Otherwise the line itself is treated as the unbiased "
                "median. Off: always use the raw historical distribution."),
    "min_ev_books": ("Minimum expected profit to recommend a sportsbook bet.",
                     "The paper's rule is any positive EV (Eq. 3/4). Raising it shows fewer, stronger picks. Kalshi "
                     "trading uses each strategy's own thresholds instead."),
    "kalshi_fee_rate": ("Kalshi taker fee coefficient.",
                        "Fee = ceil(rate × contracts × P × (1 − P)) to the cent, so it peaks at 50¢. Check Kalshi's "
                        "current fee schedule; every EV figure uses this."),
    "kalshi_maker_fee_rate": ("Kalshi maker fee coefficient, charged when a resting order fills.",
                              "Usually lower than the taker fee, which is the maker strategy's structural edge."),
}

# ------------------------------------------------------------------ Settings page
SETTINGS = {
    "mode": ("Paper simulates; Demo uses Kalshi's demo exchange; Live trades real money.",
             "Paper fills against the live Kalshi book without sending orders. Demo needs demo API keys and uses "
             "Kalshi's play-money exchange (its prices differ from the real one). Live needs live keys, the server "
             "flag allowing live trading, and typing LIVE to confirm. Switching mode never moves positions."),
    "key_id": ("The API key ID Kalshi shows when you create a key.",
               "Kalshi → Account → API keys. Stored locally; never shown again after saving."),
    "private_key": ("The private key file (.pem) Kalshi gave you with the key ID.",
                    "Used to sign each request. Upload the file or paste its contents. It is stored in the app's "
                    "local data folder and never sent anywhere except as signatures to Kalshi."),
    "x_token": ("Optional X (Twitter) API v2 credentials, to read the X accounts in the list.",
                "Create an app at developer.x.com and paste either its API key and secret (consumer key and "
                "secret; the app exchanges them for a bearer token and renews it if X revokes it) or its bearer "
                "token. The developer account needs API credits (console.x.com): without them X answers "
                "'credits depleted' and the Settings page says so. X has no free read access: reads are "
                "billed by X, so the app asks for at most 10 posts per account per pull and only posts newer than "
                "the last one seen. Without a token only Bluesky is read. Saved to the local .env file only."),
    "threads_token": ("Threads access token, to read the insiders' Threads posts.",
                      "Create a Meta app at developers.facebook.com with the Threads use case and the permissions "
                      "threads_basic and threads_profile_discovery, then generate a user access token (long-lived "
                      "tokens last 60 days; paste a new one when the Settings page says it expired). Meta must grant "
                      "the app advanced access before other people's public profiles can be read: with standard "
                      "access only Meta's own accounts are. Only public profiles with at least 100 followers are "
                      "returned, and Meta allows 1,000 requests a day, so each account is read at most every 15 "
                      "minutes (8 accounts = about 770 a day). Saved to the local .env file only."),
    "social_accounts": ("Accounts to follow: name | X handle | Bluesky handle | Threads handle.",
                        "Leave a handle blank to skip that platform. Threads handles are the Instagram usernames; "
                        "without a fourth field the X handle is used for Threads. Bluesky handles look like name.bsky.social or a "
                        "domain (32beatwriters.com). On 2026-12-13 Rapoport and 32BeatWriters posted on Bluesky; "
                        "Schefter, PFF, MySportsUpdate and NFLBet had accounts there but post on X only."),
    "odds_key": ("Your The Odds API key, for sportsbook lines.", "Free tier: 500 credits a month."),
    "regions": ("Which bookmaker regions to pull: us, us2, uk, eu, au.",
                "Each region costs one credit per market per pull. Add 'eu' to get Pinnacle, the sharpest book."),
    "interval": ("Minutes between Odds API pulls.",
                 "Shorter catches line moves sooner (the Sportsbook-leads strategy needs this) but uses more credits."),
}


def _tip(entry):
    return entry[0] if entry else ""


def tip(scope, key):
    """Short tooltip text for a setting. scope: limits, model, settings, or a strategy id."""
    if scope == "limits":
        return _tip(LIMITS.get(key))
    if scope == "model":
        return _tip(MODEL.get(key))
    if scope == "settings":
        return _tip(SETTINGS.get(key))
    if key == "edge_check":
        return _tip(EDGE_CHECK)
    return _tip(STRATEGY.get(scope, {}).get(key) or COMMON.get(key))


def anchor(scope, key):
    if scope not in ("limits", "model", "settings") and key in COMMON:
        return f"common-{key}"
    return f"{scope}-{key}"


def sections():
    """Everything for the help page, grouped by where each setting lives."""
    from ..trading import engine, strategies   # local: avoid import cycles at app start
    d = engine.DEFAULTS
    lim_labels = {"stake": "Stake per trade ($)", "sizing": "Sizing", "kelly_fraction": "Kelly fraction",
                  "max_per_game": "Max open per game ($)", "max_total": "Max total open exposure ($)",
                  "daily_loss_limit": "Daily loss limit ($)", "max_drawdown": "Max drawdown from peak ($)",
                  "max_positions_per_game": "Max positions per game", "max_spread": "Max bid/ask spread to take ($)",
                  "min_volume": "Min contract volume", "cutoff_min": "Stop trading before kickoff (min)",
                  "maker_first_sec": "Rest opening orders as maker (seconds)",
                  "max_stale_min": "Max model staleness (min)", "paper_bankroll": "Paper bankroll ($)",
                  "kinds": "Markets", "exits": "Automatic exits (take profit / stop loss)",
                  "tp_type": "Take profit", "tp_value": "Take profit at + (% return)", "sl_type": "Stop loss",
                  "sl_value": "Stop loss at − (% return)", "exit_confirm": "Confirm over scans",
                  "exit_in_game": "Keep checking after kickoff"}
    out = [{"id": "limits", "title": "Live trading: limits and sizing", "where": "Live trading page → Limits",
            "intro": "Apply to every strategy and to manual trades. Strategy thresholds are checked first; these "
                     "risk limits are checked on top.",
            "items": [{"anchor": anchor("limits", k), "label": lim_labels[k], "default": d.get(k),
                       "tip": v[0], "detail": v[1]} for k, v in LIMITS.items()]}]
    out.append({"id": "common", "title": "Every strategy", "where": "Tuning page → each strategy card",
                "intro": "Each strategy has its own copy of these five, with defaults suited to it.",
                "items": [{"anchor": f"common-{k}", "label": strategies.COMMON[k]["label"], "default": None,
                           "tip": v[0], "detail": v[1]} for k, v in COMMON.items()]})
    for sid, spec in strategies.STRATEGIES.items():
        own = {**STRATEGY.get(sid, {}), "edge_check": EDGE_CHECK}
        items = [{"anchor": anchor(sid, k), "label": p["label"], "default": p["d"],
                  "tip": own[k][0] if k in own else p.get("help", ""), "detail": own[k][1] if k in own else ""}
                 for k, p in spec["params"].items() if k not in COMMON]
        out.append({"id": f"strategy-{sid}", "title": f"Strategy: {spec['name']}", "where": "Tuning page",
                    "intro": spec["summary"], "cite": spec["cite"], "items": items})
    for gid, title, intro in tuning.GROUPS:
        items = [{"anchor": anchor("model", k), "label": p["label"], "default": p["d"],
                  "tip": MODEL.get(k, ("", ""))[0] or p.get("help", ""), "detail": MODEL.get(k, ("", ""))[1],
                  "refit": p.get("refit")}
                 for k, p in tuning.P.items() if p["g"] == gid]
        out.append({"id": f"model-{gid}", "title": f"Model: {title}", "where": "Tuning page → Model tuning",
                    "intro": intro, "items": items})
    set_labels = {"mode": "Trading mode", "key_id": "Kalshi API key ID", "private_key": "Kalshi private key",
                  "odds_key": "The Odds API key", "x_token": "X API key / secret / bearer token", "threads_token": "Threads access token", "social_accounts": "Insider accounts", "regions": "Odds API regions", "interval": "Pull odds every (minutes)"}
    out.append({"id": "settings", "title": "Settings page", "where": "Settings", "intro": "",
                "items": [{"anchor": anchor("settings", k), "label": set_labels[k], "default": None,
                           "tip": v[0], "detail": v[1]} for k, v in SETTINGS.items()]})
    return out
