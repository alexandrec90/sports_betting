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

from sports_betting.overlay.evaluate import names_team, same_game, same_spelling, same_team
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


@dataclass(frozen=True)
class _Match:
    line: FairLine
    #: The side `team` names; both when it fits them equally well ("United").
    sides: tuple[str, ...]
    #: How many of the typed names match by more than a shared nickname.
    named: int


def _match_line(line: FairLine, team: str, vs: str | None) -> _Match | None:
    # Per side: names matched by more than a nickname, then names spelled out whole, which is
    # all that tells "Dinamo Tirana" from "Tirana" when they meet.
    fits = {
        side: (
            names_team(team, side) + (vs is not None and names_team(vs, other)),
            same_spelling(team, side) + (vs is not None and same_spelling(vs, other)),
        )
        for side, other in ((line.home, line.away), (line.away, line.home))
        if same_team(team, side) and (vs is None or same_team(vs, other))
    }
    if not fits:
        return None
    best = max(fits.values())
    return _Match(line, tuple(side for side, fit in fits.items() if fit == best), best[0])


def _by_game(found: list[_Match]) -> list[list[_Match]]:
    """The matches grouped so that two sources' lines for one game are one entry."""
    games: list[list[_Match]] = []
    for match in found:
        for game in games:
            if all(same_game(match.line, other.line) for other in game):
                game.append(match)
                break
        else:
            games.append([match])
    return games


def _starts(line: FairLine, start: str) -> bool:
    """`start` is the line's start as `_label` prints it, or only its date."""
    printed = f"{line.start.astimezone(UTC):%Y-%m-%d %H:%M}"
    return start in (printed, printed.split()[0])


def _listed(games: list[list[_Match]]) -> str:
    return "\n".join(f"  {_label(game[0].line)}" for game in games)


def _only_game(found: list[_Match], team: str, vs: str | None, start: str | None) -> list[_Match]:
    """The one game that fits the typed names best, or an error listing those that tie."""
    games = _by_game(found)
    if start is not None:
        # Before the names are ranked: a start picks a game its names alone rank second.
        matched = games
        games = [game for game in games if any(_starts(match.line, start) for match in game)]
        if not games:
            raise BetLogError(
                f"{team!r} has upcoming games, but none of them starts {start} UTC:\n"
                + _listed(matched)
            )
    closest = max(match.named for game in games for match in game)
    games = [game for game in games if any(match.named == closest for match in game)]
    if len(games) > 1:
        opponent = "" if vs else "--vs OPPONENT, or "
        raise BetLogError(
            f"{team!r} matches several games; add {opponent}"
            f'--start "YYYY-MM-DD HH:MM" as listed:\n{_listed(games)}'
        )
    return games[0]


def _preference(match: _Match) -> tuple[bool, bool, float]:
    """A clear side first, then as the overlay ranks lines: Pinnacle's, then the newest."""
    return len(match.sides) > 1, not match.line.sharp, -match.line.observed_at.timestamp()


def match_bet(
    lines: list[FairLine],
    team: str,
    *,
    vs: str | None = None,
    draw: bool = False,
    start: str | None = None,
) -> tuple[FairLine, str]:
    """The upcoming game a bet is on, and the pick in the fair line's spelling.

    `team` names the side backed, or, with `draw`, either team in the game. `vs` names the
    opponent, to choose between two games the team plays, and `start` the listed UTC start
    (or its date), for two games between the same teams. A game matched by a team's name
    beats one matched by a shared nickname, so "Manchester United" is not every United. A
    game priced by two sources is one game, judged by the line the overlay would use.
    """
    found = [match for line in lines if (match := _match_line(line, team, vs)) is not None]
    if draw:
        found = [match for match in found if match.line.draw_prob is not None]
    if not found:
        what = "a three-way game" if draw else "an upcoming game"
        raise BetLogError(
            f"no fair line for {what} matching {team!r}"
            + (f" against {vs!r}" if vs else "")
            + "; check the spelling, or that the odds collector covers this league"
        )
    best = min(_only_game(found, team, vs, start), key=_preference)
    if draw:
        return best.line, DRAW
    if len(best.sides) > 1:
        raise BetLogError(
            f"{team!r} could be either side of {_label(best.line)}; type the full name"
        )
    return best.line, best.sides[0]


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
                # Unrounded, so the report prints the edge `bet add` printed.
                edge_at_bet=edge(bet.odds, bet.fair_prob),
                closing_prob=round(probability, 4) if probability is not None else None,
                clv=edge(bet.odds, probability) if probability is not None else None,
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
