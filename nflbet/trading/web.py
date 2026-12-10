import threading

from flask import Blueprint, flash, jsonify, redirect, render_template, request, url_for

from .engine import ENGINE

bp = Blueprint("trading", __name__)


def _bg(fn, *a):
    threading.Thread(target=fn, args=a, daemon=True).start()


@bp.route("/trading")
def page():
    return render_template("trading.html")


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


@bp.post("/trading/mode")
def mode():
    try:
        ENGINE.set_mode(request.form.get("mode", "paper"), request.form.get("confirm", ""))
        flash(f"Mode set to {request.form.get('mode', 'paper').upper()}. Auto-trading is OFF until you turn it on.")
    except Exception as e:  # noqa: BLE001
        flash(f"Mode not changed: {e}")
    return redirect(url_for("trading.page"))


@bp.post("/trading/auto")
def auto():
    try:
        ENGINE.set_auto(request.form.get("on") == "1")
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    return jsonify({"ok": True})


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
        rec = ENGINE.manual_trade(data["ticker"], data["side"])
        return jsonify({"ok": True, "order": rec})
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(e)}), 400


@bp.post("/trading/cancel")
def cancel():
    data = request.get_json(force=True)
    try:
        ENGINE.client().cancel_order(data["order_id"], data["ticker"])
        return jsonify({"ok": True})
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(e)}), 400
