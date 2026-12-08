"""Run the model evaluation off the request path, for the dashboard's button.

A request only starts the run and returns; the work happens on a daemon thread, and the
page polls `/api/status`, whose `models.run` block is this runner's `state()`. One run at a
time: a second press while one is going is refused rather than queued, because two runs
would race to write the same scores file.

The outcome of every run, a failure included, is also written to `logs/model-run.json`
(`state_file`), so a run that failed while nobody watched the page still says why.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

#: Longest error text kept in the state; the artifact gets the same trimmed text.
MAX_ERROR_CHARS = 500


def _now() -> str:
    return datetime.now(UTC).isoformat()


class ModelRunner:
    def __init__(self, run: Callable[[], Any], *, state_file: Path | None = None):
        self._run = run
        self._state_file = state_file
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._state: dict[str, Any] = {
            "running": False,
            "started_at": None,
            "finished_at": None,
            "ok": None,
            "error": None,
        }

    def state(self) -> dict[str, Any]:
        """A copy of where the latest run stands; cheap, safe to call from any request."""
        with self._lock:
            return dict(self._state)

    def start(self) -> bool:
        """Start a run in the background; False when one is already running."""
        with self._lock:
            if self._state["running"]:
                return False
            self._state.update(
                running=True, started_at=_now(), finished_at=None, ok=None, error=None
            )
            self._thread = threading.Thread(target=self._work, name="model-evaluation", daemon=True)
            self._thread.start()
            return True

    def join(self, timeout: float | None = None) -> None:
        """Wait for the current run, if any. For tests and orderly shutdown."""
        thread = self._thread
        if thread is not None:
            thread.join(timeout)

    def _work(self) -> None:
        try:
            self._run()
        except Exception as exc:
            # Record the failure for the page first, then re-raise so the thread's
            # excepthook (and any runtime-error recorder installed on it) sees the traceback.
            self._finish(f"{type(exc).__name__}: {exc}"[:MAX_ERROR_CHARS])
            raise
        self._finish(None)

    def _finish(self, error: str | None) -> None:
        with self._lock:
            self._state.update(running=False, finished_at=_now(), ok=error is None, error=error)
            snapshot = dict(self._state)
        self._persist(snapshot)

    def _persist(self, snapshot: dict[str, Any]) -> None:
        if self._state_file is None:
            return
        try:
            self._state_file.parent.mkdir(parents=True, exist_ok=True)
            temporary = self._state_file.with_suffix(self._state_file.suffix + ".tmp")
            temporary.write_text(json.dumps(snapshot, indent=2, sort_keys=True), encoding="utf-8")
            temporary.replace(self._state_file)
        except OSError:
            # The in-memory state still reaches the page; losing the file must not kill the thread.
            return
