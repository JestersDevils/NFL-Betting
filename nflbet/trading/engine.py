"""v2 trading engine: scan Kalshi NFL contracts, price them with the EV model, and (optionally) trade.

Safety model
  * modes: paper (simulated fills, default) / demo (Kalshi demo exchange, fake money) / live (real money).
    Live requires KALSHI_ALLOW_LIVE=1 in .env AND an explicit "LIVE" confirmation in the UI.
  * auto-trading is off by default and is switched off on every mode change, on the kill switch and
    when the daily loss limit is hit.
  * every order passes server-side limits: stake per trade, max per game, max total exposure, daily loss
    limit, minimum expected profit, price band, kickoff cutoff, fresh model inputs, no stacking a ticker.
  * every opening order goes in first as a post-only maker limit order (no spread, maker fee) and rests at least
    60 s; what is still unfilled is then bought at the market only if it still has positive expected profit
    after the taker fee. Closing orders (exits, close, close-all, reversals) go at the market at once.
    The maker strategy rests good-till-cancelled limit orders that never cross the spread and are
    cancelled on time-out, re-pricing, the kill switch and the kickoff cutoff. Nothing trades inside the
    cutoff before kickoff (the model is pre-game only).
  * strategies (strategies.py) are selected and tuned on the Tuning page; each candidate order carries its
    own thresholds, and every one passes the shared limits here.
"""
import logging
import json
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from .. import db
from ..config import Config
from ..model import predictor, tuning
from ..services import context
from ..services.refresh import build_context, upcoming_games
from . import leadlag, markets, strategies
from .client import KalshiClient, KalshiError

log = logging.getLogger("nflbet.trading")
ET = ZoneInfo("America/New_York")

DEFAULTS = {
    "mode": "paper", "auto": False, "killed": False, "halt_reason": None,
    "stake": 10.0,             # $ per trade (contracts x price + fees)
    "max_per_game": 30.0,      # $ open exposure per game, all contracts
    "max_total": 200.0,        # $ open exposure overall
    "daily_loss_limit": 50.0,  # $ equity drop since start of day (ET) -> auto-trading halts
    # min EV / min edge / price band are per strategy now (Tuning page); these remain as fallbacks
    "min_ev": 0.03, "min_edge": 0.03, "min_price": 0.20, "max_price": 0.80,
    "max_positions_per_game": 2,
    # research-driven overlays (see strategies.py): illiquid/tail prices are noisy (Diercks, Katz & Wright)
    "max_spread": 0.10,        # skip taking when the bid/ask spread is wider than this
    "min_volume": 0,           # skip contracts with less traded volume than this
    "max_drawdown": 100.0,     # $ drop from peak equity -> auto-trading halts (0 = off; Prediction Arena)
    # sizing: "fixed" = stake x strategy multiplier; "kelly" = fraction of Kelly on current equity, capped at
    # that stake. Fractional Kelly = full Kelly on a belief shrunk toward the market price (Beygelzimer,
    # Langford & Pennock), so the fraction is how much you trust the edge.
    "sizing": "fixed", "kelly_fraction": 0.25,
    "cutoff_min": 10,          # stop trading this many minutes before kickoff
    # every opening order rests first as a post-only limit order (maker: no spread, maker fee) for at least this
    # many seconds; then the unfilled rest is bought at the market only if it still has positive expected profit
    # after the taker fee. Closing orders always go at the market.
    "maker_first_sec": 60,
    "max_stale_min": 180,      # model inputs must have refreshed within this window
    "kinds": ["game", "spread", "total"],
    "paper_bankroll": 1000.0,
    # automatic exits for open positions (each position can override these on the Live trading page)
    # % return on the whole trade: (sell everything at the bid - exit fee - what was paid incl. fees) / what was paid
    "tp_type": "off", "tp_value": 50.0,   # take profit: off / pct  (+50 = close at +50% return)
    "sl_type": "off", "sl_value": 30.0,   # stop loss: off / pct    (30 = close at -30% return; entered positive)
    "exit_confirm": 2,                    # the trigger must hold this many scans in a row (filters one-tick flickers)
    "exit_in_game": True,                 # keep checking after kickoff while Kalshi still quotes the contract
}

EXIT_TYPES = ("off", "pct")                      # global rule
EXIT_TYPES_POS = ("global", "off", "pct")        # per position
MODES = ("paper", "demo", "live")


class Engine:
    def __init__(self):
        self.lock = threading.RLock()
        self.opps = []
        self.contracts = {}
        self.models = {}
        self.model_p = {}
        self.games = {}
        self.strategy_errors = {}
        self.lstm_error = None
        self.last_cycle = None
        self.last_error = None
        self._client = {}
        self.held_quotes = {}     # quotes for held contracts whose game is no longer pre-game (in-game exits)
        self.exit_hits = {}       # (ticker, side, "tp"/"sl") -> consecutive scans the trigger has held
        self._held = set()        # tickers held at the last portfolio() call

    # ---------------------------------------------------------------- settings
    def settings(self):
        s = dict(DEFAULTS)
        s.update(db.get_meta("trading_settings") or {})
        s["maker_first_sec"] = self.maker_wait(s)      # older saves allowed 0-59
        return s

    def save_settings(self, **kw):
        s = self.settings()
        s.update(kw)
        db.set_meta("trading_settings", s)
        return s

    def update_limits(self, form):
        s = self.settings()
        for k in ("stake", "max_per_game", "max_total", "daily_loss_limit", "min_ev", "min_edge", "min_price",
                  "max_price", "paper_bankroll", "max_spread", "min_volume", "max_drawdown",
                  "kelly_fraction"):
            if form.get(k) not in (None, ""):
                s[k] = max(0.0, float(form[k]))
        for k in ("cutoff_min", "max_stale_min", "max_positions_per_game", "maker_first_sec"):
            if form.get(k) not in (None, ""):
                s[k] = max(0, int(float(form[k])))
        s["min_price"] = min(max(s["min_price"], 0.01), 0.99)
        s["max_price"] = min(max(s["max_price"], s["min_price"]), 0.99)
        if form.get("sizing") in ("fixed", "kelly"):
            s["sizing"] = form["sizing"]
        s["kelly_fraction"] = min(max(s["kelly_fraction"], 0.0), 1.0)
        s["maker_first_sec"] = self.maker_wait(s)
        for leg in ("tp", "sl"):
            if form.get(f"{leg}_type") in EXIT_TYPES:
                s[f"{leg}_type"] = form[f"{leg}_type"]
            if form.get(f"{leg}_value") not in (None, ""):
                s[f"{leg}_value"] = self._exit_value(s[f"{leg}_type"], float(form[f"{leg}_value"]), leg)
        if form.get("exit_confirm") not in (None, ""):
            s["exit_confirm"] = min(max(int(float(form["exit_confirm"])), 1), 20)
        if "exit_form" in form:
            s["exit_in_game"] = bool(form.get("exit_in_game"))
        kinds = [k for k in ("game", "spread", "total") if form.get(f"kind_{k}")]
        s["kinds"] = kinds or s["kinds"]
        db.set_meta("trading_settings", s)
        return s

    MAKER_MIN_SEC, MAKER_MAX_SEC = 60, 600

    @classmethod
    def maker_wait(cls, s):
        """Seconds an opening order rests as the maker before the taker fallback (at least 60)."""
        try:
            v = int(float(s.get("maker_first_sec") or 0))
        except (TypeError, ValueError):
            v = 0
        return min(max(v, cls.MAKER_MIN_SEC), cls.MAKER_MAX_SEC)

    def set_mode(self, mode, confirm=""):
        if mode not in MODES:
            raise ValueError("unknown mode")
        if mode == "live":
            if not Config.KALSHI_ALLOW_LIVE:
                raise ValueError("Live trading is disabled. Set KALSHI_ALLOW_LIVE=1 in .env and restart.")
            if confirm.strip() != "LIVE":
                raise ValueError('Type LIVE to confirm real-money trading.')
        if mode in ("demo", "live"):
            self.client(mode).balance()  # fail fast on bad credentials
        return self.save_settings(mode=mode, auto=False)

    def client(self, mode=None):
        mode = mode or self.settings()["mode"]
        if mode == "paper":
            return None
        if mode not in self._client:
            if mode == "demo":
                self._client[mode] = KalshiClient("demo", Config.KALSHI_DEMO_KEY_ID, Config.KALSHI_DEMO_PRIVATE_KEY_PATH)
            else:
                self._client[mode] = KalshiClient("live", Config.KALSHI_LIVE_KEY_ID, Config.KALSHI_LIVE_PRIVATE_KEY_PATH)
        return self._client[mode]

    @staticmethod
    def fee_rates():
        t = tuning.get()
        return t["kalshi_fee_rate"], t["kalshi_maker_fee_rate"]

    # ---------------------------------------------------------------- scan
    def scan(self):
        s = self.settings()
        strategies.migrate_from_limits(s)
        ctx = context.get()
        games = {g["id"]: g for g in upcoming_games()}
        models, market, gctxs = {}, {}, {}
        for gid, g in games.items():
            gctx = build_context(g, ctx)
            gctxs[gid] = gctx
            res = predictor.predict(gctx, ctx["spread_model"], ctx["total_model"])
            if res:
                models[gid] = res
            market[gid] = self._market_only(gid, gctx, ctx)
        held_kinds = {r["kind"] for r in db.query("SELECT DISTINCT kind FROM paper_positions WHERE settled=0")} \
            if s["mode"] == "paper" else {"game", "spread", "total"} if self._held else set()
        raw = markets.fetch_contracts(tuple(sorted(set(s["kinds"]) | (held_kinds - {None}))))
        held_quotes = {}
        poly = {}
        for q in db.query("SELECT * FROM polymarket_quotes WHERE mid IS NOT NULL"):
            poly.setdefault(q["game_id"], []).append(q)
        contracts, model_p = {}, {}
        for m in raw:
            c = markets.parse_contract(m)
            if not c or not c["pair"]:
                continue
            g = self._match(c, games)
            if not g:
                if c["ticker"] in self._held:
                    held_quotes[c["ticker"]] = c
                continue
            if c["kind"] not in s["kinds"]:
                if c["ticker"] in self._held:
                    held_quotes[c["ticker"]] = c
                continue
            c["game_id"] = g["id"]
            contracts[c["ticker"]] = c
            res = models.get(g["id"])
            if res:
                p_yes = markets.yes_probability(c, g["home"], res["F"], res.get("Ft"))
                if p_yes is not None:
                    model_p[c["ticker"]] = p_yes
            c["book_p"] = self._book_p(c, g, market.get(g["id"]))
            c["poly_p"] = self._poly_p(c, poly.get(g["id"], []))
        self._record_ticks(contracts)
        fee_take, fee_make = self.fee_rates()
        env = {"contracts": contracts, "games": games, "model_p": model_p, "market": market,
               "fee_take": fee_take, "fee_make": fee_make, "news": self._news(), "hist": self._hist(),
               "matchup": self._matchup(gctxs, ctx) if strategies.settings()["matchup"]["enabled"] else {},
               "lstm": self._lstm(gctxs, ctx, market)}
        opps, errors = strategies.generate(env)
        if self.lstm_error:
            errors.setdefault("lstm", self.lstm_error)
        opps.sort(key=lambda o: -o["ev"])
        with self.lock:
            self.opps, self.contracts, self.model_p, self.games = opps, contracts, model_p, games
            self.held_quotes = held_quotes
            self.strategy_errors = errors
            self.env = env
            self.models = {gid: (models[gid], games[gid]) for gid in models}
        return opps

    @staticmethod
    def _market_only(gid, gctx, ctx):
        """Sportsbook-only view (for the book_gap strategy): de-vigged moneyline and the paper's F at the
        consensus line with no other signal mixed in."""
        cons = db.query_one("SELECT fetched_at FROM consensus WHERE game_id=? ORDER BY fetched_at DESC LIMIT 1", (gid,))
        s, tau = predictor.snap(gctx.get("market_line")), predictor.snap(gctx.get("market_total"))
        sm, tm = ctx["spread_model"], ctx["total_model"]
        return {"fetched_at": cons["fetched_at"] if cons else None, "home_prob": gctx.get("market_home_prob"),
                "F": (lambda x: sm.cdf(x, s)) if s is not None else None,
                "Ft": (lambda x: tm.cdf(x, tau)) if tau is not None else None,
                "s": s, "tau": tau, "sm": sm, "tm": tm}

    def _lstm(self, gctxs, ctx, market):
        """LSTM game model's winner / margin / total for each upcoming game (also saved for the pages)."""
        from ..model import lstm
        try:
            out = lstm.upcoming(gctxs, ctx, market)
            lstm.save_predictions(out)
            self.lstm_error = None
            return out
        except Exception as e:  # noqa: BLE001  the other strategies still run
            log.exception("LSTM predictions failed")
            self.lstm_error = f"{type(e).__name__}: {e}"
            return {}

    @staticmethod
    def _matchup(gctxs, ctx):
        """Personnel matchup model's predicted miss vs the sportsbook spread / total for each upcoming game."""
        from ..model import matchup
        m, fit = matchup.get(ctx["games"])
        if not fit:
            return {}
        depth = {}
        for r in db.query("SELECT team, gsis_id FROM nflv_depth WHERE pos='QB' ORDER BY team, rank"):
            depth.setdefault(r["team"], []).append(r["gsis_id"])
        out = {}
        for gid, gctx in gctxs.items():
            nv = ctx["by_espn"].get(gid)
            f = matchup.upcoming_features(m, nv, gctx.get("injuries") or [], depth) if nv else None
            if not f:
                continue
            ps, pt = m.predict(f, fit)
            top = lambda kind: ", ".join(f"{matchup.FEAT_NAMES[k]} {v:+.1f}" for k, v in sorted(  # noqa: E731
                m.contributions(f, fit, kind).items(), key=lambda kv: -abs(kv[1]))[:2])
            out[gid] = {"d_margin": ps, "d_total": pt, "why_spread": top("spread"), "why_total": top("total")}
        return out

    @staticmethod
    def _book_p(c, g, mk):
        """Sportsbook-only probability that this Kalshi contract resolves YES."""
        if not mk:
            return None
        if c["kind"] == "game" and mk.get("home_prob"):
            return mk["home_prob"] if c["team"] == g["home"] else 1 - mk["home_prob"]
        if mk.get("F") is None:
            return None
        return markets.yes_probability(c, g["home"], mk["F"], mk.get("Ft"))

    @staticmethod
    def _poly_p(c, quotes):
        """Matching Polymarket mid (same team / strike), or None. Pricing comparison only."""
        for q in quotes:
            if q["kind"] != c["kind"]:
                continue
            if (c["kind"] == "game" and q["team"] == c["team"]) or \
                    (c["kind"] == "spread" and q["team"] == c["team"] and abs((q["strike"] or 0) - c["strike"]) < 1e-6) or \
                    (c["kind"] == "total" and abs((q["strike"] or 0) - c["strike"]) < 1e-6):
                c["poly_at"] = q["fetched_at"]
                return q["mid"]
        return None

    @staticmethod
    def _news():
        since = (datetime.now(timezone.utc) - timedelta(hours=12)).isoformat()
        out = {}
        for r in db.query("SELECT game_id, MAX(ts) AS ts FROM news_events WHERE ts>=? GROUP BY game_id", (since,)):
            out[r["game_id"]] = datetime.fromisoformat(r["ts"])
        return out

    @staticmethod
    def _hist(hours=12):
        """ticker -> [(ts, book_p, mid)] oldest first, from the engine's own scan history."""
        since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
        out = {}
        for r in db.query("SELECT ts, ticker, bid, ask, book_p FROM kalshi_ticks WHERE ts>=? ORDER BY ts", (since,)):
            out.setdefault(r["ticker"], []).append(
                (datetime.fromisoformat(r["ts"]), r["book_p"], (r["bid"] + r["ask"]) / 2 if r["bid"] and r["ask"] else None))
        return out

    @staticmethod
    def _record_ticks(contracts):
        now = db.utcnow()
        rows = [(now, t, c["yes_bid"], c["yes_ask"], c.get("book_p"), c.get("poly_p"))
                for t, c in contracts.items() if c["yes_bid"] and c["yes_ask"]]
        with db.connect() as cx:
            cx.executemany("INSERT INTO kalshi_ticks(ts, ticker, bid, ask, book_p, poly_p) VALUES(?,?,?,?,?,?)", rows)
            cx.execute("DELETE FROM kalshi_ticks WHERE ts < ?",
                       ((datetime.now(timezone.utc) - timedelta(days=4)).isoformat(),))

    @staticmethod
    def _match(c, games):
        for g in games.values():
            if {g["home"], g["away"]} != set(c["pair"]):
                continue
            ko = datetime.fromisoformat(g["kickoff"].replace("Z", "+00:00"))
            if c["time"] is None or abs(c["time"] - ko) <= timedelta(days=2):
                return g
        return None

    # ---------------------------------------------------------------- portfolio view
    def portfolio(self):
        """-> dict(cash, exposure, equity, positions[{ticker, side, count, cost, mark, value, game_id, ...}])."""
        s = self.settings()
        if s["mode"] == "paper":
            rows = db.query("SELECT * FROM paper_positions WHERE settled=0")
            realized = db.query_one("SELECT COALESCE(SUM(payout - cost - fees), 0) AS r FROM paper_positions "
                                    "WHERE settled!=0")["r"]
            positions, exposure, value = [], 0.0, 0.0
            for r in rows:
                mark = self._mark(r["ticker"], r["side"])
                px = self._value_price(r["ticker"], r["side"])
                v = r["count"] * px if px is not None else r["cost"]
                exposure += r["cost"] + r["fees"]
                value += v
                positions.append(self._pnl_fields({**r, "mark": mark, "value_px": px, "value": v, "realized": 0.0}))
            cash = s["paper_bankroll"] + realized - exposure
            self._held = {p["ticker"] for p in positions}
            return {"cash": cash, "exposure": exposure, "equity": cash + value, "positions": positions,
                    "realized": realized, "totals": self._totals(positions)}
        now = time.monotonic()
        cached = getattr(self, "_live_port", None)
        if cached and cached[0] == s["mode"] and now - cached[1] < 3:   # Kalshi rate-limits; the UI polls often
            return cached[2]
        cl = self.client()
        bal = cl.balance()
        cash = float(bal.get("balance_dollars") or (bal.get("balance", 0) / 100))
        positions, exposure, value = [], 0.0, 0.0
        raw = [p for p in cl.positions() if float(p.get("position_fp") or 0) != 0]
        books = {}
        for p in raw:   # the real-time feed streams the account's own exchange (demo has its own prices)
            q = self._feed_quote(p["ticker"], s["mode"])
            if q:
                books[p["ticker"]] = {"yes_bid_dollars": q["yes_bid"], "yes_ask_dollars": q["yes_ask"],
                                      "last_price_dollars": q["last"]}
        missing = [p["ticker"] for p in raw if p["ticker"] not in books]
        try:   # anything the feed doesn't carry: ask the exchange
            books.update(cl.markets(missing) if missing else {})
        except Exception as e:  # noqa: BLE001
            log.warning("position quotes: %s", e)
        for p in raw:
            n = float(p.get("position_fp") or 0)
            side = "YES" if n > 0 else "NO"
            cost = float(p.get("market_exposure_dollars") or 0)          # cost basis of the contracts held now
            fees = float(p.get("fees_paid_dollars") or 0)                # every fee paid in this market
            realized = float(p.get("realized_pnl_dollars") or 0)         # P&L on contracts already sold
            traded = float(p.get("total_traded_dollars") or 0)
            bk = books.get(p["ticker"])
            book = {"yes_bid": markets._px(bk, "yes_bid"), "yes_ask": markets._px(bk, "yes_ask"),
                    "last": markets._px(bk, "last_price")} if bk else None
            mark = self._mark(p["ticker"], side, book)                   # bid: what an exit would get
            px = self._value_price(p["ticker"], side, book)              # Kalshi's valuation price
            v = abs(n) * px if px is not None else cost
            exposure += cost
            value += v
            c = self._quote(p["ticker"]) or {}
            positions.append(self._pnl_fields({
                "ticker": p["ticker"], "side": side, "count": abs(n), "cost": cost, "fees": fees, "realized": realized,
                # share of the market's fees that belongs to the contracts still held (for % exits)
                "held_fees": fees * min(cost / traded, 1) if traded > 0 else fees,
                "mark": mark, "value_px": px, "value": v, "game_id": c.get("game_id"), "book": book,
                "description": markets.describe(c, "", "") if c.get("kind") else p["ticker"]}))
        self._held = {p["ticker"] for p in positions}
        # Kalshi's own figure for open positions (last traded price), so equity matches the Kalshi portfolio page
        pv = bal.get("portfolio_value_dollars")
        if pv is None and bal.get("portfolio_value") is not None:
            pv = bal["portfolio_value"] / 100
        out = {"cash": cash, "exposure": exposure, "equity": cash + (float(pv) if pv is not None else value),
               "positions": positions, "realized": None, "totals": self._totals(positions),
               "kalshi_portfolio_value": float(pv) if pv is not None else None}
        self._live_port = (s["mode"], now, out)
        return out

    def _invalidate_portfolio(self):
        self._live_port = None
        self._closed_cache = None

    def _value_price(self, ticker, side, book=None):
        """Price Kalshi values a position at: the last traded price (falls back to the mid, then the bid)."""
        c = book or self._quote(ticker)
        if not c:
            return None
        last = c.get("last")
        if last:
            return last if side == "YES" else 1 - last
        if c.get("yes_bid") and c.get("yes_ask"):
            m = (c["yes_bid"] + c["yes_ask"]) / 2
            return m if side == "YES" else 1 - m
        return self._mark(ticker, side, book)

    @staticmethod
    def _pnl_fields(p):
        """P&L for the WHOLE position, not per contract.
        pnl        = value - cost basis                     (unrealised; what Kalshi shows per position)
        total_pnl  = pnl + realised on sold contracts - all fees paid in the market"""
        p["pnl"] = p["value"] - p["cost"]
        p["total_pnl"] = p["pnl"] + (p.get("realized") or 0) - (p.get("fees") or 0)
        return p

    @staticmethod
    def _totals(positions):
        keys = ("cost", "value", "pnl", "realized", "fees", "total_pnl")
        return {k: sum((x.get(k) or 0) for x in positions) for k in keys}

    def _quote(self, ticker):
        """The contract as of the last scan, with bid / ask / last from the real-time feed when it streams
        the exchange this mode trades on (demo exchange in demo mode, production otherwise)."""
        base = self.contracts.get(ticker) or self.held_quotes.get(ticker)
        live = self._feed_quote(ticker)
        if not live:
            return base
        return {**(base or live), **{k: live[k] for k in ("yes_bid", "yes_ask", "last") if k in live}}

    def _feed_quote(self, ticker, mode=None):
        from .feed import FEED
        mode = mode or self.settings()["mode"]
        if FEED.fresh(10) and FEED.env == ("demo" if mode == "demo" else "live"):
            return FEED.quotes.get(ticker)
        return None

    def _mark(self, ticker, side, book=None):
        c = book or self._quote(ticker)
        if not c:
            return None
        if side == "YES":
            return c["yes_bid"]
        return (1 - c["yes_ask"]) if c["yes_ask"] else None

    # ---------------------------------------------------------------- checks
    def _inputs_fresh(self, s):
        last = db.get_meta("last_refresh")
        if not last:
            return False
        age = datetime.now(timezone.utc) - datetime.fromisoformat(last)
        return age <= timedelta(minutes=s["max_stale_min"])

    def _kickoff(self, gid):
        g = self.games.get(gid)
        return datetime.fromisoformat(g["kickoff"].replace("Z", "+00:00")) if g else None

    def _game_started(self, gid):
        """Kickoff has passed (also for games already dropped from the pre-game list)."""
        ko = self._kickoff(gid)
        if ko is None:
            g = db.query_one("SELECT kickoff FROM games WHERE id=?", (gid,))
            ko = datetime.fromisoformat(g["kickoff"].replace("Z", "+00:00")) if g and g["kickoff"] else None
        return ko is not None and datetime.now(timezone.utc) >= ko

    EXPIRY_GRACE_SEC = 180

    def _expires(self, sid, gid, seconds, cutoff_min=0):
        """When Kalshi should cancel a resting order by itself (unix seconds): a few minutes after the app would have,
        and for pre-game strategies never later than the kickoff cutoff. It only matters if the app stops running."""
        end = datetime.now(timezone.utc) + timedelta(seconds=seconds + self.EXPIRY_GRACE_SEC)
        ko = None if sid in strategies.INPLAY_IDS else self._kickoff(gid)
        if ko is not None:
            end = min(end, ko - timedelta(minutes=cutoff_min))
        return int(end.timestamp())

    def _kind_on(self, sid, kind):
        """Per-strategy bet-type switch (settings re-read at most every 2 s)."""
        now = time.time()
        if now - getattr(self, "_scfg_t", 0) > 2:
            self._scfg, self._scfg_t = strategies.settings(), now
        cfg = self._scfg.get(sid)
        return True if cfg is None else strategies.kind_on(cfg, kind)

    def check(self, o, s, port, pending_game=None, manual=False):
        """Return (ok, reason, count, cost). pending_game carries this cycle's not-yet-visible orders and,
        under "_resting", the resting maker orders (they reserve exposure until filled or cancelled)."""
        pending_game = pending_game if pending_game is not None else {}
        if "_resting" not in pending_game:
            pending_game["_resting"] = self.resting(s)
        resting = pending_game["_resting"]
        if s["killed"]:
            return False, "kill switch on", 0, 0
        if port.get("cash") is None:
            return False, "portfolio unavailable", 0, 0
        min_ev, min_edge = o.get("min_ev", s["min_ev"]), o.get("min_edge", s["min_edge"])
        lo, hi = o.get("min_price", s["min_price"]), o.get("max_price", s["max_price"])
        if not manual and o.get("strategy") and not self._kind_on(o["strategy"], o.get("kind")):
            return False, f"{o.get('kind')} contracts off for this strategy", 0, 0
        if not manual and o["ev"] < min_ev:
            return False, f"EV below {min_ev:.3f}", 0, 0
        if o["ev"] <= 0:
            return False, "no positive expected profit", 0, 0
        if not (lo <= o["price"] <= hi):
            return False, "price outside band", 0, 0
        c = self.contracts.get(o["ticker"], {})
        if (c.get("volume") or 0) < s.get("min_volume", 0):
            return False, "volume below minimum", 0, 0
        if o.get("order", "take") == "take" and c.get("yes_bid") and c.get("yes_ask") and \
                c["yes_ask"] - c["yes_bid"] > s.get("max_spread", 1) + 1e-9:
            return False, "bid/ask spread too wide", 0, 0
        ko = datetime.fromisoformat(o["kickoff"].replace("Z", "+00:00"))
        if ko - datetime.now(timezone.utc) < timedelta(minutes=o.get("cutoff_min", s["cutoff_min"])):
            return False, "too close to kickoff", 0, 0
        if o.get("needs_model", True) and not self._inputs_fresh(s):
            return False, "model inputs stale - run a refresh", 0, 0
        held = {(p["ticker"], p["side"]) for p in port["positions"]}
        if (o["ticker"], o["side"]) in held:
            return False, "already holding", 0, 0
        if (o["ticker"], "NO" if o["side"] == "YES" else "YES") in held:
            return False, "holding the other side", 0, 0
        if any(r["ticker"] == o["ticker"] for r in resting):
            return False, "order already resting on this contract", 0, 0
        n_game = sum(1 for p in port["positions"] if p.get("game_id") == o["game_id"])
        n_game += sum(1 for r in resting if r.get("game_id") == o["game_id"])
        n_game += pending_game.get(("n", o["game_id"]), 0)
        if n_game >= s["max_positions_per_game"]:
            return False, "max positions for this game", 0, 0
        reserved = sum(r["reserved"] for r in resting)
        game_exp = sum(p["cost"] for p in port["positions"] if p.get("game_id") == o["game_id"])
        game_exp += sum(r["reserved"] for r in resting if r.get("game_id") == o["game_id"])
        game_exp += pending_game.get(o["game_id"], 0)
        stake = s["stake"] * o.get("stake_mult", 1.0)
        rate = o.get("fee_rate", self.fee_rates()[0])
        if s.get("sizing") == "kelly":
            k = o["price"] + markets.fee(100, o["price"], rate) / 100
            f_star = (o["p"] - k) / (1 - k) if k < 1 else 0          # Kelly fraction for a binary contract
            stake = min(stake, max(f_star, 0) * s.get("kelly_fraction", 0.25) * max(port.get("equity") or 0, 0))
        room = min(stake, s["max_per_game"] - game_exp, s["max_total"] - port["exposure"] - reserved,
                   port["cash"] - reserved)
        unit = o["price"] + markets.fee(1, o["price"], rate)
        count = int(room // unit) if room > 0 else 0
        if o.get("size"):
            count = min(count, int(o["size"]))
        while count > 0 and count * o["price"] + markets.fee(count, o["price"], rate) > room:
            count -= 1
        if count < 1:
            if s.get("sizing") == "kelly" and stake < unit:
                return False, "Kelly stake below one contract", 0, 0
            return False, "limit reached (stake / game / total / cash)", 0, 0
        cost = count * o["price"] + markets.fee(count, o["price"], rate)
        # re-check with the real fee for this order size (fees round up to the cent per order)
        unit_cost = cost / count
        ev_real, edge_real = o["p"] / unit_cost - 1, o["p"] - unit_cost
        if not manual and ev_real < min_ev:
            return False, f"EV after fees {ev_real:+.3f} below min", 0, 0
        if not manual and edge_real < min_edge:
            return False, f"edge {edge_real * 100:.1f}c below {min_edge * 100:.1f}c", 0, 0
        if ev_real <= 0:
            return False, "no positive expected profit after fees", 0, 0
        if not manual:     # strategies that list trades before they may place them (lstm)
            wait = o.get("enter_within_min")
            if wait is not None and ko - datetime.now(timezone.utc) > timedelta(minutes=wait):
                return False, f"would buy {count}; enters {wait:g} min before kickoff", count, cost
            if o.get("execute") is False:
                return False, f"would buy {count}; execute flag off (shown only)", count, cost
        return True, "ready", count, cost

    # ---------------------------------------------------------------- execution
    @staticmethod
    def _log(rec):
        with db.connect() as cx:
            cols = ",".join(rec)
            cur = cx.execute(f"INSERT INTO trade_orders({cols}) VALUES({','.join('?' * len(rec))})",
                             tuple(rec.values()))
            return cur.lastrowid

    def execute(self, o, count, source, maker_first=True):
        """Place an opening order.
        * order "make" (the maker strategy; longshot in maker mode): a resting good-till-cancelled limit order,
          managed by manage_resting.
        * every other opening order is maker-first: a post-only limit order one cent inside the spread (never
          above the price the strategy accepted), so it can only fill as the maker - no spread, maker fee. After
          maker_first_sec (at least 60 s) run_maker_fallbacks cancels it and buys what is still unfilled at the
          market, only if that still has positive expected profit after the taker fee.
        maker_first=False: the taker step itself (an immediate-or-cancel order at the market price)."""
        s = self.settings()
        mode = s["mode"]
        make = o.get("order") == "make"
        rate = o.get("fee_rate", self.fee_rates()[0])
        rec = {"ts": db.utcnow(), "mode": mode, "source": source, "game_id": o["game_id"], "ticker": o["ticker"],
               "kind": o["kind"], "description": o["description"], "side": o["side"], "count": count,
               "price": o["price"], "model_p": o["p"], "ev": o["ev"], "strategy": o.get("strategy", "ev_model"),
               "order_type": "make" if make else "take", "book_side": o["book_side"], "api_price": o["api_price"],
               "edge": o.get("edge"), "why": o.get("why"), "entry_mid": o.get("mid"),
               "signals": json.dumps(o["signals"]) if o.get("signals") else None}
        c = self.contracts.get(o["ticker"], {})
        notes = []
        if not make and maker_first:
            px, note = self._maker_first_price(o, mode)
            if px is not None:
                out = self._rest_maker_first(o, count, rec, px, s)
                if out is not None:
                    return out
                note = "maker-first order would cross (the price came to us) - taken now"
            notes.append(note)
        if mode == "paper" and make:
            rec.update(status="resting", fill_count=0, client_order_id=f"paper-{uuid.uuid4().hex[:12]}")
            oid = self._log(rec)
            db.execute("""INSERT INTO paper_orders(ts, strategy, ticker, side, book_side, api_price, price, count,
                          game_id, kind, team, strike, description, model_p, fee_rate, trade_order_id)
                          VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                       (rec["ts"], rec["strategy"], o["ticker"], o["side"], o["book_side"], o["api_price"], o["price"],
                        count, o["game_id"], o["kind"], c.get("team"), c.get("strike"), o["description"], o["p"],
                        rate, oid))
            return rec
        if mode == "paper":
            fees = markets.fee(count, o["price"], rate)
            rec.update(status="filled", fill_count=count, avg_price=o["price"], fees=fees,
                       client_order_id=f"paper-{uuid.uuid4().hex[:12]}")
            self._paper_open(o["ticker"], o["side"], o["game_id"], o["kind"], c.get("team"), c.get("strike"),
                             o["description"], count, count * o["price"], fees, rec["strategy"])
        else:
            filled, side_cost, fees = 0.0, 0.0, 0.0
            try:
                tif = "good_till_canceled" if make else "immediate_or_cancel"
                sc = strategies.settings()
                ttl = sc.get(o.get("strategy"), {}).get("ttl_min", sc["maker"]["ttl_min"])
                resp, coid = self.client(mode).create_order(
                    o["ticker"], o["book_side"], count, o["api_price"], time_in_force=tif,
                    expires=self._expires(o.get("strategy"), o["game_id"], ttl * 60, s["cutoff_min"]) if make else None)
                got = float(resp.get("fill_count") or 0)
                avg = resp.get("average_fill_price")
                avg_yes = float(avg) if avg is not None else None
                px = (avg_yes if o["side"] == "YES" else 1 - avg_yes) if avg_yes is not None else o["price"]
                filled, side_cost = got, got * px
                fees = float(resp.get("average_fee_paid") or 0) * got
                rec.update(order_id=resp.get("order_id"), client_order_id=coid)
            except KalshiError as e:
                rec.update(status="unknown" if e.status >= 500 or e.status == 408 else "rejected")
                notes.append(str(e))
            except Exception as e:  # timeout etc.: the order may exist - never auto-retry
                rec.update(status="unknown")
                notes.append(f"{type(e).__name__}: {e}")
            rec.update(fill_count=filled, avg_price=side_cost / filled if filled else None, fees=fees)
            if "status" not in rec or (filled > 0 and rec["status"] == "rejected"):
                if filled >= count:
                    rec["status"] = "filled"
                elif make:
                    rec["status"] = "resting"
                else:
                    rec["status"] = "partial" if filled > 0 else "unfilled"
        notes = [n for n in notes if n]
        if notes:
            rec["error"] = " · ".join(notes)
        self._log(rec)
        self._invalidate_portfolio()
        return rec

    # ---------------------------------------------------------------- maker-first opening orders
    def _book(self, ticker, mode):
        """Freshest (yes_bid, yes_ask) for this mode's exchange: the account's own book in demo/live."""
        q = None
        if mode != "paper":
            try:
                m = self.client(mode).markets([ticker]).get(ticker) or {}
                q = {"yes_bid": markets._px(m, "yes_bid"), "yes_ask": markets._px(m, "yes_ask")}
            except Exception as e:  # noqa: BLE001
                log.info("book for %s: %s", ticker, e)
        q = q or self._quote(ticker) or {}
        bid, ask = q.get("yes_bid"), q.get("yes_ask")
        return (bid if bid and 0 < bid < 1 else None), (ask if ask and 0 < ask < 1 else None)

    def _maker_first_price(self, o, mode):
        """YES price for a post-only order one cent inside the spread, never above the price the strategy
        accepted -> (yes price, None) or (None, why it cannot rest)."""
        bid, ask = self._book(o["ticker"], mode)
        if o["book_side"] == "bid":            # buy YES: rest a bid below the ask
            if ask is None:
                return None, "maker-first skipped (no ask)"
            yp = round(min((bid + 0.01) if bid is not None else ask - 0.01, ask - 0.01, o["api_price"]), 2)
            ok = 0 < yp < ask
        else:                                  # buy NO: rest a YES ask above the bid
            if bid is None:
                return None, "maker-first skipped (no bid)"
            yp = round(max((ask - 0.01) if ask is not None else bid + 0.01, bid + 0.01, o["api_price"]), 2)
            ok = bid < yp < 1
        return (yp, None) if ok else (None, "maker-first skipped (no room inside the spread)")

    def _rest_maker_first(self, o, count, rec, yp, s):
        """Rest the post-only order. -> the logged record, or None when Kalshi says it would cross (take now)."""
        mode, wait = s["mode"], self.maker_wait(s)
        side_px = yp if o["side"] == "YES" else round(1 - yp, 4)
        due = (datetime.now(timezone.utc).replace(microsecond=0) + timedelta(seconds=wait)).isoformat()
        rate_make = self.fee_rates()[1]
        rec.update(order_type="make", price=side_px, api_price=yp, taker_after=due, fill_count=0,
                   why=((o.get("why") or "") + f" · maker-first {wait}s at {side_px * 100:.0f}c").lstrip(" ·"))
        if mode == "paper":
            c = self.contracts.get(o["ticker"], {})
            rec.update(status="resting", client_order_id=f"paper-{uuid.uuid4().hex[:12]}")
            oid = self._log(rec)
            db.execute("""INSERT INTO paper_orders(ts, strategy, ticker, side, book_side, api_price, price, count,
                          game_id, kind, team, strike, description, model_p, fee_rate, trade_order_id, taker_after)
                          VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                       (rec["ts"], rec["strategy"], o["ticker"], o["side"], o["book_side"], yp, side_px, count,
                        o["game_id"], o["kind"], c.get("team"), c.get("strike"), o["description"], o["p"],
                        rate_make, oid, due))
            return rec
        try:
            resp, coid = self.client(mode).create_order(o["ticker"], o["book_side"], count, yp,
                                                        time_in_force="good_till_canceled", post_only=True,
                                                        expires=self._expires(o.get("strategy"), o["game_id"], wait))
        except KalshiError as e:
            if "cross" in str(e).lower():
                return None
            rec.update(status="rejected", error=f"maker-first: {e}")
        except Exception as e:  # noqa: BLE001  the order may exist: never follow it with another
            rec.update(status="unknown", error=f"maker-first: {type(e).__name__}: {e}")
        else:
            got = float(resp.get("fill_count") or 0)
            rec.update(order_id=resp.get("order_id"), client_order_id=coid, fill_count=got,
                       avg_price=side_px if got else None, fees=markets.fee(got, side_px, rate_make) if got else 0.0,
                       maker_fill=got, status="filled" if got >= count else "resting")
        self._log(rec)
        self._invalidate_portfolio()
        return rec

    def maker_tick(self):
        """Scheduler job (every few seconds): handle maker-first orders whose wait is over."""
        if not self.lock.acquire(blocking=False):
            return
        try:
            self.run_maker_fallbacks(self.settings())
        except Exception:  # noqa: BLE001
            log.exception("maker-first fallback failed")
        finally:
            self.lock.release()

    def run_maker_fallbacks(self, s):
        """Maker-first orders: cancel any whose strategy signal changed before it filled; take the rest of any
        whose wait is over (see _maker_fallback)."""
        now = db.utcnow()
        for r in self.resting(s):
            if not r.get("taker_after"):
                continue
            try:
                started = r.get("strategy") not in strategies.INPLAY_IDS and self._game_started(r.get("game_id"))
                why = "game started" if started else self._signal_changed(r, s)
                if why:
                    self._cancel_maker_first(r, s, f"cancelled before a fill: {why}")
                elif r["taker_after"] <= now:
                    self._maker_fallback(r, s)
            except Exception:  # noqa: BLE001
                log.exception("maker-first order %s", r.get("ticker"))

    def _signal_changed(self, r, s):
        """Why the strategy no longer wants this resting opening order (None = it still does). Judged at the
        order's own resting price, so a moving spread alone never cancels it:
          * pre-game strategies: it stopped listing this contract and side, or its probability no longer
            clears its minimum expected profit / edge at the resting price (maker fee included);
          * in-game models: the model now wants the other side, or no longer has an edge at the resting price.
        Nothing is cancelled when the strategy's last run failed (no fresh signal to judge by)."""
        sid, ticker, side = r.get("strategy"), r["ticker"], r["side"]
        price = r["price"]
        count = max(int(r["count"] - (r.get("fill_count") or 0)), 1)
        unit = price + markets.fee(count, price, self.fee_rates()[1]) / count
        if sid in strategies.INPLAY_IDS:
            m = None
            for g in (db.get_meta("inplay_live") or {}).get("games", []):
                for row in g.get("contracts", []):
                    if row.get("ticker") == ticker:
                        m = (row.get("models") or {}).get(sid)
            if not m or m.get("p") is None:
                return None
            if m.get("side") and m["side"] != side and m.get("action") in ("open", "reverse"):
                return f"model now wants {m['side']}"
            p = m["p"] if side == "YES" else 1 - m["p"]
            return None if p - unit > 0 else f"model p {p:.3f} no longer above {unit * 100:.1f}c all-in"
        if self.last_error or sid in self.strategy_errors or not self.opps:
            return None
        cfg = strategies.settings().get(sid, {})
        o = next((x for x in self.opps if x.get("strategy") == sid and x["ticker"] == ticker and x["side"] == side),
                 None)
        if o is None:
            other = any(x.get("strategy") == sid and x["ticker"] == ticker for x in self.opps)
            return "strategy now prefers the other side" if other else "strategy signal gone for this contract"
        min_ev, min_edge = o.get("min_ev", cfg.get("min_ev", s["min_ev"])), o.get("min_edge", cfg.get("min_edge", s["min_edge"]))
        ev, edge = o["p"] / unit - 1, o["p"] - unit
        if ev < min_ev:
            return f"p now {o['p']:.3f}: EV {ev:+.3f} at {price * 100:.0f}c, below {min_ev:.3f}"
        if edge < min_edge:
            return f"p now {o['p']:.3f}: edge {edge * 100:.1f}c at {price * 100:.0f}c, below {min_edge * 100:.1f}c"
        return None

    def _cancel_maker_first(self, r, s, note):
        """Cancel a maker-first order and record what filled as the maker.
        -> (trade order row, contracts filled), or (row, None) when the cancel could not be confirmed."""
        mode, count = s["mode"], int(r["count"])
        if mode == "paper":
            tor = db.query_one("SELECT * FROM trade_orders WHERE id=?", (r["trade_order_id"],)) or {}
            self.cancel(r["order_id"], r["ticker"], note)
            return tor, 0
        cl = self.client(mode)
        try:
            cl.cancel_order(r["order_id"], r["ticker"])
        except Exception as e:  # noqa: BLE001  already filled or cancelled: checked below
            log.info("maker-first cancel: %s", e)
        filled, status = 0.0, None
        for i in range(3):
            try:
                od = cl.get_order(r["order_id"])
                filled = float(od.get("fill_count_fp") or od.get("fill_count") or 0)
                status = od.get("status")
                if status in ("canceled", "cancelled", "executed"):
                    break
            except Exception:  # noqa: BLE001
                pass
            time.sleep(1 if i < 2 else 0)
        if status not in ("canceled", "cancelled", "executed"):
            db.execute("UPDATE trade_orders SET status='unknown', error=? WHERE id=?",
                       (f"{note} - cancel not confirmed, no taker step", r["id"]))
            return r, None
        filled = min(filled, count)
        fees = markets.fee(int(filled), r["price"], self.fee_rates()[1]) if filled else 0.0
        st = "filled" if filled >= count else "partial" if filled > 0 else "cancelled"
        db.execute("UPDATE trade_orders SET status=?, fill_count=?, avg_price=?, fees=?, maker_fill=?, error=? "
                   "WHERE id=?", (st, filled, r["price"] if filled else None, fees, filled,
                                  f"{note} ({filled:g}/{count} filled as maker)", r["id"]))
        self._invalidate_portfolio()
        return r, filled

    def _maker_fallback(self, r, s):
        """The maker wait is over: cancel, count what filled as the maker, and take the rest at the market if
        it still has positive expected profit after the taker fee."""
        mode, wait = s["mode"], self.maker_wait(s)
        ticker, count = r["ticker"], int(r["count"])
        if mode == "paper" and self._paper_fill_if_hit(r, self._quote(ticker)):
            return
        tor, filled = self._cancel_maker_first(r, s, f"maker-first: not filled in {wait}s")
        if filled is None or filled >= count:
            return
        rest = count - int(filled)
        why_not = self._fallback_block(tor, s)
        side = tor.get("side") or r["side"]
        bid, ask = self._book(ticker, mode)
        px = ask if side == "YES" else (round(1 - bid, 4) if bid else None)
        p, p_when = self._current_p(tor or r)
        ev = None
        if not why_not:
            if px is None:
                why_not = "no price to take"
            elif p is None:
                why_not = "no model probability"
            else:
                cost = rest * px + markets.fee(rest, px, self.fee_rates()[0])
                ev = p * rest / cost - 1
                if ev <= 0:
                    why_not = f"expected profit after the taker fee {ev:+.3f} at {px * 100:.0f}c"
        if why_not:
            self._note_order(tor.get("id") or r.get("trade_order_id"), f"no taker step: {why_not}")
            return
        unit = cost / rest
        o = {"game_id": tor["game_id"], "ticker": ticker, "kind": tor["kind"], "description": tor["description"],
             "side": side, "price": px, "p": p, "ev": ev, "edge": p - unit, "strategy": tor.get("strategy"),
             "book_side": "bid" if side == "YES" else "ask", "api_price": px if side == "YES" else round(1 - px, 4),
             "fee_rate": self.fee_rates()[0], "mid": (bid + ask) / 2 if bid and ask else None,
             "why": f"maker-first not filled in {wait}s - taken at the market (p {p:.3f} {p_when})"}
        self.execute(o, rest, tor.get("source") or "auto", maker_first=False)

    @staticmethod
    def _note_order(trade_order_id, note):
        if trade_order_id:
            db.execute("UPDATE trade_orders SET error=TRIM(COALESCE(error || ' · ', '') || ?) WHERE id=?",
                       (note, trade_order_id))

    def _fallback_block(self, tor, s):
        """Why the taker step must not run now (None = it may)."""
        if s["killed"]:
            return "kill switch on"
        if tor.get("source") == "auto" and not s["auto"]:
            return "auto-trading off"
        sid = tor.get("strategy")
        st = strategies.settings()
        if sid in st:
            if not st[sid]["enabled"]:
                return f"{sid} switched off"
            if not strategies.kind_on(st[sid], tor.get("kind")):
                return f"{tor.get('kind')} contracts off for {sid}"
        if sid not in strategies.INPLAY_IDS:
            ko = self._kickoff(tor.get("game_id"))
            if ko is None or datetime.now(timezone.utc) >= ko:
                return "game started"
        return None

    def _current_p(self, tor):
        """The strategy's probability for the side bought, as fresh as available -> (p, 'now' / 'at entry')."""
        sid, ticker, side = tor.get("strategy"), tor.get("ticker"), tor.get("side")
        for o in self.opps:
            if o.get("strategy") == sid and o["ticker"] == ticker and o["side"] == side:
                return o["p"], "now"
        if sid in strategies.INPLAY_IDS:
            for g in (db.get_meta("inplay_live") or {}).get("games", []):
                for row in g.get("contracts", []):
                    m = (row.get("models") or {}).get(sid) if row.get("ticker") == ticker else None
                    if m and m.get("p") is not None:
                        return (m["p"] if side == "YES" else 1 - m["p"]), "now"
        return tor.get("model_p"), "at entry"

    @staticmethod
    def _paper_open(ticker, side, gid, kind, team, strike, desc, count, cost, fees, strategy):
        with db.connect() as cx:
            cx.execute("""INSERT INTO paper_positions(ticker, side, game_id, kind, team, strike, description,
                          count, cost, fees, opened_at, strategy) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                          ON CONFLICT(ticker, side, settled) DO UPDATE SET count=count+excluded.count,
                          cost=cost+excluded.cost, fees=fees+excluded.fees""",
                       (ticker, side, gid, kind, team, strike, desc, count, cost, fees, db.utcnow(), strategy))

    def manual_trade(self, ticker, side, strategy=None):
        with self.lock:
            self.scan()
            cands = [x for x in self.opps if x["ticker"] == ticker and x["side"] == side and
                     (strategy is None or x.get("strategy") == strategy)]
            o = max(cands, key=lambda x: x["ev"]) if cands else None
            if not o:
                raise ValueError("contract no longer available")
            s = self.settings()
            ok, reason, count, _ = self.check(o, s, self.portfolio(), manual=True)
            if not ok:
                raise ValueError(reason)
            return self.execute(o, count, "manual")

    # ---------------------------------------------------------------- resting (maker) orders
    def resting(self, s=None):
        """Our resting maker orders: [{id, order_id, ticker, side, price, api_price, count, reserved, game_id,
        strategy, ts, description}]."""
        s = s or self.settings()
        if s["mode"] == "paper":
            rows = db.query("SELECT * FROM paper_orders WHERE status='resting'")
            return [{**r, "order_id": f"paper-{r['id']}", "reserved": r["count"] * r["price"]} for r in rows]
        rows = db.query("SELECT * FROM trade_orders WHERE mode=? AND order_type='make' AND status='resting'",
                        (s["mode"],))
        return [{**r, "reserved": (r["count"] - (r["fill_count"] or 0)) * r["price"]} for r in rows]

    def fill_paper_orders(self):
        """Paper maker fills (conservative): a resting bid fills only once the ask has come down to it,
        a resting ask only once the bid has come up to it. Maker fee charged on fill."""
        for r in db.query("SELECT * FROM paper_orders WHERE status='resting'"):
            self._paper_fill_if_hit(r, self.contracts.get(r["ticker"]))

    def _paper_fill_if_hit(self, r, c):
        if not c:
            return False
        if r["book_side"] == "bid":
            hit = c.get("yes_ask") is not None and c["yes_ask"] <= r["api_price"] + 1e-9
        else:
            hit = c.get("yes_bid") is not None and c["yes_bid"] >= r["api_price"] - 1e-9
        if not hit:
            return False
        fees = markets.fee(r["count"], r["price"], r["fee_rate"] or 0)
        self._paper_open(r["ticker"], r["side"], r["game_id"], r["kind"], r["team"], r["strike"],
                         r["description"], r["count"], r["count"] * r["price"], fees, r["strategy"])
        now = db.utcnow()
        db.execute("UPDATE paper_orders SET status='filled', closed_at=? WHERE id=?", (now, r["id"]))
        db.execute("UPDATE trade_orders SET status='filled', fill_count=?, avg_price=?, fees=?, maker_fill=? WHERE id=?",
                   (r["count"], r["price"], fees, r["count"] if r.get("taker_after") else None, r["trade_order_id"]))
        return True

    def sync_resting(self, s):
        """Demo/live: mark our maker orders that are no longer resting on the exchange."""
        rows = self.resting(s)
        if not rows:
            return
        cl = self.client()
        live_ids = {o.get("order_id") for o in cl.orders("resting")}
        for r in rows:
            if r["order_id"] in live_ids:
                continue
            status, filled = "done", None
            try:
                od = cl.get_order(r["order_id"])
                filled = float(od.get("fill_count_fp") or od.get("fill_count") or 0)
                status = "filled" if filled >= r["count"] else "partial" if filled > 0 else "cancelled"
            except Exception:  # noqa: BLE001
                pass
            db.execute("UPDATE trade_orders SET status=?, fill_count=COALESCE(?, fill_count) WHERE id=?",
                       (status, filled, r["id"]))

    def cancel(self, order_id, ticker, reason="cancelled"):
        s = self.settings()
        if str(order_id).startswith("paper-"):
            pid = int(str(order_id).split("-", 1)[1])
            r = db.query_one("SELECT trade_order_id FROM paper_orders WHERE id=?", (pid,))
            db.execute("UPDATE paper_orders SET status='cancelled', closed_at=? WHERE id=? AND status='resting'",
                       (db.utcnow(), pid))
            if r:
                db.execute("UPDATE trade_orders SET status='cancelled', error=? WHERE id=?", (reason, r["trade_order_id"]))
            return
        self.client(s["mode"]).cancel_order(order_id, ticker)
        db.execute("UPDATE trade_orders SET status='cancelled', error=? WHERE order_id=? AND status='resting'",
                   (reason, order_id))

    def cancel_all_resting(self, reason):
        n = 0
        s = self.settings()
        for r in self.resting(s):
            try:
                self.cancel(r["order_id"], r["ticker"], reason)
                n += 1
            except Exception as e:  # noqa: BLE001
                log.warning("cancel failed: %s", e)
        return n

    def manage_resting(self, s):
        """Cancel maker orders that timed out, need re-pricing, lost their edge, or are inside the cutoff.
        Works for every strategy that rests orders (maker; longshot in maker mode): each order is managed
        with its own strategy's time-to-live and re-price step (the maker strategy's when it has none)."""
        st = strategies.settings()
        mcfg = st["maker"]
        want = {(o.get("strategy"), o["ticker"], o["side"]): o for o in self.opps if o.get("order") == "make"}
        penv = {"games": self.games, "news": self._news(), "hist": self._hist(2)}
        now = datetime.now(timezone.utc)
        for r in self.resting(s):
            sid = r.get("strategy") if r.get("strategy") in st else "maker"
            cfg = st[sid]
            ttl, requote = cfg.get("ttl_min", mcfg["ttl_min"]), cfg.get("requote", mcfg["requote"])
            age = now - datetime.fromisoformat(r["ts"])
            ko = self._kickoff(r["game_id"])
            o = want.get((sid, r["ticker"], r["side"]))
            reason = None
            if r.get("taker_after"):     # maker-first opening order: run_maker_fallbacks owns its timing
                reason = "kill switch" if s["killed"] else (
                    f"{sid} strategy disabled" if r.get("strategy") in st and not st[r["strategy"]]["enabled"] else None)
            elif s["killed"]:
                reason = "kill switch"
            elif ko and ko - now < timedelta(minutes=s["cutoff_min"]):
                reason = "kickoff cutoff"
            elif not cfg["enabled"]:
                reason = f"{sid} strategy disabled"
            elif age > timedelta(minutes=ttl):
                reason = f"time-to-live {ttl:g} min"
            elif strategies.maker_pause(r["game_id"], r["ticker"], mcfg, penv):
                reason = strategies.maker_pause(r["game_id"], r["ticker"], mcfg, penv)
            elif o is None or o["edge"] < o["min_edge"]:
                reason = "edge gone"
            elif abs(o["api_price"] - (r["api_price"] or 0)) >= requote - 1e-9:
                reason = "re-price"
            if reason:
                try:
                    self.cancel(r["order_id"], r["ticker"], reason)
                except Exception as e:  # noqa: BLE001
                    log.warning("cancel failed: %s", e)

    # ---------------------------------------------------------------- paper settlement
    def settle_paper(self):
        for p in db.query("SELECT pp.*, g.home, g.away, g.home_score, g.away_score, g.status FROM paper_positions pp "
                          "JOIN games g ON g.id=pp.game_id WHERE pp.settled=0"):
            if p["status"] != "post" or p["home_score"] is None:
                continue
            m = p["home_score"] - p["away_score"]
            t = p["home_score"] + p["away_score"]
            if p["kind"] == "game":
                yes = (m > 0) if p["team"] == p["home"] else (m < 0)
                if m == 0:
                    payout = 0.5 * p["count"]  # Kalshi: a tie resolves at $0.50 per side
                    self._settle(p, payout)
                    continue
            elif p["kind"] == "spread":
                yes = (m > p["strike"]) if p["team"] == p["home"] else (-m > p["strike"])
            else:
                yes = t > p["strike"]
            win = yes if p["side"] == "YES" else not yes
            self._settle(p, float(p["count"]) if win else 0.0)

    @staticmethod
    def _settle(p, payout):
        db.execute("UPDATE paper_positions SET settled=id, payout=?, settled_at=? WHERE id=?",
                   (payout, db.utcnow(), p["id"]))

    # ---------------------------------------------------------------- cycle
    def day_start_equity(self, mode):
        start = datetime.now(ET).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
        r = db.query_one("SELECT equity FROM equity_snapshots WHERE mode=? AND ts>=? ORDER BY ts LIMIT 1",
                         (mode, start.isoformat()))
        return r["equity"] if r else None

    def update_clv(self):
        """Closing-line value for every filled buy whose game has kicked off: the bought side's Kalshi mid and
        sportsbook probability at the last scan before kickoff, minus what we paid."""
        rows = db.query("""SELECT t.id, t.ticker, t.side, t.price, t.avg_price, g.kickoff FROM trade_orders t
                           JOIN games g ON g.id=t.game_id
                           WHERE t.clv IS NULL AND t.status IN ('filled','partial') AND t.description NOT LIKE 'CLOSE %'
                             AND g.kickoff <= ? AND g.kickoff >= ?""",
                        (db.utcnow(), (datetime.now(timezone.utc) - timedelta(days=4)).isoformat()))
        for r in rows:
            tk = db.query_one("SELECT bid, ask, book_p FROM kalshi_ticks WHERE ticker=? AND ts<=? ORDER BY ts DESC LIMIT 1",
                              (r["ticker"], r["kickoff"]))
            if not tk or not tk["bid"] or not tk["ask"]:
                continue
            m = (tk["bid"] + tk["ask"]) / 2
            close = m if r["side"] == "YES" else 1 - m
            bp = tk["book_p"]
            close_b = None if bp is None else (bp if r["side"] == "YES" else 1 - bp)
            paid = r["avg_price"] if r["avg_price"] is not None else r["price"]
            db.execute("UPDATE trade_orders SET close_mid=?, close_book_p=?, clv=?, clv_book=? WHERE id=?",
                       (close, close_b, close - paid, None if close_b is None else close_b - paid, r["id"]))

    def peak_equity(self, mode, since):
        r = db.query_one("SELECT MAX(equity) AS m FROM equity_snapshots WHERE mode=? AND ts>=?", (mode, since))
        return r["m"] if r else None

    def cycle(self):
        if not self.lock.acquire(blocking=False):
            return
        try:
            s = self.settings()
            self.scan()
            if s["mode"] == "paper":
                self.settle_paper()
                self.fill_paper_orders()
            else:
                self.sync_resting(s)
            self.update_clv()
            port = self.portfolio()
            db.execute("INSERT INTO equity_snapshots(ts, mode, cash, exposure, equity) VALUES(?,?,?,?,?)",
                       (db.utcnow(), s["mode"], port["cash"], port["exposure"], port["equity"]))
            start = self.day_start_equity(s["mode"])
            if start is not None and start - port["equity"] >= s["daily_loss_limit"] and s["auto"]:
                self.save_settings(auto=False, halt_reason=f"daily loss limit hit ({start - port['equity']:.2f})")
            peak = self.peak_equity(s["mode"], s.get("auto_since") or "")
            if s["auto"] and s.get("max_drawdown") and peak is not None and peak - port["equity"] >= s["max_drawdown"]:
                self.save_settings(auto=False, halt_reason=f"drawdown {peak - port['equity']:.2f} from peak "
                                                           f"{peak:.2f} since auto-trading was switched on")
            s = self.settings()
            self.manage_resting(s)
            self.run_maker_fallbacks(s)
            self.run_exits(s, port)
            self.run_hold_exits(s, self.portfolio())
            port = self.portfolio()
            placed = 0
            if s["auto"] and not s["killed"]:
                pending = {"_resting": self.resting(s)}
                max_rest = strategies.settings()["maker"]["max_resting"]
                for o in self.opps:
                    if o["ev"] < o.get("min_ev", s["min_ev"]):
                        continue
                    if o.get("order") == "make" and sum(not r.get("taker_after") for r in pending["_resting"]) >= max_rest:
                        continue
                    ok, reason, count, cost = self.check(o, s, port, pending)
                    if not ok:
                        continue
                    rec = self.execute(o, count, "auto")
                    placed += 1
                    if rec["status"] in ("filled", "partial", "unknown"):
                        pending[o["game_id"]] = pending.get(o["game_id"], 0) + cost
                        pending[("n", o["game_id"])] = pending.get(("n", o["game_id"]), 0) + 1
                        port = self.portfolio()
                    elif rec["status"] == "resting":
                        pending["_resting"] = self.resting(s)
                    time.sleep(0.2)  # well under Kalshi's write rate limit
            self.last_cycle = {"ts": db.utcnow(), "placed": placed, "opps": len(self.opps)}
            self.last_error = None
        except Exception as e:  # noqa: BLE001
            log.exception("trading cycle failed")
            self.last_error = f"{type(e).__name__}: {e}"
        finally:
            self.lock.release()

    # ---------------------------------------------------------------- closing positions
    def close_position(self, pos, source="close"):
        """Exit one position at the market as soon as an exit triggers: at the touch (paper), or (demo/live) with
        an immediate-or-cancel reduce-only order priced to sweep the book (sell YES down to 1c / buy YES back up
        to 99c), so it fills against whatever is resting at the best prices. Returns the logged order record."""
        s = self.settings()
        c = self._quote(pos["ticker"])
        if pos.get("book"):     # demo/live: the bid/ask on the account's own exchange
            c = {**(c or {}), **{k: v for k, v in pos["book"].items() if v is not None}}
        count = int(round(float(pos["count"])))
        rec = {"ts": db.utcnow(), "mode": s["mode"], "source": source, "game_id": pos.get("game_id"),
               "ticker": pos["ticker"], "kind": (c or {}).get("kind"),
               "description": f"CLOSE {pos.get('description') or pos['ticker']}", "side": pos["side"],
               "count": count, "model_p": None, "ev": None}
        bid, ask = (c or {}).get("yes_bid"), (c or {}).get("yes_ask")
        if s["mode"] == "paper":
            price = bid if pos["side"] == "YES" else (1 - ask if ask else None)
            if not price:
                rec.update(price=None, status="rejected", error="no bid to sell into")
            else:
                fee = markets.fee(count, price, self.fee_rates()[0])
                db.execute("UPDATE paper_positions SET settled=id, payout=?, settled_at=? WHERE id=?",
                           (count * price - fee, db.utcnow(), pos["id"]))
                rec.update(price=price, status="filled", fill_count=count, avg_price=price, fees=fee,
                           client_order_id=f"paper-{uuid.uuid4().hex[:12]}")
        else:
            if pos["side"] == "YES":   # sell YES into the bids, at the market
                ref, book_side, limit = bid, "ask", 0.01
                shown = bid
            else:                      # buy YES back to close a NO position, at the market
                ref, book_side, limit = ask, "bid", 0.99
                shown = 1 - ask if ask else None
            if not ref:
                rec.update(price=None, status="rejected", error="no price to close against")
            else:
                rec["price"] = shown
                try:
                    resp, coid = self.client().create_order(pos["ticker"], book_side, count, limit, reduce_only=True)
                    filled = float(resp.get("fill_count") or 0)
                    avg = resp.get("average_fill_price")
                    if avg is not None and filled:
                        rec["avg_price"] = float(avg) if pos["side"] == "YES" else 1 - float(avg)
                    rec.update(order_id=resp.get("order_id"), client_order_id=coid, fill_count=filled,
                               fees=float(resp.get("average_fee_paid") or 0) * filled,
                               status="filled" if filled >= count else "partial" if filled > 0 else "unfilled")
                except KalshiError as e:
                    rec.update(status="unknown" if e.status >= 500 or e.status == 408 else "rejected", error=str(e))
                except Exception as e:  # noqa: BLE001
                    rec.update(status="unknown", error=f"{type(e).__name__}: {e}")
        cols = ",".join(rec)
        db.execute(f"INSERT INTO trade_orders({cols}) VALUES({','.join('?' * len(rec))})", tuple(rec.values()))
        self._invalidate_portfolio()
        if rec["status"] == "filled":
            db.execute("DELETE FROM exit_rules WHERE mode=? AND ticker=? AND side=?", (s["mode"], pos["ticker"], pos["side"]))
        return rec

    # ---------------------------------------------------------------- take profit / stop loss
    @staticmethod
    def _exit_value(kind, v, leg):
        """Clamp a rule value to something meaningful for its type."""
        v = abs(float(v))
        if kind == "pct":   # a loss can't exceed 100% of what was paid
            return min(max(v, 0.1), 100.0) if leg == "sl" else min(max(v, 0.1), 10000.0)
        return v

    def exit_rule(self, s, pos, rules=None):
        """Effective rule for a position -> {tp: (type, value, source), sl: (...)}; source global / position."""
        if rules is None:
            r = db.query_one("SELECT * FROM exit_rules WHERE mode=? AND ticker=? AND side=?",
                             (s["mode"], pos["ticker"], pos["side"]))
        else:
            r = rules.get((pos["ticker"], pos["side"]))
        if not r:   # strategies that ride to settlement ignore the global rule (a per-position rule still applies)
            sid, _ = self._opened(s, pos)
            if sid and strategies.hold_to_settle(sid):
                return {"tp": ("off", None, "strategy"), "sl": ("off", None, "strategy")}
        out = {}
        for leg in ("tp", "sl"):
            t = (r or {}).get(f"{leg}_type") or "global"
            if t not in EXIT_TYPES_POS:     # retired per-contract types (cents / price)
                t = "global"
            if t == "global":
                g = s[f"{leg}_type"] if s[f"{leg}_type"] in EXIT_TYPES else "off"
                out[leg] = (g, s[f"{leg}_value"], "global")
            else:
                out[leg] = (t, r[f"{leg}_value"], "position")
        return out

    def exit_status(self, s, pos, rule):
        """% return on the whole trade if it were closed now: proceeds from selling every contract at the bid,
        minus the exit fee, against everything paid for the contracts held (cost + their entry fees)."""
        mark = pos.get("mark")
        count = float(pos["count"] or 0)
        basis = (pos["cost"] or 0) + (pos.get("held_fees", pos["fees"]) or 0)
        if mark is None or count <= 0 or basis <= 0:
            return {"mark": mark, "pct": None, "proceeds": None, "basis": basis, "tp_hit": False, "sl_hit": False}
        exit_fee = markets.fee(int(round(count)), mark, self.fee_rates()[0])
        proceeds = count * mark - exit_fee
        pct = (proceeds - basis) / basis * 100
        hit = {}
        for leg in ("tp", "sl"):
            t, v, _ = rule[leg]
            hit[leg] = t == "pct" and (pct >= v if leg == "tp" else pct <= -v)
        return {"mark": mark, "pct": pct, "proceeds": proceeds, "basis": basis, "tp_hit": hit["tp"], "sl_hit": hit["sl"]}

    def _in_game(self, gid):
        g = db.query_one("SELECT kickoff FROM games WHERE id=?", (gid,)) if gid else None
        return bool(g) and g["kickoff"] <= db.utcnow()

    def run_exits(self, s, port):
        """Close positions whose take-profit or stop-loss has held for `exit_confirm` scans in a row.
        Runs whether or not auto-trading is on (exits only reduce risk); never while the kill switch is on."""
        if s["killed"]:
            return []
        rules = {(r["ticker"], r["side"]): r for r in db.query("SELECT * FROM exit_rules WHERE mode=?", (s["mode"],))}
        held = {(p["ticker"], p["side"]) for p in port["positions"]}
        for key in set(rules) - held:                     # positions closed or settled elsewhere
            db.execute("DELETE FROM exit_rules WHERE mode=? AND ticker=? AND side=?", (s["mode"], *key))
        done, seen = [], set()
        for pos in port["positions"]:
            rule = self.exit_rule(s, pos, rules)
            if rule["tp"][0] == "off" and rule["sl"][0] == "off":
                continue
            if not s.get("exit_in_game", True) and self._in_game(pos.get("game_id")):
                continue
            st = self.exit_status(s, pos, rule)
            for leg, label in (("sl", "stop-loss"), ("tp", "take-profit")):   # stop loss wins if both fire
                k = (pos["ticker"], pos["side"], leg)
                seen.add(k)
                if not st[f"{leg}_hit"]:
                    self.exit_hits.pop(k, None)
                    continue
                self.exit_hits[k] = self.exit_hits.get(k, 0) + 1
                if self.exit_hits[k] < s.get("exit_confirm", 2):
                    continue
                t, v, src = rule[leg]
                rec = self.close_position(pos, label)
                db.execute("UPDATE trade_orders SET why=? WHERE id=(SELECT MAX(id) FROM trade_orders)",
                           (f"{label} ({src} rule {'+' if leg == 'tp' else '−'}{v:g}% return): trade return "
                            f"{st['pct']:+.1f}% (${st['basis']:.2f} in, ${st['proceeds']:.2f} out at "
                            f"{(st['mark'] or 0) * 100:.0f}¢ bid)",))
                log.info("%s %s %s -> %s", label, pos["ticker"], pos["side"], rec["status"])
                self.exit_hits.pop(k, None)
                done.append(rec)
                break
        for k in set(self.exit_hits) - seen:
            self.exit_hits.pop(k, None)
        return done

    def _opened(self, s, pos):
        """(strategy, opened at) of a held position: the paper position itself, or the latest opening order."""
        if s["mode"] == "paper":
            return pos.get("strategy"), pos.get("opened_at")
        r = db.query_one("SELECT strategy, ts FROM trade_orders WHERE mode=? AND ticker=? AND side=? "
                         "AND status IN ('filled','partial') AND description NOT LIKE 'CLOSE %' ORDER BY ts DESC LIMIT 1",
                         (s["mode"], pos["ticker"], pos["side"]))
        return (r["strategy"], r["ts"]) if r else (None, None)

    def run_hold_exits(self, s, port):
        """Measured lead-lag positions: sell after the holding time, or early once Kalshi's mid has reached the books'
        probability. Runs whether or not auto-trading is on, like the other exits; never while the kill switch is on."""
        if s["killed"]:
            return []
        cfg = strategies.settings()["lead_lag"]
        now = datetime.now(timezone.utc)
        done = []
        for pos in port["positions"]:
            sid, opened = self._opened(s, pos)
            if sid != "lead_lag" or not opened:
                continue
            c = self._quote(pos["ticker"])
            kind = (c or {}).get("kind") or pos.get("kind") or "game"
            hold = leadlag.hold_minutes(cfg, kind)
            age = (now - datetime.fromisoformat(opened)).total_seconds() / 60
            why = None
            if age >= hold:
                why = f"lead-lag hold of {hold:g} min reached ({age:.0f} min)"
            elif cfg["exit_on_catch_up"] and c and c.get("book_p") is not None:
                m = strategies.mid(c)
                if m is not None:
                    fair = c["book_p"] if pos["side"] == "YES" else 1 - c["book_p"]
                    mid_side = m if pos["side"] == "YES" else 1 - m
                    if mid_side >= fair:
                        why = f"Kalshi caught up: mid {mid_side * 100:.0f}c vs books {fair * 100:.0f}c"
            if not why:
                continue
            rec = self.close_position(pos, "lead-lag exit")
            db.execute("UPDATE trade_orders SET why=? WHERE id=(SELECT MAX(id) FROM trade_orders)", (why,))
            log.info("lead-lag exit %s %s -> %s (%s)", pos["ticker"], pos["side"], rec["status"], why)
            done.append(rec)
        return done

    def set_exit_rule(self, ticker, side, form):
        s = self.settings()
        pos = next((p for p in self.portfolio()["positions"] if p["ticker"] == ticker and p["side"] == side), None)
        if not pos:
            raise ValueError("position not found")
        vals = {}
        for leg in ("tp", "sl"):
            t = form.get(f"{leg}_type") or "global"
            if t not in EXIT_TYPES_POS:
                raise ValueError(f"bad {leg} type")
            v = form.get(f"{leg}_value")
            if t not in ("global", "off"):
                if v in (None, ""):
                    raise ValueError(("Take-profit" if leg == "tp" else "Stop-loss") + " needs a value")
                v = self._exit_value(t, float(v), leg)
            else:
                v = None
            vals[leg] = (t, v)
        if vals["tp"][0] == "global" and vals["sl"][0] == "global":
            db.execute("DELETE FROM exit_rules WHERE mode=? AND ticker=? AND side=?", (s["mode"], ticker, side))
        else:
            db.execute("INSERT OR REPLACE INTO exit_rules(mode, ticker, side, tp_type, tp_value, sl_type, sl_value, "
                       "updated) VALUES(?,?,?,?,?,?,?,?)", (s["mode"], ticker, side, *vals["tp"], *vals["sl"], db.utcnow()))
        rule = self.exit_rule(s, pos)
        st = self.exit_status(s, pos, rule)
        warn = None
        if st["tp_hit"] or st["sl_hit"]:
            warn = ("Take-profit" if st["tp_hit"] else "Stop-loss") + " is already met at the current bid: the position " \
                   f"will be closed within {s.get('exit_confirm', 2)} scans unless you change it."
        return {"rule": rule, "warning": warn}

    def close_one(self, ticker, side):
        with self.lock:
            self.scan()
            pos = next((p for p in self.portfolio()["positions"] if p["ticker"] == ticker and p["side"] == side), None)
            if not pos:
                raise ValueError("position not found")
            return self.close_position(pos)

    def close_all(self):
        """Turn auto-trading off, cancel resting orders, then exit every open position."""
        with self.lock:
            self.save_settings(auto=False, halt_reason="close-all requested")
            cancelled = self.cancel_all_resting("close-all")
            if self.settings()["mode"] != "paper":
                cl = self.client()
                for o in cl.orders("resting"):
                    try:
                        cl.cancel_order(o["order_id"], o["ticker"])
                        cancelled += 1
                    except KalshiError as e:
                        log.warning("cancel failed: %s", e)
            self.scan()
            results = [self.close_position(p, "close-all") for p in self.portfolio()["positions"]]
            return {"cancelled": cancelled, "results": results,
                    "closed": sum(1 for r in results if r["status"] == "filled"),
                    "problems": [r for r in results if r["status"] != "filled"]}

    # ---------------------------------------------------------------- per-game chart data
    def game_ladder(self, gid):
        """Model vs Kalshi probabilities for a game: P(home margin > x) and P(total > x)."""
        if gid not in self.models:
            raise ValueError("no model for this game - run a scan")
        res, g = self.models[gid]
        F, Ft = res["F"], res.get("Ft")

        def mid(c):
            if c["yes_bid"] and c["yes_ask"]:
                return (c["yes_bid"] + c["yes_ask"]) / 2
            return c["yes_bid"] or c["yes_ask"]

        spread_k, total_k = [], []
        for c in self.contracts.values():
            if c.get("game_id") != gid or mid(c) is None:
                continue
            m = mid(c)
            if c["kind"] == "game":
                spread_k.append({"x": 0, "y": m if c["team"] == g["home"] else 1 - m, "label": f"{c['team']} to win"})
            elif c["kind"] == "spread":
                if c["team"] == g["home"]:
                    spread_k.append({"x": c["strike"], "y": m, "label": f"{c['team']} by {c['strike'] + .5:g}+"})
                else:
                    spread_k.append({"x": -c["strike"], "y": 1 - m, "label": f"{c['team']} by {c['strike'] + .5:g}+"})
            else:
                total_k.append({"x": c["strike"], "y": m, "label": f"over {c['strike']:g}"})
        spread_p, total_p = [], []   # Polymarket mids, same transformation (pricing comparison only)
        for q in db.query("SELECT * FROM polymarket_quotes WHERE game_id=? AND mid IS NOT NULL", (gid,)):
            m = q["mid"]
            if q["kind"] == "game":
                spread_p.append({"x": 0, "y": m if q["team"] == g["home"] else 1 - m, "label": f"{q['team']} to win"})
            elif q["kind"] == "spread":
                x = q["strike"] if q["team"] == g["home"] else -q["strike"]
                y = m if q["team"] == g["home"] else 1 - m
                spread_p.append({"x": x, "y": y, "label": f"{q['team']} by {q['strike'] + .5:g}+"})
            else:
                total_p.append({"x": q["strike"], "y": m, "label": f"over {q['strike']:g}"})
        xs = [x / 2 for x in range(-80, 81)]
        txs = [x / 2 for x in range(30, 161)]
        return {
            "home": g["home"], "away": g["away"], "matchup": f"{g['away']} @ {g['home']}", "kickoff": g["kickoff"],
            "median_margin": res["median_margin"], "fair_total": res.get("fair_total"),
            "market_home_spread": res.get("market_home_spread"), "market_total": res.get("market_total"),
            "spread_model": [{"x": x, "y": 1 - F(x)} for x in xs],
            "spread_kalshi": sorted(spread_k, key=lambda p: p["x"]),
            "total_model": [{"x": x, "y": 1 - Ft(x)} for x in txs] if Ft else [],
            "total_kalshi": sorted(total_k, key=lambda p: p["x"]),
            "spread_poly": sorted(spread_p, key=lambda p: p["x"]),
            "total_poly": sorted(total_p, key=lambda p: p["x"]),
        }

    def kill(self):
        self.save_settings(auto=False, killed=True, halt_reason="kill switch")
        cancelled = self.cancel_all_resting("kill switch")
        s = self.settings()
        if s["mode"] != "paper":
            cl = self.client()
            for o in cl.orders("resting"):
                try:
                    cl.cancel_order(o["order_id"], o["ticker"])
                    cancelled += 1
                except KalshiError as e:
                    log.warning("cancel failed: %s", e)
        return cancelled

    def resume(self):
        return self.save_settings(killed=False, halt_reason=None)

    def set_auto(self, on):
        s = self.settings()
        if on and s["killed"]:
            raise ValueError("Reset the kill switch first")
        if on:   # drawdown is measured from the peak since auto-trading was last switched on
            return self.save_settings(auto=True, halt_reason=None, auto_since=db.utcnow())
        return self.save_settings(auto=False)

    @staticmethod
    def entry_expectation(mode, pos):
        """What was expected when this position was opened: the filled buy orders since the last close of the
        same contract/side, aggregated (fill-weighted). None if it was opened outside the app."""
        last_close = db.query_one(
            "SELECT MAX(ts) AS ts FROM trade_orders WHERE mode=? AND ticker=? AND side=? AND description LIKE 'CLOSE %' "
            "AND status IN ('filled','partial')", (mode, pos["ticker"], pos["side"]))["ts"]
        since = last_close or ""
        if mode == "paper":
            settled = db.query_one("SELECT MAX(settled_at) AS ts FROM paper_positions WHERE ticker=? AND side=? "
                                   "AND settled!=0", (pos["ticker"], pos["side"]))["ts"]
            since = max(since, settled or "")
        rows = db.query("SELECT * FROM trade_orders WHERE mode=? AND ticker=? AND side=? AND ts>? "
                        "AND status IN ('filled','partial') AND description NOT LIKE 'CLOSE %' ORDER BY ts",
                        (mode, pos["ticker"], pos["side"], since))
        rows = [r for r in rows if r["model_p"] is not None]
        if not rows:
            return None
        n = cost = fees = exp = 0.0
        for r in rows:
            k = float(r["fill_count"] if r["fill_count"] is not None else r["count"] or 0)
            px = r["avg_price"] if r["avg_price"] is not None else r["price"]
            n += k
            cost += k * px
            fees += r["fees"] or 0
            exp += k * r["model_p"]
        if n <= 0:
            return None
        last = rows[-1]
        try:
            sig = json.loads(last["signals"]) if last["signals"] else {}
        except ValueError:
            sig = {}
        return {
            "ts": rows[0]["ts"], "orders": len(rows), "count": n,
            "strategies": sorted({r["strategy"] or "ev_model" for r in rows}),
            "p": exp / n, "price": cost / n,                       # expected win probability, avg price paid
            "ev": exp / (cost + fees) - 1 if cost + fees > 0 else None,   # expected profit per $1 at entry
            "edge": exp / n - (cost + fees) / n,                   # p - all-in cost per contract
            # expected profit in $ for the whole position held now: contracts held x (p - all-in cost each)
            "exp_pnl": float(pos.get("count") or n) * (exp - cost - fees) / n,
            "mid": last["entry_mid"], "why": last["why"], "signals": sig,
        }

    def signals_now(self, pos):
        c = self.contracts.get(pos["ticker"])
        env = getattr(self, "env", None)
        if not c or not env or c.get("game_id") not in env.get("games", {}):
            return {}
        sig = strategies.signals(c, env)
        return {k: round(v if pos["side"] == "YES" else 1 - v, 4) for k, v in sig.items()}

    @staticmethod
    def strategy_stats(mode):
        out = {}
        for r in db.query("SELECT COALESCE(strategy, 'ev_model') AS st, COUNT(*) AS n, "
                          "SUM(CASE WHEN status IN ('filled','partial') THEN 1 ELSE 0 END) AS filled, "
                          "COUNT(clv) AS clv_n, AVG(clv) AS clv, AVG(clv_book) AS clv_book, "
                          "AVG(CASE WHEN clv IS NULL THEN NULL WHEN clv > 0 THEN 1.0 ELSE 0.0 END) AS clv_pos "
                          "FROM trade_orders WHERE mode=? AND description NOT LIKE 'CLOSE %' GROUP BY 1", (mode,)):
            out[r["st"]] = {"orders": r["n"], "filled": r["filled"], "clv_n": r["clv_n"], "clv": r["clv"],
                            "clv_book": r["clv_book"], "clv_pos": r["clv_pos"]}
        if mode == "paper":
            for r in db.query("SELECT COALESCE(strategy, 'ev_model') AS st, SUM(settled=0) AS open, "
                              "SUM(settled!=0) AS closed, "
                              "SUM(CASE WHEN settled!=0 THEN payout - cost - fees END) AS pnl, "
                              "SUM(CASE WHEN settled!=0 THEN cost + fees END) AS staked "
                              "FROM paper_positions GROUP BY 1"):
                out.setdefault(r["st"], {}).update(open=r["open"], closed=r["closed"], pnl=r["pnl"],
                                                   roi=(r["pnl"] / r["staked"]) if r["staked"] else None)
        return out

    def strategy_results(self, sid):
        """Everything the Strategy results page shows for one strategy ("all" = every strategy)."""
        if sid != "all" and sid not in strategies.STRATEGIES:
            raise ValueError("unknown strategy")
        s = self.settings()
        mode = s["mode"]
        cond, args = ("", ()) if sid == "all" else (" AND COALESCE(strategy, 'ev_model')=?", (sid,))
        orders = db.query("SELECT * FROM trade_orders WHERE mode=? AND description NOT LIKE 'CLOSE %'" + cond +
                          " ORDER BY id DESC LIMIT 300", (mode, *args))
        closed = db.query("SELECT * FROM paper_positions WHERE settled!=0" + cond + " ORDER BY settled_at DESC LIMIT 500",
                          args) if mode == "paper" else []
        try:
            port = self.portfolio()
        except Exception:  # noqa: BLE001
            port = {"positions": []}
        open_pos = []
        for p in port["positions"]:
            e = self.entry_expectation(mode, p)
            owner = (e or {}).get("strategies") or ([p.get("strategy")] if p.get("strategy") else [])
            if sid == "all" or sid in owner:
                open_pos.append({**{k: v for k, v in p.items() if k != "book"}, "entry": e})
        stats = self.strategy_stats(mode)
        if sid == "all":   # sum across strategies
            agg = {}
            for v in stats.values():
                for k in ("orders", "filled", "open", "closed", "pnl", "clv_n"):
                    agg[k] = (agg.get(k) or 0) + (v.get(k) or 0)
            n = agg.get("clv_n") or 0
            if n:
                agg["clv"] = sum((v.get("clv") or 0) * (v.get("clv_n") or 0) for v in stats.values()) / n
                agg["clv_pos"] = sum((v.get("clv_pos") or 0) * (v.get("clv_n") or 0) for v in stats.values()) / n
            staked = sum(p["cost"] + p["fees"] for p in closed)
            agg["roi"] = agg.get("pnl", 0) / staked if staked else None
            st = agg
        else:
            st = stats.get(sid, {})
        spec = strategies.STRATEGIES.get(sid, {})
        return {"strategy": sid, "mode": mode, "summary": spec.get("summary"), "cite": spec.get("cite"),
                "stats": st, "orders": orders, "closed": closed, "open": open_pos}

    # ---------------------------------------------------------------- UI state
    # ---------------------------------------------------------------- closed trades
    OPEN_SOURCES = ("auto", "manual")

    def closed_trades(self, s=None, limit=500):
        """Every closed position with its P&L (whole position, fees included), newest first.
        paper: settled / exited paper_positions (payout - cost - fees).
        demo / live, from Kalshi:
          * a market that settled: revenue + matched YES/NO pairs x $1 - YES cost - NO cost - fees
            (a position closed by buying the other side settles as pairs; Kalshi leaves pairs out of revenue)
          * sold back to zero, not settled yet: realised P&L - fees paid in the market
        The order log adds the side opened, entry price, strategy and how the trade was closed."""
        s = s or self.settings()
        if s["mode"] == "paper":
            out = []
            for r in db.query("SELECT * FROM paper_positions WHERE settled!=0 ORDER BY settled_at DESC LIMIT ?",
                              (limit if limit else -1,)):
                paid = (r["cost"] or 0) + (r["fees"] or 0)
                pnl = (r["payout"] or 0) - paid
                out.append({"ticker": r["ticker"], "description": r["description"], "game_id": r["game_id"],
                            "side": r["side"], "count": r["count"], "entry": r["cost"] / r["count"] if r["count"] else None,
                            "cost": r["cost"], "fees": r["fees"], "proceeds": r["payout"], "pnl": pnl,
                            "pct": pnl / paid if paid else None, "opened": r["opened_at"], "closed": r["settled_at"],
                            "how": self._close_how(s["mode"], r["ticker"])
                            or f"settled {'won' if (r['payout'] or 0) > 0 else 'lost'}", "strategy": None})
            return self._with_orders(s["mode"], out)
        now = time.monotonic()
        cached = getattr(self, "_closed_cache", None)
        if cached and cached[0] == s["mode"] and now - cached[1] < 60:      # two Kalshi calls; refreshed each minute
            return cached[2]
        cl = self.client(s["mode"])
        out, seen = [], set()
        for st in self._settlements(cl):
            t = st["ticker"]
            seen.add(t)
            y, n = float(st.get("yes_count_fp") or 0), float(st.get("no_count_fp") or 0)
            yc, nc = float(st.get("yes_total_cost_dollars") or 0), float(st.get("no_total_cost_dollars") or 0)
            fees = float(st.get("fee_cost") or 0)
            pairs = min(y, n)
            proceeds = float(st.get("revenue_dollars") or 0) + pairs
            pnl = proceeds - yc - nc - fees
            held = "YES" if y > n else "NO" if n > y else None
            res = (st.get("market_result") or "").upper()
            how = (f"settled {'won' if held == res else 'lost'}" if held else "closed")
            out.append({"ticker": t, "side": held, "count": max(y, n), "cost": None, "fees": fees,
                        "proceeds": proceeds, "pnl": pnl, "pct": None, "_yc": yc, "_nc": nc,
                        "closed": st.get("settled_time"), "how": how, "result": res})
        for p in self._all_positions(cl):
            t = p["ticker"]
            if t in seen or float(p.get("position_fp") or 0) != 0 or not float(p.get("total_traded_dollars") or 0):
                continue
            fees = float(p.get("fees_paid_dollars") or 0)
            pnl = float(p.get("realized_pnl_dollars") or 0) - fees
            out.append({"ticker": t, "side": None, "count": None, "cost": None, "fees": fees, "proceeds": None,
                        "pnl": pnl, "pct": None, "closed": p.get("last_updated_ts"), "how": "sold"})
        out = self._with_orders(s["mode"], out)
        out.sort(key=lambda r: r.get("closed") or "", reverse=True)
        self._closed_cache = (s["mode"], now, out)
        return out

    @staticmethod
    def _settlements(cl):
        out, cursor = [], None
        for _ in range(10):
            p = {"limit": 200, **({"cursor": cursor} if cursor else {})}
            d = cl._req("GET", "/portfolio/settlements", p)
            out += d.get("settlements", [])
            cursor = d.get("cursor")
            if not cursor:
                break
        return out

    @staticmethod
    def _all_positions(cl):
        """Every market position, closed ones included (positions() keeps only open ones)."""
        out, cursor = [], None
        for _ in range(10):
            p = {"limit": 1000, **({"cursor": cursor} if cursor else {})}
            d = cl._req("GET", "/portfolio/positions", p)
            out += d.get("market_positions", [])
            cursor = d.get("cursor")
            if not cursor:
                break
        return out

    def _close_how(self, mode, ticker):
        r = db.query_one("SELECT source FROM trade_orders WHERE mode=? AND ticker=? AND COALESCE(fill_count, 0)>0 "
                         "AND source NOT IN ('auto', 'manual') ORDER BY id DESC LIMIT 1", (mode, ticker))
        return r["source"] if r else None

    def _with_orders(self, mode, rows):
        """Fill side / count / entry price / cost / strategy / game / how-closed from the order log."""
        for r in rows:
            fills = db.query("SELECT * FROM trade_orders WHERE mode=? AND ticker=? AND COALESCE(fill_count, 0)>0 "
                             "ORDER BY id", (mode, r["ticker"]))
            opens = [o for o in fills if o["source"] in self.OPEN_SOURCES]
            closes = [o for o in fills if o["source"] not in self.OPEN_SOURCES]
            if opens:
                n = sum(o["fill_count"] for o in opens)
                avg = sum(o["fill_count"] * (o["avg_price"] or o["price"]) for o in opens) / n
                r.setdefault("side", None)
                r["side"] = r["side"] or opens[0]["side"]
                r["count"] = r["count"] or n
                r["entry"] = r.get("entry") or avg
                r["opened"] = r.get("opened") or opens[0]["ts"]
                r["strategy"] = r.get("strategy") or opens[0].get("strategy")
                r["game_id"] = r.get("game_id") or opens[0]["game_id"]
                r["description"] = r.get("description") or opens[0]["description"]
                if r.get("cost") is None:
                    r["cost"] = avg * n
            if "_yc" in r:   # settlement: cost = the side opened; buying the other side to close counts against proceeds
                yc, nc = r.pop("_yc"), r.pop("_nc")
                side = r.get("side") or ("YES" if yc >= nc else "NO")
                r["side"] = side
                r["cost"], other = (yc, nc) if side == "YES" else (nc, yc)
                r["proceeds"] -= other
            if closes:
                src = closes[-1]["source"]
                how = r.get("how")
                if how in ("sold", "closed", "settled", None) or str(how).startswith(src):
                    r["how"] = src if how in ("sold", "closed", "settled", None) else how
                else:
                    r["how"] = f"{src} + {how}"
            r.setdefault("description", None)
            r["description"] = r["description"] or r["ticker"]
            if r.get("proceeds") is None and r.get("cost") is not None:
                r["proceeds"] = r["pnl"] + r["cost"] + (r.get("fees") or 0)
            if r.get("pct") is None and r.get("cost"):
                r["pct"] = r["pnl"] / (r["cost"] + (r.get("fees") or 0))
            for k in ("entry", "opened", "strategy", "game_id"):
                r.setdefault(k, None)
        return rows

    @staticmethod
    def _ts(v):
        try:
            d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
            return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            return None

    def orders_with_pnl(self, mode, closed, port, limit=50):
        """limit None = every order."""
        """The order log with each filled order's final P&L once its trade is closed. An order belongs to the
        first closed trade on its contract (and side) that closed at or after it. Opening orders carry their
        share of the trade's P&L (by contracts filled); the order that closed it carries the whole trade's.
        Orders on positions still held are marked open."""
        orders = db.query("SELECT * FROM trade_orders WHERE mode=? ORDER BY id DESC LIMIT ?",
                          (mode, limit if limit else -1))
        held = {(p["ticker"], p["side"]) for p in port.get("positions") or []}
        trades = {}
        for c in closed:
            end = self._ts(c.get("closed"))
            if end is not None:
                trades.setdefault(c["ticker"], []).append((end, c))
        for v in trades.values():
            v.sort(key=lambda x: x[0])

        def trade_of(o):
            ts = self._ts(o["ts"])
            for end, c in trades.get(o["ticker"], []):
                if ts and ts <= end + timedelta(seconds=5) and (not c.get("side") or c["side"] == o["side"]):
                    return c
            return None

        shares = {}
        for t in {o["ticker"] for o in orders if (o.get("fill_count") or 0) > 0}:
            if t not in trades:
                continue
            per = {}
            for o in db.query("SELECT id, ts, ticker, side, source, fill_count FROM trade_orders WHERE mode=? AND ticker=? "
                              "AND COALESCE(fill_count, 0)>0", (mode, t)):
                c = trade_of(o)
                if c is not None and o["source"] in self.OPEN_SOURCES:
                    per.setdefault(id(c), []).append(o)
            for lst in per.values():
                n = sum(x["fill_count"] for x in lst)
                for x in lst:
                    shares[x["id"]] = x["fill_count"] / n if n else 0
        for o in orders:
            o["pnl"] = o["trade_pnl"] = o["trade_how"] = o["pnl_role"] = o["trade_strategy"] = None
            if not (o.get("fill_count") or 0) > 0:
                continue
            c = trade_of(o)
            if c is None:
                if (o["ticker"], o["side"]) in held:
                    o["pnl_role"] = "open"
                continue
            o["trade_pnl"], o["trade_how"], o["trade_strategy"] = c.get("pnl"), c.get("how"), c.get("strategy")
            if o["source"] in self.OPEN_SOURCES:
                o["pnl_role"] = "open_share"
                o["pnl"] = None if c.get("pnl") is None else c["pnl"] * shares.get(o["id"], 1.0)
            else:
                o["pnl_role"] = "close"
                o["pnl"] = c.get("pnl")
        return orders

    def export(self, mode):
        """Everything for the Trade export page in one mode: every order submitted (with its trade's final P/L),
        every closed trade, and the open positions when it is the current mode. -> dict with an error text for
        a part that could not be read (e.g. no keys for that exchange)."""
        if mode not in MODES:
            raise ValueError("unknown mode")
        s = {**self.settings(), "mode": mode}
        current = mode == self.settings()["mode"]
        out = {"mode": mode, "current": current, "errors": []}
        try:
            port = self.portfolio() if current else {"positions": []}
        except Exception as e:  # noqa: BLE001
            port = {"positions": []}
            out["errors"].append(f"open positions: {e}")
        try:
            closed = self.closed_trades(s, limit=None)
        except Exception as e:  # noqa: BLE001
            closed = []
            out["errors"].append(f"closed trades: {e}")
        out["orders"] = self.orders_with_pnl(mode, closed, port, limit=None)
        out["trades"] = closed
        out["open"] = port["positions"]
        return out

    def state(self):
        s = self.settings()
        err = self.last_error
        try:
            port = self.portfolio()
        except Exception as e:  # noqa: BLE001
            port = {"cash": None, "exposure": None, "equity": None, "positions": [], "realized": None}
            err = f"portfolio: {e}"
        start = self.day_start_equity(s["mode"])
        opps = []
        pending = {"_resting": self.resting(s)}
        for o in self.opps:
            ok, reason, count, cost = self.check(o, s, port, pending)
            opps.append({**o, "ok": ok, "reason": reason, "count": count, "cost": cost})
        for p in port["positions"]:
            mp = self.model_p.get(p["ticker"])
            p["model_p"] = None if mp is None else (mp if p["side"] == "YES" else 1 - mp)
            p["entry"] = self.entry_expectation(s["mode"], p)
            if not p.get("strategy"):
                try:
                    p["strategy"] = self._opened(s, p)[0]
                except Exception:  # noqa: BLE001
                    p["strategy"] = None
            rule = self.exit_rule(s, p)
            p["exit"] = {"tp": rule["tp"], "sl": rule["sl"], **self.exit_status(s, p, rule),
                         "pending": {leg: self.exit_hits.get((p["ticker"], p["side"], leg), 0) for leg in ("tp", "sl")}}
            p["signals_now"] = self.signals_now(p)
        try:
            closed = self.closed_trades(s)
        except Exception as e:  # noqa: BLE001
            closed = []
            err = err or f"closed trades: {e}"
        ours = {r["order_id"]: r for r in pending["_resting"]}
        resting = [{"order_id": r["order_id"], "ticker": r["ticker"], "description": r["description"],
                    "side": r["side"], "price": r["price"], "count": r["count"] - (r.get("fill_count") or 0),
                    "strategy": r["strategy"], "ts": r["ts"]} for r in ours.values()]
        if s["mode"] != "paper":
            try:   # also show resting orders placed elsewhere (e.g. on kalshi.com)
                for o in self.client().orders("resting"):
                    if o.get("order_id") in ours:
                        continue
                    yp = float(o.get("yes_price_dollars") or 0)
                    bs = o.get("side") or o.get("book_side")
                    resting.append({"order_id": o.get("order_id"), "ticker": o.get("ticker"), "description": o.get("ticker"),
                                    "side": "YES" if bs in ("bid", "yes") else "NO",
                                    "price": yp if bs in ("bid", "yes") else 1 - yp,
                                    "count": float(o.get("remaining_count_fp") or o.get("remaining_count") or 0),
                                    "strategy": "external", "ts": o.get("created_time")})
            except Exception as e:  # noqa: BLE001
                err = f"orders: {e}"
        return {
            "settings": s, "allow_live": Config.KALSHI_ALLOW_LIVE,
            "has_demo_keys": bool(Config.KALSHI_DEMO_KEY_ID and Config.KALSHI_DEMO_PRIVATE_KEY_PATH),
            "has_live_keys": bool(Config.KALSHI_LIVE_KEY_ID and Config.KALSHI_LIVE_PRIVATE_KEY_PATH),
            "portfolio": port, "day_pnl": (port["equity"] - start) if (start is not None and port["equity"] is not None) else None,
            "opportunities": opps, "resting": resting,
            "strategies": [{"id": v["id"], "name": v["name"], "enabled": v["enabled"], "order": v["order"],
                            "kinds": {i["key"][5:]: bool(i["value"]) for i in v["items"] if i["key"].startswith("kind_")}}
                           for v in strategies.view()],
            "signal_names": strategies.SIGNAL_NAMES,
            "strategy_stats": self.strategy_stats(s["mode"]), "strategy_errors": self.strategy_errors,
            "orders": self.orders_with_pnl(s["mode"], closed, port),
            "equity": db.query("SELECT ts, equity FROM equity_snapshots WHERE mode=? ORDER BY ts DESC LIMIT 2000",
                               (s["mode"],))[::-1],
            "closed": closed,
            "last_cycle": self.last_cycle, "error": err, "last_refresh": db.get_meta("last_refresh"),
        }


ENGINE = Engine()

