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


def grade_all():
    rows = db.query("""SELECT p.*, g.home, g.away, g.home_score, g.away_score FROM predictions p
                       JOIN games g ON g.id=p.game_id
                       WHERE g.status='post' AND g.home_score IS NOT NULL""")
    for r in rows:
        res = grade(r, r)
        db.execute("""UPDATE predictions SET locked=1, su_result=?, ats_result=?, ats_units=?, total_result=?,
                      total_units=?, ml_units=? WHERE game_id=?""",
                   (res["su_result"], res["ats_result"], res["ats_units"], res["total_result"],
                    res["total_units"], res["ml_units"], r["game_id"]))
    return f"{len(rows)} finished games graded"
