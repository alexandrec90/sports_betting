"""Measure the bet journal on the real odds archive, for `bet-journal-tells-the-truth.toml`.

Runs the real `bet` command against a throwaway journal, never the operator's own, and only
reads the archive. Usage: `bet_journal.py <archive root>`, with an interpreter that has the
project's dependencies; the code measured is the checkout this file sits in.
"""

from __future__ import annotations

import contextlib
import io
import os
import sys
import tempfile
import unicodedata
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

LOOK_BACK = timedelta(days=14)
#: How far ahead of a game the operator is taken to be typing: other games are on offer too.
ON_OFFER = timedelta(days=5)
SAMPLE = 4


def plain(name: str) -> str:
    return unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()


def archived_twice(lines: list) -> list[tuple]:
    """Pairs of one game from the two sources: same start and one team spelled the same.

    Deliberately not the matcher's own rule, which is what is being measured.
    """
    first = [line for line in lines if line.external_id.startswith("football:")]
    second = [
        line
        for line in lines
        if line.sport == "Soccer" and not line.external_id.startswith("football:")
    ]
    return [
        (a, b)
        for a in first
        for b in second
        if a.start == b.start and (plain(a.home) == plain(b.home) or plain(a.away) == plain(b.away))
    ]


def misrecorded(lines: list, pairs: list[tuple]) -> int:
    """Bets on a twice-archived game, both teams named in full, refused or put on another side."""
    from sports_betting.betlog import BetLogError, match_bet

    wrong = 0
    for pair in pairs:
        start = pair[0].start
        offered = [x for x in lines if start - timedelta(hours=1) <= x.start <= start + ON_OFFER]
        for typed in pair:
            for team, other, side in (
                (typed.home, typed.away, "home"),
                (typed.away, typed.home, "away"),
            ):
                try:
                    line, pick = match_bet(offered, team, vs=other)
                    right = line in pair and pick == getattr(line, side)
                except BetLogError:
                    right = False
                if not right:
                    wrong += 1
                    sys.stdout.write(f"# wrong or refused: {team!a} --vs {other!a}\n")
    return wrong


def command(*args: str) -> str:
    from sports_betting import cli

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        cli.main(["bet", *args])
    return out.getvalue()


def main(archive: str) -> int:
    with tempfile.TemporaryDirectory() as work:
        # Set before the package reads its settings.
        os.environ["ARCHIVE_ROOT"] = archive
        os.environ["BET_LOG_FILE"] = str(Path(work) / "bet-log.json")
        from sports_betting.betlog import BetLog
        from sports_betting.overlay.lines import load_fair_lines

        now = datetime.now(UTC)
        lines = load_fair_lines(archive, now=now - LOOK_BACK)
        pairs = archived_twice(lines)
        finished = [x for x in lines if x.start < now][-SAMPLE:]
        upcoming = [x for x in lines if x.start > now + timedelta(minutes=5)][:SAMPLE]

        journal = BetLog(os.environ["BET_LOG_FILE"])
        for line in finished:
            journal.add(line, line.home, odds=2.0, now=line.start - timedelta(hours=1))
        for line in upcoming:
            command("add", line.home, "2.0", "--vs", line.away)

        unstarted = {bet.id for bet in journal.load() if bet.start > now}
        clv = {}
        for row in command("report").splitlines():
            cells = row.split()
            if cells and cells[0].isdigit() and len(cells) > 6:
                clv[int(cells[0])] = cells[-3]

        values = {
            "cases": min(len(finished), len(unstarted), len(pairs)),
            "clv_before_start": sum(1 for i in unstarted if clv.get(i) != "-"),
            "finished_without_clv": sum(
                1 for i, value in clv.items() if i not in unstarted and value == "-"
            ),
            "misrecorded": misrecorded(lines, pairs),
        }
    for name, value in values.items():
        sys.stdout.write(f"{name} = {value}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
