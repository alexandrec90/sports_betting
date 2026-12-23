"""Type a bet on every real game on offer, for `every-listed-game-can-be-bet.toml`.

Replays the real odds archive as it stood at the moments the four known games were on offer,
and as it stands now, and types both sides of every game two days ahead into the real `bet add`
command with both teams in full. A refusal is retried once the way its own text says to.
Writes only to a throwaway journal. Usage: `bet_every_game.py <archive root>`, with an
interpreter that has the project's dependencies; the code measured is this file's checkout.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

KNOWN = {
    frozenset({"Lecce U20", "Como U20"}): datetime(2026, 12, 16, 6, tzinfo=UTC),
    frozenset({"Fiorentina U20", "Bologna U20"}): datetime(2026, 12, 16, 12, tzinfo=UTC),
    frozenset({"Winnipeg Jets", "Dallas Stars"}): datetime(2026, 12, 20, 0, 6, tzinfo=UTC),
    frozenset({"Dinamo Tirana", "Tirana"}): datetime(2026, 12, 23, 6, tzinfo=UTC),
}
#: Games this close are typed; those up to `ON_OFFER` ahead are there to be confused with.
TYPED = timedelta(days=2)
ON_OFFER = timedelta(days=21)
_COLUMNS = ["external_id", "observed_at", "event_ts", "sport", "league_name", "payload_json"]


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def lines_as_of(archive: Path, moments: list[datetime]) -> dict[datetime, list]:
    """The fair lines on offer at each moment, from the snapshots taken by then."""
    from sports_betting.overlay.lines import SOURCES

    newest: dict[datetime, dict[str, tuple[str, dict[str, Any]]]] = {m: {} for m in moments}
    for source in SOURCES:
        for path in archive.glob(f"*/source={source}/sport=*/event_date=*/odds.parquet"):
            day = _as_utc(datetime.fromisoformat(path.parent.name.removeprefix("event_date=")))
            near = [m for m in moments if m - timedelta(days=2) <= day <= m + ON_OFFER]
            if not near:
                continue
            for row in pq.read_table(path, columns=_COLUMNS).to_pylist():
                row["observed_at"] = _as_utc(row["observed_at"])
                for moment in near:
                    if row["observed_at"] > moment or _as_utc(row["event_ts"]) <= moment:
                        continue
                    kept = newest[moment].get(row["external_id"])
                    if kept is None or row["observed_at"] > kept[1]["observed_at"]:
                        newest[moment][row["external_id"]] = (source, row)
    offered: dict[datetime, list] = {}
    for moment, rows in newest.items():
        parsed = [
            SOURCES[source](
                json.loads(row["payload_json"]),
                sport=row["sport"],
                league=row["league_name"],
                observed_at=row["observed_at"],
            )
            for source, row in rows.values()
        ]
        offered[moment] = [line for line in parsed if line is not None]
    return offered


def bet_add(*args: str) -> tuple[int, str]:
    """The exit code and text of one real `bet add`."""
    from sports_betting import cli

    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        try:
            code = cli.main(["bet", "add", *args])
        except SystemExit as stop:
            code = int(stop.code or 0)
    return code, out.getvalue()


def outcome(line: Any, team: str, other: str, journal: Path) -> str:
    """`ok`, `unrecordable` or `misrecorded` for one bet typed in full."""
    journal.unlink(missing_ok=True)
    typed = [team, "2.0", "--vs", other]
    code, said = bet_add(*typed)
    if code and "--start" in said:
        code, said = bet_add(*typed, "--start", f"{line.start:%Y-%m-%d %H:%M}")
    if code:
        return "unrecordable"
    [bet] = json.loads(journal.read_text(encoding="utf-8"))["bets"]
    # The other source's line for the same game is right too, under its own spelling.
    same = bet["external_id"] == line.external_id or (
        bet["external_id"].startswith("football:") != line.external_id.startswith("football:")
        and abs(datetime.fromisoformat(bet["start"]) - line.start) < timedelta(hours=3)
    )
    side = "home" if team == line.home else "away"
    return "ok" if same and bet["pick"] == bet[side] else "misrecorded"


def main(archive: str) -> int:
    counts = {"known_games": 0, "bets_tried": 0, "unrecordable": 0, "misrecorded": 0}
    with tempfile.TemporaryDirectory() as work:
        journal = Path(work) / "bet-log.json"
        # Set before the package reads its settings.
        os.environ["ARCHIVE_ROOT"] = archive
        os.environ["BET_LOG_FILE"] = str(journal)
        from sports_betting import cli

        offered = lines_as_of(Path(archive), [*KNOWN.values(), datetime.now(UTC)])
        for game, moment in KNOWN.items():
            counts["known_games"] += any({x.home, x.away} == game for x in offered[moment])
        for moment, lines in offered.items():
            cli.load_fair_lines = lambda _root, lines=lines: lines
            for line in lines:
                if line.start > moment + TYPED:
                    continue
                for team, other in ((line.home, line.away), (line.away, line.home)):
                    counts["bets_tried"] += 1
                    result = outcome(line, team, other, journal)
                    if result != "ok":
                        counts[result] += 1
                        sys.stdout.write(f"# {result}: {team!a} --vs {other!a} {line.start}\n")
    for name, value in counts.items():
        sys.stdout.write(f"{name} = {value}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
