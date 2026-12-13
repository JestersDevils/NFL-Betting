"""Shared HTTP session. Generic browser-like UA; no personal info is sent to any source."""
import requests

SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
})


def get_json(url, params=None, timeout=20, headers=None):
    r = SESSION.get(url, params=params, timeout=timeout, headers=headers)
    r.raise_for_status()
    return r.json(), r


def get_text(url, params=None, timeout=20):
    r = SESSION.get(url, params=params, timeout=timeout)
    r.raise_for_status()
    return r.text
