"""Sorting failed EMR calls into "definitely failed" and "outcome unknown"."""

from __future__ import annotations

from enum import StrEnum

import httpx

from orderly.fhir_client import FhirError

# The server read the request and rejected it: nothing was saved, and sending the same
# request again would be rejected again. Record it; never retry.
DEFINITE_FAILURE_STATUSES = frozenset({400, 422})


class CallOutcome(StrEnum):
    DEFINITELY_FAILED = "definitely_failed"
    UNKNOWN = "unknown"


def classify_error(exc: Exception) -> CallOutcome:
    """400/422 -> definitely failed. Everything else -> unknown, and must be checked in
    the EMR before any retry: timeouts, dropped connections, 500/502/503/504, and any other
    status, because guessing "nothing was saved" is the dangerous direction."""
    if isinstance(exc, FhirError) and exc.status_code in DEFINITE_FAILURE_STATUSES:
        return CallOutcome.DEFINITELY_FAILED
    if isinstance(exc, (FhirError, httpx.HTTPError)):
        return CallOutcome.UNKNOWN
    raise TypeError(f"not an EMR call error: {exc!r}") from exc


def describe_error(exc: Exception) -> dict[str, object]:
    detail: dict[str, object] = {"error": type(exc).__name__, "message": str(exc).split("\n", 1)[0][:200]}
    if isinstance(exc, FhirError):
        detail["status"] = exc.status_code
    return detail
