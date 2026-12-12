"""Live progress of a scenario run, read by the dashboard while the run is still going."""

from __future__ import annotations

import threading
from collections.abc import Callable

from orderly.results import TimelineEntry


class RunProgress:
    """Timeline entries known so far. A runner adds fixed entries (reset, crash) with
    `add`, and can `attach` functions that read live state (e.g. the ledger) on demand."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: list[TimelineEntry] = []
        self._live: Callable[[], list[TimelineEntry]] | None = None
        self._waiting: Callable[[], str | None] | None = None

    def add(self, entry: TimelineEntry) -> None:
        with self._lock:
            self._entries.append(entry)

    def attach(self, live: Callable[[], list[TimelineEntry]], waiting: Callable[[], str | None] | None = None) -> None:
        with self._lock:
            self._live, self._waiting = live, waiting

    def timeline(self) -> list[TimelineEntry]:
        """Everything so far, oldest first. Fixed entries win ties, so a reset comes first."""
        with self._lock:
            fixed, live = list(self._entries), self._live
        merged = [(e.at, 0, i, e) for i, e in enumerate(fixed)]
        if live:
            merged += [(e.at, 1, i, e) for i, e in enumerate(live())]
        return [e for *_, e in sorted(merged, key=lambda t: t[:3])]

    def waiting(self) -> str | None:
        """e.g. 'Waiting 2s before check 3 of 4…', or None."""
        with self._lock:
            waiting, started = self._waiting, bool(self._entries) or self._live is not None
        if not started:
            return "Resetting Sarah Miller's record and setting up the scenario…"
        return waiting() if waiting else None
