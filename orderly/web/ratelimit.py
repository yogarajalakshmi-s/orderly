"""Per-IP rate limit for the endpoints that act on the demo EMR (runs, Run all, reset,
review decisions). The demo is public; this keeps one visitor from hogging it.

A sliding window: at most `limit` requests from one address in any `window_s` seconds,
shared across those endpoints. In memory, like the run lock: one dashboard process.
Behind Caddy the address is the visitor's, from X-Forwarded-For (uvicorn's
--forwarded-allow-ips; Caddy overwrites any X-Forwarded-For a visitor sends).
"""

from __future__ import annotations

import math
import os
import threading
import time
from collections import deque
from collections.abc import Callable

from fastapi import HTTPException, Request

DEFAULT_PER_MINUTE = 10


class RateLimiter:
    def __init__(self, limit: int, window_s: float = 60.0, clock: Callable[[], float] = time.monotonic) -> None:
        self.limit, self.window_s, self._clock = limit, window_s, clock
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    @classmethod
    def from_env(cls) -> RateLimiter | None:
        """ORDERLY_RATE_LIMIT requests per minute per address (default 10; 0 turns it off)."""
        per_minute = int(os.environ.get("ORDERLY_RATE_LIMIT", DEFAULT_PER_MINUTE))
        return cls(per_minute) if per_minute > 0 else None

    def hit(self, key: str) -> float | None:
        """Count one request. None if allowed; otherwise seconds until the next is allowed."""
        now = self._clock()
        with self._lock:
            self._forget_before(now - self.window_s)
            hits = self._hits.setdefault(key, deque())
            if len(hits) >= self.limit:
                return hits[0] + self.window_s - now
            hits.append(now)
            return None

    def _forget_before(self, cutoff: float) -> None:
        for key in list(self._hits):
            hits = self._hits[key]
            while hits and hits[0] <= cutoff:
                hits.popleft()
            if not hits:
                del self._hits[key]

    def dependency(self, request: Request) -> None:
        """FastAPI dependency: 429 with Retry-After once an address is over the limit."""
        address = request.client.host if request.client else "unknown"
        wait = self.hit(address)
        if wait is not None:
            seconds = max(1, math.ceil(wait))
            raise HTTPException(
                429,
                f"Too many requests from your address: at most {self.limit} runs, resets or "
                f"review decisions a minute. Try again in {seconds}s.",
                headers={"Retry-After": str(seconds)},
            )
