"""Game prediction + bet recommendation.

Pipeline (all in the paper's margin convention, m = home - visitor, s > 0 = home favored):

1. Every information source is translated into an estimate of the MEDIAN margin:
     market     median of the paper's line-conditional distribution F(m | s) at the consensus line
     Kalshi     contract price -> win prob -> margin (pooled residual shape)
     ESPN FPI   win prob -> margin
     Elo        rating diff / 25, adjusted for injuries (starting QB aware) and rest days
     experts    straight-up pick share (and ATS pick share) -> margin
2. Weighted blend of those medians (+ small line-movement momentum term) -> model median mu.
3. Model distribution = paper's empirical F(m | s) for the market line, shifted by (mu - market median).
4. For every sportsbook offer, expected profit per unit by Dmochowski (2023) Eq. 3 / Eq. 4 using that
   book's actual payout phi; bet only when EV > 0 (Theorem 2 - outside the no-bet quantile band).
   Totals use the same machinery with F(t | tau). Moneylines are the s = 0 case.
"""
from .distribution import ev_home, ev_visitor, no_bet_band, payout
from . import tuning
from .elo import expected_margin

# Tunable numbers (signal weights, momentum, injury/rest/weather values, bet threshold) live in
# tuning.py and are edited on Settings -> Model tuning. Defaults: weights market .50 / kalshi .12 /
# FPI .13 / Elo .15 / experts .10; momentum kept small because the paper finds the CURRENT line is
# already an unbiased median, so line movement is an unvalidated heuristic on top of it.

# points of team strength lost when the player is out (non-QB values are per player)
POS_POINTS = {"QB": 5.0, "WR": 0.6, "TE": 0.4, "RB": 0.35, "OT": 0.5, "T": 0.5, "G": 0.35, "OG": 0.35,
              "C": 0.4, "OL": 0.4, "DE": 0.5, "EDGE": 0.5, "DT": 0.4, "DL": 0.4, "LB": 0.3, "ILB": 0.3,
              "OLB": 0.4, "CB": 0.55, "S": 0.35, "FS": 0.35, "SS": 0.35, "DB": 0.35, "K": 0.4, "PK": 0.4,
              "P": 0.1, "LS": 0.05}
STATUS_MULT = {"out": 1.0, "injured reserve": 1.0, "ir": 1.0, "doubtful": 0.85, "questionable": 0.35,
               "suspension": 1.0, "pup": 1.0}


def to_paper(home_spread):
    """Standard book notation (home -3) -> paper s (+3)."""
    return None if home_spread is None else -home_spread


def snap(x):
    return None if x is None else round(x * 2) / 2


def _via(inj):
    return f" per {inj['via']}" if inj.get("via") else ""


def injury_points(injuries, team, starter_qb, T=None):
    """Points of strength lost. Only the team's current starting QB counts at QB (backup QBs don't)."""
    T = T or tuning.get()
    status_mult = {**STATUS_MULT, "doubtful": T["inj_doubtful"], "questionable": T["inj_questionable"]}
    qb_pts, other_pts, notes = 0.0, 0.0, []
    for inj in injuries:
        if inj["team"] != team:
            continue
        st = (inj.get("status") or "").lower()
        mult = next((v for k, v in status_mult.items() if k in st), 0.0)
        if not mult:
            continue
        pos = (inj.get("position") or "").upper()
        v = (T["inj_qb"] if pos == "QB" else POS_POINTS.get(pos, 0.2) * T["inj_scale"]) * mult
        if pos == "QB":
            player = (inj.get("player") or "").split()
            is_starter = bool(starter_qb and player and player[-1].lower() in starter_qb.lower())
            if not is_starter and mult >= 0.8 and starter_qb:
                notes.append(f"{inj['player']} (QB, {inj['status']}) not counted: {starter_qb} started last game")
            if not is_starter or qb_pts:
                continue
            qb_pts = v
            notes.append(f"{inj['player']} (starting QB, {inj['status']}{_via(inj)}) -{v:.1f}")
        else:
            other_pts += v
            if v >= 0.4:
                notes.append(f"{inj['player']} ({pos}, {inj['status']}{_via(inj)}) -{v:.1f}")
    return qb_pts + min(other_pts, T["inj_cap"]), notes


def weather_total_adjustment(w, indoor, T=None):
    """Points added to the expected total (negative = lower scoring). Heuristic, not from the paper."""
    if not w or indoor:
        return 0.0, []
    T = T or tuning.get()
    adj, notes = 0.0, []
    wind = w.get("wind_mph") or 0
    if wind >= T["wind_threshold"] and T["wind_per_mph"] > 0:
        a = -min(max(wind - 10, 0) * T["wind_per_mph"], T["wind_cap"])
        adj += a
        notes.append(f"wind {wind:.0f} mph ({a:+.1f})")
    if T["precip_adj"] and (w.get("precip_prob") or 0) >= T["precip_prob"] and (w.get("precip_in") or 0) >= 0.1:
        adj -= T["precip_adj"]
        notes.append(f"rain/snow likely (-{T['precip_adj']:g})")
    t = w.get("temp_f")
    if T["cold_adj"] and t is not None and t <= T["cold_temp"]:
        adj -= T["cold_adj"]
        notes.append(f"{t:.0f}°F (-{T['cold_adj']:g})")
    return adj, notes


def predict(ctx, spread_model, total_model):
    """ctx keys: home, away, market_line (paper s), market_total, market_home_prob, open_line,
    open_total, kalshi_home_prob, fpi_home_prob, elo (rh, ra, hfa), injuries, starter_qbs,
    rest (home, away), weather, indoor, experts, offers [{book, market, side, point, price}]."""
    T = tuning.get()
    WEIGHTS = {k: T[f"w_{k}"] for k in ("market", "kalshi", "polymarket", "espn_fpi", "elo", "experts", "epa")}
    MOMENTUM, MOMENTUM_CAP = T["momentum"], T["momentum_cap"]
    factors = []
    mus = {}
    s = snap(ctx.get("market_line"))

    # 1. market --------------------------------------------------------------
    if s is not None:
        mus["market"] = spread_model.median(s)
        si = spread_model.stratum_info(s)
        if si["pooled"]:
            note = "line stratum < 100 games: pooled residual shape centred on the line"
        elif si["significant"]:
            note = (f"stratum n={si['n']}: historical median margin {si['raw_median']:+.1f}, 95% CI "
                    f"[{si['ci'][0]:+.1f}, {si['ci'][1]:+.1f}] excludes the line - bias kept")
        else:
            note = (f"stratum n={si['n']}: 95% CI of median [{si['ci'][0]:+.1f}, {si['ci'][1]:+.1f}] "
                    f"contains the line - treated as unbiased (re-centred)")
        factors.append({"key": "market", "name": "Sportsbook consensus line",
                        "detail": f"home {-s:+g}; {note}"})
    elif ctx.get("market_home_prob"):
        mus["market"] = spread_model.margin_for_prob(ctx["market_home_prob"])
        factors.append({"key": "market", "name": "Sportsbook moneyline (de-vigged)",
                        "detail": f"home {ctx['market_home_prob']:.0%}"})

    # 2. Kalshi --------------------------------------------------------------
    if ctx.get("kalshi_home_prob"):
        mus["kalshi"] = spread_model.margin_for_prob(ctx["kalshi_home_prob"])
        factors.append({"key": "kalshi", "name": "Kalshi market", "detail": f"home {ctx['kalshi_home_prob']:.0%}"})

    # 2b. Polymarket (pricing signal only) ------------------------------------
    if ctx.get("poly_home_prob"):
        mus["polymarket"] = spread_model.margin_for_prob(ctx["poly_home_prob"])
        factors.append({"key": "polymarket", "name": "Polymarket market",
                        "detail": f"home {ctx['poly_home_prob']:.0%} (moneyline mid)"})

    # 3. ESPN FPI ------------------------------------------------------------
    if ctx.get("fpi_home_prob"):
        mus["espn_fpi"] = spread_model.margin_for_prob(ctx["fpi_home_prob"])
        factors.append({"key": "espn_fpi", "name": "ESPN FPI matchup predictor",
                        "detail": f"home {ctx['fpi_home_prob']:.0%}"})

    # 4. Elo + injuries + rest -------------------------------------------------
    inj_notes = {}
    if ctx.get("elo"):
        rh, ra, hfa = ctx["elo"]
        mu = expected_margin(rh, ra, hfa)
        parts = [f"Elo {rh:.0f} vs {ra:.0f} -> {mu:+.1f}"]
        qbs = ctx.get("starter_qbs") or {}
        ih, nh = injury_points(ctx.get("injuries") or [], ctx["home"], qbs.get(ctx["home"]), T)
        ia, na = injury_points(ctx.get("injuries") or [], ctx["away"], qbs.get(ctx["away"]), T)
        inj_notes = {ctx["home"]: nh, ctx["away"]: na}
        if ih or ia:
            mu += ia - ih
            parts.append(f"injuries {ia - ih:+.1f}")
        rest = ctx.get("rest")
        if rest and rest[0] is not None and rest[1] is not None and rest[0] != rest[1]:
            cap = T["rest_cap"]
            r = max(-cap, min(cap, (rest[0] - rest[1]) * T["rest_per_day"]))
            mu += r
            parts.append(f"rest {rest[0]}d vs {rest[1]}d {r:+.1f}")
        mus["elo"] = mu
        factors.append({"key": "elo", "name": "Elo + injuries + rest", "detail": "; ".join(parts)})

    # 5. experts --------------------------------------------------------------
    ex = ctx.get("experts") or []
    su = [e for e in ex if e["pick_type"] == "su"]
    ats = [e for e in ex if e["pick_type"] == "ats"]
    if su or ats:
        parts, est, wt = [], 0.0, 0
        if su:
            h = sum(1 for e in su if e["pick_team"] == ctx["home"])
            p = (h + 1) / (len(su) + 2)
            est += spread_model.margin_for_prob(p) * len(su)
            wt += len(su)
            parts.append(f"SU {h}/{len(su)} on {ctx['home']}")
        if ats and s is not None:
            h = sum(1 for e in ats if e["pick_team"] == ctx["home"])
            share = (h + 1) / (len(ats) + 2)
            est += (spread_model.median(s) + (share - 0.5) * T["expert_ats_scale"]) * len(ats)
            wt += len(ats)
            parts.append(f"ATS {h}/{len(ats)} on {ctx['home']}")
        if wt:
            mus["experts"] = est / wt
            factors.append({"key": "experts", "name": "Expert picks", "detail": "; ".join(parts)})

    # 6. team efficiency (nflverse EPA per play) -----------------------------
    if ctx.get("efficiency"):
        mu_e, detail = ctx["efficiency"]
        mus["epa"] = mu_e
        factors.append({"key": "epa", "name": "Team efficiency (nflverse EPA/play)",
                        "detail": detail + ("" if WEIGHTS["epa"] > 0 else "; shown only (weight 0)")})

    mus = {k: v for k, v in mus.items() if WEIGHTS[k] > 0} or mus
    if not mus:
        return None

    wsum = sum(WEIGHTS[k] for k in mus) or 1.0
    if not any(WEIGHTS[k] for k in mus):
        WEIGHTS = {k: 1.0 for k in WEIGHTS}
        wsum = len(mus)
    mu_hat = sum(WEIGHTS[k] * v for k, v in mus.items()) / wsum
    for f in factors:
        k = f["key"]
        if k in mus:
            f["margin"] = mus[k]
            f["home_prob"] = spread_model.prob_for_margin(mus[k]) if k != "market" or s is None \
                else 1 - spread_model.cdf(0, s)
            f["weight"] = WEIGHTS[k] / wsum

    # line movement momentum
    o = snap(ctx.get("open_line"))
    if s is not None and o is not None and s != o:
        mv = max(-MOMENTUM_CAP, min(MOMENTUM_CAP, (s - o) * MOMENTUM))
        mu_hat += mv
        factors.append({"key": "movement", "name": "Line movement",
                        "detail": f"opened home {-o:+g}, now {-s:+g}: {mv:+.2f} pts toward "
                                  f"{ctx['home'] if mv > 0 else ctx['away']}"})

    # 6. model distribution = paper's F(m|s_ref) shifted to the blended median
    s_ref = s if s is not None else snap(mu_hat)
    delta = mu_hat - spread_model.median(s_ref)
    F = lambda x: spread_model.cdf(x, s_ref, delta)  # noqa: E731
    p_home = 1 - F(0)
    q_lo, q_hi = no_bet_band()
    out = {
        "home_prob": p_home,
        "pick_team": ctx["home"] if p_home >= 0.5 else ctx["away"],
        "median_margin": mu_hat,
        "fair_home_spread": -mu_hat,
        "market_home_spread": -s if s is not None else None,
        "band": (spread_model.quantile(q_lo, s_ref, delta), spread_model.quantile(q_hi, s_ref, delta)),
        "factors": factors, "injury_notes": inj_notes,
    }
    win = max(p_home, 1 - p_home)
    out["confidence"] = "High" if win >= 0.72 else "Medium" if win >= 0.6 else "Low"

    # 7. totals
    tau = snap(ctx.get("market_total"))
    t_adj, t_notes = weather_total_adjustment(ctx.get("weather"), ctx.get("indoor"), T)
    to = snap(ctx.get("open_total"))
    if tau is not None and to is not None and tau != to:
        mv = max(-MOMENTUM_CAP, min(MOMENTUM_CAP, (tau - to) * MOMENTUM))
        t_adj += mv
        t_notes.append(f"total moved {to:g} -> {tau:g} ({mv:+.2f})")
    Ft = None
    if tau is not None:
        t_med = total_model.median(tau) + t_adj
        Ft = lambda x: total_model.cdf(x, tau, t_adj)  # noqa: E731
        ti = total_model.stratum_info(tau)
        if not ti["pooled"] and ti["significant"]:
            t_notes.insert(0, f"total {tau:g} stratum: historical median {ti['raw_median']:.1f}, CI "
                              f"[{ti['ci'][0]:.1f}, {ti['ci'][1]:.1f}] excludes the line")
        out.update({"market_total": tau, "fair_total": t_med, "total_notes": t_notes,
                    "total_band": (total_model.quantile(q_lo, tau, t_adj), total_model.quantile(q_hi, tau, t_adj))})
        if t_notes:
            factors.append({"key": "weather", "name": "Weather / total movement", "detail": "; ".join(t_notes)})

    # model CDFs, so any strike (e.g. Kalshi "wins by over 7.5", "over 61.5") can be priced
    out["F"], out["Ft"] = F, Ft

    # 8. expected profit for every offer (Eq. 3 / Eq. 4)
    evaluated = []
    for off in ctx.get("offers") or []:
        phi = payout(off.get("price"))
        m, side, pt = off["market"], off["side"], off.get("point")
        ev = None
        if m == "spreads" and pt is not None:
            if side == "home":
                ev = ev_home(F(-pt), phi)        # home covers if m > -point
            else:
                ev = ev_visitor(F(pt), phi)      # visitor covers if m < point
        elif m == "totals" and pt is not None and Ft:
            ev = ev_home(Ft(pt), phi) if side == "over" else ev_visitor(Ft(pt), phi)
        elif m == "h2h":
            ev = ev_home(F(0), phi) if side == "home" else ev_visitor(F(0), phi)
        if ev is not None:
            evaluated.append({**off, "ev": ev, "phi": phi})
    out["offers"] = evaluated

    def best(market):
        c = [e for e in evaluated if e["market"] == market]
        return max(c, key=lambda e: e["ev"]) if c else None

    for market, key in (("spreads", "ats"), ("totals", "total"), ("h2h", "ml")):
        b = best(market)
        out[f"{key}_best"] = b
        out[f"{key}_bet"] = b if b and b["ev"] > T["min_ev_books"] else None
    return out
