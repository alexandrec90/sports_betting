"""Every prediction model the evaluator can run, by name.

Adding a model is adding an entry: nothing here replaces another, so each one keeps its
own row on the dashboard and a new idea is judged against the ones already there. A
variant with different settings (another `dims`, another drift rate) is its own entry
with its own name, never an edit to an existing one, so a score in an older artifact keeps
meaning what it meant.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass

from sports_betting.models.ratings import (
    BaseRateModel,
    EloModel,
    MarketModel,
    Model,
    StateSpaceModel,
)


@dataclass(frozen=True)
class ModelSpec:
    name: str
    description: str
    #: A fresh, untrained model for one competition; the argument says whether draws exist.
    build: Callable[[bool], Model]
    #: A benchmark is shown for reference: the market is what a model must beat, not one
    #: of the models being chosen between.
    benchmark: bool = False


MODELS: tuple[ModelSpec, ...] = (
    ModelSpec(
        "base-rate",
        "Competition's home/draw/away frequencies so far; ignores who plays.",
        lambda three_way: BaseRateModel(three_way),
    ),
    ModelSpec(
        "elo",
        "Classic Elo: one rating per team, fixed step, off-season regression.",
        lambda three_way: EloModel(three_way),
    ),
    ModelSpec(
        "dynamic",
        "Random-walk rating filter (Glicko-like): one strength per team with uncertainty.",
        lambda three_way: StateSpaceModel(three_way, dims=0),
    ),
    ModelSpec(
        "cyclic-2d",
        "Dynamic rating plus a drifting 2-D matchup vector: rock-paper-scissors edges.",
        lambda three_way: StateSpaceModel(three_way, dims=2),
    ),
    ModelSpec(
        "cyclic-4d",
        "As cyclic-2d with two independent matchup planes.",
        lambda three_way: StateSpaceModel(three_way, dims=4),
    ),
    ModelSpec(
        "market-close",
        "Closing 1X2 line, margin removed (Pinnacle, else market average).",
        lambda three_way: MarketModel(three_way),
        benchmark=True,
    ),
)


def select_models(names: Iterable[str] | None = None) -> list[ModelSpec]:
    """The named models in registry order, or all of them; an unknown name is an error."""
    if names is None:
        return list(MODELS)
    wanted = set(names)
    unknown = sorted(wanted - {spec.name for spec in MODELS})
    if unknown:
        known = ", ".join(spec.name for spec in MODELS)
        raise ValueError(f"unknown model(s) {unknown}; known: {known}")
    return [spec for spec in MODELS if spec.name in wanted]
