"""Outcome distributions and the betting decision rule from

    Dmochowski, J. P. (2023). "A statistical theory of optimal decision-making in sports betting."
    PLoS ONE 18(6): e0287601. https://pmc.ncbi.nlm.nih.gov/articles/PMC10306238/

Conventions follow the paper:
  * margin  m = home score - visitor score                                  (Eq. 1)
  * spread  s = points the HOME team is favored by (s = +3 -> home -3)     (paper / nflverse sign)
  * the home side covers when m > s; over wins when total t > tau           (Eq. 2, Eq. 14)
  * phi = profit per unit staked on a win (-110 -> 100/110 = 0.909)

Distribution estimate (paper's Methods):
  * games stratified by the consensus line; strata with >= 100 games are used directly
  * Gaussian kernel density, bandwidth 2, CDF evaluated on a 4000-point grid
  * otherwise (rare lines) the pooled residual (outcome - line) distribution, re-centred on the line

Decision rule:
  E[profit | bet home]    = phi_h - F_m(s) (1 + phi_h)                      (Eq. 3)
  E[profit | bet visitor] = F_m(s) (1 + phi_v) - 1                          (Eq. 4)
  Theorem 1: bet home iff s < F^-1((1 + phi_h) / (2 + phi_h + phi_v))
  Theorem 2: positive EV only if s < F^-1(phi_h/(1+phi_h)) or s > F^-1(1/(1+phi_v))
             (the 0.476 / 0.524 quantiles at -110): inside that band -> no bet.
"""
import random
from bisect import bisect_left
from collections import Counter
from math import erf, sqrt

BOOTSTRAPS = 1000
BANDWIDTH = 2.0
MIN_STRATUM = 100
GRID_POINTS = 4000
FIRST_SEASON = 2002  # paper's sample: regular season 2002-2022 (we extend it to the present)


def _phi_cdf(z):
    return 0.5 * (1 + erf(z / sqrt(2)))


def payout(american):
    """phi for an American price."""
    if american is None:
        return 100 / 110
    american = float(american)
    return american / 100 if american > 0 else 100 / -american


class KDE:
    """Gaussian-kernel CDF over a weighted sample, tabulated on a grid."""

    def __init__(self, values, lo, hi, bw=BANDWIDTH):
        cnt = Counter(values)
        n = sum(cnt.values())
        self.n = n
        pts = sorted(cnt.items())
        step = (hi - lo) / (GRID_POINTS - 1)
        self.xs = [lo + i * step for i in range(GRID_POINTS)]
        self.F = []
        for x in self.xs:
            self.F.append(sum(w * _phi_cdf((x - v) / bw) for v, w in pts) / n)
        self.lo, self.hi = lo, hi

    def cdf(self, x):
        if x <= self.lo:
            return self.F[0]
        if x >= self.hi:
            return self.F[-1]
        i = bisect_left(self.xs, x)
        x0, x1 = self.xs[i - 1], self.xs[i]
        f0, f1 = self.F[i - 1], self.F[i]
        return f0 + (f1 - f0) * (x - x0) / (x1 - x0)

    def quantile(self, q):
        i = bisect_left(self.F, q)
        if i <= 0:
            return self.xs[0]
        if i >= len(self.F):
            return self.xs[-1]
        f0, f1 = self.F[i - 1], self.F[i]
        x0, x1 = self.xs[i - 1], self.xs[i]
        return x0 if f1 == f0 else x0 + (x1 - x0) * (q - f0) / (f1 - f0)


def bootstrap_median_ci(values, n_boot=BOOTSTRAPS, bw=BANDWIDTH, seed=7):
    """95% CI of the KDE median via smoothed bootstrap (resample + N(0, bw) noise = sampling the KDE),
    1000 resamples, 2.5th / 97.5th percentiles - as in the paper's Methods."""
    rng = random.Random(seed)
    n = len(values)
    meds = []
    for _ in range(n_boot):
        s = sorted(rng.choice(values) + rng.gauss(0, bw) for _ in range(n))
        meds.append(s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2)
    meds.sort()
    return meds[int(0.025 * n_boot)], meds[int(0.975 * n_boot) - 1]


class LineConditionalModel:
    """F(outcome | book line) for spreads (kind='spread') or totals (kind='total').

    Per the paper, a stratum's departure from the line is only treated as real when the line falls
    outside the bootstrap 95% CI of the stratum median; otherwise the distribution is re-centred so its
    median equals the line (the book is statistically unbiased there - the paper's majority finding).
    """

    def __init__(self, kind, bandwidth=BANDWIDTH, min_stratum=MIN_STRATUM, first_season=FIRST_SEASON, ci_gate=True):
        self.kind = kind
        self.bw, self.min_stratum, self.first_season, self.ci_gate = bandwidth, min_stratum, first_season, ci_gate
        self.strata = {}
        self.recentre = {}   # line -> shift applied so the median equals the line (0 when bias is significant)
        self.ci = {}         # line -> (lo, hi) bootstrap CI of the median
        self.pooled = None
        self.pooled_shift = 0.0
        self.n_games = 0
        self.fitted = False

    def fit(self, games):
        by_line, resid = {}, []
        for g in games:
            if g.get("game_type") != "REG" or g["season"] < self.first_season:
                continue
            if self.kind == "spread":
                line, y = g.get("spread_line"), g.get("result")
            else:
                line, y = g.get("total_line"), g.get("total")
            if line is None or y is None:
                continue
            by_line.setdefault(line, []).append(y)
            resid.append(y - line)
        self.n_games = len(resid)
        if not resid:
            return self
        span = 40 if self.kind == "spread" else 45
        self.pooled = KDE(resid, -span, span, bw=self.bw)
        lo_ci, hi_ci = bootstrap_median_ci(resid, n_boot=200, bw=self.bw)
        self.pooled_shift = 0.0 if not (lo_ci <= 0 <= hi_ci) else -self.pooled.quantile(0.5)
        for line, ys in by_line.items():
            if len(ys) >= self.min_stratum:
                # paper: margins on [-40, 40], totals on [10, 90]; widen around the line to keep tails
                lo, hi = (min(-40, line - span), max(40, line + span)) if self.kind == "spread" \
                    else (min(10, line - span), max(90, line + span))
                k = KDE(ys, lo, hi, bw=self.bw)
                self.strata[line] = k
                ci = bootstrap_median_ci(ys, bw=self.bw)
                self.ci[line] = ci
                inside = ci[0] <= line <= ci[1]
                # ci_gate off: always keep the stratum's raw historical shape (no re-centring)
                self.recentre[line] = line - k.quantile(0.5) if (inside and self.ci_gate) else 0.0
        self.fitted = True
        return self

    def stratum_info(self, line):
        k = self.strata.get(line)
        if not k:
            return {"n": 0, "pooled": True}
        lo, hi = self.ci[line]
        return {"n": k.n, "pooled": False, "raw_median": k.quantile(0.5), "ci": (lo, hi),
                "significant": not (lo <= line <= hi)}

    # -- distribution for a given market line, optionally shifted by the model's disagreement (delta)
    def cdf(self, x, line, delta=0.0):
        k = self.strata.get(line)
        if k is not None:
            return k.cdf(x - delta - self.recentre[line])
        return self.pooled.cdf(x - delta - line - self.pooled_shift)

    def quantile(self, q, line, delta=0.0):
        k = self.strata.get(line)
        if k is not None:
            return k.quantile(q) + delta + self.recentre[line]
        return self.pooled.quantile(q) + line + delta + self.pooled_shift

    def median(self, line, delta=0.0):
        return self.quantile(0.5, line, delta)

    def stratum_size(self, line):
        k = self.strata.get(line)
        return k.n if k else 0

    # -- convert a win probability into a median margin using the pooled shape
    def margin_for_prob(self, p_home):
        """Median margin mu such that P(m > 0) = p_home under the pooled residual shape."""
        p = min(max(p_home, 0.005), 0.995)
        med = self.pooled.quantile(0.5)
        # P(m > 0) = 1 - F_r(-(mu) + med) ... solve via quantile of residual
        return -(self.pooled.quantile(1 - p) - med)

    def prob_for_margin(self, mu):
        med = self.pooled.quantile(0.5)
        return 1 - self.pooled.cdf(-mu + med)


def ev_home(F_s, phi_h):
    return phi_h - F_s * (1 + phi_h)  # Eq. 3


def ev_visitor(F_s, phi_v):
    return F_s * (1 + phi_v) - 1  # Eq. 4


def no_bet_band(phi_h=100 / 110, phi_v=100 / 110):
    """Quantile levels from Theorem 2 (0.476 / 0.524 at -110)."""
    return phi_h / (1 + phi_h), 1 / (1 + phi_v)
