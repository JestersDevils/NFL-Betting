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


# ---------------------------------------------------------------- trade export
def _strategy_name(sid):
    from . import strategies
    return strategies.name(sid)


ORDER_COLS = [
    ("order_no", "id"), ("time_utc", "ts"), ("mode", "mode"), ("source", "source"),
    ("strategy_id", lambda r: r.get("strategy") or r.get("trade_strategy")),
    ("strategy", lambda r: _strategy_name(r.get("strategy") or r.get("trade_strategy"))),
    ("order_type", lambda r: ("maker-first" if r.get("taker_after") else "maker") if r.get("order_type") == "make"
     else (r.get("order_type") or ("close" if str(r.get("description") or "").startswith("CLOSE ") else ""))),
    ("ticker", "ticker"), ("contract", "description"), ("bet_type", "kind"), ("side", "side"),
    ("contracts_ordered", "count"), ("limit_price", "price"), ("model_p", "model_p"), ("ev", "ev"), ("edge", "edge"),
    ("status", "status"), ("contracts_filled", "fill_count"), ("avg_fill_price", "avg_price"), ("fees", "fees"),
    ("filled_as_maker", "maker_fill"), ("clv", "clv"),
    ("pnl", "pnl"), ("pnl_basis", lambda r: {"open_share": "share of trade", "close": "whole trade",
                                              "open": "position still open"}.get(r.get("pnl_role"), "")),
    ("trade_pnl", "trade_pnl"), ("trade_result", "trade_how"), ("kalshi_order_id", "order_id"),
    ("reason", "why"), ("note", "error"),
]
TRADE_COLS = [
    ("opened_utc", "opened"), ("closed_utc", "closed"), ("strategy_id", "strategy"),
    ("strategy", lambda r: _strategy_name(r.get("strategy"))), ("ticker", "ticker"), ("contract", "description"),
    ("game_id", "game_id"), ("side", "side"), ("contracts", "count"), ("avg_entry_price", "entry"), ("cost", "cost"),
    ("fees", "fees"), ("proceeds", "proceeds"), ("pnl", "pnl"), ("return_pct", lambda r: None if r.get("pct") is None
                                                                  else round(r["pct"] * 100, 2)),
    ("result", "how"),
]
OPEN_COLS = [
    ("opened_utc", "opened_at"), ("strategy_id", "strategy"), ("strategy", lambda r: _strategy_name(r.get("strategy"))),
    ("ticker", "ticker"), ("contract", "description"), ("side", "side"), ("contracts", "count"), ("cost", "cost"),
    ("fees", "fees"), ("value_now", "value"), ("unrealised_pnl", "pnl"), ("total_pnl", "total_pnl"),
]
EXPORTS = {"orders": ("orders", ORDER_COLS), "trades": ("trades", TRADE_COLS), "open": ("open", OPEN_COLS)}


def _cell(v):
    """CSV-safe value: numbers as is; text that a spreadsheet would run as a formula gets a leading quote."""
    if v is None:
        return ""
    if isinstance(v, float):
        return round(v, 6)
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r"):
        try:
            float(v)
            return v
        except ValueError:
            return "'" + v
    return v


def _rows(data, cols):
    for r in data:
        yield [_cell(f(r) if callable(f) else r.get(f)) for _, f in cols]


def _summary(ex):
    trades, orders = ex["trades"], ex["orders"]
    pnl = [t["pnl"] for t in trades if t.get("pnl") is not None]
    return {"orders": len(orders), "filled": sum(1 for o in orders if (o.get("fill_count") or 0) > 0),
            "trades": len(trades), "wins": sum(1 for p in pnl if p > 0), "losses": sum(1 for p in pnl if p < 0),
            "pnl": sum(pnl), "fees": sum((t.get("fees") or 0) for t in trades), "open": len(ex["open"])}


@bp.route("/trading/export")
def export_page():
    mode = request.args.get("mode") or ENGINE.settings()["mode"]
    try:
        ex = ENGINE.export(mode)
    except ValueError:
        return redirect(url_for("trading.export_page"))
    return render_template("export.html", ex=ex, summary=_summary(ex), mode=mode,
                           modes=("paper", "demo", "live"), sname=_strategy_name)


@bp.route("/trading/export/<kind>.csv")
def export_csv(kind):
    import csv
    import io
    from datetime import datetime, timezone

    from flask import Response
    if kind not in EXPORTS:
        return jsonify({"error": "unknown export"}), 404
    mode = request.args.get("mode") or ENGINE.settings()["mode"]
    try:
        ex = ENGINE.export(mode)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    key, cols = EXPORTS[kind]
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([c for c, _ in cols])
    w.writerows(_rows(ex[key], cols))
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M")
    return Response("\ufeff" + buf.getvalue(), mimetype="text/csv",       # BOM: Excel opens it as UTF-8
                    headers={"Content-Disposition": f'attachment; filename="nflbet-{mode}-{kind}-{stamp}.csv"'})


# ------------------------------------------------------------------ exit lab (take profit / stop loss testing)
@bp.route("/trading/exits")
def exits_page():
    from . import exitlab, strategies
    from .. import db
    res = db.get_meta(exitlab.META)
    scope = request.args.get("scope") or str(exitlab.FIT)
    metric = request.args.get("metric") if request.args.get("metric") in ("roi", "p10", "p50", "p90", "beat") else "roi"
    if res and scope not in res["scopes"]:
        scope = next(iter(res["scopes"]))
    st = strategies.settings()
    strat = [{"id": k, "name": v["name"], "tp": st[k].get("tp_pct"), "sl": st[k].get("sl_pct"),
              "min_price": st[k].get("min_price"), "max_price": st[k].get("max_price"),
              "kinds": [x for x in strategies.KIND_LABELS if strategies.kind_on(st[k], x)]}
             for k, v in strategies.STRATEGIES.items()]
    return render_template("exits.html", res=res, scope=scope, metric=metric, status=exitlab.status(),
                           cfg={**exitlab.DEFAULTS, **((res or {}).get("cfg") or {})}, picks=exitlab.PICKS,
                           strat=strat, grid=_exit_grid(res, scope, metric) if res else None)


def _exit_grid(res, scope, metric):
    """Rows of cells for the heatmap: value, difference from holding, shade (-1..1), tooltip."""
    sc = res["scopes"][scope]
    by = {(r["tp"], r["sl"]): r for r in sc["pairs"]}
    hold = by[(0, 0)]
    diffs = [r["roi"] - hold["roi"] for r in sc["pairs"]]
    span = max(abs(d) for d in diffs) or 1
    best = res.get("best") or {}
    rows = []
    for tp in res["tp_grid"]:
        cells = []
        for sl in res["sl_grid"]:
            r = by[(tp, sl)]
            v = r[metric]
            d = r["roi"] - hold["roi"]
            tip = (f"take profit {'+%g%%' % tp if tp else 'off'}, stop loss {'-%g%%' % sl if sl else 'off'}: "
                   f"return {r['roi'] * 100:+.1f}% (Monte Carlo 10th-90th {r['p10'] * 100:+.1f}% to {r['p90'] * 100:+.1f}%), "
                   f"{d * 100:+.1f} pts vs holding; {r['tp_n']} take-profits, {r['sl_n']} stop-losses, "
                   f"held {r['held_min']:.0f} min on average"
                   + (f"; beat holding in {r['beat'] * 100:.0f}% of draws" if r["beat"] is not None else ""))
            cells.append({"tp": tp, "sl": sl, "v": v, "d": d, "shade": d / span, "tip": tip,
                          "hold": (tp, sl) == (0, 0), "best": (tp, sl) == (best.get("tp"), best.get("sl"))})
        rows.append({"tp": tp, "cells": cells})
    return {"rows": rows, "hold": hold, "trades": sc["trades"], "games": sc["games"]}


@bp.post("/trading/exits/run")
def exits_run():
    from . import exitlab
    cfg = exitlab.parse(request.form)
    if exitlab.start_background(cfg):
        flash("Exit test started: it takes a few seconds. This page refreshes when it is done.")
    else:
        flash("An exit test is already running.")
    return redirect(url_for("trading.exits_page"))


@bp.post("/trading/exits/apply")
def exits_apply():
    from . import strategies
    sid = request.form.get("sid")
    try:
        cur = strategies.set_params(sid, tp_pct=request.form.get("tp", ""), sl_pct=request.form.get("sl", ""))
    except (ValueError, TypeError) as e:
        flash(f"Not applied: {e}")
        return redirect(url_for("trading.exits_page"))
    name = strategies.STRATEGIES[sid]["name"]
    flash(f"{name}: take profit {'+%g%%' % cur['tp_pct'] if cur['tp_pct'] else 'off'}, "
          f"stop loss {'-%g%%' % cur['sl_pct'] if cur['sl_pct'] else 'off'}.")
    return redirect(url_for("trading.exits_page", scope=request.form.get("scope"), metric=request.form.get("metric")))


@bp.route("/api/trading/exits/status")
def exits_status():
    from . import exitlab
    from .. import db
    return jsonify(exitlab.status())
