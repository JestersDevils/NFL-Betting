"""Update check for the packaged Windows / macOS app.

packaging/build.py stamps the release tag into nflbet/_build.py (VERSION). Only a packaged build has it, so the
check runs only there (from source, update with git pull). Every few hours the app reads the latest GitHub release
of this repo; when it is newer than the running version and has a download for this computer, every page shows a
banner with the download link. Nothing is downloaded or installed automatically.
"""
import platform
import re
import sys
import threading
import time

REPO = "JestersDevils/NFL-Betting"
LATEST = f"https://api.github.com/repos/{REPO}/releases/latest"
RELEASES = f"https://github.com/{REPO}/releases/latest"
CHECK_EVERY_S = 6 * 3600

try:
    from ._build import VERSION
except ImportError:
    VERSION = None

_STATE = {"t": 0.0, "result": None, "error": None, "running": False}
_LOCK = threading.Lock()


def parse(v):
    m = re.match(r"v?(\d+)\.(\d+)\.(\d+)", v or "")
    return tuple(int(x) for x in m.groups()) if m else None


def asset_names():
    """Download names for this computer, best first."""
    if sys.platform == "darwin":
        arm = platform.machine().lower() in ("arm64", "aarch64")
        # Apple Silicon runs the Intel build too (Rosetta) when the native one isn't published
        return ["NFLLinesLab-macOS-AppleSilicon.zip", "NFLLinesLab-macOS-Intel.zip"] if arm else \
            ["NFLLinesLab-macOS-Intel.zip"]
    if sys.platform.startswith("win"):
        return ["NFLLinesLab-Windows.zip"]
    return []


def evaluate(release, current, names):
    """-> update info dict when `release` (GitHub API JSON) is newer than `current` and has a download here."""
    latest, have = parse(release.get("tag_name")), parse(current)
    if not latest or not have or latest <= have or release.get("draft") or release.get("prerelease"):
        return None
    assets = {a.get("name"): a.get("browser_download_url") for a in release.get("assets") or []}
    url = next((assets[n] for n in names if assets.get(n)), None)
    if not url:
        return None      # e.g. the Mac build of this release is not published yet: say nothing until it is
    return {"latest": release["tag_name"], "current": current, "download": url,
            "page": release.get("html_url") or RELEASES, "name": release.get("name") or release["tag_name"]}


def _check():
    from .http import get_json
    try:
        data, _ = get_json(LATEST, timeout=15, headers={"Accept": "application/vnd.github+json"})
        res = evaluate(data, VERSION, asset_names())
        with _LOCK:
            _STATE.update(result=res, error=None)
        if res:
            print(f"\n*** Update available: NFL Lines Lab {res['latest']} (you have {VERSION}). "
                  f"Download: {res['download']}\n", flush=True)
    except Exception as e:  # noqa: BLE001  offline / rate limited: try again later
        with _LOCK:
            _STATE["error"] = f"{type(e).__name__}: {e}"
    finally:
        with _LOCK:
            _STATE["running"] = False


def status():
    """The cached result for the pages (never waits on the network); refreshes in the background when stale."""
    if not VERSION:
        return None
    with _LOCK:
        stale = time.time() - _STATE["t"] > CHECK_EVERY_S
        if stale and not _STATE["running"]:
            _STATE.update(t=time.time(), running=True)
            threading.Thread(target=_check, daemon=True, name="update-check").start()
        return _STATE["result"]
