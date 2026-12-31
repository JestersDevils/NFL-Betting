# NFL Lines Lab

A local Python (Flask) website that shows every NFL line and how it has moved. It predicts upcoming games and recommends bets, and it tracks how its past recommendations did.

## Quick start

Double-click **`run.bat`** to start the full app (site, insider news, live scores, real-time Kalshi prices and the Live trading screen) in a command window titled "NFL Lines Lab (port 5001)". It creates the virtual environment if needed, installs requirements, creates `.env` from the template if it's missing, starts the server and opens your browser.

Or manually:

```powershell
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python run_trading.py
```

Open http://127.0.0.1:5001. (`run.py` still starts the analysis site alone on port 5000 for development; the launchers no longer offer it.) Then open **Settings** and paste your Odds API key. The key is saved to `.env`, and you can also put it there yourself (see `.env.example`).

On first launch the app pulls this week's games and backfills prior weeks in the background, which takes about a minute. After that a scheduler refreshes every source on its own interval.

CLI:

```powershell
.venv\Scripts\python manage.py refresh --odds --experts   # pull everything now
.venv\Scripts\python manage.py backfill 2026              # graded history from nflverse closing lines
.venv\Scripts\python manage.py grade
```

## Portable .exe (Windows)

`build_exe.bat` builds `dist\NFLLinesLab.exe`, a single file that runs without Python installed. Run `run.bat` once first, so the build environment exists. Copy the exe to any folder and double-click it: it opens the site with the trading screen in your browser at http://127.0.0.1:5001/trading. Close its console window to stop it.

- **Your files live next to the exe** (`.env`, `data\`, `expert_sources.json`), so the folder can be moved or copied as a whole. To bring your history and settings, copy `data\` and `.env` beside it.
- **Kalshi private keys are stored in your user folder** (`%USERPROFILE%\.nflbet`), not in the exe or its folder. On another PC, re-enter them on the Settings page.
- **Options:**
  - `NFLLinesLab.exe --no-trading`: analysis site only.
  - `--no-browser`: don't open a browser window.
  - `NFLLinesLab.exe refresh | backfill | grade`: the `manage.py` tasks.
- **If it's already running,** starting it again just opens the browser.
- **Windows SmartScreen** may warn the first time, because the exe is unsigned: choose "More info → Run anyway".

## macOS

Two ways to run it on a Mac:

**1. Self-contained app (nothing to install).** Python and every library are built in.
- Get the build: download `NFLLinesLab-macOS-AppleSilicon.zip` (M1 and later) or `NFLLinesLab-macOS-Intel.zip` from the repo's **Releases** page. You can also take the latest build from **Actions → build → Artifacts**.
- Allow it once: the app isn't signed with an Apple developer certificate, so macOS blocks it. Run `xattr -dr com.apple.quarantine ~/Downloads/NFLLinesLab-macOS-*` in Terminal, or use System Settings → Privacy & Security → "Open Anyway".
- Unzip it and double-click **Start NFL Lines Lab.command**. A Terminal window runs the app and your browser opens the trading screen; close the window to stop.
- Data (`.env`, `data/`) lives in that folder, and Kalshi keys live in `~/.nflbet`. `README-mac.txt` in the zip has the details.

**2. From source, with automatic setup.** Clone or download the repo and double-click **run_mac.command**:
- The first time, it installs Python 3 if you don't have 3.10 or newer: with Homebrew if present, otherwise the official python.org installer, which asks for your password.
- It creates a private `.venv`, installs the requirements, and starts the app. Later runs just update and start.
- It accepts the same options as the exe: `--no-trading`, `--no-browser`.

**How the Mac builds are made.** `.github/workflows/build.yml` builds on GitHub's Apple Silicon and Intel Mac machines, and on Windows, every time code is pushed. Each build is started as a test that loads every page, then zipped with its launcher. Pushing a tag such as `v2.1.0` publishes the zips as a GitHub Release. On a Mac, `build_mac.command` makes the same zip locally.

## Pages

- **This week**: every game with the home spread and total (open → now), sportsbook, Kalshi and ESPN FPI win %, model pick and fair line, the best spread, total and moneyline bets with expected profit, weather, key injuries, and results. Positive-EV bets are listed at the top.
  - **Pick any season and week** (every nflverse season, weeks 1-18 and the playoffs). Weeks the app followed show everything. Other weeks show the nflverse schedule with closing lines, results and the weather.
  - **Pick a strategy** to add its view of every game and a summary for the week:
    - **Its call.** Main model: pick and fair line. LSTM: walk-forward pick, ATS and over/under, graded. In-game models: backtest trades for 2026 weeks and live decisions during games.
    - **What it would buy now.**
    - **Its orders and the closed P&L for each game.**
    - **Its backtest result for that week**, where it has one.
- **Game page**: line-movement and win-probability charts, how each source fed the prediction, every sportsbook's prices with expected profit per offer, team stats from nflverse (EPA per play on offence and defence with league ranks, yards, turnovers and sacks per game, the starting QB's season and last three games, the leading rusher, receivers and pass rushers, depth-chart starters and the official injury report), injuries, weather, Kalshi, and expert picks. You can add your own expert picks here.
- **Insider news**: posts from NFL insiders and news accounts on Bluesky, X (with your own API key and secret or bearer token, and X API credits) and Threads (with your own Threads access token; Meta must grant your app advanced access to `threads_profile_discovery` before it can read other people's public profiles), newest first, tagged with the teams, players and games they mention. Posts with availability language (out, questionable, injury, will start, signed…) are marked as news. Filter by team, time window or news only. Each game page shows that game's posts too. Posts that say a player is ruled out, doubtful, questionable or expected to play also change the model: the latest insider report per player overrides his ESPN injury status (shown as "Model uses: …" under the post and as "Insiders vs ESPN" on the game page), so picks and trade edges move before the official report. A changed status re-runs the predictions at once; the trading engine picks it up within a minute.
- **Results history**: week-by-week record straight-up, ATS, totals and moneyline, with units and ROI. You can toggle backfilled weeks on or off.
- **Sources**: the status of each source, a manual refresh, and the expert articles found.
- **Sports lead-lag**: measures whether the US sportsbooks or Kalshi move first on game-winner prices, for NFL, NBA,
  NHL, MLB, college football, men's college basketball and WNBA. Nothing is traded there.
  - **Collecting**: *Start collecting* runs in the app's server (it keeps going when the page is closed and starts
    again by itself when the app restarts, until *Stop*). It snapshots a league only when it has a game in the next
    24 hours or in progress, saving every book's moneyline (with the time that book last changed it) and Kalshi's
    bid / ask at the same moment in `data/sports/sports.duckdb`. Each snapshot costs 1 Odds API credit from the same
    key and monthly budget as the app's own odds pulls; the collector spreads what is left over the month (at least
    15 minutes apart). Kalshi's prices are public and free.
  - **Analyse** (per league, before the game and in play): *gap closing* (when the books' fair price and Kalshi
    differ, which side closes the gap by the next snapshot), *book changes* (when a bookmaker changes its price, had
    Kalshi already moved that way, or does it move after, from Kalshi's 1-minute history), and a *trading test*
    (buy the cheaper side when the gap is at least N cents, sell after 5-60 minutes or hold to the result, after
    Kalshi's taker fee). Games are matched by date and team names.
- **Strategy results** (trading version): choose **All strategies** or any single strategy. Each view shows:
  - a summary: prices now, orders, CLV, open positions, and closed P&L with ROI (paper);
  - the open positions it opened, with the expectation at entry;
  - its closed and settled trades, with a cumulative P&L chart;
  - its current expected-value table (sortable, filterable, with Trade buttons and per-game charts);
  - every order it placed, with the reason.

  The expected-value table moved here from the Live trading page.
- **Exit test** (trading version): replays take-profit / stop-loss levels on real Kalshi prices with a Monte Carlo bootstrap, and sets each strategy's levels (see *Exit test* below).
- **Trade export** (trading version): every order and closed trade with its final P/L, as CSV files.
- **Help**: every setting explained: what it does, how it's used and what changing it does. Hovering any setting elsewhere shows a one-line tooltip, and its **?** opens the full entry here.
- **Settings**: Odds API key and credits, Kalshi live and demo credentials (with a connection test), and the trading mode (Paper / Demo / Live) in the trading version.

## Data sources

| Source | What it provides |
|---|---|
| The Odds API | Every US book's spread, total and moneyline. Snapshots build the line history. |
| ESPN (public API) | Schedule and scores, DraftKings open/current lines, FPI Matchup Predictor, injuries, forecast |
| Kalshi | `KXNFLGAME` game-winner contract prices (plus the full spread/total ladders and settled-market history in the trading version). **Real time**: a background websocket (`nflbet/trading/feed.py`) streams every open NFL game/spread/total contract from the exchange your trading mode uses (demo: `wss://external-api-ws.demo.kalshi.co/trade-api/ws/v2`; live/paper: production; `KALSHI_WS_URL` overrides), falling back to 2-second polling if the socket is down. Pages update Kalshi odds every 2 s, game pages list every contract live, the trading engine prices from the feed, and production prices reach the model within a minute (demo prices never feed the model). |
| Polymarket | Moneyline, spread-ladder and total-ladder quotes for each NFL game (Gamma API). **Market data and pricing only: nothing is ever traded there.** The moneyline mid is a model signal, used only when its bid/ask spread is 10¢ or tighter. The Kalshi screens show it next to each matching contract. |
| CBS Sports | Expert SU/ATS picks table, plus weekly picks articles |
| Bluesky | Insider posts, read every 5 minutes from the public API (no key). Default accounts: Ian Rapoport, Adam Schefter, 32BeatWriters, PFF, MySportsUpdate, NFLBet and an NFL news reposter bot; edit the list in Settings. In December 2026 only Rapoport, 32BeatWriters and the bot were posting there. |
| X (Twitter) | The same accounts on X, read only with your own X API bearer token (Settings). X bills reads, so it is pulled at most every 15 minutes, 10 posts per account, newer posts only. Threads cannot be read: Meta's API returns only your own posts. |
| NBC Sports, FOX Sports, ESPN, Yahoo, USA Today, SI | Weekly picks/prediction articles (best-effort parsing; edit `expert_sources.json`) |
| nflverse | All results and closing lines since 1999. Used for the outcome distributions, Elo, rest days, starting QBs and backfill. |
| nflverse via [nflreadpy](https://pypi.org/project/nflreadpy/) | Team stats per game since 1999 (plays, yards, passing / rushing EPA, turnovers), player stats per game since 2010 (passing EPA and CPOE, rushing, receiving, defence), official injury reports and rosters since 2010, and the current depth chart. Copied into the database every 6 hours (past seasons once). Used for the team-efficiency factor and the game page's team stats. Optional: without nflreadpy installed the Sources page says so and everything else works. (nfl-data-py, the older package, needs numpy < 2 and pandas < 2, which do not install on current Python.) |
| Open-Meteo | Stadium-hour forecast (wind, precipitation, temperature) |

### Price history archive (Parquet, DuckDB)

Every price and odds row the app downloads or records is also kept in Parquet files under `data/history/<table>/month=YYYY-MM/` (`nflbet/history.py`, written and read with DuckDB and pyarrow), so nothing has to be downloaded twice:

- **What:** the engine's own Kalshi quotes every scan, the one-minute in-game Kalshi candles and their results, the calibration study's Kalshi prices, every Odds API sportsbook price and consensus line, and the Kalshi and Polymarket snapshots and quotes. In December 2026 all of it was 3.6 MB, against 788 MB for the working database.
- **When:** new rows are appended every hour (rows with a higher id or later time, or, for tables without one, rows that differ from the archive), and each month's files are merged into one once a day.
- **Nothing is lost to pruning.** The database keeps only 4 days of the engine's quotes and the latest Polymarket quotes, so those exist in full only here. Quotes leave the database only once they are archived, and after 14 days at the latest if archiving stops working.
- **No re-downloading.** At start, and before the in-game backtest or the calibration study downloads anything, archived rows the database lacks are copied back into it. A new install or a rebuilt database then starts with the whole history, and the downloaders fetch only what is new.
- **Querying:** `history.connect()` gives a DuckDB connection with one view per table, for example `history.connect().sql("FROM kalshi_ticks WHERE ticker LIKE 'KXNFLGAME-26DEC%'")`. From the command line: `python manage.py history` (export, then a summary), `history compact`, `history restore`, `history summary`.
- `data/` is not in git: copy `data/history` to a new machine to bring the history with you.

## Model: Dmochowski (2023)

All betting calculations follow [Dmochowski, J. P. (2023). *A statistical theory of optimal decision-making in sports betting.* PLoS ONE 18(6): e0287601](https://pmc.ncbi.nlm.nih.gov/articles/PMC10306238/).

1. **Outcome distribution given the line.** Margin `m = home − away`; `s` = points the home team is favored by. Regular-season games since 2002 are grouped by closing line, and groups with 100 or more games are used. Each group gets a Gaussian KDE with bandwidth 2, evaluated on a 4000-point grid. A 95% bootstrap CI of the median comes from 1000 resamples. If the line falls inside that CI, the distribution is re-centred on the line, because the book is statistically unbiased there. A group's historical bias is kept only when it is significant. Totals are handled the same way on `t = home + away`.
2. **Signals move the median.** Kalshi, ESPN FPI, Elo (adjusted for injuries to the current starting QB, other injured starters and rest days), and expert pick shares are each converted into a median margin. They are blended with the market's median (weights in `nflbet/model/predictor.py`). A small, unvalidated line-movement term is also added. Weather adjusts the expected total.
3. **Bet only on positive expected profit.** For each sportsbook offer with payout φ:
   `E[home] = φh − F(s)(1+φh)` (Eq. 3), `E[visitor] = F(s)(1+φv) − 1` (Eq. 4). A bet is recommended only when this is above 0, i.e. outside the 0.476 / 0.524 quantile no-bet band at −110 (Theorem 2). Moneylines are the case `s = 0`.

Results are graded in units. A 1-unit bet wins φ or loses 1.

### Team efficiency (nflverse EPA)

Each team's offence EPA per play and defence EPA per play allowed, from the nflverse team stats, over its last 16
games (this season and last; each game further back counts 0.92 as much, last season's games 0.6). The difference
between the two teams becomes points through a least-squares fit on earlier seasons (home edge about 2.2 points).
It is listed on every game page, but its **weight is 0 by default**: in an out-of-sample backtest over 3,743 games
from 2013 to 2025 (each season predicted from a fit on earlier seasons only), adding it to the closing line and Elo
made the blend slightly worse at every weight tried (average miss 9.91 points without it, 9.94 at weight 0.10; the
closing line alone misses by 9.90). The Model tuning page shows the current backtest and lets you change the weight
and the window.

## Version 2: Kalshi trading (`run_trading.py`)

Double-click **`run.bat`** (`run_trading.bat` does the same), or run:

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
- minimum EV, minimum edge (after the real fee for that order size) and price band, set **per strategy** on the Tuning page. For Expected Value the default band is 20–80¢, because deep-tail longshots mostly reflect error in the model's distribution shape, which the paper doesn't validate
- max bid/ask spread to take and minimum contract volume
- max drawdown from peak equity since auto-trading was last turned on (halts auto-trading)
- trading stops a set number of minutes before kickoff
- model inputs must have refreshed recently
- no stacking more on a contract you already hold

On the **Live trading** screen:

- **Expected value: every contract**: each Kalshi price with its model probability, edge and EV. Click any column to sort (EV high → low by default), and filter by game or market.
- **Click a game** to chart it: the model's P(home margin > x) and P(total > x) curves plotted against every Kalshi contract's mid price. Dots below the line are cheap YES; dots above are cheap NO. The link `/trading#game=<id>` opens a game directly.
- **Strategies**: every strategy with an **ON / OFF** button and **ML / Spread / O/U** buttons that limit it to some bet types (the same switches are on the Tuning page as "Trade … contracts"), plus its candidates now, orders, fills and CLV. A bet type switched off stops new positions of that type for that strategy; positions already open are still managed and closed. The global bet types in Limits still apply to every strategy.
- **Open positions** and **Closed trades** each have a **Strategy** column: the strategy whose order opened the position.
- **Close all positions**: turns auto-trading off, cancels resting orders, and exits every position. In demo/live this uses reduce-only immediate-or-cancel orders at the market (priced to sweep the book), and reports anything that couldn't fill. Each position also has its own **Close** button.

**Opening orders are maker-first, for every strategy and for manual buys.** Each new position goes in as a post-only limit order one cent inside the spread (never above the price the strategy accepted), so it can only fill as the maker: no spread and no taker fee. It rests for at least 60 seconds (*Rest opening orders as maker*, 60–600). Then the unfilled part is cancelled. It is bought at the market only if the strategy's probability (re-read when the strategy still lists the contract) still gives a positive expected profit after the taker fee at the current price. Otherwise it is left. **If the signal changes before the order fills, it is cancelled, with no market buy.** That happens when the strategy stops listing that side, or when its probability no longer clears its own minimum expected profit and edge at the order's resting price, maker fee included. For the in-game models it happens when the model now wants the other side or has no edge left. Spread moves alone never cancel an order, and nothing is cancelled when the strategy's last run failed. There is no taker step after kickoff for pre-game strategies, with auto-trading off, with the kill switch on, or with the strategy or bet type switched off. The wait doesn't hold up other orders; a job checks every 10 seconds. Paper mode simulates the same, and a resting order fills once the price reaches it. **Closing orders** (take-profit, stop-loss, hold exits, in-game closes and reversals, Close, Close all) go at the market at once. Orders go through Kalshi's V2 order endpoint. The maker strategy sends good-till-cancelled limit orders that never cross the spread. The app cancels them on time-out, re-pricing, the kill switch, close-all, and the kickoff cutoff. Every resting order also carries an expiry on Kalshi's side, a few minutes after the app would cancel it and never later than kickoff for pre-game strategies, so nothing stays on the book if the app closes. An opening order that is still resting at kickoff is cancelled. If an order times out, it's logged as `unknown` and never auto-retried. The **kill switch** turns off auto-trading and cancels resting orders.

The taker fee is estimated as `ceil(0.07 × contracts × P × (1−P))` to the cent, and the maker fee with a 0.0175 coefficient. That's Kalshi's published quadratic schedule for these series; check it against Kalshi's current fee page. Both coefficients can be edited on the Tuning page. For demo and live fills, the fees Kalshi reports are recorded in the order log.

Run it in paper and then demo mode long enough to trust it before going live.

## Tuning page

**Model tuning** (both versions) controls the numbers behind every prediction:
- signal weights (sportsbook, Kalshi, Polymarket, ESPN FPI, Elo, experts)
- sportsbook consensus: de-vig method and sharp-book weight
- line-movement lean and cap
- injury values: starting QB, other positions, doubtful/questionable, cap
- rest days
- expert ATS swing
- weather adjustments to totals: wind, rain, cold
- Elo K, home field and offseason regression
- the paper's distribution settings: KDE bandwidth, minimum stratum size, first season, bootstrap-CI gate
- the minimum EV to recommend a sportsbook bet
- Kalshi fee coefficients

Saving re-runs predictions in the background. Changing the Elo or distribution settings rebuilds them, which takes about 30 s. Defaults follow the paper where it gives a value.

**Trading strategies** (trading version) can be switched on in any combination, and each has its own parameters. Every order a strategy proposes still passes the limits above. The Live trading screen summarises candidates, orders and paper P&L per strategy. Each strategy's prices and results are on the Strategy results page.

| Strategy | Idea | Source |
|---|---|---|
| Expected Value | The original: price contracts with the blended model distribution, take when EV after fees clears the bar | Dmochowski (2023), PLoS ONE |
| Favorite-longshot fade | Model-free recalibration p = logistic(slope × logit(price)); slope > 1 means cheap contracts are overpriced. The bias is scaled down as kickoff nears. Buys NO only by default | Bürgi, Deng & Whelan, *Makers and Takers* (2025/26); Le, *Decomposing Crowd Wisdom* (2026); Becker (2026) |
| Passive maker quotes | Rest limit orders inside the spread below fair value and pay the maker fee only when filled. Required edge widens with the contract's logit-space belief volatility; quoting pauses after jumps | Bürgi, Deng & Whelan (takers lose far more than makers); Becker (2026); Dalen, *Toward Black-Scholes for Prediction Markets* (2025) |
| Combined signals | Pools the model, sportsbook, Polymarket, and calibrated-Kalshi probabilities by weighted log-odds, then trades only when enough signals are present, enough of them independently show an edge after fees, and few enough say the side is overpriced | Standard forecast pooling over the signals above |

Removed in December 2026: Sportsbook leads Kalshi, Measured lead-lag, Large-trade order flow and Personnel matchup. Their past orders and trades keep their names, marked "(removed)". The personnel matchup model itself stays, because the LSTM and the in-game models use its calls as inputs.

### Edge check: how much of a disagreement with Kalshi is real

`nflbet/trading/edgecheck.py`, on by default in Expected Value, Passive maker, LSTM and Combined signals (*Edge check* on the Tuning page, 0 = off). These strategies price contracts from the sportsbook line, or from a model that shifts it, and see an edge whenever they differ from Kalshi. The check measures how much of that difference came true on every settled contract of the calibration study, takes off one standard error (clustered by game), and lets the strategy keep only that share: price = Kalshi mid + share × (strategy − mid).

December 2026, 493 games of 2025-26. Profit is per contract, buying at the ask with the taker fee and holding to settlement; the distributions were fit on seasons before 2025:

| Bet type | Share counted: 6 h / 2 h / 30 min before kickoff | Buying every edge over 0¢, 30 min before | Over 3¢ |
|---|---|---|---|
| Moneyline | 90% / 64% / 45% | +11.1¢ ± 11.4 (102 contracts, 62 games) | none |
| Spread | 0% / 0% / 0% | −1.9¢ ± 2.9 (4,016 contracts) | −4.2¢ ± 5.7 (−6.4¢ ± 5.3 at the paper's KDE bandwidth of 2) |
| Over / under | 23% / 3% / 0% | +2.0¢ ± 4.1 (1,862 contracts) | −4.6¢ ± 12.3 |

- **What it does:** it stops trades on differences that have not paid. **What it does not do:** it has not been shown to make the remaining trades profitable. Tested on one season with the share measured on the other, it skipped most of the losing spread trades, and what was left was too few to judge.
- **Seasons disagree.** On spreads the measured share was about +0.8 in 2025 and −0.8 in 2026, which is why the standard error is taken off.
- **Look-ahead:** past sportsbook prices are closing lines, so shares beyond 6 hours are capped at the 6-hour one.
- It measures the sportsbook-line probability. Elo, expert and injury shifts in the blended model have no price history to test on; they get the same share.
- It is re-measured whenever the calibration study runs. The Tuning page shows the full table.

Related tests from the same work, which led to no new strategy:

| Idea | Result |
|---|---|
| Buy on Kalshi when Polymarket is dearer (477 moneylines, 3,198 spreads, 1,448 totals) | The two differ by 0.3-0.5¢ on average; the gap almost never covered Kalshi's fee. That is why Polymarket no longer votes in Combined signals: its vote was against 77% of the time and for 0.3% |
| Rest orders on the main spread and total, 6 h to 30 min before kickoff (39,767 trades) | Against the last pregame mid, after the maker fee: spreads −0.01¢ ± 0.27, totals −0.35¢ ± 0.59 per contract |
| Bollinger-band reversals on moneylines (464 games) | −3.2¢ per contract in play after costs |
| Sell NFL parlays | Winner-only parlays are overpriced (0.4% with 2 legs, 18% with 10 or more), but sellers of NFL parlays kept 2.7% ± 14.9 of stakes and won on 9 of 15 Sundays. Not built |

### LSTM game model (10 min before kickoff, hold to settlement)

`nflbet/model/lstm.py`, strategy `lstm` (on, execute flag off). The network is the stacked-LSTM regressor from the Trading_Strategies repo (`strategy_app/lstm_model.py`), trained the way `train_lstm.py` trains it: the oldest 80% of games train it, the next 10% pick the stopping point and the best of 3 seeds, and the newest 10% is only scored. Each time step holds one of the home team's and one of the away team's last 10 games: points, margin, covers and overs against the closing lines, offence and defence EPA per dropback and per carry, sacks, turnovers, pace, starting-QB changes and rest. The inputs for the game being priced are added too: the current line, the personnel matchup features (unit-vs-unit EPA, the starting QB, players ruled out), division game and dome. It predicts the winner, the home margin (expected spread) and the total, as a miss against the sportsbook line. The home page and each game page show these predictions.

The strategy prices Kalshi contracts with the paper's distribution shifted by its predicted miss and lists its trades all the time. The auto-trader buys only inside the entry window (by default from 10 minutes before kickoff until 2 minutes before) and only when **Execute** is set to 1 on the Tuning page. Positions ride to settlement unless the strategy's own take profit (+25%) fires first, or a stop loss if you set one.

**Daily retraining and insider reports.** Once a day (an hourly job checks), the app retrains the network on every game played so far and adds the newest finished week to the backtest. Every engine scan (every minute) re-runs the predictions with the current lines and the injury list, where the insiders' latest statuses (Bluesky / X) override ESPN's report. The network prices each game from ESPN's official report, which matches the official reports it was trained on. Each status the insiders report differently then moves the margin by the app's tuned injury values on the Tuning page (a starting QB out is 5 points by default; other positions are scaled and capped), as the main model does. The network couldn't be trusted with this itself: tested with a starting QB ruled out, it moved the margin the wrong way, because QB changes are too rare in its training data. The **LSTM model** page and each game page show how far the insider reports moved each prediction against ESPN's report alone.

**Weekly backtest.** The **LSTM model** page shows every prior week of 2025 and 2026. Before each week, the network is retrained on earlier games only and then scored on that week: winners (against the sportsbook favourite), against the spread, over/under, and the strategy's Kalshi buys at the real price 30 minutes before kickoff, held to settlement. Past weeks use the official injury reports, because insider posts weren't stored back then.

The app runs the network in numpy from `nflbet/model/weights/nfl_lstm.npz`, so the app and its packaged builds don't need torch; they keep the weights they shipped with. Retraining needs torch (`pip install -r requirements-train.txt`; `run.bat` and `run_mac.command` try to install it, and there are no Intel-Mac packages): `python manage.py train-lstm` (live model), `python manage.py lstm-backtest` (weekly backtest) and `python manage.py lstm-holdout` (the study below).

Backtest (December 2026): trained on 2003 to Oct 2022, stopping point picked on Oct 2022 to Nov 2024, then scored on 640 later games it never saw.

| Test | LSTM | Closing line |
|---|---|---|
| Margin error (MAE, points) | 9.64 | 9.57 |
| Total error (MAE, points) | 10.55 | 10.50 |
| Winners picked | 67.7% | 67.9% |
| Against the spread / over-under | 47-50% / 46-51% | 52.4% break-even |
| Kalshi asks 30 min before kickoff, held to settlement | -4.7% ± 7.8% per $1 (1,139 contracts, 168 games) | |
| Same, 2 h before kickoff | -2.9% ± 7.4% | |

It shows no edge over the line, so Execute stays at 0 unless you choose otherwise.

### Weather in every model

All models use the same weather source, Open-Meteo, at the home stadium, averaged from 30 minutes before kickoff to 3 hours after (`nflbet/model/wx.py`):

- **Training data**: Open-Meteo's historical archive for every outdoor game since 2003 (table `weather_hist`; 4,694 games). It is topped up once a day as games finish. nflverse's own readings stop for many recent games and have no precipitation. The archive agrees with them where both exist (temperature correlation 0.97, wind 0.67).
- **Before kickoff**: the forecast, refreshed on every app refresh (hourly, so at least daily) until the game starts.
- **During the game**: the forecast for the rest of the game from now, refreshed every 5 minutes (`WEATHER_LIVE_MINUTES`) for outdoor games in progress.
- Domes and closed roofs count as indoor: no wind, no rain, 70°F.

How each model uses it:

- **Main model**: the tuned adjustments to the expected total (Tuning page: wind, rain or snow, cold), as before.
- **Personnel matchup model** (an input to the LSTM and in-game models): wind, precipitation and cold are inputs to its totals regression. Fitted through 2025, it takes 2.2 points off the total per 10 mph of wind and 3 points per quarter-inch of rain or snow, beyond what the closing line already priced.
- **LSTM**: temperature, wind, precipitation and snow join the game's static inputs (dome was already one).
- **In-game models**: the state network gets the five weather inputs, plus wind and rain scaled by the time left, because weather matters less as the game runs out. The four models that review the other strategies get the same five inputs.

In the data, closing totals run high in still air and low in wind and rain: games with 16+ mph of wind finished 1.3 points under the line, and games with more than 0.1 inch of rain 3.0 under. Training uses the weather that actually happened, but before kickoff only a forecast is known, so live predictions will lean on weather a little less reliably than the training suggests.

### In-game models (moneyline, spread, total after kickoff)

`nflbet/model/inplay.py` and `nflbet/model/trees.py`, four strategies: `inplay` (neural network), `inplay_gbt` (gradient boosted trees), `inplay_rf` (random forest) and `inplay_tree` (one regression tree). All four are on with Execute 0, so they show their decisions without placing orders. They trade only after kickoff, and only three contracts per game: the home team to win, the spread strike nearest the pregame line (favourite side), and the total strike nearest the pregame total.

1. **State network.** An MLP trained on every nflverse play since 2012 (score, clock, possession, down, distance, field position, timeouts, the pregame spread and total) predicts the points each team still scores: a mean, spread and correlation. A Monte Carlo simulation of the rest of the game (4,000 draws, whole points) turns that into each contract's chance of paying.
2. **The model that reviews the other strategies.** For each contract at each moment, it takes 14 inputs: the simulated chance, the live Kalshi mid and its 5-minute move, the bid/ask spread, the time left, the LSTM's and the personnel matchup's pregame calls, the sportsbook line's probability and the Kalshi price at kickoff. It outputs the chance the contract pays. The four strategies differ only in this model: an MLP, gradient boosted trees, a random forest or one regression tree. Each is trained on the 2025 season minute by minute at real Kalshi prices (one-minute candlesticks), with the last 20% of 2025 games choosing the epoch, the number of trees or the depth.
3. **Policy.** Every 15 seconds (`INPLAY_SECONDS`) each strategy decides, per contract: open (buy YES or NO when the edge after fees clears a threshold), hold, close (sell when that beats holding) or reverse (close and buy the other side). Each model's thresholds come from its own Monte Carlo search. Random settings and six ways to run it (full, no reversing, hold to settlement, moneyline only, spread only, total only) are scored on bootstrap resamples of the 2025 games, and the setting with the best 10th-percentile profit per game wins. The search uses out-of-fold predictions: each 2025 game is scored by a copy of the model trained on the other four-fifths of the season, so the thresholds aren't tuned to a model that has already seen those games (the first version did that, and its 2025 profits didn't hold up in 2026). It is then backtested on the 2026 season, which none of the models saw.

Orders go through the engine's normal path (stake, per-game and total limits, daily loss limit, kill switch) and need auto-trading on, the strategy on and Execute 1. While one strategy holds a contract, the others leave it alone. Each loop manages its own exits; the strategy's own take profit (+25%), and a stop loss if you set one, also apply, while the global rule does not.

Backtest (December 2026), trained and tuned on 2025 (284 games), tested on 2026 (194 games), one contract per position, after Kalshi fees:

| Model | Brier, last 20% of 2025 (Kalshi mid 0.1665; simulation alone 0.1661) | Option chosen on 2025 | 2026 P&L | Per game, 5–95% |
|---|---|---|---|---|
| Neural network | 0.1669 | totals only | −$1.78 on $19 | −0.03 to +0.01 |
| Gradient boosted trees | 0.1714 | totals only | −$0.19 on $82 | −0.04 to +0.04 |
| Random forest | 0.1689 | totals only | +$3.28 on $45 | −0.01 to +0.05 |
| Decision tree | 0.1684 | totals only | +$0.14 on $66 | −0.03 to +0.03 |

Every interval includes zero: no model has shown an edge over Kalshi's in-game prices, so Execute stays 0. Weather made the state simulation as accurate as the Kalshi mid; without weather it was worse (0.1689), and all four chose different options.

The **In-game** tab shows the four models side by side, the live games with each model's probability and decision, and for the model you pick, every option's 2026 result and a week-by-week backtest with each game's trades. **Refresh** re-runs the live step now. **Re-run backtest** downloads any new in-game prices and retrains the models, then redoes the searches and the backtest. It needs `requirements-train.txt`: torch for the network, scikit-learn for the trees. The same run from the command line is `python manage.py inplay-backtest [inplay inplay_gbt inplay_rf inplay_tree]`. The app itself runs all of them in numpy from `nflbet/model/weights/inplay_*.npz`.

### Combined signals

Each signal gives its own probability that the contract pays out:
- the EV model;
- the de-vigged sportsbook consensus;
- the matching Polymarket mid;
- the Kalshi mid, after the calibration study's correction.

The pooled probability is the weighted average of their log-odds, and a weight of 0 drops a signal. Sportsbook and Polymarket prices are used only if they are fresher than the age limit.

Before trading, the strategy checks three things:
- **Min signals present:** how many signals must have data for the contract.
- **Min agree:** how many signals must each put the side's probability above the all-in cost.
- **Max disagree:** how many may put it below the price.

The Kalshi mid and the Polymarket mid anchor the pooled number toward the market but never vote. They are nearly the same price, and a mid is always below the ask, so they would always disagree.

### Take profit and stop loss

Open positions can close themselves when their **% return on the whole trade** reaches a level. Return is what selling every contract at the bid would bring in, after the exit fee, compared with everything paid for them, entry fees included. It's not a per-contract measure, and several fills in one contract count as one trade.

- **Setting levels:** take profit +50 closes when $10 in would come out as $15. Stop loss 30 closes at −30%, when $10 would come out as $7.
- **Each strategy has its own levels** (Tuning page → *Take profit at +* and *Stop loss at −*): **Expected Value closes at +20%, every other strategy at +25%. There is no stop loss by default** (it was −10% until the exit test below showed every stop losing more than holding). These replace the global rule for that strategy's positions, including strategies that otherwise ride to settlement (LSTM, the in-game models). Set a level to 0 to fall back to the global rule, or to no exit for those held to settlement.
- **Where to set them:** strategy levels on the Tuning page; the global rule, which manual trades and positions with no known strategy use, under **Limits → Automatic exits**. **exits** in the Open positions table overrides either leg for a single position, or switches it off.

How exits work:
- The engine checks every cycle, whether or not auto-trading is on, and closes the whole position once the rule has held for the confirmation number of scans.
- Paper closes at the bid. Demo and live use an immediate-or-cancel reduce-only order at the market, and anything unfilled is retried next cycle.
- With "keep checking after kickoff" on, exits continue in-game.
- The kill switch stops exits too.
- Exit orders appear in the order log as `take-profit` or `stop-loss`, with the trade's return, money in and money out.
- A stop sells at the bid after the move, so on news it can fill well past its level.

### Exit test: choosing take-profit and stop-loss levels

The **Exit test** page (`nflbet/trading/exitlab.py`) replays trades minute by minute on stored Kalshi prices: the moneyline, main spread and main total of every game since September 2025, from 15 minutes before kickoff to the end of the game. It scores every pair on a grid of take profits (off, +5% to +100%) and stop losses (off, −5% to −50%) exactly as the engine runs exits: return on the whole trade after fees in and out, a level must hold for the confirm count, then the position sells at the bid, and no exit means held to settlement.

- **Entries:** every contract on both sides shortly before kickoff, random minutes in the game, or the app's own filled orders. These are not a strategy's own picks, which have no price history to replay, so a result shows what a rule does to an ordinary entry at Kalshi's prices.
- **Monte Carlo:** whole games are resampled with replacement (1,000 draws by default), giving the 10th, 50th and 90th percentile of each pair's return and how often it beat holding to settlement.
- **No look-ahead in the pick:** the best pair is chosen on 2025 (by the 10th percentile, the average, or the chance of beating holding) and reported on 2026, which the choice never saw.
- Adjustable: entry time, bet types, side, price band, buying at the ask or resting at the bid, contracts per trade, confirm count, sell delay, number of draws and seed. Each strategy's take profit and stop loss can be saved from the page, or set to the best pair with one click. Also `python manage.py exit-test [pregame|ingame|orders]`.

First results (December 2026, 2,852 entries 15 minutes before kickoff, buying at the ask):

| Rule | Return | Stop-loss exits |
|---|---|---|
| Hold to settlement | −4.4% | – |
| +20% / −10% | −11.0% | 91% of trades |
| +25% / −10% | −10.9% | 92% |

Buying at the ask and selling at the bid after the taker fee is already about −9% on a 50¢ contract with a 1¢ spread, so a −10% stop mostly fires on the round-trip cost rather than on a real move. On random in-game entries the picture was the same (−6.7% holding, −14.6% with +20% / −10%). No pair beat holding on these entries; a strategy with a real edge may differ, which is what the "own orders" option is for once there are enough of them.

### Position P&L

All P&L figures are for the **whole position**, not per contract. They match how Kalshi values positions:
- **Value:** contracts × the last traded price on the account's own exchange. In Demo, that's the demo exchange's prices, which differ from the real exchange. The sum equals Kalshi's portfolio value, and equity is cash plus that.
- **Unrealised P&L:** value minus the cost basis of the contracts held. This is what Kalshi shows for an open position.
- **Total P&L:** unrealised, plus P&L already realised on contracts sold in the same market, minus every fee paid in that market.

The bid (what selling right now would get) is shown under the value. Take profit and stop loss measure the trade's return at the bid, because that's what closing would actually get.

### Expectation at entry

Every order stores what was expected when it was placed: the strategy's probability, EV, edge after fees, the Kalshi mid, its reason, and a snapshot of every signal for the side bought. **Open positions** on the Live trading page show this for each position:
- p and price at entry, EV, and expected P&L in dollars;
- how the model probability has moved since, next to the unrealised P&L.

**details** opens the reason and a table of each signal at entry against now. If a position was built over several fills, the figures are averaged, weighted by fill. Positions opened outside the app show "opened outside the app".

### Closing-line value (CLV)

Win/loss records take years to tell skill from luck. At a 52.4% breakeven, telling a 2.6-point edge apart from noise needs about 1,500 bets. CLV is the low-noise alternative:
- **Kalshi trades:** for every filled buy, the app records the bought side's Kalshi mid and the sportsbook-only probability at the last scan before kickoff, minus the price paid. The Live trading screen shows this per order and per strategy: average ¢, share that beat the close, and n.
- **Sportsbook recommendations:** Results history shows how many points better the recommended spread or total was than the closing consensus. Backfilled picks are excluded, because they were made at the close.

### Calibration study

On the Tuning page, **Run calibration study** downloads every settled Kalshi NFL game, spread and total contract (live and archived endpoints, back to the 2025 season). It takes each contract's mid at 168, 72, 24, 6, 2 and 0.5 hours before kickoff from hourly candlesticks. Archived markets need one request per contract, so the first run takes an hour or more in the background; later runs fetch only new games. For each horizon it fits P(YES) = logistic(a + b·logit(price)):
- b > 1: prices squeezed toward 50¢, the favorite-longshot bias.
- Standard errors are clustered by game.
- Brier score and log loss are reported out of sample (2-fold cross-validation, split by game).
- A reliability chart plots price against how often YES actually won.

The Favorite-longshot and Maker strategies use the fitted curve when "Use the fitted calibration curve" is on, but **only where the fit beats raw prices out of sample**, checked first per market type, then per horizon. Otherwise they take Kalshi prices at face value, and the longshot strategy finds no edge. An in-sample bias that doesn't validate is noise. Re-running only downloads new games; downloads that failed (for example on rate limits) are retried.

### Sportsbook signal

- **De-vig method:** proportional, **Shin** (the default), or power. Shin's method shrinks longshots more, matching the favorite-longshot bias (Shin 1993; Štrumbelj 2014).
- **Sharp-book weight:** Pinnacle, Circa, LowVig, BetOnline and Bookmaker count N× a retail book in the consensus. Spreads and totals use a weighted median; moneylines a weighted mean in log-odds. Pinnacle requires adding the `eu` region in Settings, which costs extra credits.
- Changing the de-vig method or sharp weight re-derives the stored prices without spending Odds API credits.

### Maker news pauses

The Maker strategy stops quoting, and cancels resting orders:
- within N minutes of kickoff (default 100, covering the inactives announcement about 90 minutes before);
- for N minutes after an injury status change that matters (any QB, or anyone newly out, doubtful or questionable);
- for N minutes after an insider post with availability news about a team in that game, posted within the last 3 hours;
- when the sportsbook probability for that contract jumped within that window.

This follows Bartlett & O'Hara's finding that makers lose to informed order flow right after news.

### Sizing

On the Live trading page, choose **Fixed stake** or **Fractional Kelly on equity**: stake = fraction × (p − cost)/(1 − cost) × equity, never more than the stake per trade. A fraction λ of Kelly equals full Kelly on λ·p + (1−λ)·price (Beygelzimer, Langford & Pennock), so the fraction expresses how much you trust the model over the market.

Risk overlays drawn from the same reading:
- **Spread and volume filters.** Illiquid and tail prices are noisy (Diercks, Katz & Wright, *Kalshi and the Rise of Macro Markets*, 2026).
- **No trading inside the kickoff cutoff.** Price distortions cluster just before settlement (Dai, Jia & Yu, *Settlement Manipulation in Prediction Markets*, 2026).
- **Single-game contracts only, never parlays.** Moshrefi, *Prices, Probabilities, and Parlays* (2026), finds parlays systematically overpriced.
- **A drawdown stop and conservative defaults.** In *Prediction Arena* (2026), AI models trading live on Kalshi lost money.

The crypto-derivatives (ScienceDirect) paper could not be located, so nothing is based on it.

In paper mode, maker fills are simulated conservatively: a resting bid fills only once the ask drops to it. The research effects are small after fees and were measured on Kalshi as a whole, not on NFL contracts. Compare strategies in Paper before using real money.

## Security

The app only answers on localhost. Every form and button sends a per-session CSRF token, so other websites open in your browser can't trigger trades or settings changes. The session secret is generated per install in `data/`.

## Tests

`.venv\Scripts\python -m unittest discover tests` (all tests; add `tests.test_edge_check` or another module name after `-m unittest` to run one file).

## Caveats

- Backfilled weeks only have the closing line, Elo and rest days. The distributions are fit on 2002–present, so those weeks are partly in-sample.
- Expert-article scraping depends on each site's HTML and will need tweaks when sites change. Manual pick entry is the fallback.
- The free Odds API plan gives 500 credits per month. The defaults (one region, 3 markets, every 6 hours) stay under that.
- This is an analytical tool, not financial advice. Bet responsibly and only where it's legal.
