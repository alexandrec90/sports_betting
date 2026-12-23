"""The operator's own journal of the bets placed on Mise-o-jeu+, and their closing line value.

Everything here is typed in by the operator. Nothing is read from the sportsbook, its bet slip
or the account. Each bet is matched, as it is recorded, to the archived fair line for the
game, and the fair probability at that moment is kept. The report later compares the price
taken with the game's closing fair line. That **closing line value** (CLV) shows sooner than
win/loss results do whether the bets beat the market.

The journal is a local JSON file (`BET_LOG_FILE`, gitignored). It holds the operator's own
wagers, which `.claude/rules/data-lake.md` forbids writing to the lake, so nothing here
touches `ARCHIVE_ROOT` except to read fair lines.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from statistics import fmean
from typing import Any

from sports_betting.overlay.evaluate import same_team
from sports_betting.overlay.lines import DRAW, FairLine

RESULTS = ("won", "lost", "void")


class BetLogError(ValueError):
    """Bad input from the operator. The CLI prints the message as given."""


@dataclass(frozen=True)
class Bet:
    id: int
    placed_at: datetime
    external_id: str
    sport: str
    league: str | None
    start: datetime
    home: str
    away: str
    #: The fair line's spelling of the team backed, or `Draw`.
    pick: str
    odds: float
    #: The margin-free probability of `pick` when the bet was recorded.
    fair_prob: float
    #: That probability was Pinnacle's own line rather than an average of softer books.
    sharp: bool
    stake: float | None = None
    result: str | None = None

    def as_record(self) -> dict[str, Any]:
        record = asdict(self)
        record["placed_at"] = self.placed_at.isoformat()
        record["start"] = self.start.isoformat()
        return record

    @classmethod
    def from_record(cls, record: dict[str, Any]) -> Bet:
        values = dict(record)
        values["placed_at"] = datetime.fromisoformat(values["placed_at"])
        values["start"] = datetime.fromisoformat(values["start"])
        return cls(**values)


def pick_probability(line: FairLine, pick: str) -> float | None:
    """The fair probability of `pick` (a team in the line's spelling, or `Draw`)."""
    if pick == DRAW:
        return line.draw_prob
    if pick == line.home:
        return line.home_prob
    if pick == line.away:
        return line.away_prob
    return None


def _label(line: FairLine) -> str:
    return f"{line.away} at {line.home}, {line.start.astimezone(UTC):%Y-%m-%d %H:%M} UTC"


def match_bet(
    lines: list[FairLine], team: str, *, vs: str | None = None, draw: bool = False
) -> tuple[FairLine, str]:
    """The upcoming game a bet is on, and the pick in the fair line's spelling.

    `team` names the side backed, or, with `draw`, either team in the game. `vs` names the
    opponent, to choose between two games the team plays.
    """
    found = []
    for line in lines:
        for side, other in ((line.home, line.away), (line.away, line.home)):
            if same_team(team, side) and (vs is None or same_team(vs, other)):
                found.append((line, DRAW if draw else side))
                break
    if draw:
        found = [(line, pick) for line, pick in found if line.draw_prob is not None]
    if not found:
        what = "a three-way game" if draw else "an upcoming game"
        raise BetLogError(
            f"no fair line for {what} matching {team!r}"
            + (f" against {vs!r}" if vs else "")
            + "; check the spelling, or that the odds collector covers this league"
        )
    if len(found) > 1:
        options = "\n".join(f"  {_label(line)}" for line, _ in found)
        raise BetLogError(f"{team!r} matches several games; add --vs OPPONENT:\n{options}")
    return found[0]


class BetLog:
    def __init__(self, path: Path | str):
        self.path = Path(path)

    def load(self) -> list[Bet]:
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except ValueError as error:
            raise BetLogError(f"{self.path} is not valid JSON ({error}); fix or move it") from None
        return [Bet.from_record(record) for record in payload.get("bets", [])]

    def _save(self, bets: list[Bet]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"bets": [bet.as_record() for bet in bets]}
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        temporary.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        temporary.replace(self.path)

    def add(
        self,
        line: FairLine,
        pick: str,
        *,
        odds: float,
        stake: float | None = None,
        now: datetime | None = None,
    ) -> Bet:
        if odds <= 1:
            raise BetLogError("odds are decimal and above 1.00, e.g. 2.15")
        if stake is not None and stake <= 0:
            raise BetLogError("a stake is a positive amount")
        probability = pick_probability(line, pick)
        if probability is None:
            raise BetLogError(f"{pick!r} is not a side of {_label(line)}")
        bets = self.load()
        bet = Bet(
            id=max((bet.id for bet in bets), default=0) + 1,
            placed_at=now or datetime.now(UTC),
            external_id=line.external_id,
            sport=line.sport,
            league=line.league,
            start=line.start,
            home=line.home,
            away=line.away,
            pick=pick,
            odds=odds,
            fair_prob=round(probability, 4),
            sharp=line.sharp,
            stake=stake,
        )
        self._save([*bets, bet])
        return bet

    def _update(self, bet_id: int, change: Callable[[Bet], Bet | None]) -> list[Bet]:
        bets = self.load()
        if not any(bet.id == bet_id for bet in bets):
            raise BetLogError(f"no bet #{bet_id} in {self.path}")
        kept = [changed for bet in bets if (changed := change(bet)) is not None]
        self._save(kept)
        return kept

    def settle(self, bet_id: int, result: str) -> None:
        if result not in RESULTS:
            raise BetLogError(f"a result is one of {', '.join(RESULTS)}")
        self._update(bet_id, lambda bet: replace(bet, result=result) if bet.id == bet_id else bet)

    def remove(self, bet_id: int) -> None:
        self._update(bet_id, lambda bet: None if bet.id == bet_id else bet)


def edge(odds: float, probability: float) -> float:
    """Expected return per unit staked at `odds` if `probability` is the true chance."""
    return odds * probability - 1


def profit(bet: Bet) -> float | None:
    """What a settled, staked bet won or lost; None while either is missing."""
    if bet.stake is None or bet.result is None:
        return None
    return {"won": bet.stake * (bet.odds - 1), "lost": -bet.stake, "void": 0.0}[bet.result]


@dataclass(frozen=True)
class BetRow:
    bet: Bet
    #: Edge against the fair line when the bet was recorded.
    edge_at_bet: float
    #: The closing fair probability of the pick; None until the game has a closing snapshot.
    closing_prob: float | None
    #: Edge against the closing fair line: the CLV.
    clv: float | None


def report_rows(bets: list[Bet], closing: Callable[[Bet], FairLine | None]) -> list[BetRow]:
    rows = []
    for bet in bets:
        line = closing(bet)
        probability = pick_probability(line, bet.pick) if line is not None else None
        rows.append(
            BetRow(
                bet=bet,
                edge_at_bet=round(edge(bet.odds, bet.fair_prob), 4),
                closing_prob=round(probability, 4) if probability is not None else None,
                clv=round(edge(bet.odds, probability), 4) if probability is not None else None,
            )
        )
    return rows


def _percent(value: float | None) -> str:
    return "-" if value is None else f"{value * 100:+.1f}%"


def _row_line(row: BetRow) -> str:
    bet, made = row.bet, profit(row.bet)
    return (
        f"{bet.id:>3} {bet.start.astimezone(UTC):%Y-%m-%d %H:%M} {bet.pick[:24]:<24} "
        f"{bet.odds:>5.2f} {_percent(row.edge_at_bet):>7} {_percent(row.clv):>7} "
        f"{bet.result or '-':<6} {'-' if made is None else f'{made:+.2f}':>8}"
    )


def _clv_summary(rows: list[BetRow]) -> list[str]:
    measured = [row.clv for row in rows if row.clv is not None]
    lines = []
    if measured:
        beat = sum(1 for clv in measured if clv > 0)
        lines.append(
            f"CLV over {len(measured)} bet(s) with a closing line: average "
            f"{_percent(fmean(measured))}, beat the close {beat} of {len(measured)}"
        )
    if len(rows) > len(measured):
        lines.append(
            f"{len(rows) - len(measured)} bet(s) with no closing line yet "
            "(game not started or not archived)"
        )
    return lines


def _profit_summary(rows: list[BetRow]) -> list[str]:
    settled = [(row.bet.stake or 0, made) for row in rows if (made := profit(row.bet)) is not None]
    if not settled:
        return []
    staked = sum(stake for stake, _ in settled)
    won = sum(made for _, made in settled)
    return [
        f"settled {len(settled)} staked bet(s): profit {won:+.2f} on {staked:.2f} "
        f"staked ({won / staked:+.1%})"
    ]


def report_lines(rows: list[BetRow]) -> list[str]:
    if not rows:
        return ["no bets recorded yet; add one with `sports-betting bet add TEAM ODDS`"]
    header = (
        f"{'#':>3} {'start (UTC)':<16} {'pick':<24} {'odds':>5} {'at bet':>7} "
        f"{'CLV':>7} {'result':<6} {'profit':>8}"
    )
    return [header, *map(_row_line, rows), "", *_clv_summary(rows), *_profit_summary(rows)]
