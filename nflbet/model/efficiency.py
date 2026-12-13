"""Team efficiency from nflverse team stats (nflreadpy): EPA per play on offence and allowed on defence.

For each team and game, the pre-game rating uses only earlier games: the last `epa_games` games of this season and the
previous one, each game weighted `epa_decay` per game further back, and last season's games times `epa_carry`.
    net = offence EPA/play - defence EPA/play allowed
    expected home margin = hfa * (not neutral) + slope * (net_home - net_away)
hfa and slope are fit by least squares on earlier seasons only (no look-ahead), so the factor is in points like the
model's other sources and blends with them by its weight.

backtest() refits season by season and compares the closing line, Elo, this factor and their blends on games the
fit has not seen, which is how the default weight was chosen.
"""
import math

from .. import db
from .elo import expected_margin

SIGMA = 13.5            # spread of NFL margins around the expected margin (points), for win probabilities


def team_games():
    """team -> chronological [{season, game_id, oe, op, de, dp}] (offence EPA / plays, defence EPA / plays allowed)."""
    rows = db.query("SELECT season, week, team, opponent, game_id, plays, pass_epa, rush_epa FROM nflv_team_week "
                    "WHERE plays > 0 ORDER BY season, week")
    by_game = {}
    for r in rows:
        by_game.setdefault(r["game_id"], {})[r["team"]] = ((r["pass_epa"] or 0) + (r["rush_epa"] or 0), r["plays"])
    out = {}
    for r in rows:
        opp = by_game[r["game_id"]].get(r["opponent"])
        if not opp:
            continue
        mine = by_game[r["game_id"]][r["team"]]
        out.setdefault(r["team"], []).append({"season": r["season"], "game_id": r["game_id"], "oe": mine[0],
                                              "op": mine[1], "de": opp[0], "dp": opp[1]})
    return out


class Efficiency:
    def __init__(self, games_by_team, n=10, decay=0.9, carry=0.5, min_games=3):
        self.n, self.decay, self.carry, self.min_games = int(n), float(decay), float(carry), int(min_games)
        self.pre, self.current, self.fit = {}, {}, None
        self.last_season = max((g["season"] for h in games_by_team.values() for g in h), default=None)
        for team, hist in games_by_team.items():
            for i, g in enumerate(hist):
                v = self.rating(hist[:i], g["season"])
                if v:
                    self.pre.setdefault(g["game_id"], {})[team] = v
            if self.last_season is not None:
                self.current[team] = self.rating(hist, self.last_season)

    def rating(self, hist, season):
        """(off EPA/play, def EPA/play allowed, games used) for a game in `season`, from the earlier games given."""
        sel = [h for h in hist if h["season"] >= season - 1][-self.n:]
        if len(sel) < self.min_games:
            return None
        oe = op = de = dp = 0.0
        for k, h in enumerate(reversed(sel)):
            w = self.decay ** k * (self.carry if h["season"] < season else 1.0)
            oe, op, de, dp = oe + w * h["oe"], op + w * h["op"], de + w * h["de"], dp + w * h["dp"]
        if op <= 0 or dp <= 0:
            return None
        return oe / op, de / dp, len(sel)

    def ratings_for(self, nflv_game_id, home, away, season):
        """Pre-game ratings of both teams: stored for played games, the latest ones for a game still to come."""
        got = self.pre.get(nflv_game_id) or {}
        if home in got and away in got:
            return got[home], got[away]
        if season is not None and season >= (self.last_season or 0):
            h, a = self.current.get(home), self.current.get(away)
            if h and a:
                return h, a
        return None

    # ------------------------------------------------------------ fit
    @staticmethod
    def x(h, a):
        return (h[0] - h[1]) - (a[0] - a[1])

    def samples(self, games, seasons):
        out = []
        for g in games:
            if g["season"] not in seasons or g["result"] is None:
                continue
            r = (self.pre.get(g["game_id"]) or {})
            if g["home"] in r and g["away"] in r:
                out.append((0.0 if g["location"] == "Neutral" else 1.0, self.x(r[g["home"]], r[g["away"]]), g["result"]))
        return out

    @staticmethod
    def ols(samples):
        """Least squares y = hfa * h + slope * x (no free intercept: neutral games have no home edge)."""
        shh = sum(h * h for h, x, y in samples)
        sxx = sum(x * x for h, x, y in samples)
        shx = sum(h * x for h, x, y in samples)
        shy = sum(h * y for h, x, y in samples)
        sxy = sum(x * y for h, x, y in samples)
        det = shh * sxx - shx * shx
        if len(samples) < 200 or abs(det) < 1e-12:
            return None
        hfa = (shy * sxx - sxy * shx) / det
        slope = (sxy * shh - shy * shx) / det
        res = [y - hfa * h - slope * x for h, x, y in samples]
        return {"hfa": hfa, "slope": slope, "n": len(samples),
                "rmse": math.sqrt(sum(e * e for e in res) / len(res))}

    def fit_until(self, games, last_season, first_season=2002):
        return self.ols(self.samples(games, set(range(first_season, last_season + 1))))

    def margin(self, fit, h, a, neutral=False):
        return (0.0 if neutral else fit["hfa"]) + fit["slope"] * self.x(h, a)


def build(games, T):
    """Ratings for every game plus the fit on every completed season (the one used for upcoming games)."""
    eff = Efficiency(team_games(), T["epa_games"], T["epa_decay"], T["epa_carry"], T["epa_min_games"])
    done = [g["season"] for g in games if g["result"] is not None]
    eff.fit = eff.fit_until(games, max(done)) if done else None
    return eff


def for_game(eff, nflv_game_id, home, away, season, neutral=False):
    """-> (expected home margin, detail text) or None."""
    if not eff or not eff.fit:
        return None
    got = eff.ratings_for(nflv_game_id, home, away, season)
    if not got:
        return None
    h, a = got
    mu = eff.margin(eff.fit, h, a, neutral)
    detail = (f"{home} off {h[0]:+.3f} / def {h[1]:+.3f} EPA/play ({h[2]} games), {away} off {a[0]:+.3f} / def "
              f"{a[1]:+.3f} ({a[2]} games) -> {mu:+.1f} pts")
    return mu, detail


# ---------------------------------------------------------------- backtest
def _phi(z):
    return 0.5 * (1 + math.erf(z / math.sqrt(2)))


def backtest(games, pre_elo, T, first_test=2013, weights=(0.0, 0.05, 0.10, 0.15, 0.20, 0.30)):
    """Out-of-sample comparison per season (fit on earlier seasons only). Returns rows of
    {name, games, mae, brier} for: closing line, Elo, EPA, and the blend line+Elo (the model's default 0.50 / 0.15)
    with the EPA factor added at each weight."""
    eff = Efficiency(team_games(), T["epa_games"], T["epa_decay"], T["epa_carry"], T["epa_min_games"])
    seasons = sorted({g["season"] for g in games if g["result"] is not None and g["season"] >= first_test})
    acc = {}

    def add(name, mu, y):
        a = acc.setdefault(name, [0, 0.0, 0.0])
        p = _phi(mu / SIGMA)
        a[0] += 1
        a[1] += abs(y - mu)
        a[2] += (p - (1.0 if y > 0 else 0.0)) ** 2

    for s in seasons:
        fit = eff.fit_until(games, s - 1)
        if not fit:
            continue
        for g in games:
            if g["season"] != s or g["result"] is None or g["result"] == 0 or g["spread_line"] is None:
                continue
            got = eff.ratings_for(g["game_id"], g["home"], g["away"], None)
            elo = pre_elo.get(g["game_id"])
            if not got or not elo:
                continue
            y, line = g["result"], g["spread_line"]
            m_epa = eff.margin(fit, *got, neutral=g["location"] == "Neutral")
            m_elo = expected_margin(*elo)
            add("Closing line", line, y)
            add("Elo", m_elo, y)
            add("EPA factor", m_epa, y)
            for w in weights:
                add(f"Line 0.50 + Elo 0.15 + EPA {w:.2f}", (0.5 * line + 0.15 * m_elo + w * m_epa) / (0.65 + w), y)
    return [{"name": k, "games": v[0], "mae": v[1] / v[0], "brier": v[2] / v[0]} for k, v in acc.items() if v[0]]
