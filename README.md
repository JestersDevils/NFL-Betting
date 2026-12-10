# NFL Lines Lab

A local Python (Flask) website that shows every NFL line and how it has moved. It predicts upcoming games and recommends bets, and it tracks how its past recommendations did.

## Quick start

Double-click **`run.bat`** for the analysis site, or **`run_trading.bat`** for the version 2 trading screen. It creates the virtual environment if needed, installs requirements, creates `.env` from the template if it's missing, starts the server and opens your browser.

Or manually:

```powershell
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python run.py
```

Open http://127.0.0.1:5000. Then open **Settings** and paste your Odds API key. The key is saved to `.env`, and you can also put it there yourself (see `.env.example`).

On first launch the app pulls this week's games and backfills prior weeks in the background, which takes about a minute. After that a scheduler refreshes every source on its own interval.

CLI:

```powershell
.venv\Scripts\python manage.py refresh --odds --experts   # pull everything now
.venv\Scripts\python manage.py backfill 2026              # graded history from nflverse closing lines
.venv\Scripts\python manage.py grade
```

## Pages

- **This week**: every game with the home spread and total (open → now), sportsbook, Kalshi and ESPN FPI win %, model pick and fair line, the best spread, total and moneyline bets with expected profit, weather, key injuries, and results. Positive-EV bets are listed at the top.
- **Game page**: line-movement and win-probability charts, how each source fed the prediction, every sportsbook's prices with expected profit per offer, injuries, weather, Kalshi, and expert picks. You can add your own expert picks here.
- **Results history**: week-by-week record straight-up, ATS, totals and moneyline, with units and ROI. You can toggle backfilled weeks on or off.
- **Sources**: the status of each source, a manual refresh, and the expert articles found.
- **Settings**: Odds API key and credits, Kalshi live and demo credentials (with a connection test), and the trading mode (Paper / Demo / Live) in the trading version.

## Data sources

| Source | What it provides |
|---|---|
| The Odds API | Every US book's spread, total and moneyline. Snapshots build the line history. |
| ESPN (public API) | Schedule and scores, DraftKings open/current lines, FPI Matchup Predictor, injuries, forecast |
| Kalshi | `KXNFLGAME` game-winner contract prices |
| CBS Sports | Expert SU/ATS picks table, plus weekly picks articles |
| NBC Sports, FOX Sports, ESPN, Yahoo, USA Today, SI | Weekly picks/prediction articles (best-effort parsing; edit `expert_sources.json`) |
| nflverse | All results and closing lines since 1999. Used for the outcome distributions, Elo, rest days, starting QBs and backfill. |
| Open-Meteo | Stadium-hour forecast (wind, precipitation, temperature) |

## Model: Dmochowski (2023)

All betting calculations follow [Dmochowski, J. P. (2023). *A statistical theory of optimal decision-making in sports betting.* PLoS ONE 18(6): e0287601](https://pmc.ncbi.nlm.nih.gov/articles/PMC10306238/).

1. **Outcome distribution given the line.** Margin `m = home − away`; `s` = points the home team is favored by. Regular-season games since 2002 are grouped by closing line, and groups with 100 or more games are used. Each group gets a Gaussian KDE with bandwidth 2, evaluated on a 4000-point grid. A 95% bootstrap CI of the median comes from 1000 resamples. If the line falls inside that CI, the distribution is re-centred on the line, because the book is statistically unbiased there. A group's historical bias is kept only when it is significant. Totals are handled the same way on `t = home + away`.
2. **Signals move the median.** Kalshi, ESPN FPI, Elo (adjusted for injuries to the current starting QB, other injured starters and rest days), and expert pick shares are each converted into a median margin. They are blended with the market's median (weights in `nflbet/model/predictor.py`). A small, unvalidated line-movement term is also added. Weather adjusts the expected total.
3. **Bet only on positive expected profit.** For each sportsbook offer with payout φ:
   `E[home] = φh − F(s)(1+φh)` (Eq. 3), `E[visitor] = F(s)(1+φv) − 1` (Eq. 4). A bet is recommended only when this is above 0, i.e. outside the 0.476 / 0.524 quantile no-bet band at −110 (Theorem 2). Moneylines are the case `s = 0`.

Results are graded in units. A 1-unit bet wins φ or loses 1.

## Version 2: Kalshi trading (`run_trading.py`)

Double-click **`run_trading.bat`**, or run:

```powershell
.venv\Scripts\python run_trading.py      # http://127.0.0.1:5001/trading
```

Version 2 is the same site plus a **Live trading** screen. It prices every open Kalshi NFL contract with the model and can trade them. Version 1 (`run.py`) never trades.

| Kalshi series | Contract | Model probability (m = home − away, t = total) |
|---|---|---|
| `KXNFLGAME` | "Team wins" | home: P(m > 0); away: P(m < 0) |
| `KXNFLSPREAD` | "Team wins by over X" | home: P(m > X); away: P(m < −X) |
| `KXNFLTOTAL` | "Over X points" | P(t > X) |

Buying at price c with fee f pays $1 if the contract wins. That means φ = (1 − c − f)/(c + f), and expected profit per $1 follows the paper's Eq. 3. Both sides are priced: buy YES at the ask, or buy NO at 1 − bid.

**Modes**
- **Paper** (default): simulated fills at the displayed price, with paper settlement when games finish.
- **Demo**: Kalshi's demo exchange with fake money. Needs keys from demo.kalshi.co.
- **Live**: real money. It needs live keys, `KALSHI_ALLOW_LIVE=1` in `.env`, and typing `LIVE` in the mode form. Auto-trading switches off on every mode change.

**Setup for demo or live.** Create an API key on Kalshi, then open **Settings**. Paste the key ID and upload or paste the private key. The key is checked, then saved to `~/.nflbet/` outside the project (never committed), and its path goes in `.env`. Click **Test connection** to see your balance. To go live, choose **Live** under Trading mode and type `LIVE`; the app verifies the credentials with Kalshi before switching.

**Limits checked on every order** (all editable on the screen):
- stake per trade, max $ per game, max positions per game, max total exposure
- daily loss limit (halts auto-trading)
- minimum EV and minimum edge after the real fee for that order size
- price band: 20–80¢ by default, because deep-tail longshots mostly reflect error in the model's distribution shape, which the paper doesn't validate
- trading stops a set number of minutes before kickoff
- model inputs must have refreshed recently
- no stacking more on a contract you already hold

On the **Live trading** screen:

- **Expected value: every contract**: each Kalshi price with its model probability, edge and EV. Click any column to sort (EV high → low by default), and filter by game or market.
- **Click a game** to chart it: the model's P(home margin > x) and P(total > x) curves plotted against every Kalshi contract's mid price. Dots below the line are cheap YES; dots above are cheap NO. The link `/trading#game=<id>` opens a game directly.
- **Close all positions**: turns auto-trading off, cancels resting orders, and exits every position. In demo/live this uses reduce-only immediate-or-cancel orders, accepting at most `close_slippage` (default 5¢) worse than the best bid/ask, and reports anything that couldn't fill. Each position also has its own **Close** button.

Orders are immediate-or-cancel limit orders at the displayed price, sent through Kalshi's V2 order endpoint. If an order times out, it's logged as `unknown` and never auto-retried. The **kill switch** turns off auto-trading and cancels resting orders.

The taker fee is estimated as `ceil(0.07 × contracts × P × (1−P))` to the cent (`KALSHI_TAKER_FEE_RATE`). That's Kalshi's published quadratic schedule for these series; check it against Kalshi's current fee page. For demo and live fills, the fees Kalshi reports are recorded in the order log.

Run it in paper and then demo mode long enough to trust it before going live.

## Security

The app only answers on localhost. Every form and button sends a per-session CSRF token, so other websites open in your browser can't trigger trades or settings changes. The session secret is generated per install in `data/`.

## Caveats

- Backfilled weeks only have the closing line, Elo and rest days. The distributions are fit on 2002–present, so those weeks are partly in-sample.
- Expert-article scraping depends on each site's HTML and will need tweaks when sites change. Manual pick entry is the fallback.
- The free Odds API plan gives 500 credits per month. The defaults (one region, 3 markets, every 6 hours) stay under that.
- This is an analytical tool, not financial advice. Bet responsibly and only where it's legal.
