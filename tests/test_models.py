"""Prediction models: the game loaders, each rating model, the registry and the scorer."""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from sports_betting import cli
from sports_betting.config import Settings
from sports_betting.models import MODELS, ModelSpec, evaluate, select_models, write_scores
from sports_betting.models.evaluate import (
    CompetitionReport,
    Scored,
    Tally,
    game_scores,
    overall,
    replay,
    summary_lines,
)
from sports_betting.models.games import (
    AWAY,
    DRAW,
    HOME,
    Game,
    game_from_football_data,
    game_from_moneypuck,
    load_games,
    margin_free,
    parse_football_date,
    season_of,
)
from sports_betting.models.ratings import (
    BaseRateModel,
    EloModel,
    League,
    MarketModel,
    Model,
    StateSpaceModel,
    TeamState,
    cyclic_gradients,
    cyclic_term,
    ordered_logit,
    outcome_slope,
    sigmoid,
    theta_slope,
)

DAY0 = datetime(2020, 8, 1, tzinfo=UTC)


def game(
    home: str,
    away: str,
    score: tuple[int, int],
    *,
    day: int = 0,
    competition: str = "soccer:T1",
    three_way: bool = True,
    closing=None,
) -> Game:
    start = DAY0 + timedelta(days=day)
    return Game(
        competition=competition,
        game_id=f"{competition}:{day}:{home}:{away}",
        start=start,
        season=season_of(start),
        home=home,
        away=away,
        home_score=score[0],
        away_score=score[1],
        three_way=three_way,
        closing=closing,
    )


# --- games ----------------------------------------------------------------------------


def test_game_outcome_reads_the_score():
    assert game("A", "B", (2, 1)).outcome == HOME
    assert game("A", "B", (1, 1)).outcome == DRAW
    assert game("A", "B", (0, 3)).outcome == AWAY


def test_margin_free_removes_the_overround():
    home, draw, away = margin_free(["2.0", "3.5", "4.0"])
    assert math.isclose(home + draw + away, 1.0)
    assert home > draw > away


@pytest.mark.parametrize(
    "prices", [["2.0", None, "4.0"], ["2.0", "1.0", "4.0"], ["x", 2, 3], [2, 3]]
)
def test_margin_free_refuses_an_unusable_line(prices):
    assert margin_free(prices) is None


def test_parse_football_date_reads_both_year_widths_and_the_kick_off():
    assert parse_football_date("14/08/15") == datetime(2015, 8, 14, tzinfo=UTC)
    assert parse_football_date("15/08/2025", "18:00") == datetime(2025, 8, 15, 18, tzinfo=UTC)
    assert parse_football_date("15/08/2025", "late") == datetime(2025, 8, 15, tzinfo=UTC)
    assert parse_football_date("2025-08-15") is None
    assert parse_football_date(None) is None


def test_season_of_splits_in_july():
    assert season_of(datetime(2024, 7, 1, tzinfo=UTC)) == "2024-25"
    assert season_of(datetime(2025, 5, 30, tzinfo=UTC)) == "2024-25"
    assert season_of(datetime(1999, 12, 1, tzinfo=UTC)) == "1999-00"


FOOTBALL_ROW = {
    "Div": "E0",
    "Date": "15/08/2025",
    "Time": "20:00",
    "HomeTeam": "Liverpool",
    "AwayTeam": "Bournemouth",
    "FTHG": "4",
    "FTAG": "2",
    "PSCH": "1.30",
    "PSCD": "6.0",
    "PSCA": "11.0",
    "AvgCH": "1.28",
    "AvgCD": "5.8",
    "AvgCA": "10.0",
}


def test_game_from_football_data_prefers_the_pinnacle_closing_line():
    parsed = game_from_football_data(FOOTBALL_ROW)
    assert parsed is not None
    assert (parsed.competition, parsed.home, parsed.away) == (
        "soccer:E0",
        "Liverpool",
        "Bournemouth",
    )
    assert (parsed.home_score, parsed.away_score, parsed.three_way) == (4, 2, True)
    assert parsed.season == "2025-26"
    assert parsed.closing == margin_free(["1.30", "6.0", "11.0"])


def test_game_from_football_data_falls_back_to_the_average_then_to_no_line():
    average = game_from_football_data({**FOOTBALL_ROW, "PSCH": None})
    assert average is not None and average.closing == margin_free(["1.28", "5.8", "10.0"])
    bare = game_from_football_data({**FOOTBALL_ROW, "PSCH": None, "AvgCH": None})
    assert bare is not None and bare.closing is None


def test_game_from_football_data_skips_an_unplayed_or_broken_row():
    assert game_from_football_data({**FOOTBALL_ROW, "FTHG": None}) is None
    assert game_from_football_data({**FOOTBALL_ROW, "Date": "soon"}) is None
    assert game_from_football_data({**FOOTBALL_ROW, "HomeTeam": ""}) is None


def test_game_from_football_data_reads_the_extra_league_layout():
    row = {
        "Country": "USA",
        "League": "MLS",
        "Season": "2024",
        "Date": "01/06/2024",
        "Home": "Montreal",
        "Away": "Toronto",
        "HG": "1",
        "AG": "1",
    }
    parsed = game_from_football_data(row, extra=True)
    assert parsed is not None
    assert (parsed.competition, parsed.season, parsed.outcome) == ("soccer:USA-MLS", "2024", DRAW)


MONEYPUCK_ROW = {
    "gameId": "2023020001",
    "season": "2023",
    "gameDate": "20231010",
    "playerTeam": "MTL",
    "opposingTeam": "TOR",
    "home_or_away": "HOME",
    "situation": "all",
    "goalsFor": "3.0",
    "goalsAgainst": "2.0",
}


def test_game_from_moneypuck_reads_the_home_all_situations_row():
    parsed = game_from_moneypuck(MONEYPUCK_ROW)
    assert parsed is not None
    assert (parsed.competition, parsed.home, parsed.away) == ("hockey:NHL", "MTL", "TOR")
    assert (parsed.outcome, parsed.three_way, parsed.closing) == (HOME, False, None)


@pytest.mark.parametrize(
    "change",
    [
        {"situation": "5on5"},
        {"home_or_away": "AWAY"},
        {"goalsAgainst": "3.0"},  # level: a shootout, whose winner the data leaves out
        {"gameDate": "unknown"},
        {"gameId": ""},
    ],
)
def test_game_from_moneypuck_skips_every_other_row(change):
    assert game_from_moneypuck({**MONEYPUCK_ROW, **change}) is None


def write_bulk(root: Path, dataset: str, part: str, rows: list[dict], fetched: datetime) -> None:
    path = root / dataset / part / "data.parquet"
    path.parent.mkdir(parents=True)
    rows = [{**row, "source_fetched_at": fetched} for row in rows]
    pq.write_table(pa.Table.from_pylist(rows), path)


def test_load_games_merges_sources_in_order_and_the_newest_download_wins(tmp_path):
    early, late = datetime(2025, 9, 1, tzinfo=UTC), datetime(2025, 10, 1, tzinfo=UTC)
    write_bulk(tmp_path, "football_data_uk_matches", "league=E0/version=b", [FOOTBALL_ROW], early)
    corrected = {**FOOTBALL_ROW, "FTHG": "5"}
    write_bulk(tmp_path, "football_data_uk_matches", "league=E0/version=a", [corrected], late)
    write_bulk(tmp_path, "moneypuck_team_games", "scope=all", [MONEYPUCK_ROW], early)

    games = load_games(tmp_path)

    # Kick-off order: the 2023 NHL game before the 2025 soccer one.
    assert [g.competition for g in games] == ["hockey:NHL", "soccer:E0"]
    assert games[1].home_score == 5


def test_load_games_is_empty_without_an_archive(tmp_path):
    assert load_games(tmp_path) == []


# --- the shared link and its derivatives -----------------------------------------------


def test_sigmoid_is_stable_at_the_extremes():
    assert sigmoid(0) == 0.5
    assert sigmoid(800) == 1.0 and sigmoid(-800) == 0.0


def test_ordered_logit_sums_to_one_and_is_two_way_without_a_threshold():
    probabilities = ordered_logit(0.3, 0.5)
    assert math.isclose(sum(probabilities), 1.0)
    assert probabilities[0] > probabilities[2]
    assert ordered_logit(0.3, 0.0)[1] == 0.0


@pytest.mark.parametrize("outcome", [HOME, DRAW, AWAY])
@pytest.mark.parametrize("z", [-1.2, 0.0, 0.7])
def test_outcome_and_theta_slopes_match_numerical_derivatives(outcome, z):
    theta, h = 0.5, 1e-5

    def loglik(zz: float, tt: float) -> float:
        return math.log(ordered_logit(zz, tt)[outcome])

    slope, curvature = outcome_slope(z, theta, outcome)
    assert math.isclose(
        slope, (loglik(z + h, theta) - loglik(z - h, theta)) / (2 * h), abs_tol=1e-5
    )
    numeric = (loglik(z + h, theta) - 2 * loglik(z, theta) + loglik(z - h, theta)) / h**2
    assert math.isclose(curvature, -numeric, abs_tol=1e-3)
    assert curvature >= 0
    by_theta = (loglik(z, theta + h) - loglik(z, theta - h)) / (2 * h)
    assert math.isclose(theta_slope(z, theta, outcome), by_theta, abs_tol=1e-5)


def test_league_learns_home_advantage_and_keeps_theta_positive():
    league = League(three_way=True)
    start = league.home_advantage
    for _ in range(200):
        league.learn(league.home_advantage, HOME)
    assert league.home_advantage > start
    assert league.theta > 0


def test_a_two_way_league_never_predicts_draws():
    league = League(three_way=False)
    league.learn(0.0, AWAY)
    assert league.theta == 0.0


# --- each model ----------------------------------------------------------------------


def test_base_rate_model_counts_results_and_ignores_draws_when_two_way():
    model = BaseRateModel(three_way=True)
    for _ in range(8):
        model.update(game("A", "B", (1, 0)))
    home, draw, away = model.predict(game("C", "D", (0, 0)))
    assert home > draw and math.isclose(draw, away)
    assert BaseRateModel(three_way=False).predict(game("A", "B", (1, 0)))[1] == 0.0


def test_market_model_returns_the_closing_line_or_abstains():
    model = MarketModel(three_way=True)
    line = (0.5, 0.3, 0.2)
    assert model.predict(game("A", "B", (1, 0), closing=line)) == line
    assert model.predict(game("A", "B", (1, 0))) is None
    model.update(game("A", "B", (1, 0)))


def test_elo_rewards_the_winner_and_regresses_after_a_break():
    model = EloModel(three_way=True)
    for day in range(10):
        model.update(game("A", "B", (2, 0), day=day))
    assert model.ratings["A"] > 0 > model.ratings["B"]
    after_break = model.predict(game("A", "B", (0, 0), day=200))
    right_away = model.predict(game("A", "B", (0, 0), day=10))
    assert after_break[0] < right_away[0]


def test_cyclic_term_is_antisymmetric_and_its_gradients_are_exact():
    c_home, c_away = [0.3, -0.2, 0.5, 0.1], [0.4, 0.7, -0.6, 0.2]
    assert math.isclose(cyclic_term(c_home, c_away), -cyclic_term(c_away, c_home))
    assert cyclic_term(c_home, c_home) == 0
    d_home, d_away = cyclic_gradients(c_home, c_away)
    h = 1e-6
    for i in range(4):
        bumped = list(c_home)
        bumped[i] += h
        assert math.isclose(
            (cyclic_term(bumped, c_away) - cyclic_term(c_home, c_away)) / h, d_home[i], abs_tol=1e-5
        )
        bumped = list(c_away)
        bumped[i] += h
        assert math.isclose(
            (cyclic_term(c_home, bumped) - cyclic_term(c_home, c_away)) / h, d_away[i], abs_tol=1e-5
        )


def test_state_space_model_refuses_an_odd_dimension():
    with pytest.raises(ValueError, match="even"):
        StateSpaceModel(three_way=False, dims=3)


def test_state_space_variance_relaxes_to_the_prior_and_no_further():
    model = StateSpaceModel(three_way=True, dims=2)
    for day in range(30):
        model.update(game("A", "B", (1, 0), day=day))
    settled: TeamState = model.teams["A"]
    assert settled.cov[0][0] < model.prior_r
    later = model._state("A", settled.seen + timedelta(days=50_000))
    assert math.isclose(later.cov[0][0], model.prior_r, rel_tol=1e-6)
    assert all(abs(value) < 1e-6 for value in later.mean)


def test_state_space_uncertainty_pulls_predictions_toward_even():
    sure = StateSpaceModel(three_way=False, prior_r=0.01)
    unsure = StateSpaceModel(three_way=False, prior_r=4.0)
    for model in (sure, unsure):
        model.league.home_advantage = 1.0
    assert sure.predict(game("A", "B", (1, 0)))[0] > unsure.predict(game("A", "B", (1, 0)))[0] > 0.5


def test_state_space_is_reproducible():
    games = [game("A", "B", (1, 0), day=d) for d in range(5)]
    first, second = StateSpaceModel(three_way=True, dims=2), StateSpaceModel(three_way=True, dims=2)
    for g in games:
        first.update(g)
        second.update(g)
    assert first.teams["A"].mean == second.teams["A"].mean


def rock_paper_scissors(days: int) -> list[Game]:
    """A beats B, B beats C, C beats A, at either venue: no transitive order fits it."""
    beats = [("A", "B"), ("B", "C"), ("C", "A")]
    games = []
    for day in range(days):
        for winner, loser in beats:
            games.append(game(winner, loser, (1, 0), day=day, three_way=False, competition="x"))
            games.append(game(loser, winner, (0, 1), day=day, three_way=False, competition="x"))
    return games


def test_matchup_vectors_learn_a_cycle_a_single_rating_cannot():
    cyclic = StateSpaceModel(three_way=False, dims=2, prior_c=1.0, seed_scale=0.3)
    flat = StateSpaceModel(three_way=False, dims=0)
    for g in rock_paper_scissors(150):
        cyclic.update(g)
        flat.update(g)
    # A visiting B, and C visiting A: the visitor wins both in the cycle.
    for home, away in (("B", "A"), ("A", "C"), ("C", "B")):
        probe = game(home, away, (0, 1), day=151, three_way=False, competition="x")
        assert cyclic.predict(probe)[AWAY] > 0.7
        assert 0.35 < flat.predict(probe)[AWAY] < 0.65


def test_every_registered_model_satisfies_the_protocol_and_predicts_valid_probabilities():
    g = game("A", "B", (1, 1), closing=(0.4, 0.3, 0.3))
    for spec in MODELS:
        model: Model = spec.build(True)
        probabilities = model.predict(g)
        assert probabilities is not None
        assert math.isclose(sum(probabilities), 1.0) and min(probabilities) >= 0
        model.update(g)


# --- registry ------------------------------------------------------------------------


def test_registry_names_are_unique_and_the_market_is_the_benchmark():
    names = [spec.name for spec in MODELS]
    assert len(names) == len(set(names))
    assert [spec.name for spec in MODELS if spec.benchmark] == ["market-close"]


def test_select_models_keeps_registry_order_and_rejects_unknown_names():
    assert select_models(None) == list(MODELS)
    assert [s.name for s in select_models(["cyclic-2d", "elo"])] == ["elo", "cyclic-2d"]
    with pytest.raises(ValueError, match="unknown model"):
        select_models(["nope"])


# --- scoring -------------------------------------------------------------------------


def test_game_scores_are_log_loss_brier_and_favourite():
    log_loss, brier, correct = game_scores((0.5, 0.3, 0.2), HOME)
    assert math.isclose(log_loss, -math.log(0.5))
    assert math.isclose(brier, 0.25 + 0.09 + 0.04)
    assert correct is True
    assert math.isfinite(game_scores((1.0, 0.0, 0.0), AWAY)[0])


def test_tally_averages_and_is_empty_without_games():
    tally = Tally()
    assert tally.as_dict()["log_loss"] is None
    tally.add((0.5, 0.0, 0.5), HOME)
    tally.add((0.5, 0.0, 0.5), AWAY)
    assert tally.as_dict() == {"games": 2, "log_loss": math.log(2), "brier": 0.5, "accuracy": 0.5}


class Spy:
    """Records whether it was asked to predict a game before learning its result."""

    def __init__(self, log: list):
        self.log = log

    def predict(self, game: Game):
        self.log.append(("predict", game.game_id))
        return (0.4, 0.3, 0.3)

    def update(self, game: Game) -> None:
        self.log.append(("update", game.game_id))


def test_replay_predicts_every_game_before_learning_it_and_skips_the_warmup():
    log: list = []
    spec = ModelSpec("spy", "test", lambda _three_way: Spy(log))
    games = [game("A", "B", (1, 0), day=d) for d in (0, 5, 10)]
    scored = replay(games, [spec], warmup_days=5)
    assert len(scored) == 2 and isinstance(scored[0], Scored)
    assert log[:2] == [("predict", games[0].game_id), ("update", games[0].game_id)]
    assert replay([], [spec], warmup_days=0) == []


def test_competition_report_compares_on_the_common_set_and_drops_non_participants():
    rows = [
        Scored("s1", HOME, {"m": (0.6, 0.2, 0.2), "market": (0.7, 0.2, 0.1), "never": None}),
        Scored("s1", AWAY, {"m": (0.6, 0.2, 0.2), "market": None, "never": None}),
    ]
    specs = [ModelSpec(n, n, lambda _t: BaseRateModel(True)) for n in ("m", "market", "never")]
    report = CompetitionReport("c", 2, DAY0, DAY0, scored=rows)
    assert report.participants(specs) == ["m", "market"]
    payload = report.as_dict(specs)
    assert (payload["scored"], payload["common"]) == (2, 1)
    assert [row["model"] for row in payload["models"]] == ["m", "market"]
    assert payload["seasons"][0]["models"]["m"] == pytest.approx(-math.log(0.6))


def test_overall_weights_by_games_and_counts_wins_among_non_benchmarks():
    specs = [
        ModelSpec("a", "a", lambda _t: BaseRateModel(True)),
        ModelSpec("b", "b", lambda _t: BaseRateModel(True)),
        ModelSpec("mkt", "mkt", lambda _t: MarketModel(True), benchmark=True),
    ]
    competitions = [
        {
            "models": [
                {"model": "a", "games": 10, "log_loss": 1.0},
                {"model": "b", "games": 10, "log_loss": 0.9},
                {"model": "mkt", "games": 10, "log_loss": 0.5},
            ]
        },
        {
            "models": [
                {"model": "a", "games": 30, "log_loss": 0.6},
                {"model": "b", "games": 30, "log_loss": 0.7},
            ]
        },
    ]
    rows = {row["model"]: row for row in overall(competitions, specs)}
    assert rows["a"]["log_loss"] == pytest.approx((10 * 1.0 + 30 * 0.6) / 40)
    assert (rows["a"]["wins"], rows["b"]["wins"], rows["mkt"]["wins"]) == (1, 1, 0)
    assert (rows["mkt"]["competitions"], rows["mkt"]["games"]) == (1, 10)


def test_evaluate_scores_each_competition_and_round_trips_through_the_artifact(tmp_path):
    games = rock_paper_scissors(40) + [
        game("A", "B", (1, 0), day=d, closing=(0.5, 0.3, 0.2)) for d in range(0, 80, 2)
    ]
    now = datetime(2026, 12, 7, tzinfo=UTC)
    payload = evaluate(games, select_models(None), warmup_days=10, now=now)

    assert payload["generated_at"] == now.isoformat()
    assert [c["competition"] for c in payload["competitions"]] == ["soccer:T1", "x"]
    hockey_like = payload["competitions"][1]
    assert "market-close" not in [row["model"] for row in hockey_like["models"]]
    path = tmp_path / "logs" / "scores.json"
    write_scores(payload, path)
    assert json.loads(path.read_text(encoding="utf-8")) == json.loads(json.dumps(payload))
    lines = summary_lines(payload)
    assert lines[0].startswith(f"scored {len(games)} game(s) across 2")
    assert any("(benchmark)" in line for line in lines)


def test_evaluate_refuses_a_negative_warmup():
    with pytest.raises(ValueError, match="warmup"):
        evaluate([], list(MODELS), warmup_days=-1)


def test_summary_lines_say_when_nothing_was_scored():
    payload = evaluate([], list(MODELS))
    assert "nothing scored" in summary_lines(payload)[1]


def test_cli_evaluate_models_writes_the_artifact_for_the_chosen_models(
    monkeypatch, tmp_path, capsys
):
    write_bulk(tmp_path / "archive", "moneypuck_team_games", "scope=all", [MONEYPUCK_ROW], DAY0)
    settings = Settings(
        _env_file=None,
        archive_root=tmp_path / "archive",
        model_scores_file=tmp_path / "scores.json",
    )
    monkeypatch.setattr(cli, "get_settings", lambda: settings)

    assert cli.main(["evaluate-models", "--model", "elo", "--competition", "hockey"]) == 0

    payload = json.loads((tmp_path / "scores.json").read_text(encoding="utf-8"))
    assert [row["model"] for row in payload["models"]] == ["elo"]
    assert payload["games"] == 1
    assert f"artifact: {tmp_path / 'scores.json'}" in capsys.readouterr().out


def test_cli_evaluate_models_reports_an_unknown_model_as_a_failure(monkeypatch, tmp_path):
    report = tmp_path / "report.json"
    monkeypatch.setattr(cli, "REPORT_PATH", report)
    monkeypatch.setattr(
        cli, "get_settings", lambda: Settings(_env_file=None, archive_root=tmp_path)
    )
    assert cli.main(["evaluate-models", "--model", "nope"]) == 1
    assert "unknown model" in json.loads(report.read_text(encoding="utf-8"))["error"]
