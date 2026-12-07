"""Finished games, read from the bronze archive, as the one shape every model learns from.

Two sources carry results today:

- Football-Data (`football_data_uk_matches`, `football_data_uk_extra_matches`): soccer, with
  the closing 1X2 prices that become the market benchmark. Kick-off times are UK local and
  are read as UTC; they only order games within a day, so the hour's offset is harmless.
- MoneyPuck (`moneypuck_team_games`): NHL. Its `situation == "all"` goals leave out the
  shootout, so a game level after it has no winner in the data and is dropped. NHL is
  two-way: there is no draw outcome to predict.

This is an offline research read of the bronze tier, not a hot-path dependency.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq

#: (home win, draw, away win). A two-way game's draw entry is always 0.
Probabilities = tuple[float, float, float]
HOME, DRAW, AWAY = 0, 1, 2

FOOTBALL_DATA = "football_data_uk_matches"
FOOTBALL_DATA_EXTRA = "football_data_uk_extra_matches"
MONEYPUCK_GAMES = "moneypuck_team_games"

#: Closing 1X2 price columns, best first: Pinnacle's, then the market average.
CLOSING_COLUMNS = (("PSCH", "PSCD", "PSCA"), ("AvgCH", "AvgCD", "AvgCA"))

#: Football-Data's two file layouts: (home, away, home goals, away goals).
_MAIN_COLUMNS = ("HomeTeam", "AwayTeam", "FTHG", "FTAG")
_EXTRA_COLUMNS = ("Home", "Away", "HG", "AG")
_MONEYPUCK_COLUMNS = [
    "gameId",
    "season",
    "gameDate",
    "playerTeam",
    "opposingTeam",
    "home_or_away",
    "situation",
    "goalsFor",
    "goalsAgainst",
]


@dataclass(frozen=True)
class Game:
    """One finished game. `competition` groups the games one set of ratings is fitted on."""

    competition: str
    game_id: str
    start: datetime
    season: str
    home: str
    away: str
    home_score: int
    away_score: int
    #: Whether a draw is a result (soccer) or not (NHL, where a tie never reaches here).
    three_way: bool
    #: Margin-free closing probabilities, when the source priced the game.
    closing: Probabilities | None = None

    @property
    def outcome(self) -> int:
        """HOME, DRAW or AWAY."""
        if self.home_score > self.away_score:
            return HOME
        return DRAW if self.home_score == self.away_score else AWAY


def margin_free(prices: Iterable[Any]) -> Probabilities | None:
    """Decimal (home, draw, away) prices with the bookmaker's margin removed, or None."""
    try:
        values = [float(price) for price in prices]
    except (TypeError, ValueError):
        return None
    if len(values) != 3 or any(not value > 1 for value in values):
        return None
    raw = [1 / value for value in values]
    total = sum(raw)
    return raw[0] / total, raw[1] / total, raw[2] / total


def parse_football_date(day: Any, clock: Any = None) -> datetime | None:
    """Football-Data's `dd/mm/yy` or `dd/mm/yyyy` date, plus an optional `HH:MM`."""
    if not day:
        return None
    for pattern in ("%d/%m/%Y", "%d/%m/%y"):
        try:
            moment = datetime.strptime(str(day).strip(), pattern).replace(tzinfo=UTC)
        except ValueError:
            continue
        try:
            hour, minute = (int(part) for part in str(clock).split(":")[:2])
        except (TypeError, ValueError):
            return moment
        return moment.replace(hour=hour, minute=minute) if 0 <= hour < 24 else moment
    return None


def season_of(moment: datetime) -> str:
    """A July-to-June season label, `2024-25`, for sources whose rows carry none."""
    first = moment.year if moment.month >= 7 else moment.year - 1
    return f"{first}-{(first + 1) % 100:02d}"


def _score(value: Any) -> int | None:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _closing(row: dict[str, Any]) -> Probabilities | None:
    for columns in CLOSING_COLUMNS:
        probabilities = margin_free(row.get(column) for column in columns)
        if probabilities is not None:
            return probabilities
    return None


def game_from_football_data(row: dict[str, Any], *, extra: bool = False) -> Game | None:
    """One Football-Data row as a Game, or None for an unplayed or unreadable row."""
    home_col, away_col, home_goals, away_goals = _EXTRA_COLUMNS if extra else _MAIN_COLUMNS
    league = f"{row.get('Country')}-{row.get('League')}" if extra else row.get("Div")
    start = parse_football_date(row.get("Date"), row.get("Time"))
    home, away = row.get(home_col), row.get(away_col)
    home_score, away_score = _score(row.get(home_goals)), _score(row.get(away_goals))
    if not league or start is None or not home or not away:
        return None
    if home_score is None or away_score is None:
        return None
    return Game(
        competition=f"soccer:{league}",
        game_id=f"{league}:{start.date().isoformat()}:{home}:{away}",
        start=start,
        season=str(row.get("Season") or season_of(start)) if extra else season_of(start),
        home=str(home),
        away=str(away),
        home_score=home_score,
        away_score=away_score,
        three_way=True,
        closing=_closing(row),
    )


def game_from_moneypuck(row: dict[str, Any]) -> Game | None:
    """The home team's all-situations row of one NHL game, or None for any other row.

    A level score is a shootout, whose goals MoneyPuck leaves out: no winner, so None.
    """
    if row.get("situation") != "all" or row.get("home_or_away") != "HOME":
        return None
    home_score, away_score = _score(row.get("goalsFor")), _score(row.get("goalsAgainst"))
    try:
        start = datetime.strptime(str(row.get("gameDate")), "%Y%m%d").replace(tzinfo=UTC)
    except ValueError:
        return None
    if home_score is None or away_score is None or home_score == away_score:
        return None
    if not row.get("gameId") or not row.get("playerTeam") or not row.get("opposingTeam"):
        return None
    return Game(
        competition="hockey:NHL",
        game_id=str(row["gameId"]),
        start=start,
        season=str(row.get("season") or season_of(start)),
        home=str(row["playerTeam"]),
        away=str(row["opposingTeam"]),
        home_score=home_score,
        away_score=away_score,
        three_way=False,
    )


def _fetched_at(path: Path) -> str:
    """When a bulk artifact was downloaded, so a newer version of a season wins."""
    try:
        column = pq.read_table(path, columns=["source_fetched_at"]).column(0)
    except (KeyError, ValueError, OSError):
        return ""
    return str(column[0].as_py()) if len(column) else ""


def _rows(root: Path, dataset: str, columns: list[str] | None) -> Iterator[dict[str, Any]]:
    """Every row of a bulk dataset, oldest download first, reading only `columns`."""
    files = sorted(Path(root, dataset).rglob("data.parquet"), key=_fetched_at)
    for path in files:
        names = set(pq.read_schema(path).names)
        wanted = None if columns is None else [name for name in columns if name in names]
        yield from pq.read_table(path, columns=wanted).to_pylist()


def _extra_game(row: dict[str, Any]) -> Game | None:
    return game_from_football_data(row, extra=True)


def _football_columns(extra: bool) -> list[str]:
    keys = ["Country", "League", "Season"] if extra else ["Div"]
    teams = list(_EXTRA_COLUMNS if extra else _MAIN_COLUMNS)
    closing = [column for group in CLOSING_COLUMNS for column in group]
    return keys + teams + ["Date", "Time", *closing]


def load_games(archive_root: Path | str) -> list[Game]:
    """Every finished game the archive holds, deduplicated, in kick-off order.

    A season re-imported under a newer version replaces the older copy's games.
    """
    root = Path(archive_root)
    games: dict[tuple[str, str], Game] = {}
    sources: tuple[tuple[str, list[str], Callable[[dict[str, Any]], Game | None]], ...] = (
        (FOOTBALL_DATA, _football_columns(False), game_from_football_data),
        (FOOTBALL_DATA_EXTRA, _football_columns(True), _extra_game),
        (MONEYPUCK_GAMES, _MONEYPUCK_COLUMNS, game_from_moneypuck),
    )
    for dataset, columns, parse in sources:
        for row in _rows(root, dataset, columns):
            game = parse(row)
            if game is not None:
                games[(game.competition, game.game_id)] = game
    return sorted(games.values(), key=lambda game: (game.start, game.competition, game.game_id))
