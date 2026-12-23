"""Authenticated Kalshi trade-api v2 client (orders use the V2 endpoints; legacy /portfolio/orders writes are 410).

Signing: message = timestamp_ms + METHOD + path (incl. /trade-api/v2, no query string);
RSA keys -> RSA-PSS / SHA-256 / MGF1-SHA256 / salt = digest length; Ed25519 keys sign the message directly.
"""
import base64
import time
import uuid
from pathlib import Path
from urllib.parse import urlparse

import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa

BASES = {
    "demo": "https://demo-api.kalshi.co/trade-api/v2",
    "live": "https://api.elections.kalshi.com/trade-api/v2",
}


class KalshiError(Exception):
    def __init__(self, status, body):
        self.status, self.body = status, body
        err = body.get("error", {}) if isinstance(body, dict) else {}
        super().__init__(f"HTTP {status} {err.get('code', '')}: {err.get('message', body)}")
        self.code = err.get("code")


class KalshiClient:
    def __init__(self, env, key_id, private_key_path):
        if env not in BASES:
            raise ValueError("env must be 'demo' or 'live'")
        if not key_id or not private_key_path:
            raise ValueError(f"Kalshi {env} API key id / private key path not configured in .env")
        self.env = env
        self.base = BASES[env]
        self.key_id = key_id
        pem = Path(private_key_path).expanduser().read_bytes()
        self.key = serialization.load_pem_private_key(pem, password=None)
        self.session = requests.Session()

    # ---------------------------------------------------------------- signing
    def _sign(self, msg: bytes) -> str:
        if isinstance(self.key, rsa.RSAPrivateKey):
            sig = self.key.sign(msg, padding.PSS(mgf=padding.MGF1(hashes.SHA256()),
                                                 salt_length=padding.PSS.DIGEST_LENGTH), hashes.SHA256())
        elif isinstance(self.key, ed25519.Ed25519PrivateKey):
            sig = self.key.sign(msg)
        else:
            raise ValueError("Unsupported Kalshi key type (use RSA or Ed25519)")
        return base64.b64encode(sig).decode()

    def _headers(self, method, url):
        ts = str(int(time.time() * 1000))
        path = urlparse(url).path
        return {
            "KALSHI-ACCESS-KEY": self.key_id,
            "KALSHI-ACCESS-TIMESTAMP": ts,
            "KALSHI-ACCESS-SIGNATURE": self._sign((ts + method.upper() + path).encode()),
            "Content-Type": "application/json",
        }

    def _req(self, method, path, params=None, body=None):
        url = self.base + path
        r = self.session.request(method, url, params=params, json=body, headers=self._headers(method, url), timeout=15)
        try:
            data = r.json()
        except ValueError:
            data = {"raw": r.text}
        if r.status_code >= 400:
            raise KalshiError(r.status_code, data)
        return data

    # ---------------------------------------------------------------- portfolio
    def balance(self):
        return self._req("GET", "/portfolio/balance")

    def positions(self):
        out, cursor = [], None
        for _ in range(10):
            p = {"count_filter": "position", "limit": 1000}
            if cursor:
                p["cursor"] = cursor
            d = self._req("GET", "/portfolio/positions", p)
            out += d.get("market_positions", [])
            cursor = d.get("cursor")
            if not cursor:
                break
        return out

    def markets(self, tickers):
        """Quotes for specific markets on THIS exchange (demo prices differ from production)."""
        out = {}
        tickers = list(tickers)
        for i in range(0, len(tickers), 100):
            d = self._req("GET", "/markets", {"tickers": ",".join(tickers[i:i + 100]), "limit": 100})
            for m in d.get("markets", []):
                out[m["ticker"]] = m
        return out

    def orders(self, status="resting"):
        return self._req("GET", "/portfolio/orders", {"status": status, "limit": 200}).get("orders", [])

    def get_order(self, order_id):
        return self._req("GET", f"/portfolio/orders/{order_id}").get("order", {})

    def fills(self, limit=100):
        return self._req("GET", "/portfolio/fills", {"limit": limit}).get("fills", [])

    def orderbook(self, ticker, depth=5):
        return self._req("GET", f"/markets/{ticker}/orderbook", {"depth": depth}).get("orderbook_fp", {})

    # ---------------------------------------------------------------- orders (V2)
    def create_order(self, ticker, book_side, count, yes_price, time_in_force="immediate_or_cancel",
                     client_order_id=None, reduce_only=False, post_only=False, expires=None):
        """book_side 'bid' = buy YES at yes_price; 'ask' = sell YES at yes_price (= buy NO at 1 - yes_price).
        post_only (good_till_canceled only): Kalshi rejects the order (400 "post only cross") rather than let it
        take liquidity, so it can only ever fill as the maker.
        expires (good_till_canceled only): unix seconds after which Kalshi itself cancels the order, so nothing is left
        resting if this app stops running."""
        body = {
            "ticker": ticker,
            "side": book_side,
            "count": f"{int(count)}.00",
            "price": f"{yes_price:.4f}",
            "time_in_force": time_in_force,
            "self_trade_prevention_type": "taker_at_cross",
            "client_order_id": client_order_id or f"nflbet-{uuid.uuid4().hex[:24]}",
        }
        if reduce_only:  # closing orders can only shrink a position (Kalshi requires IOC with this)
            body["reduce_only"] = True
        if post_only:
            body["post_only"] = True
        if expires and time_in_force == "good_till_canceled":
            body["expiration_time"] = int(expires)
        return self._req("POST", "/portfolio/events/orders", body=body), body["client_order_id"]

    def cancel_order(self, order_id, ticker):
        return self._req("DELETE", f"/portfolio/events/orders/{order_id}", {"market_ticker": ticker})
