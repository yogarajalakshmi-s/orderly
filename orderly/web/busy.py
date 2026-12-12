"""One thing at a time touches the demo EMR.

Every run resets Sarah Miller's record and sets the fault proxy's mode, so two runs at once
would wreck each other: one would wipe the order the other is checking, or send its writes
through the other's fault. The same goes for a reset, and for a review decision (which writes
through the proxy). On a shared deployment, other visitors get "a run is in progress" instead.

The lock lives in the dashboard process, so the dashboard must run as a single process
(uvicorn's default; don't add --workers).
"""

from __future__ import annotations

import threading


class EmrLock:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._what: str | None = None

    def try_acquire(self, what: str) -> bool:
        """Take the lock without waiting. `what` says what is running, for other visitors."""
        if not self._lock.acquire(blocking=False):
            return False
        self._what = what
        return True

    def describe(self, what: str) -> None:
        """Update what is running (Run all moves from step to step while holding the lock)."""
        self._what = what

    def release(self) -> None:
        self._what = None
        self._lock.release()

    @property
    def holder(self) -> str | None:
        """What is running now, or None if nothing is."""
        return self._what if self._lock.locked() else None

    def busy_message(self) -> str:
        what = self.holder or "another run"
        return f"A run is in progress: {what}. Only one runs at a time; try again when it finishes."
