"""The operator dashboard as `overlay-serve` wires it, over real HTTP, with its worker held.

`.claude/rules/dashboards.md`: the dashboard hands over what a worker already loaded and
never waits on the load. The worker here is `CachedLines`' archive reload; the stand-in
below blocks it until the test releases it, so both kinds of test run while it is busy.
They need nothing but loopback, so they run in the default suite.
"""

from __future__ import annotations

import functools
import http.client
import importlib.util
import json
import sys
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sports_betting import cli
from sports_betting.config import Settings
from sports_betting.overlay.lines import FairLine
from sports_betting.overlay.server import CachedLines, OverlayServer

REPO_ROOT = Path(__file__).resolve().parents[1]
HOOKS = REPO_ROOT / "scripts" / "hooks"
# The vendored module imports `harness_config` beside it, so its directory goes on the path.
sys.path.insert(0, str(HOOKS))
_SPEC = importlib.util.spec_from_file_location("dashboard_tests", HOOKS / "dashboard_tests.py")
assert _SPEC is not None and _SPEC.loader is not None
dashboard_tests = importlib.util.module_from_spec(_SPEC)
sys.modules["dashboard_tests"] = dashboard_tests  # its @dataclass looks the module up here
_SPEC.loader.exec_module(dashboard_tests)

WAIT_SECONDS = 10.0


def a_line() -> FairLine:
    now = datetime.now(UTC)
    return FairLine(
        external_id="e2e-1",
        sport="basketball_nba",
        league=None,
        start=now + timedelta(hours=3),
        home="Home",
        away="Away",
        home_prob=0.55,
        away_prob=0.45,
        books=3,
        observed_at=now,
    )


class HeldArchive:
    """A `load_fair_lines` stand-in: the start-up read answers at once with no lines, and
    every reload after it blocks until `release()`, then answers one line."""

    def __init__(self) -> None:
        self.reloading = threading.Event()
        self.released = threading.Event()
        self._calls = 0

    def __call__(self, root: object, **_: object) -> list[FairLine]:
        self._calls += 1
        if self._calls == 1:
            return []
        self.reloading.set()
        if not self.released.wait(WAIT_SECONDS):
            raise TimeoutError("the test never released the held archive read")
        return [a_line()]

    def release(self) -> None:
        self.released.set()


@dataclass
class Served:
    port: int
    archive: HeldArchive

    def get(self, path: str) -> tuple[int, str, bytes]:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=WAIT_SECONDS)
        try:
            connection.request("GET", path)
            response = connection.getresponse()
            return response.status, response.getheader("Content-Type") or "", response.read()
        finally:
            connection.close()

    def status(self) -> dict:
        code, _, body = self.get("/api/status")
        assert code == 200
        return json.loads(body)

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"


@pytest.fixture
def served(monkeypatch, tmp_path):
    """`overlay-serve`'s own wiring, handed to a real server on a free loopback port. A
    zero TTL makes every dashboard read find the lines stale, so each one would reload."""
    wiring: dict = {}

    class CapturingServer:
        server_port = 0

        def __init__(self, address, **kwargs):
            wiring.update(kwargs)

        def serve_forever(self):
            raise KeyboardInterrupt

        def server_close(self):
            pass

    archive = HeldArchive()
    settings = Settings(_env_file=None, archive_root=tmp_path / "archive")
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "OverlayServer", CapturingServer)
    monkeypatch.setattr(cli, "CachedLines", functools.partial(CachedLines, ttl_seconds=0))
    monkeypatch.setattr(cli, "load_fair_lines", archive)
    monkeypatch.setattr(cli, "COVERAGE_PATH", tmp_path / "coverage.json")
    monkeypatch.chdir(tmp_path)
    assert cli.main(["overlay-serve"]) == 0

    server = OverlayServer(("127.0.0.1", 0), **wiring)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield Served(server.server_port, archive)
    finally:
        archive.release()
        server.shutdown()
        server.server_close()


@pytest.mark.dashboard_e2e
def test_the_dashboard_answers_before_its_lines_load_and_shows_them_after(served):
    code, kind, page = served.get("/")
    assert code == 200 and kind.startswith("text/html")
    assert b'fetch("/api/status"' in page

    before = served.status()  # a page opened while the archive read is still running
    assert served.archive.reloading.wait(WAIT_SECONDS)
    assert before["fair_lines"]["total"] == 0
    assert before["health"]["readable"] is False  # no scheduler has written health yet
    assert served.status()["fair_lines"]["total"] == 0

    served.archive.release()
    deadline = time.monotonic() + WAIT_SECONDS
    while served.status()["fair_lines"]["total"] != 1:
        assert time.monotonic() < deadline, "the reloaded lines never reached the dashboard"
        time.sleep(0.05)


@pytest.mark.dashboard_perf
def test_every_dashboard_request_answers_within_budget_while_the_load_is_held(served):
    served.status()  # starts the reload
    assert served.archive.reloading.wait(WAIT_SECONDS)

    budget = dashboard_tests.budget_seconds(REPO_ROOT)
    slow = [
        said
        for path in ("/", "/api/status")
        if (said := dashboard_tests.too_slow(served.url(path), budget))
    ]

    assert not slow, "\n".join(slow)
    assert not served.archive.released.is_set()  # it was timed while the load was held
