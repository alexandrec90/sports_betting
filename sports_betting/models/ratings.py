"""Rating models: each predicts a game before it is played, then learns from its result.

Every rating model shares one link from a strength gap `z` (logit units, home minus away
plus home advantage) to the three outcomes, an ordered logit with draw threshold `theta`:

    P(home) = sigmoid(z - theta)    P(away) = sigmoid(-z - theta)    P(draw) = the rest

`theta` is 0 for a two-way sport, so the draw has probability 0 there. Home advantage and
`theta` are learned online per competition by `League`, the same way for every model, so
two models differ only in how they rate teams.

`StateSpaceModel` is the random-walk rating filter discussed with the operator: each team
carries a strength `r` and, when `dims > 0`, a matchup vector `c`; the gap gains the
antisymmetric term `c_home' Omega c_away`, which is what lets A beat B, B beat C and C beat
A. Both drift between games as a mean-reverting random walk, and an extended-Kalman step
updates them after each result. Pure Python: a team's state is at most a few numbers.
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

from sports_betting.models.games import AWAY, DRAW, HOME, Game, Probabilities

#: Strength gap at which a game opens, before any learning: modest for every sport.
INITIAL_HOME_ADVANTAGE = 0.2
#: P(draw) of an even game of about 0.26, the long-run soccer draw rate.
INITIAL_THETA = 0.53


def sigmoid(x: float) -> float:
    if x >= 0:
        return 1 / (1 + math.exp(-x))
    e = math.exp(x)
    return e / (1 + e)


def ordered_logit(z: float, theta: float) -> Probabilities:
    """(home, draw, away) from a strength gap; theta 0 gives a two-way prediction."""
    home, away = sigmoid(z - theta), sigmoid(-z - theta)
    return home, max(0.0, 1 - home - away), away


def outcome_slope(z: float, theta: float, outcome: int) -> tuple[float, float]:
    """The result's log-likelihood slope in `z`, and its curvature as a non-negative number.

    The curvature is the precision one result adds along the gradient; the ordered logit is
    log-concave, so it is never negative.
    """
    if outcome == HOME:
        p = sigmoid(z - theta)
        return 1 - p, p * (1 - p)
    if outcome == AWAY:
        q = sigmoid(z + theta)
        return -q, q * (1 - q)
    upper, lower = sigmoid(z + theta), sigmoid(z - theta)
    draw = max(upper - lower, 1e-12)
    d_upper, d_lower = upper * (1 - upper), lower * (1 - lower)
    slope = (d_upper - d_lower) / draw
    second = (d_upper * (1 - 2 * upper) - d_lower * (1 - 2 * lower)) / draw
    return slope, max(0.0, slope * slope - second)


def theta_slope(z: float, theta: float, outcome: int) -> float:
    """The result's log-likelihood slope in `theta`."""
    if outcome == HOME:
        return -(1 - sigmoid(z - theta))
    if outcome == AWAY:
        return -(1 - sigmoid(-z - theta))
    upper, lower = sigmoid(z + theta), sigmoid(z - theta)
    draw = max(upper - lower, 1e-12)
    return (upper * (1 - upper) + lower * (1 - lower)) / draw


@dataclass
class League:
    """Home advantage and draw threshold of one competition, learned by gradient steps."""

    three_way: bool
    home_advantage: float = INITIAL_HOME_ADVANTAGE
    log_theta: float = math.log(INITIAL_THETA)
    rate: float = 0.005

    @property
    def theta(self) -> float:
        return math.exp(self.log_theta) if self.three_way else 0.0

    def learn(self, z: float, outcome: int) -> None:
        """One step on this result, given the gap `z` (home advantage included)."""
        slope, _ = outcome_slope(z, self.theta, outcome)
        self.home_advantage += self.rate * slope
        if self.three_way:
            self.log_theta += self.rate * theta_slope(z, self.theta, outcome) * self.theta


class Model(Protocol):
    """What the evaluator needs: a prediction before kick-off, then the result."""

    def predict(self, game: Game) -> Probabilities | None: ...

    def update(self, game: Game) -> None: ...


@dataclass
class BaseRateModel:
    """The competition's own result frequencies so far, ignoring who plays: the floor."""

    three_way: bool
    counts: list[float] = field(default_factory=lambda: [1.0, 1.0, 1.0])

    def predict(self, game: Game) -> Probabilities:
        home, draw, away = self.counts
        if not self.three_way:
            draw = 0.0
        total = home + draw + away
        return home / total, draw / total, away / total

    def update(self, game: Game) -> None:
        self.counts[game.outcome] += 1


@dataclass
class MarketModel:
    """The closing line, margin removed: the benchmark a model has to beat to have an edge.

    Abstains on a game nobody priced, so it is compared only where it has a line.
    """

    three_way: bool

    def predict(self, game: Game) -> Probabilities | None:
        return game.closing

    def update(self, game: Game) -> None:
        return None


@dataclass
class EloModel:
    """Classic Elo in logit units: one number per team, a fixed step `k` per result.

    A team back from a break of `break_days` or more is pulled `regression` of the way to
    the mean first, standing in for the off-season roster churn Elo cannot see.
    """

    three_way: bool
    k: float = 0.1
    regression: float = 0.25
    break_days: float = 60.0
    ratings: dict[str, float] = field(default_factory=dict)
    last_seen: dict[str, datetime] = field(default_factory=dict)
    league: League = field(init=False)

    def __post_init__(self) -> None:
        self.league = League(self.three_way)

    def _rating(self, team: str, when: datetime) -> float:
        rating = self.ratings.get(team, 0.0)
        last = self.last_seen.get(team)
        if last is not None and (when - last).total_seconds() >= self.break_days * 86400:
            rating *= 1 - self.regression
        return rating

    def _gap(self, game: Game) -> float:
        home, away = self._rating(game.home, game.start), self._rating(game.away, game.start)
        return home - away + self.league.home_advantage

    def predict(self, game: Game) -> Probabilities:
        return ordered_logit(self._gap(game), self.league.theta)

    def update(self, game: Game) -> None:
        z = self._gap(game)
        home, draw, _ = ordered_logit(z, self.league.theta)
        actual = (1.0, 0.5, 0.0)[game.outcome]
        step = self.k * (actual - (home + draw / 2))
        self.ratings[game.home] = self._rating(game.home, game.start) + step
        self.ratings[game.away] = self._rating(game.away, game.start) - step
        self.last_seen[game.home] = self.last_seen[game.away] = game.start
        self.league.learn(z, game.outcome)


@dataclass
class TeamState:
    """A team's mean `[r, c_1 .. c_dims]`, its covariance, and when it was last updated."""

    mean: list[float]
    cov: list[list[float]]
    seen: datetime


def cyclic_term(c_home: list[float], c_away: list[float]) -> float:
    """`c_home' Omega c_away` with Omega built of [[0, 1], [-1, 0]] blocks.

    Antisymmetric, so swapping the teams flips its sign: the matchup edge one team has is
    exactly the edge the other lacks.
    """
    return sum(
        c_home[i] * c_away[i + 1] - c_home[i + 1] * c_away[i] for i in range(0, len(c_home), 2)
    )


def cyclic_gradients(c_home: list[float], c_away: list[float]) -> tuple[list[float], list[float]]:
    """The cyclic term's gradient in the home vector, then in the away vector."""
    d_home: list[float] = []
    d_away: list[float] = []
    for i in range(0, len(c_home), 2):
        d_home += [c_away[i + 1], -c_away[i]]
        d_away += [-c_home[i + 1], c_home[i]]
    return d_home, d_away


def _mat_vec(matrix: list[list[float]], vector: list[float]) -> list[float]:
    return [sum(a * b for a, b in zip(row, vector, strict=True)) for row in matrix]


def _dot(left: list[float], right: list[float]) -> float:
    return sum(a * b for a, b in zip(left, right, strict=True))


@dataclass
class StateSpaceModel:
    """Random-walk ratings with optional rock-paper-scissors matchup vectors.

    Between games each component decays toward 0 and gains variance as an
    Ornstein-Uhlenbeck process: after `dt` days the mean is scaled by
    `a = exp(-dt / tau)` and the variance moves to `a^2 var + (1 - a^2) prior`. Long
    breaks therefore loosen a team's rating without ever letting it exceed the prior.
    Strength (`tau_r`, `prior_r`) and style (`tau_c`, `prior_c`) drift at their own rates.

    A matchup vector starting at exactly 0 would have zero gradient forever, so each team's
    starts at a small pseudo-random point seeded by its name: reproducible across runs.
    """

    three_way: bool
    dims: int = 0
    tau_r: float = 730.0
    tau_c: float = 1460.0
    prior_r: float = 0.4
    prior_c: float = 0.15
    seed_scale: float = 0.1
    teams: dict[str, TeamState] = field(default_factory=dict)
    league: League = field(init=False)

    def __post_init__(self) -> None:
        if self.dims < 0 or self.dims % 2:
            raise ValueError("dims must be a non-negative even number")
        self.league = League(self.three_way)

    @property
    def _priors(self) -> list[float]:
        return [self.prior_r] + [self.prior_c] * self.dims

    @property
    def _taus(self) -> list[float]:
        return [self.tau_r] + [self.tau_c] * self.dims

    def _new_team(self, name: str, when: datetime) -> TeamState:
        jitter = random.Random(f"{name}:{self.dims}")  # noqa: S311 - reproducible seed, not crypto
        mean = [0.0] + [jitter.gauss(0, self.seed_scale) for _ in range(self.dims)]
        priors = self._priors
        cov = [
            [priors[i] if i == j else 0.0 for j in range(len(priors))] for i in range(len(priors))
        ]
        return TeamState(mean, cov, when)

    def _state(self, name: str, when: datetime) -> TeamState:
        """The team's state propagated to `when`, without storing the propagation."""
        team = self.teams.get(name) or self._new_team(name, when)
        days = max(0.0, (when - team.seen).total_seconds() / 86400)
        decay = [math.exp(-days / tau) for tau in self._taus]
        priors = self._priors
        size = len(decay)
        mean = [m * a for m, a in zip(team.mean, decay, strict=True)]
        cov = [
            [
                decay[i] * decay[j] * team.cov[i][j]
                + (priors[i] * (1 - decay[i] ** 2) if i == j else 0)
                for j in range(size)
            ]
            for i in range(size)
        ]
        return TeamState(mean, cov, when)

    def _gap(self, home: TeamState, away: TeamState) -> tuple[float, list[float], list[float]]:
        """The strength gap at the means, and its gradient in each team's state."""
        c_home, c_away = home.mean[1:], away.mean[1:]
        z = home.mean[0] - away.mean[0] + self.league.home_advantage
        z += cyclic_term(c_home, c_away)
        d_home, d_away = cyclic_gradients(c_home, c_away)
        return z, [1.0, *d_home], [-1.0, *d_away]

    def predict(self, game: Game) -> Probabilities:
        home, away = self._state(game.home, game.start), self._state(game.away, game.start)
        z, g_home, g_away = self._gap(home, away)
        spread = _dot(g_home, _mat_vec(home.cov, g_home)) + _dot(g_away, _mat_vec(away.cov, g_away))
        # Rating uncertainty pulls a prediction toward even (the probit approximation).
        shrink = 1 / math.sqrt(1 + math.pi * spread / 8)
        theta = self.league.theta
        home_p, away_p = sigmoid((z - theta) * shrink), sigmoid((-z - theta) * shrink)
        return home_p, max(0.0, 1 - home_p - away_p), away_p

    def update(self, game: Game) -> None:
        home, away = self._state(game.home, game.start), self._state(game.away, game.start)
        z, g_home, g_away = self._gap(home, away)
        slope, precision = outcome_slope(z, self.league.theta, game.outcome)
        u_home, u_away = _mat_vec(home.cov, g_home), _mat_vec(away.cov, g_away)
        denominator = 1 + precision * (_dot(g_home, u_home) + _dot(g_away, u_away))
        for state, u in ((home, u_home), (away, u_away)):
            state.mean = [m + v * slope / denominator for m, v in zip(state.mean, u, strict=True)]
            state.cov = [
                [state.cov[i][j] - precision * u[i] * u[j] / denominator for j in range(len(u))]
                for i in range(len(u))
            ]
        self.teams[game.home], self.teams[game.away] = home, away
        self.league.learn(z, game.outcome)


__all__ = [
    "AWAY",
    "DRAW",
    "HOME",
    "BaseRateModel",
    "EloModel",
    "League",
    "MarketModel",
    "Model",
    "StateSpaceModel",
    "TeamState",
    "cyclic_gradients",
    "cyclic_term",
    "ordered_logit",
    "outcome_slope",
    "sigmoid",
    "theta_slope",
]
