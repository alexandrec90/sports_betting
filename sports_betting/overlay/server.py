"""Loopback-only HTTP service the browser extension asks for verdicts.

`POST /evaluate` takes a Mise-o-jeu+ odds response the page already loaded and returns a
verdict per event. The body is parsed in memory and dropped: no odds, teams or event IDs are
logged or written. The one file it touches is the coverage report, which holds only counts
per league (`sports_betting/overlay/coverage.py`).
No CORS header is sent, so an ordinary web page cannot read the answer; the extension's
service worker can, because its host permission covers this origin.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

from sports_betting.dashboard.page import PAGE
from sports_betting.overlay.coverage import CoverageTracker
from sports_betting.overlay.evaluate import evaluate
from sports_betting.overlay.lines import FairLine
from sports_betting.overlay.offers import parse_catalog, parse_offers

HOST = "127.0.0.1"
#: Mirrored by `SERVICE` in `extensions/mise-overlay/background.js` and the manifest's
#: host permission; `tests/test_overlay.py` fails if they drift apart.
DEFAULT_PORT = 8765
DEFAULT_MIN_EDGE = 0.03
MAX_BODY_BYTES = 8 * 1024 * 1024
LINES_TTL_SECONDS = 60.0
#: The dashboard's routes; served only when the server was given a `status` source.
DASHBOARD_PATHS = frozenset({"/", "/api/status"})
LOOPBACK_NAMES = frozenset({"127.0.0.1", "localhost"})
#: The dashboard's "Score models" button posts here.
MODEL_RUN_PATH = "/api/models/run"
#: Sent by the dashboard page; a header no simple cross-origin request can carry.
DASHBOARD_HEADER = "X-Dashboard"
#: The page is self-contained: inline style and script, same-origin fetch, nothing else.
PAGE_POLICY = (
    "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
)


class CachedLines:
    """Re-read the archive at most once a minute; a page load fires several requests.

    Calling it waits for a stale copy to reload, which `/evaluate` needs. The dashboard
    reads `latest()` instead, which never waits: a dashboard request hands over what the
    last load wrote (`.claude/rules/dashboards.md`) and leaves the reload to a thread.
    """

    def __init__(self, load: Callable[[], list[FairLine]], ttl_seconds: float = LINES_TTL_SECONDS):
        self._load = load
        self._ttl = ttl_seconds
        self._lock = threading.Lock()
        self._reloading = threading.Lock()
        self._lines: list[FairLine] = []
        self._loaded_at: float | None = None

    def _stale(self) -> bool:
        loaded_at = self._loaded_at
        return loaded_at is None or time.monotonic() - loaded_at >= self._ttl

    def __call__(self) -> list[FairLine]:
        with self._lock:
            if self._stale():
                self._lines = self._load()
                self._loaded_at = time.monotonic()
            return self._lines

    def latest(self) -> list[FairLine]:
        """The lines last loaded, without waiting. A stale copy starts one reload in a
        background thread, unless one is already running."""
        if self._stale() and self._reloading.acquire(blocking=False):
            threading.Thread(target=self._reload_in_background, daemon=True).start()
        return self._lines

    def _reload_in_background(self) -> None:
        try:
            self()
        finally:
            self._reloading.release()


def _jsonable(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    if isinstance(value, dict):
        return {key: _jsonable(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_jsonable(item) for item in value]
    return value


def loopback_host(header: str | None) -> bool:
    """Whether a request's `Host` names this machine's loopback, whatever the port.

    The port is not checked: devkit's dashboard gateway holds the public port and forwards
    to this server on another, so the header carries the gateway's port, not ours.
    """
    if not header:
        return False
    name = header.strip().lower()
    if name.startswith("["):
        return name.split("]", 1)[0] == "[::1"
    return name.rsplit(":", 1)[0] in LOOPBACK_NAMES


def _summary(lines: list[FairLine]) -> dict[str, Any]:
    return {
        "lines": len(lines),
        "lines_as_of": max((line.observed_at for line in lines), default=None),
    }


class OverlayServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self,
        address: tuple[str, int],
        *,
        lines: Callable[[], list[FairLine]],
        min_edge: float = DEFAULT_MIN_EDGE,
        coverage: CoverageTracker | None = None,
        status: Callable[[], dict[str, Any]] | None = None,
        run_models: Callable[[], bool] | None = None,
    ):
        if address[0] != HOST:
            raise ValueError(f"the overlay service binds {HOST} only, not {address[0]!r}")
        super().__init__(address, OverlayHandler)
        self.lines = lines
        self.min_edge = min_edge
        self.coverage = coverage
        #: The dashboard's payload (`sports_betting.dashboard.build_status`); None serves
        #: no dashboard, so `/` and `/api/status` answer 404.
        self.status = status
        #: Starts a background model evaluation (`ModelRunner.start`), False when one is
        #: already running. None leaves `/api/models/run` answering 404.
        self.run_models = run_models


class OverlayHandler(BaseHTTPRequestHandler):
    server: OverlayServer

    def log_message(self, format: str, *args: Any) -> None:
        """Silence per-request logging: request lines would echo page data to the terminal."""

    def _send(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(_jsonable(payload)).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_page(self) -> None:
        body = PAGE.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", PAGE_POLICY)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        if path == "/health":
            lines = self.server.lines()
            self._send(200, {"ok": True, "min_edge": self.server.min_edge, **_summary(lines)})
            return
        if path not in DASHBOARD_PATHS or self.server.status is None:
            self._send(404, {"ok": False, "error": "not found"})
            return
        if not loopback_host(self.headers.get("Host")):
            # A DNS-rebinding page reaches 127.0.0.1 under its own name; refuse it.
            self._send(421, {"ok": False, "error": "the dashboard answers loopback names only"})
            return
        if path == "/api/status":
            self._send(200, self.server.status())
        else:
            self._send_page()

    def _start_model_run(self) -> None:
        """`POST /api/models/run`: start the evaluation in the background and return at once.

        Loopback `Host` only (DNS rebinding), and only with the page's custom header: a
        cross-origin page cannot send one without a CORS preflight, which this server never
        answers, so no other site can make this machine spend minutes on a run.
        """
        if self.server.run_models is None:
            self._send(404, {"ok": False, "error": "not found"})
            return
        if not loopback_host(self.headers.get("Host")):
            self._send(421, {"ok": False, "error": "the dashboard answers loopback names only"})
            return
        if self.headers.get(DASHBOARD_HEADER) != "1":
            self._send(403, {"ok": False, "error": f"missing {DASHBOARD_HEADER} header"})
            return
        if self.server.run_models():
            self._send(202, {"ok": True, "started": True})
        else:
            self._send(409, {"ok": False, "started": False, "error": "a run is already going"})

    def do_POST(self) -> None:
        if self.path == MODEL_RUN_PATH:
            self._start_model_run()
            return
        if self.path != "/evaluate":
            self._send(404, {"ok": False, "error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY_BYTES:
            self._send(413, {"ok": False, "error": "body too large or unsized"})
            return
        try:
            payload = json.loads(self.rfile.read(length) or b"null")
        except ValueError:
            self._send(400, {"ok": False, "error": "body is not JSON"})
            return
        lines = self.server.lines()
        verdicts = evaluate(parse_offers(payload), lines, min_edge=self.server.min_edge)
        catalog = parse_catalog(payload)
        priced = {verdict.event_id for verdict in verdicts if verdict.status == "matched"}
        if self.server.coverage is not None:
            self.server.coverage.record(catalog, priced)
        self._send(
            200,
            {
                "ok": True,
                "min_edge": self.server.min_edge,
                **_summary(lines),
                # IDs, not counts: the panel unions them across a page's overlapping requests.
                "page": {
                    "event_ids": sorted(entry.event_id for entry in catalog),
                    "priced_ids": sorted(priced),
                },
                "events": [asdict(verdict) for verdict in verdicts],
            },
        )
