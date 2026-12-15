import threading

from flask import Blueprint, flash, jsonify, redirect, render_template, request, url_for

from .engine import ENGINE

bp = Blueprint("trading", __name__)


def _bg(fn, *a):
    threading.Thread(target=fn, args=a, daemon=True).start()


@bp.route("/trading")
def page():
    return render_template("trading.html")


@bp.route("/trading/strategies")
def strategies_page():
    return render_template("strategies.html")


@bp.route("/api/trading/strategy/<sid>")
def strategy_results(sid):
    try:
        return jsonify(ENGINE.strategy_results(sid))
    except ValueError as e:
        return jsonify({"error": str(e)}), 404


@bp.route("/api/trading/state")
def state():
    return jsonify(ENGINE.state())


@bp.post("/trading/scan")
def scan():
    _bg(ENGINE.cycle)
    return jsonify({"ok": True})


@bp.post("/trading/settings")
def settings():
    ENGINE.update_limits(request.form)
    flash("Limits saved.")
    return redirect(url_for("trading.page"))


@bp.post("/trading/auto")
def auto():
    try:
        ENGINE.set_auto(request.form.get("on") == "1")
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    return jsonify({"ok": True})


@bp.post("/trading/strategy-enabled")
def strategy_enabled():
    from . import strategies
    try:
        d = request.get_json(silent=True) or request.form
        key = d.get("key") or "enabled"
        cur = strategies.set_enabled(d.get("sid", ""), str(d.get("on")) == "1", key)
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    return jsonify({"ok": True, "enabled": cur["enabled"], key: cur[key]})


@bp.post("/trading/kill")
def kill():
    try:
        n = ENGINE.kill()
        return jsonify({"ok": True, "cancelled": n})
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(e)}), 500


@bp.post("/trading/resume")
def resume():
    ENGINE.resume()
    return jsonify({"ok": True})


@bp.post("/trading/order")
def order():
    data = request.get_json(force=True)
    try:
        rec = ENGINE.manual_trade(data["ticker"], data["side"], data.get("strategy"))
        return jsonify({"ok": True, "order": rec})
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(e)}), 400


@bp.post("/trading/cancel")
def cancel():
    data = request.get_json(force=True)
    try:
        ENGINE.cancel(data["order_id"], data["ticker"], "cancelled by you")
        return jsonify({"ok": True})
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(e)}), 400


@bp.post("/trading/close-all")
def close_all():
    try:
        return jsonify({"ok": True, **ENGINE.close_all()})
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(e)}), 500


@bp.post("/trading/close")
def close_one():
    data = request.get_json(force=True)
    try:
        return jsonify({"ok": True, "order": ENGINE.close_one(data["ticker"], data["side"])})
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(e)}), 400


@bp.post("/trading/exit-rule")
def exit_rule():
    data = request.get_json(force=True)
    try:
        return jsonify({"ok": True, **ENGINE.set_exit_rule(data["ticker"], data["side"], data)})
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(e)}), 400


@bp.route("/api/trading/game/<gid>")
def game_ladder(gid):
    try:
        return jsonify(ENGINE.game_ladder(gid))
    except ValueError as e:
        return jsonify({"error": str(e)}), 404
