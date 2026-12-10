"""Margin-of-victory Elo (FiveThirtyEight-style) built from nflverse results.

Rating difference / 25 = expected point margin. Ratings regress 1/3 toward the mean each offseason.
`pre_game` holds each game's pre-kickoff ratings, so prior weeks can be backfilled without look-ahead.
"""
from math import log

MEAN = 1505
K = 20
HFA = 40          # ~1.6 points of home-field advantage
REVERT = 1 / 3


def build(games, start_season=2012, k=K, hfa_pts=HFA, revert=REVERT):
    ratings, pre_game, season = {}, {}, None
    for g in games:
        if g["season"] < start_season or not g["home"] or not g["away"]:
            continue
        if g["season"] != season:
            season = g["season"]
            ratings = {t: r + (MEAN - r) * revert for t, r in ratings.items()}
        rh, ra = ratings.get(g["home"], MEAN), ratings.get(g["away"], MEAN)
        hfa = 0 if g["location"] == "Neutral" else hfa_pts
        pre_game[g["game_id"]] = (rh, ra, hfa)
        if g["result"] is None:
            continue
        diff = rh + hfa - ra
        exp_home = 1 / (1 + 10 ** (-diff / 400))
        mov = g["result"]
        actual = 1.0 if mov > 0 else 0.0 if mov < 0 else 0.5
        if mov != 0:
            win_diff = diff if mov > 0 else -diff
            mult = log(abs(mov) + 1) * (2.2 / (win_diff * 0.001 + 2.2))
        else:
            mult = 1.0
        shift = k * mult * (actual - exp_home)
        ratings[g["home"]] = rh + shift
        ratings[g["away"]] = ra - shift
    return ratings, pre_game


def expected_margin(r_home, r_away, hfa=HFA):
    """Paper sign: positive = home favored."""
    return (r_home + hfa - r_away) / 25
