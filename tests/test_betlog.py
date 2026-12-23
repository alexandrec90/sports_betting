"""The operator's bet journal: matching a typed bet to a fair line, the journal file, the
closing line and the CLV report, and the `bet` subcommand."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from sports_betting import cli
from sports_betting.archive.odds import OddsArchive
from sports_betting.betlog import (
    Bet,
    BetLog,
    BetLogError,
    BetRow,
    edge,
    match_bet,
    pick_probability,
    profit,
    report_lines,
    report_rows,
)
from sports_betting.config import Settings
from sports_betting.overlay.lines import DRAW, FairLine, load_closing_line
from sports_betting.providers.odds_api import OddsSnapshot

START = datetime(2026, 10, 3, 20, tzinfo=UTC)
NOW = START - timedelta(hours=4)


def line(
    home: str = "Montreal Canadiens",
    away: str = "Toronto Maple Leafs",
    *,
    home_prob: float = 0.55,
    draw_prob: float | None = None,
    start: datetime = START,
    external_id: str = "odds-1",
    sharp: bool = True,
) -> FairLine:
    rest = 1 - home_prob - (draw_prob or 0)
    return FairLine(
        external_id=external_id,
        sport="Ice Hockey",
        league="NHL",
        start=start,
        home=home,
        away=away,
        home_prob=home_prob,
        away_prob=rest,
        books=1,
        observed_at=START - timedelta(hours=6),
        draw_prob=draw_prob,
        sharp=sharp,
    )


def bet(**changes) -> Bet:
    values: dict[str, Any] = {
        "id": 1,
        "placed_at": NOW,
        "external_id": "odds-1",
        "sport": "Ice Hockey",
        "league": "NHL",
        "start": START,
        "home": "Montreal Canadiens",
        "away": "Toronto Maple Leafs",
        "pick": "Montreal Canadiens",
        "odds": 2.0,
        "fair_prob": 0.55,
        "sharp": True,
    }
    return Bet(**(values | changes))


# --- matching ------------------------------------------------------------------------


def test_match_bet_finds_either_side_by_a_short_name():
    lines = [line(), line("Boston Bruins", "Ottawa Senators", external_id="odds-2")]

    assert match_bet(lines, "Canadiens") == (lines[0], "Montreal Canadiens")
    assert match_bet(lines, "Leafs") == (lines[0], "Toronto Maple Leafs")
    assert match_bet(lines, "ottawa") == (lines[1], "Ottawa Senators")


def test_match_bet_needs_vs_to_choose_between_two_games_of_one_team():
    home = line()
    later = line("Montreal Canadiens", "Boston Bruins", start=START + timedelta(days=2))

    with pytest.raises(BetLogError, match="several games") as raised:
        match_bet([home, later], "Canadiens")
    assert "Toronto Maple Leafs at Montreal Canadiens" in str(raised.value)
    assert match_bet([home, later], "Canadiens", vs="Bruins") == (later, "Montreal Canadiens")


def soccer(home: str, away: str, external_id: str, **changes) -> FairLine:
    values: dict[str, Any] = {"home_prob": 0.4, "draw_prob": 0.25, "sharp": False}
    return line(home, away, external_id=external_id, **(values | changes))


def test_match_bet_takes_a_game_priced_by_two_sources_as_one_and_prefers_pinnacle():
    averaged = soccer("Atlético Madrid", "Elche CF", "abc")
    pinnacle = soccer("Atletico Madrid", "Elche", "football:7", sharp=True)

    for lines in ([averaged, pinnacle], [pinnacle, averaged]):
        assert match_bet(lines, "Elche", vs="Atletico Madrid") == (pinnacle, "Elche")
        assert match_bet(lines, "Elche") == (pinnacle, "Elche")
        assert match_bet(lines, "Elche", draw=True) == (pinnacle, DRAW)


def test_match_bet_joins_two_sources_that_name_one_team_differently():
    lines = [
        soccer("Athletic Bilbao", "Real Betis", "abc"),
        soccer("Athletic Club", "Real Betis", "football:7", sharp=True),
    ]

    assert match_bet(lines, "Betis") == (lines[1], "Real Betis")
    assert match_bet(lines, "Athletic Bilbao") == (lines[0], "Athletic Bilbao")


def test_match_bet_keeps_two_different_games_of_two_sources_apart():
    lines = [
        soccer("Newcastle United", "Hull City", "abc"),
        soccer("Leeds United", "Manchester City", "football:7"),
    ]

    with pytest.raises(BetLogError, match="several games"):
        match_bet(lines, "United")
    # One source lists a game once: a reserve side's game is another game.
    reserves = [
        soccer("Benfica", "Porto", "football:1"),
        soccer("Benfica B", "Porto B", "football:2"),
    ]
    with pytest.raises(BetLogError, match="several games"):
        match_bet(reserves, "Benfica")


def test_match_bet_prefers_the_team_named_to_a_shared_nickname():
    leeds_away = soccer("Manchester United", "Leeds United", "abc")
    lines = [soccer("Dubai United", "Hatta", "football:7"), leeds_away]

    assert match_bet(lines, "Manchester United") == (leeds_away, "Manchester United")
    assert match_bet(lines, "Leeds United") == (leeds_away, "Leeds United")
    assert match_bet(lines, "Leeds United", vs="Manchester United") == (leeds_away, "Leeds United")
    with pytest.raises(BetLogError, match="either side of Leeds United at Manchester United"):
        match_bet([leeds_away], "United")


def test_match_bet_tells_two_sides_apart_when_one_name_contains_the_other():
    derby = soccer("Dinamo Tirana", "Tirana", "football:1")

    assert match_bet([derby], "Dinamo Tirana") == (derby, "Dinamo Tirana")
    assert match_bet([derby], "Tirana") == (derby, "Tirana")
    assert match_bet([derby], "Dinamo Tirana", vs="Tirana") == (derby, "Dinamo Tirana")
    assert match_bet([derby], "Tirana", vs="Dinamo Tirana") == (derby, "Tirana")


def test_match_bet_chooses_between_two_games_of_the_same_teams_by_start():
    early = line(start=START)
    late = line(start=START + timedelta(hours=3, minutes=30), external_id="odds-2")
    lines = [early, late]

    with pytest.raises(BetLogError, match="several games") as raised:
        match_bet(lines, "Canadiens", vs="Leafs")
    # --vs is already typed, so the way out it names is the start it lists.
    assert "--start" in str(raised.value)
    assert "--vs" not in str(raised.value)
    assert "2026-10-03 23:30 UTC" in str(raised.value)

    assert match_bet(lines, "Canadiens", start="2026-10-03 23:30")[0] == late
    assert match_bet(lines, "Leafs", vs="Canadiens", start="2026-10-03 20:00")[0] == early
    with pytest.raises(BetLogError, match="several games"):
        match_bet(lines, "Canadiens", start="2026-10-03")
    with pytest.raises(BetLogError, match="none of them starts 2026-10-05") as raised:
        match_bet(lines, "Canadiens", start="2026-10-05")
    assert "2026-10-03 20:00 UTC" in str(raised.value)


def test_match_bet_by_start_reaches_a_junior_game_and_keeps_pinnacles_line():
    juniors = soccer("Lecce U20", "Como U20", "football:1")
    seniors = [
        soccer("Lecce", "Como", "abc", start=START + timedelta(days=4)),
        soccer("Lecce", "Como", "football:2", start=START + timedelta(days=4), sharp=True),
    ]

    with pytest.raises(BetLogError, match="--start"):
        match_bet([juniors, *seniors], "Lecce U20", vs="Como U20")
    found = match_bet([juniors, *seniors], "Lecce U20", vs="Como U20", start="2026-10-03")
    assert found == (juniors, "Lecce U20")
    assert match_bet([juniors, *seniors], "Lecce", start="2026-10-07") == (seniors[1], "Lecce")


def test_match_bet_explains_a_miss():
    with pytest.raises(BetLogError, match="no fair line for an upcoming game matching 'Jets'"):
        match_bet([line()], "Jets")
    with pytest.raises(BetLogError, match="against 'Bruins'"):
        match_bet([line()], "Canadiens", vs="Bruins")


def test_match_bet_backs_the_draw_of_a_three_way_game_only():
    soccer = line("Arsenal", "Leeds", home_prob=0.5, draw_prob=0.25, external_id="football:7")

    assert match_bet([soccer], "Arsenal", draw=True) == (soccer, DRAW)
    with pytest.raises(BetLogError, match="three-way"):
        match_bet([line()], "Canadiens", draw=True)


def test_pick_probability_reads_each_side():
    soccer = line("Arsenal", "Leeds", home_prob=0.5, draw_prob=0.2)

    assert pick_probability(soccer, "Arsenal") == 0.5
    assert pick_probability(soccer, "Leeds") == pytest.approx(0.3)
    assert pick_probability(soccer, DRAW) == 0.2
    assert pick_probability(line(), DRAW) is None
    assert pick_probability(line(), "Arsenal") is None


# --- the journal file ----------------------------------------------------------------


def test_journal_round_trips_and_numbers_bets(tmp_path):
    journal = BetLog(tmp_path / "journal" / "bets.json")
    assert journal.load() == []

    first = journal.add(line(), "Montreal Canadiens", odds=2.0, stake=10, now=NOW)
    second = journal.add(line(), "Toronto Maple Leafs", odds=1.8, now=NOW)

    assert (first.id, second.id) == (1, 2)
    assert journal.load() == [first, second]
    assert (first.fair_prob, first.sharp, first.stake) == (0.55, True, 10)
    assert second.fair_prob == pytest.approx(0.45)


def test_journal_refuses_bad_odds_stake_and_pick(tmp_path):
    journal = BetLog(tmp_path / "bets.json")

    with pytest.raises(BetLogError, match="decimal"):
        journal.add(line(), "Montreal Canadiens", odds=1.0)
    with pytest.raises(BetLogError, match="positive"):
        journal.add(line(), "Montreal Canadiens", odds=2.0, stake=0)
    with pytest.raises(BetLogError, match="not a side"):
        journal.add(line(), "Arsenal", odds=2.0)
    assert not journal.path.exists()


def test_journal_settles_and_removes_by_id(tmp_path):
    journal = BetLog(tmp_path / "bets.json")
    journal.add(line(), "Montreal Canadiens", odds=2.0, now=NOW)
    journal.add(line(), "Toronto Maple Leafs", odds=1.8, now=NOW)

    journal.settle(2, "won")
    journal.remove(1)

    [kept] = journal.load()
    assert (kept.id, kept.result) == (2, "won")
    assert journal.add(line(), "Montreal Canadiens", odds=2.1, now=NOW).id == 3
    with pytest.raises(BetLogError, match="no bet #9"):
        journal.settle(9, "lost")
    with pytest.raises(BetLogError, match="won, lost, void"):
        journal.settle(2, "push")


def test_journal_reports_a_corrupt_file_instead_of_overwriting_it(tmp_path):
    path = tmp_path / "bets.json"
    path.write_text("{not json", encoding="utf-8")

    with pytest.raises(BetLogError, match="not valid JSON"):
        BetLog(path).add(line(), "Montreal Canadiens", odds=2.0)
    assert path.read_text(encoding="utf-8") == "{not json"


# --- edge, profit and the report -----------------------------------------------------


def test_edge_and_profit():
    assert edge(2.0, 0.55) == pytest.approx(0.10)
    assert profit(bet(stake=10, result="won")) == pytest.approx(10)
    assert profit(bet(stake=10, result="lost")) == -10
    assert profit(bet(stake=10, result="void")) == 0
    assert profit(bet(stake=10)) is None
    assert profit(bet(result="won")) is None


def test_report_rows_measure_clv_against_the_closing_line():
    closing = {"odds-1": line(home_prob=0.52)}
    rows = report_rows(
        [bet(), bet(id=2, external_id="odds-2")], lambda item: closing.get(item.external_id)
    )

    assert all(isinstance(row, BetRow) for row in rows)
    assert rows[0].edge_at_bet == pytest.approx(0.10)
    assert (rows[0].closing_prob, rows[0].clv) == (0.52, pytest.approx(0.04))
    assert (rows[1].closing_prob, rows[1].clv) == (None, None)


def test_report_lines_summarise_clv_and_profit():
    rows = report_rows(
        [
            bet(stake=10, result="won"),
            bet(id=2, odds=1.8, stake=10, result="lost"),
            bet(id=3, external_id="later"),
        ],
        lambda item: line(home_prob=0.52) if item.external_id == "odds-1" else None,
    )
    text = "\n".join(report_lines(rows))

    assert "CLV over 2 bet(s) with a closing line: average -1.2%, beat the close 1 of 2" in text
    assert "1 bet(s) with no closing line yet" in text
    assert "settled 2 staked bet(s): profit +0.00 on 20.00 staked (+0.0%)" in text


def test_report_lines_on_an_empty_journal():
    assert report_lines([]) == [
        "no bets recorded yet; add one with `sports-betting bet add TEAM ODDS`"
    ]


# --- the closing line ----------------------------------------------------------------


def odds_payload(home: float, away: float, *, start: datetime = START) -> dict:
    return {
        "id": "odds-1",
        "commence_time": start.isoformat().replace("+00:00", "Z"),
        "home_team": "Montreal Canadiens",
        "away_team": "Toronto Maple Leafs",
        "bookmakers": [
            {
                "key": "pinnacle",
                "markets": [
                    {
                        "key": "h2h",
                        "outcomes": [
                            {"name": "Montreal Canadiens", "price": home},
                            {"name": "Toronto Maple Leafs", "price": away},
                        ],
                    }
                ],
            }
        ],
    }


def snapshot(payload: dict, observed_at: datetime) -> OddsSnapshot:
    return OddsSnapshot.from_api(payload, sport_key="icehockey_nhl", observed_at=observed_at)


def test_load_closing_line_takes_the_last_snapshot_before_the_start(tmp_path):
    other = odds_payload(1.5, 2.5)
    other["id"] = "odds-2"
    OddsArchive(tmp_path).write(
        [
            snapshot(odds_payload(2.0, 2.0), START - timedelta(hours=12)),
            snapshot(odds_payload(1.6, 2.4), START - timedelta(hours=1)),
            snapshot(odds_payload(1.2, 4.0), START + timedelta(minutes=30)),
            snapshot(other, START - timedelta(minutes=10)),
        ]
    )

    closing = load_closing_line(tmp_path, "odds-1", START)

    assert closing is not None
    assert closing.observed_at == START - timedelta(hours=1)
    assert closing.home_prob == pytest.approx(0.6)
    assert closing.sharp
    assert load_closing_line(tmp_path, "missing", START) is None
    assert load_closing_line(tmp_path / "empty", "odds-1", START) is None
    before = START - timedelta(minutes=1)
    assert load_closing_line(tmp_path, "odds-1", START, now=before) is None
    assert load_closing_line(tmp_path, "odds-1", START, now=START) == closing


# --- the `bet` subcommand ------------------------------------------------------------


@pytest.fixture
def settings(tmp_path, monkeypatch) -> Settings:
    configured = Settings(
        _env_file=None,  # type: ignore[call-arg]  # runtime-only init arg
        archive_root=tmp_path / "archive",
        bet_log_file=tmp_path / "bets.json",
    )
    monkeypatch.setattr(cli, "get_settings", lambda: configured)
    return configured


def test_bet_add_report_settle_and_remove_through_the_cli(settings, capsys):
    start = datetime.now(UTC) + timedelta(days=1)
    OddsArchive(settings.archive_root).write(
        [snapshot(odds_payload(1.8, 2.2, start=start), datetime.now(UTC))]
    )

    assert cli.main(["bet", "add", "Canadiens", "2.0", "--stake", "5"]) == 0
    assert "bet #1: Montreal Canadiens @ 2.00" in capsys.readouterr().out
    [recorded] = json.loads(settings.bet_log_file.read_text(encoding="utf-8"))["bets"]
    assert (recorded["pick"], recorded["odds"], recorded["stake"]) == (
        "Montreal Canadiens",
        2.0,
        5.0,
    )

    assert cli.main(["bet", "settle", "1", "won"]) == 0
    assert cli.main(["bet", "report"]) == 0
    out = capsys.readouterr().out
    # The game has not started: the archived line is the current one, not the close.
    assert "beat the close" not in out
    assert "1 bet(s) with no closing line yet" in out
    assert "profit +5.00 on 5.00 staked" in out

    assert cli.main(["bet", "remove", "1"]) == 0
    assert json.loads(settings.bet_log_file.read_text(encoding="utf-8")) == {"bets": []}


def test_bet_add_takes_the_start_the_refusal_lists(settings, capsys):
    first = (datetime.now(UTC) + timedelta(days=1)).replace(second=0, microsecond=0)
    second = first + timedelta(hours=22)
    OddsArchive(settings.archive_root).write(
        [
            snapshot(odds_payload(1.8, 2.2, start=first), datetime.now(UTC)),
            snapshot(odds_payload(1.9, 2.0, start=second) | {"id": "odds-2"}, datetime.now(UTC)),
        ]
    )
    typed = ["bet", "add", "Canadiens", "2.0", "--vs", "Leafs"]

    assert cli.main(typed) == 2
    listed = f"{second:%Y-%m-%d %H:%M}"
    out = capsys.readouterr().out
    assert "--start" in out
    assert listed in out
    assert cli.main([*typed, "--start", listed]) == 0
    [recorded] = json.loads(settings.bet_log_file.read_text(encoding="utf-8"))["bets"]
    assert recorded["external_id"] == "odds-2"


def test_bet_report_measures_a_started_game_against_its_close(settings, capsys):
    start = datetime.now(UTC) - timedelta(hours=1)
    OddsArchive(settings.archive_root).write(
        [snapshot(odds_payload(1.6, 2.4, start=start), start - timedelta(hours=2))]
    )
    BetLog(settings.bet_log_file).add(line(start=start), "Montreal Canadiens", odds=2.0)

    assert cli.main(["bet", "report"]) == 0
    assert "average +20.0%, beat the close 1 of 1" in capsys.readouterr().out


def test_bet_add_prints_a_miss_and_writes_nothing(settings, capsys):
    assert cli.main(["bet", "add", "Canadiens", "2.0"]) == 2

    assert "bet add: no fair line" in capsys.readouterr().out
    assert not settings.bet_log_file.exists()
