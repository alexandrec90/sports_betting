"""Walk-forward scoring of every registered model, written to one artifact the dashboard reads.

Each competition is replayed in kick-off order. Every model predicts a game before any
model sees its result, then all of them learn from it, so no score ever uses the future.
The first `warmup_days` of each competition train without being scored.

Models are compared on the **common** set: the scored games every participating model
predicted. A model that abstains everywhere in a competition (the market where no closing
line exists) does not participate there, rather than shrinking every other model's set to
nothing. Lower log loss is better; it is the primary metric because it punishes a
confident miss, which is what loses money.
"""

from __future__ import annotations

import json
import math
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sports_betting.models.games import Game, Probabilities, load_games
from sports_betting.models.registry import ModelSpec, select_models

DEFAULT_WARMUP_DAYS = 365
#: Floor on a predicted probability, so one impossible result cannot make log loss infinite.
MIN_PROBABILITY = 1e-6


@dataclass(frozen=True)
class Scored:
    """One scored game: its season, its result, and each model's prediction (None abstains)."""

    season: str
    outcome: int
    predictions: dict[str, Probabilities | None]


def game_scores(probabilities: Probabilities, outcome: int) -> tuple[float, float, bool]:
    """Log loss, multi-class Brier score, and whether the favourite won, for one game."""
    log_loss = -math.log(max(probabilities[outcome], MIN_PROBABILITY))
    brier = sum((p - (1.0 if i == outcome else 0.0)) ** 2 for i, p in enumerate(probabilities))
    favourite = max(range(3), key=lambda i: probabilities[i])
    return log_loss, brier, favourite == outcome


@dataclass
class Tally:
    games: int = 0
    log_loss: float = 0.0
    brier: float = 0.0
    correct: int = 0

    def add(self, probabilities: Probabilities, outcome: int) -> None:
        log_loss, brier, correct = game_scores(probabilities, outcome)
        self.games += 1
        self.log_loss += log_loss
        self.brier += brier
        self.correct += correct

    def as_dict(self) -> dict[str, Any]:
        n = self.games
        return {
            "games": n,
            "log_loss": self.log_loss / n if n else None,
            "brier": self.brier / n if n else None,
            "accuracy": self.correct / n if n else None,
        }


def replay(games: list[Game], specs: list[ModelSpec], *, warmup_days: int) -> list[Scored]:
    """Run every model over one competition's games, returning the scored predictions."""
    if not games:
        return []
    three_way = any(game.three_way for game in games)
    models = {spec.name: spec.build(three_way) for spec in specs}
    scored_from = games[0].start + timedelta(days=warmup_days)
    scored: list[Scored] = []
    for game in games:
        predictions = {name: model.predict(game) for name, model in models.items()}
        if game.start >= scored_from:
            scored.append(Scored(game.season, game.outcome, predictions))
        for model in models.values():
            model.update(game)
    return scored


@dataclass
class CompetitionReport:
    competition: str
    games: int
    first: datetime
    last: datetime
    scored: list[Scored] = field(default_factory=list)

    def participants(self, specs: list[ModelSpec]) -> list[str]:
        """Models that predicted at least one scored game here."""
        return [
            spec.name
            for spec in specs
            if any(row.predictions.get(spec.name) is not None for row in self.scored)
        ]

    def as_dict(self, specs: list[ModelSpec]) -> dict[str, Any]:
        names = self.participants(specs)
        common = [
            row for row in self.scored if all(row.predictions[name] is not None for name in names)
        ]
        totals = {name: Tally() for name in names}
        seasons: dict[str, dict[str, Tally]] = defaultdict(
            lambda: {name: Tally() for name in names}
        )
        for row in common:
            for name in names:
                prediction = row.predictions[name]
                if prediction is not None:  # always, in `common`; narrows the type
                    totals[name].add(prediction, row.outcome)
                    seasons[row.season][name].add(prediction, row.outcome)
        return {
            "competition": self.competition,
            "games": self.games,
            "scored": len(self.scored),
            "common": len(common),
            "first": self.first.isoformat(),
            "last": self.last.isoformat(),
            "models": [{"model": name, **totals[name].as_dict()} for name in names],
            "seasons": [
                {
                    "season": season,
                    "models": {
                        name: tally.as_dict()["log_loss"] for name, tally in by_name.items()
                    },
                }
                for season, by_name in sorted(seasons.items())
            ],
        }


def overall(competitions: list[dict[str, Any]], specs: list[ModelSpec]) -> list[dict[str, Any]]:
    """Each model's game-weighted log loss over the competitions it took part in, and how
    many of those it won (lowest log loss among the non-benchmark models)."""
    rows = []
    for spec in specs:
        games = 0
        loss = 0.0
        wins = 0
        entered = 0
        for competition in competitions:
            entries = {row["model"]: row for row in competition["models"] if row["games"]}
            if spec.name not in entries:
                continue
            entered += 1
            games += entries[spec.name]["games"]
            loss += entries[spec.name]["log_loss"] * entries[spec.name]["games"]
            contenders = [row for name, row in entries.items() if not _is_benchmark(name, specs)]
            if contenders and not spec.benchmark:
                wins += min(contenders, key=lambda row: row["log_loss"])["model"] == spec.name
        rows.append(
            {
                "model": spec.name,
                "description": spec.description,
                "benchmark": spec.benchmark,
                "competitions": entered,
                "games": games,
                "log_loss": loss / games if games else None,
                "wins": wins,
            }
        )
    return rows


def _is_benchmark(name: str, specs: list[ModelSpec]) -> bool:
    return any(spec.name == name and spec.benchmark for spec in specs)


def evaluate(
    games: list[Game],
    specs: list[ModelSpec],
    *,
    warmup_days: int = DEFAULT_WARMUP_DAYS,
    now: datetime | None = None,
) -> dict[str, Any]:
    """The artifact payload: per-competition and overall scores for every model."""
    if warmup_days < 0:
        raise ValueError("warmup_days must not be negative")
    by_competition: dict[str, list[Game]] = defaultdict(list)
    for game in sorted(games, key=lambda game: (game.start, game.game_id)):
        by_competition[game.competition].append(game)
    competitions = []
    for name, group in sorted(by_competition.items()):
        report = CompetitionReport(name, len(group), group[0].start, group[-1].start)
        report.scored = replay(group, specs, warmup_days=warmup_days)
        competitions.append(report.as_dict(specs))
    return {
        "generated_at": (now or datetime.now(UTC)).astimezone(UTC).isoformat(),
        "warmup_days": warmup_days,
        "games": len(games),
        "models": [
            {"model": spec.name, "description": spec.description, "benchmark": spec.benchmark}
            for spec in specs
        ],
        "overall": overall(competitions, specs),
        "competitions": competitions,
    }


def write_scores(payload: dict[str, Any], path: Path) -> None:
    """Replace the artifact atomically, so the dashboard never reads half of one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    temporary.replace(path)


def run_evaluation(
    archive_root: Path,
    scores_file: Path,
    *,
    names: list[str] | None = None,
    competition: str | None = None,
    warmup_days: int = DEFAULT_WARMUP_DAYS,
) -> dict[str, Any]:
    """Load the archive's games, score the chosen models, and write the artifact.

    The one path both `evaluate-models` and the dashboard's button take.
    """
    specs = select_models(names)
    games = load_games(archive_root)
    if competition:
        games = [game for game in games if game.competition.startswith(competition)]
    payload = evaluate(games, specs, warmup_days=warmup_days)
    write_scores(payload, scores_file)
    return payload


def summary_lines(payload: dict[str, Any]) -> list[str]:
    """The terminal's status: one line per model, best overall log loss first."""
    rows = [row for row in payload["overall"] if row["games"]]
    rows.sort(key=lambda row: row["log_loss"])
    lines = [
        f"scored {payload['games']} game(s) across {len(payload['competitions'])} competition(s)"
    ]
    for row in rows:
        tag = " (benchmark)" if row["benchmark"] else ""
        lines.append(
            f"  {row['model']:<14} log loss {row['log_loss']:.4f} over {row['games']} game(s), "
            f"best in {row['wins']}/{row['competitions']}{tag}"
        )
    if len(lines) == 1:
        lines.append("  nothing scored: no finished games past the warm-up in the archive")
    return lines
