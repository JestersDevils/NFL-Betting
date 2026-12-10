"""Grade locked predictions against final scores. Units use the paper's payout phi:
a 1-unit bet wins phi (e.g. 0.909 at -110) or loses 1; pushes return 0."""
from .. import db
from ..model.distribution import payout


def _units(outcome, price):
    return payout(price) if outcome == "W" else -1.0 if outcome == "L" else 0.0


def grade(p, g):
    hs, as_ = g["home_score"], g["away_score"]
    margin, total = hs - as_, hs + as_
    winner = g["home"] if margin > 0 else g["away"] if margin < 0 else None
    out = {"su_result": "P" if winner is None else ("W" if p["pick_team"] == winner else "L")}

    if p["ats_pick"] and p["ats_point"] is not None:
        # point is the picked side's own number (home -3 / away +3)
        side_margin = margin if p["ats_pick"] == g["home"] else -margin
        v = side_margin + p["ats_point"]
        r = "W" if v > 0 else "L" if v < 0 else "P"
        out.update(ats_result=r, ats_units=_units(r, p["ats_price"]))
    else:
        out.update(ats_result=None, ats_units=None)

    if p["total_pick"] and p["total_point"] is not None:
        d = total - p["total_point"]
        r = "P" if d == 0 else ("W" if (d > 0) == (p["total_pick"] == "over") else "L")
        out.update(total_result=r, total_units=_units(r, p["total_price"]))
    else:
        out.update(total_result=None, total_units=None)

    if p["ml_pick"]:
        r = "P" if winner is None else ("W" if p["ml_pick"] == winner else "L")
        out["ml_units"] = _units(r, p["ml_price"])
    else:
        out["ml_units"] = None
    return out


def closing_line(game_id, kickoff):
    """Last consensus before kickoff (Odds API preferred, else ESPN)."""
    for src in ("odds_api", None):
        q = "SELECT home_spread, total FROM consensus WHERE game_id=? AND fetched_at<=?"
        args = [game_id, kickoff]
        if src:
            q += " AND source=?"
            args.append(src)
        r = db.query_one(q + " ORDER BY fetched_at DESC LIMIT 1", tuple(args))
        if r and (r["home_spread"] is not None or r["total"] is not None):
            return r
    return None


def clv(p, g):
    """Closing-line value in points: how much better the recommended number was than the closing number.
    +1 = we had home -3 and it closed home -4 (or over 44 that closed 45)."""
    out = {"ats_close": None, "ats_clv": None, "total_close": None, "total_clv": None}
    close = closing_line(g["game_id"], g["kickoff"])
    if not close:
        return out
    if p["ats_pick"] and p["ats_point"] is not None and close["home_spread"] is not None:
        side_close = close["home_spread"] if p["ats_pick"] == g["home"] else -close["home_spread"]
        out.update(ats_close=side_close, ats_clv=p["ats_point"] - side_close)
    if p["total_pick"] and p["total_point"] is not None and close["total"] is not None:
        d = close["total"] - p["total_point"]
        out.update(total_close=close["total"], total_clv=d if p["total_pick"] == "over" else -d)
    return out


def grade_all():
    rows = db.query("""SELECT p.*, g.home, g.away, g.home_score, g.away_score, g.kickoff FROM predictions p
                       JOIN games g ON g.id=p.game_id
                       WHERE g.status='post' AND g.home_score IS NOT NULL""")
    for r in rows:
        res = grade(r, r)
        c = clv(r, r)
        db.execute("""UPDATE predictions SET locked=1, su_result=?, ats_result=?, ats_units=?, total_result=?,
                      total_units=?, ml_units=?, ats_close=?, ats_clv=?, total_close=?, total_clv=?
                      WHERE game_id=?""",
                   (res["su_result"], res["ats_result"], res["ats_units"], res["total_result"],
                    res["total_units"], res["ml_units"], c["ats_close"], c["ats_clv"], c["total_close"],
                    c["total_clv"], r["game_id"]))
    return f"{len(rows)} finished games graded"
