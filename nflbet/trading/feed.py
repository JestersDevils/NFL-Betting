"""Real-time Kalshi NFL prices for KXNFLGAME / KXNFLSPREAD / KXNFLTOTAL.

The feed follows the trading mode's exchange:
  demo        -> wss://external-api-ws.demo.kalshi.co/trade-api/ws/v2  (the prices demo orders fill against)
  live, paper -> wss://api.elections.kalshi.com/trade-api/ws/v2
  (KALSHI_WS_URL in .env overrides the URL.)

How: one REST snapshot of every open contract on that exchange, then a signed websocket subscription to the
"ticker" channel for those markets; each tick updates bid / ask / last / volume in place. The REST snapshot is
re-read every minute to pick up new markets. If the websocket can't connect (no API key, network), the feed
falls back to re-reading the REST snapshot every KALSHI_FEED_SECONDS (default 2) and retries the socket.

Used by:
  * markets.fetch_contracts: the trading engine prices from the feed instead of its own request when fresh
  * /api/kalshi/live: pages update Kalshi odds and quotes in place (static/kalshi_live.js)
  * the kalshi table (production exchange only): a per-game row when the price moves, so the model's Kalshi
    signal is current. Demo prices never feed the model; in demo mode the hourly refresh keeps doing that.
"""
import asyncio
import json
import logging
import threading
import time
from datetime import datetime, timezone

from .. import db
from ..config import Config

log = logging.getLogger("nflbet")

WS_URLS = {"demo": "wss://external-api-ws.demo.kalshi.co/trade-api/ws/v2",
           "live": "wss://api.elections.kalshi.com/trade-api/ws/v2"}
SERIES = {"game": "KXNFLGAME", "spread": "KXNFLSPREAD", "total": "KXNFLTOTAL"}
RESNAPSHOT = 60          # seconds between REST re-reads while the socket is up (new markets, resync)
FALLBACK_RETRY = 30      # seconds of polling before trying the socket again
# websocket ticker fields -> REST market fields
TICK_FIELDS = {"price_dollars": "last_price_dollars", "yes_bid_dollars": "yes_bid_dollars",
               "yes_ask_dollars": "yes_ask_dollars", "volume_fp": "volume_fp", "open_interest_fp": "open_interest_fp",
               "yes_bid_size_fp": "yes_bid_size_fp", "yes_ask_size_fp": "yes_ask_size_fp",
               "price": "last_price", "yes_bid": "yes_bid", "yes_ask": "yes_ask", "volume": "volume"}


class KalshiFeed:
    def __init__(self):
        self.raw = {}            # ticker -> raw market dict (with _kind), updated by ticks
        self.quotes = {}         # ticker -> parsed contract + game_id + mid + moved (+1 / -1 / 0) + changed_at
        self.games = {}          # game_id -> {home, away, home_prob, away_prob, bids/asks, volume, moved}
        self.ts = None           # wall-clock ISO time of the last update
        self.mono = 0.0          # monotonic time of the last update (or of the socket being alive)
        self.error = None
        self.env = None          # demo / live
        self.source = None       # websocket / polling
        self.ticks = 0           # ticker messages received since start
        self.interval = 2.0
        self._events = {}        # event ticker -> (game id or None, when looked up)
        self._saved = {}         # game id -> (home_prob, monotonic time) of the last kalshi-table row
        self._thread = None
        self._lock = threading.Lock()

    # ---------------------------------------------------------------- lifecycle
    def start(self, interval=2.0):
        if self._thread and self._thread.is_alive():
            return
        self.interval = max(1.0, float(interval))
        self._thread = threading.Thread(target=self._loop, name="kalshi-feed", daemon=True)
        self._thread.start()

    @staticmethod
    def _env():
        s = db.get_meta("trading_settings") or {}
        return "demo" if s.get("mode") == "demo" else "live"

    def _loop(self):
        while True:
            env = self._env()
            try:
                asyncio.run(self._websocket(env))        # returns when the trading mode changes
                continue
            except Exception as e:  # noqa: BLE001  fall back to polling, then try the socket again
                self.error = f"websocket: {type(e).__name__}: {e}"
                log.info("kalshi feed %s", self.error)
            self.source = "polling"
            until = time.monotonic() + FALLBACK_RETRY
            wait = self.interval
            while time.monotonic() < until and self._env() == env:
                try:
                    self._rebuild(self._snapshot_rest(env), env)
                    wait = self.interval
                except Exception as e:  # noqa: BLE001  back off on errors (429s included), never die
                    self.error = f"polling: {type(e).__name__}: {e}"
                    wait = min(max(wait * 2, 5), 60)
                time.sleep(wait)

    def age(self):
        return None if not self.mono else time.monotonic() - self.mono

    def fresh(self, max_age=10):
        a = self.age()
        return a is not None and a <= max_age

    # ---------------------------------------------------------------- data sources
    @staticmethod
    def _snapshot_rest(env):
        from ..http import get_json
        from .client import BASES
        out = {}
        for kind, series in SERIES.items():
            cursor = None
            for _ in range(10):
                params = {"series_ticker": series, "status": "open", "limit": 1000, **({"cursor": cursor} if cursor else {})}
                d, _ = get_json(f"{BASES[env]}/markets", params)
                for m in d.get("markets", []):
                    m["_kind"] = kind
                    out[m["ticker"]] = m
                cursor = d.get("cursor")
                if not cursor:
                    break
        return out

    @staticmethod
    def _signed_headers(env, url):
        from .client import KalshiClient
        key, path = ((Config.KALSHI_DEMO_KEY_ID, Config.KALSHI_DEMO_PRIVATE_KEY_PATH) if env == "demo"
                     else (Config.KALSHI_LIVE_KEY_ID, Config.KALSHI_LIVE_PRIVATE_KEY_PATH))
        h = KalshiClient(env, key, path)._headers("GET", url.replace("wss://", "https://", 1))
        h.pop("Content-Type", None)
        return h

    async def _websocket(self, env):
        import websockets
        url = Config.KALSHI_WS_URL or WS_URLS[env]
        raw = self._snapshot_rest(env)
        self._rebuild(raw, env)
        async with websockets.connect(url, additional_headers=self._signed_headers(env, url),
                                      ping_interval=20, open_timeout=15, max_size=None) as ws:
            sub_id = 1
            await ws.send(json.dumps({"id": sub_id, "cmd": "subscribe",
                                      "params": {"channels": ["ticker"], "market_tickers": sorted(raw)}}))
            self.source, self.error = "websocket", None
            subscribed, dirty = set(raw), False
            last_build = last_snap = last_env = time.monotonic()
            while True:
                try:
                    msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=1))
                except asyncio.TimeoutError:
                    msg = None
                now = time.monotonic()
                if msg and msg.get("type") == "ticker":
                    t = msg.get("msg") or {}
                    m = raw.get(t.get("market_ticker"))
                    if m is not None:
                        for src, dst in TICK_FIELDS.items():
                            if t.get(src) is not None:
                                m[dst] = t[src]
                        self.ticks += 1
                        dirty = True
                elif msg and msg.get("type") == "error":
                    raise RuntimeError(f"Kalshi websocket error: {msg.get('msg')}")
                if now - last_snap >= RESNAPSHOT:          # new markets, and a resync of every price
                    last_snap = now
                    fresh = await asyncio.to_thread(self._snapshot_rest, env)
                    new = sorted(set(fresh) - subscribed)
                    raw = {**fresh, **{k: v for k, v in raw.items() if k in fresh}}
                    if new:
                        sub_id += 1
                        await ws.send(json.dumps({"id": sub_id, "cmd": "subscribe",
                                                  "params": {"channels": ["ticker"], "market_tickers": new}}))
                        subscribed |= set(new)
                    dirty = True
                if dirty and now - last_build >= 1:
                    self._rebuild(raw, env)
                    last_build, dirty = now, False
                elif not dirty:
                    self.mono = now                                # the socket is up: prices are current
                if now - last_env >= 5:
                    last_env = now
                    if self._env() != env:                         # trading mode switched exchange
                        return

    # ---------------------------------------------------------------- derived views
    def _rebuild(self, raw, env):
        from . import markets
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        quotes, games = {}, {}
        for m in list(raw.values()):
            c = markets.parse_contract(m)
            if not c:
                continue
            gid = self._game_for(c)
            old = self.quotes.get(c["ticker"])
            mid = _mid(c)
            moved, changed = 0, now_iso
            if old:
                om = old.get("mid")
                moved = 0 if (mid is None or om is None or abs(mid - om) < 1e-9) else (1 if mid > om else -1)
                changed = now_iso if moved else old.get("changed_at")
            quotes[c["ticker"]] = {**{k: v for k, v in c.items() if k != "time"}, "game_id": gid, "mid": mid,
                                   "moved": moved, "changed_at": changed}
            if c["kind"] == "game" and gid and mid is not None:
                gg = games.setdefault(gid, {"teams": {}, "volume": 0, "bid": {}, "ask": {}})
                gg["teams"][c["team"]] = mid
                gg["bid"][c["team"]], gg["ask"][c["team"]] = c["yes_bid"], c["yes_ask"]
                gg["volume"] += c["volume"] or 0
        out = {}
        if games:
            meta = {g["id"]: g for g in db.query(
                f"SELECT id, home, away FROM games WHERE id IN ({','.join('?' * len(games))})", tuple(games))}
            for gid, gg in games.items():
                g = meta.get(gid)
                if not g or g["home"] not in gg["teams"] or g["away"] not in gg["teams"]:
                    continue
                ph, pa = gg["teams"][g["home"]], gg["teams"][g["away"]]
                if ph + pa <= 0:
                    continue
                old = self.games.get(gid, {})
                hp = ph / (ph + pa)
                out[gid] = {"home": g["home"], "away": g["away"], "home_prob": hp, "away_prob": 1 - hp,
                            "home_bid": gg["bid"][g["home"]], "home_ask": gg["ask"][g["home"]],
                            "away_bid": gg["bid"][g["away"]], "away_ask": gg["ask"][g["away"]],
                            "volume": gg["volume"],
                            "moved": 0 if "home_prob" not in old or abs(old["home_prob"] - hp) < 1e-9
                            else (1 if hp > old["home_prob"] else -1)}
        with self._lock:
            self.raw = {k: dict(v) for k, v in raw.items()}
            self.quotes, self.games, self.env = quotes, out, env
            self.ts, self.mono = now_iso, time.monotonic()
        if env == "live":
            self._save_model_rows(out)

    def _game_for(self, c):
        ev = c.get("event_ticker")
        hit = self._events.get(ev)
        if hit and (hit[0] or time.monotonic() - hit[1] < 600):   # unmatched events: look again every 10 min
            return hit[0]
        gid = None
        if c.get("pair"):
            from ..services.refresh import _match_game
            a, b = c["pair"]
            t = c["time"].isoformat() if c.get("time") else None
            for home, away in ((b, a), (a, b)):
                g = _match_game(home, away, t)
                if g:
                    gid = g["id"]
                    break
        self._events[ev] = (gid, time.monotonic())
        return gid

    def _save_model_rows(self, games):
        """A kalshi-table row per game whose production price moved (or every 15 min): the model's Kalshi input."""
        now, mono, rows = db.utcnow(), time.monotonic(), []
        for gid, g in games.items():
            last = self._saved.get(gid)
            if last and (abs(last[0] - g["home_prob"]) < 1e-9 or mono - last[1] < 60) and mono - last[1] < 900:
                continue
            self._saved[gid] = (g["home_prob"], mono)
            rows.append((gid, now, g["home_prob"], g["away_prob"], int(g["volume"]), "feed"))
        if rows:
            with db.connect() as cx:
                cx.executemany("INSERT INTO kalshi(game_id, fetched_at, home_prob, away_prob, volume, tickers) "
                               "VALUES(?,?,?,?,?,?)", rows)

    # ---------------------------------------------------------------- readers
    def contracts(self, kinds):
        with self._lock:
            return [dict(m) for m in self.raw.values() if m["_kind"] in kinds]

    def view(self, game_id=None):
        with self._lock:
            out = {"ts": self.ts, "age": self.age(), "error": self.error, "env": self.env, "source": self.source,
                   "ticks": self.ticks, "running": bool(self._thread and self._thread.is_alive()),
                   "games": dict(self.games)}
            if game_id:
                out["quotes"] = sorted((q for q in self.quotes.values() if q["game_id"] == game_id),
                                       key=lambda q: ({"game": 0, "spread": 1, "total": 2}[q["kind"]],
                                                      q.get("team") or "", q.get("strike") or 0))
            return out


def _mid(c):
    b, a = c.get("yes_bid"), c.get("yes_ask")
    if b and a and a >= b:
        return (a + b) / 2
    return c.get("last")


FEED = KalshiFeed()
