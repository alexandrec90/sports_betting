"""The dashboard's "Score models" button: the background runner and its route."""

from __future__ import annotations

import http.client
import json
import threading
import time
from pathlib import Path

import pytest

from sports_betting.dashboard import StatusSources, build_status
from sports_betting.dashboard.page import PAGE
from sports_betting.dashboard.runner import MAX_ERROR_CHARS, ModelRunner
from sports_betting.models.evaluate import run_evaluation
from sports_betting.overlay.server import DASHBOARD_HEADER, MODEL_RUN_PATH, OverlayServer


class Gate:
    """A stand-in evaluation that blocks until released, so a run can be held open."""

    def __init__(self, error: Exception | None = None):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.error = error
        self.calls = 0

    def __call__(self) -> None:
        self.calls += 1
        self.entered.set()
        assert self.release.wait(5), "the test never released the run"
        if self.error is not None:
            raise self.error


# --- the runner ----------------------------------------------------------------------


def test_runner_starts_once_reports_running_then_success(tmp_path):
    gate = Gate()
    runner = ModelRunner(gate, state_file=tmp_path / "logs" / "run.json")
    assert runner.state()["running"] is False

    assert runner.start() is True
    assert gate.entered.wait(5)
    assert runner.state()["running"] is True
    assert runner.start() is False  # one run at a time

    gate.release.set()
    runner.join(5)
    state = runner.state()
    assert (state["running"], state["ok"], state["error"]) == (False, True, None)
    assert state["started_at"] and state["finished_at"]
    assert gate.calls == 1
    assert json.loads((tmp_path / "logs" / "run.json").read_text(encoding="utf-8")) == state


def test_runner_records_and_persists_a_failure(tmp_path, monkeypatch):
    raised: list[BaseException | None] = []
    monkeypatch.setattr(threading, "excepthook", lambda args: raised.append(args.exc_value))
    gate = Gate(error=RuntimeError("x" * 2000))
    gate.release.set()
    runner = ModelRunner(gate, state_file=tmp_path / "run.json")
    runner.start()
    runner.join(5)
    state = runner.state()
    assert state["ok"] is False and state["error"].startswith("RuntimeError: x")
    assert len(state["error"]) == MAX_ERROR_CHARS
    assert json.loads((tmp_path / "run.json").read_text(encoding="utf-8"))["ok"] is False
    assert runner.start() is True  # a failed run frees the slot
    runner.join(5)
    # The failure is recorded, not swallowed: it still reaches the thread's excepthook.
    assert raised == [gate.error, gate.error]


def test_runner_survives_an_unwritable_state_file(tmp_path):
    blocker = tmp_path / "a-file"
    blocker.write_text("", encoding="utf-8")
    gate = Gate()
    gate.release.set()
    runner = ModelRunner(gate, state_file=blocker / "run.json")
    runner.start()
    runner.join(5)
    assert runner.state()["ok"] is True


def test_runner_without_a_state_file_keeps_the_state_in_memory():
    gate = Gate()
    gate.release.set()
    runner = ModelRunner(gate)
    runner.join()  # nothing started yet: a no-op
    runner.start()
    runner.join(5)
    assert runner.state()["ok"] is True


def test_run_evaluation_writes_the_artifact_even_for_an_empty_archive(tmp_path):
    scores = tmp_path / "scores.json"
    payload = run_evaluation(tmp_path / "archive", scores, names=["elo"], competition="soccer")
    assert payload["games"] == 0
    assert json.loads(scores.read_text(encoding="utf-8"))["models"][0]["model"] == "elo"


# --- the status payload and the page -------------------------------------------------


def sources(tmp_path: Path) -> StatusSources:
    return StatusSources(
        health_file=tmp_path / "health.json",
        quota_file=tmp_path / "quotas.json",
        coverage_file=tmp_path / "coverage.json",
        archive_root=tmp_path / "archive",
        odds_monthly_budget=450,
        api_sports_daily_budget=90,
        model_scores_file=tmp_path / "scores.json",
    )


def test_build_status_carries_the_run_state_or_none(tmp_path):
    assert build_status(sources(tmp_path), [])["models"]["run"] is None
    state = {"running": True, "started_at": "t", "finished_at": None, "ok": None, "error": None}
    assert build_status(sources(tmp_path), [], model_run=state)["models"]["run"] == state


def test_page_posts_the_run_with_the_dashboard_header():
    assert f'fetch("{MODEL_RUN_PATH}"' in PAGE
    assert f'"{DASHBOARD_HEADER}": "1"' in PAGE
    assert 'id="models-button"' in PAGE


# --- the route -----------------------------------------------------------------------


@pytest.fixture
def serve():
    started: list[OverlayServer] = []

    def start(runner: ModelRunner | None, status=None) -> int:
        server = OverlayServer(
            ("127.0.0.1", 0),
            lines=list,
            status=status or (lambda: {"ok": True}),
            run_models=runner.start if runner else None,
        )
        threading.Thread(target=server.serve_forever, daemon=True).start()
        started.append(server)
        return server.server_port

    yield start
    for server in started:
        server.shutdown()
        server.server_close()


def request(port: int, method: str, path: str, headers: dict | None = None) -> tuple[int, dict]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request(method, path, headers=headers or {})
        response = connection.getresponse()
        return response.status, json.loads(response.read() or b"{}")
    finally:
        connection.close()


def test_route_starts_a_run_and_refuses_a_second_while_it_goes(serve):
    gate = Gate()
    runner = ModelRunner(gate)
    port = serve(runner)
    status, body = request(port, "POST", MODEL_RUN_PATH, {DASHBOARD_HEADER: "1"})
    assert (status, body["started"]) == (202, True)
    assert gate.entered.wait(5)
    status, body = request(port, "POST", MODEL_RUN_PATH, {DASHBOARD_HEADER: "1"})
    assert (status, body["started"]) == (409, False)
    gate.release.set()
    runner.join(5)


def test_route_refuses_a_foreign_host_and_a_request_without_the_header(serve):
    gate = Gate()
    runner = ModelRunner(gate)
    port = serve(runner)
    assert (
        request(port, "POST", MODEL_RUN_PATH, {"Host": "rebound.example", DASHBOARD_HEADER: "1"})[0]
        == 421
    )
    assert request(port, "POST", MODEL_RUN_PATH)[0] == 403
    assert gate.calls == 0


def test_route_is_absent_when_the_server_cannot_run_models(serve):
    port = serve(None)
    assert request(port, "POST", MODEL_RUN_PATH, {DASHBOARD_HEADER: "1"})[0] == 404


def test_status_answers_promptly_while_a_run_is_held_open(serve, tmp_path):
    """The dashboard rule: a request hands over state, it never waits on the worker."""
    gate = Gate()
    runner = ModelRunner(gate)
    port = serve(
        runner, status=lambda: build_status(sources(tmp_path), [], model_run=runner.state())
    )
    request(port, "POST", MODEL_RUN_PATH, {DASHBOARD_HEADER: "1"})
    assert gate.entered.wait(5)
    begun = time.monotonic()
    status, body = request(port, "GET", "/api/status")
    elapsed = time.monotonic() - begun
    gate.release.set()
    runner.join(5)
    assert status == 200 and body["models"]["run"]["running"] is True
    assert elapsed < 1.0
