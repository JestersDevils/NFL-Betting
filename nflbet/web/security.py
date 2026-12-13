"""Local-app hardening. The app stores API keys and can place real-money orders, so:

* per-install random session secret (never a value from the public repo)
* every POST needs a CSRF token (hidden form field or X-CSRF-Token header), so another website open
  in your browser cannot submit forms to http://127.0.0.1 behind your back
* only localhost Host headers are served (blocks DNS-rebinding tricks). With HOST=0.0.0.0 in .env (reachable
  from the local network) private LAN addresses (10.x, 172.16-31.x, 192.168.x) and this computer's name are also
  served; other names still are not, so a web page cannot rebind its own domain to this app.
"""
import hmac
import ipaddress
import secrets
import socket

from flask import abort, request, session

from ..config import DATA_DIR, Config

SECRET_FILE = DATA_DIR / ".secret_key"
LOCAL_HOSTS = {"127.0.0.1", "localhost", "[::1]"}


def _secret():
    if not SECRET_FILE.exists():
        SECRET_FILE.write_text(secrets.token_hex(32))
    return SECRET_FILE.read_text().strip()


def lan_names():
    name = socket.gethostname().lower()
    return {name, f"{name}.local", f"{name}.lan", f"{name}.home"}


def allowed_host(host, lan=None):
    """localhost always; with LAN access on, private IPv4 addresses and this computer's name too."""
    host = (host or "").lower()
    if host in LOCAL_HOSTS:
        return True
    lan = Config.HOST in ("0.0.0.0", "") if lan is None else lan
    if not lan:
        return False
    try:
        ip = ipaddress.ip_address(host)
        return ip.version == 4 and ip.is_private and not ip.is_loopback
    except ValueError:
        return host in lan_names()


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(32)
    return session["csrf"]


def init_security(app):
    app.secret_key = _secret()
    app.config.update(SESSION_COOKIE_SAMESITE="Strict", SESSION_COOKIE_HTTPONLY=True)
    app.jinja_env.globals["csrf_token"] = csrf_token

    @app.before_request
    def _guard():
        host = (request.host or "").rsplit(":", 1)[0] if not request.host.startswith("[") else request.host.split("]")[0] + "]"
        if not allowed_host(host) and not app.config.get("TESTING"):
            abort(403)
        if request.method == "POST":
            sent = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token") or ""
            if not hmac.compare_digest(sent, session.get("csrf", "") or "\0"):
                abort(403, "Missing or invalid CSRF token - reload the page and try again.")
