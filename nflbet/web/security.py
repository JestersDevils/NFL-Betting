"""Local-app hardening. The app stores API keys and can place real-money orders, so:

* per-install random session secret (never a value from the public repo)
* every POST needs a CSRF token (hidden form field or X-CSRF-Token header), so another website open
  in your browser cannot submit forms to http://127.0.0.1 behind your back
* only localhost Host headers are served (blocks DNS-rebinding tricks)
"""
import hmac
import secrets

from flask import abort, request, session

from ..config import DATA_DIR

SECRET_FILE = DATA_DIR / ".secret_key"
LOCAL_HOSTS = {"127.0.0.1", "localhost", "[::1]"}


def _secret():
    if not SECRET_FILE.exists():
        SECRET_FILE.write_text(secrets.token_hex(32))
    return SECRET_FILE.read_text().strip()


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
        if host not in LOCAL_HOSTS and not app.config.get("TESTING"):
            abort(403)
        if request.method == "POST":
            sent = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token") or ""
            if not hmac.compare_digest(sent, session.get("csrf", "") or "\0"):
                abort(403, "Missing or invalid CSRF token - reload the page and try again.")
