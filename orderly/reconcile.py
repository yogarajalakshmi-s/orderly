"""Verification: after an unclear outcome, find out what the EMR actually holds.

Each check round:
1. Search by correlation identifier (urn:orderly:action-id|<id>). Exactly one hit: present.
2. Otherwise match on details ("fingerprint"): same patient + code + bodySite, with
   authoredOn inside the action's time window. Never meta.lastUpdated: that changes
   whenever anyone touches an old order, so it says nothing about when it was placed.
   Orders that carry a *different* Orderly action id belong to other actions and are
   ignored. One candidate whose authoredOn equals ours exactly: present. More than one,
   or one with a different authoredOn (it could be an older legitimate order): ambiguous.

Rounds repeat with backoff, so a late commit (slow_commit) is seen before Orderly decides
"absent". Ambiguity stops the checks at once: waiting longer cannot make it go away.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
from enum import StrEnum

from pydantic import BaseModel, Field

from orderly import codes
from orderly.fhir_client import FhirClient
from orderly.models import OrderRequest, ServiceRequestRecord



class CheckPolicy(BaseModel):
    """How many times to check, and how long to wait before each check.

    Wait before check n = first_delay_s * factor**(n-1). The default (4 checks, 0.5s, x2)
    waits 0.5, 1, 2, 4 seconds: 7.5s in all, longer than slow_commit's 3s delay. Fewer or
    shorter checks risk deciding "absent" before a late commit lands, and then retrying
    into a duplicate.
    Env: ORDERLY_CHECKS, ORDERLY_CHECK_FIRST_DELAY_S, ORDERLY_CHECK_BACKOFF.
    """

    checks: int = Field(default=4, ge=1, le=10)
    first_delay_s: float = Field(default=0.5, ge=0.0, le=10.0)
    factor: float = Field(default=2.0, ge=1.0, le=4.0)

    def delays(self) -> tuple[float, ...]:
        return tuple(round(self.first_delay_s * self.factor**i, 3) for i in range(self.checks))

    def describe(self) -> str:
        waits = ", ".join(f"{d:g}s" for d in self.delays())
        return f"{self.checks} check{'s' if self.checks != 1 else ''}, waiting {waits} ({sum(self.delays()):g}s in all)"

    @classmethod
    def from_env(cls) -> CheckPolicy:
        env = os.environ
        return cls(
            checks=int(env.get("ORDERLY_CHECKS", 4)),
            first_delay_s=float(env.get("ORDERLY_CHECK_FIRST_DELAY_S", 0.5)),
            factor=float(env.get("ORDERLY_CHECK_BACKOFF", 2.0)),
        )


DEFAULT_BACKOFF: tuple[float, ...] = CheckPolicy.from_env().delays()  # seconds before each check
FINGERPRINT_LOOKBACK = timedelta(minutes=5)  # the window starts this long before the action was planned
CLOCK_SKEW = timedelta(minutes=1)  # the window ends this long after "now"


class Verdict(StrEnum):
    PRESENT = "present"
    ABSENT = "absent"
    AMBIGUOUS = "ambiguous"


class Candidate(BaseModel):
    """One order that could be ours, as shown to a person in review."""

    reference: str
    authored_on: datetime | None
    identifiers: list[str]
    code: str | None
    body_site: str | None
    body_site_code: str | None = None
    exact_authored_on: bool


class Verification(BaseModel):
    verdict: Verdict
    matched_by: str | None = None  # "identifier" or "fingerprint"
    external_id: str | None = None
    candidates: list[Candidate] = []
    checks: int = 0
    window_from: datetime | None = None
    window_to: datetime | None = None
    reason: str

    def evidence(self) -> dict[str, object]:
        return self.model_dump(mode="json", exclude_none=True)


def _candidate(sr: ServiceRequestRecord, ours: OrderRequest) -> Candidate:
    return Candidate(
        reference=f"ServiceRequest/{sr.id}",
        authored_on=sr.authored_on,
        identifiers=[f"{i.system}|{i.value}" for i in sr.identifiers],
        code=sr.codes[0].code if sr.codes else None,
        body_site=sr.body_sites[0].display if sr.body_sites else None,
        body_site_code=sr.body_sites[0].code if sr.body_sites else None,
        exact_authored_on=sr.authored_on == ours.authored_on,
    )


def check_order_once(emr: FhirClient, action_id: str, order: OrderRequest, planned_at: datetime, now: datetime) -> Verification:
    hits = emr.search_service_requests(identifier=(codes.ACTION_ID_SYSTEM, action_id))
    if len(hits) == 1:
        return Verification(verdict=Verdict.PRESENT, matched_by="identifier", external_id=hits[0].id,
                            candidates=[_candidate(hits[0], order)], reason="found by correlation identifier")
    if len(hits) > 1:
        return Verification(verdict=Verdict.AMBIGUOUS, matched_by="identifier",
                            candidates=[_candidate(h, order) for h in hits],
                            reason=f"{len(hits)} orders carry this action's identifier")

    window_from, window_to = planned_at - FINGERPRINT_LOOKBACK, now + CLOCK_SKEW
    found = emr.search_service_requests(
        patient_id=order.patient_id, code=order.code, authored_from=window_from, authored_to=window_to,
    )
    candidates = [
        sr for sr in found
        if any((b.system, b.code) == (order.body_site.system, order.body_site.code) for b in sr.body_sites)
        and sr.identifier(codes.ACTION_ID_SYSTEM) in (None, action_id)
        and sr.authored_on is not None and window_from <= sr.authored_on <= window_to
    ]
    base = {"window_from": window_from, "window_to": window_to, "candidates": [_candidate(c, order) for c in candidates]}
    if not candidates:
        return Verification(verdict=Verdict.ABSENT, reason="no matching order yet", **base)
    if len(candidates) == 1 and candidates[0].authored_on == order.authored_on:
        return Verification(verdict=Verdict.PRESENT, matched_by="fingerprint", external_id=candidates[0].id,
                            reason="one order matches every detail, including authoredOn", **base)
    if len(candidates) == 1:
        return Verification(verdict=Verdict.AMBIGUOUS, matched_by="fingerprint",
                            reason="one similar order, but placed at a different time: it could be an older legitimate order",
                            **base)
    return Verification(verdict=Verdict.AMBIGUOUS, matched_by="fingerprint",
                        reason=f"{len(candidates)} similar orders and no identifier to tell them apart", **base)


def check_notification_once(emr: FhirClient, action_id: str, patient_id: str, service_request_id: str) -> Verification:
    hits = emr.search_communications(identifier=(codes.ACTION_ID_SYSTEM, action_id))
    if len(hits) == 1:
        return Verification(verdict=Verdict.PRESENT, matched_by="identifier", external_id=hits[0].id,
                            reason="found by correlation identifier")
    if len(hits) > 1:
        return Verification(verdict=Verdict.AMBIGUOUS, matched_by="identifier",
                            reason=f"{len(hits)} notifications carry this action's identifier")
    about = f"ServiceRequest/{service_request_id}"
    matches = [
        c for c in emr.search_communications(patient_id=patient_id)
        if about in c.about and all(i.system != codes.ACTION_ID_SYSTEM or i.value == action_id for i in c.identifiers)
    ]
    if not matches:
        return Verification(verdict=Verdict.ABSENT, reason="no notification about this order yet")
    if len(matches) == 1:
        return Verification(verdict=Verdict.PRESENT, matched_by="fingerprint", external_id=matches[0].id,
                            reason=f"one notification about {about}")
    return Verification(verdict=Verdict.AMBIGUOUS, matched_by="fingerprint",
                        reason=f"{len(matches)} notifications about {about}")


def check_summary(v: Verification) -> str:
    """Plain words for one check's result, e.g. for 'Check 1 of 4: not found'."""
    if v.verdict is Verdict.ABSENT:
        return "not found"
    if v.verdict is Verdict.PRESENT:
        return "found by correlation identifier" if v.matched_by == "identifier" else "found by matching details"
    if len(v.candidates) > 1:
        return f"{len(v.candidates)} possible matches, so a person decides"
    return "a similar order placed at a different time, so a person decides"


def verify(
    check: Callable[[], Verification],
    *,
    backoff: Sequence[float] = DEFAULT_BACKOFF,
    sleep: Callable[[float], None] = time.sleep,
    on_check: Callable[[int, int, float, Verification], None] | None = None,
) -> Verification:
    """Run `check` once per backoff step until it finds something. "Absent" only after all.
    `on_check(n, total, waited_s, result)` is called after every check."""
    result: Verification | None = None
    for n, delay in enumerate(backoff, 1):
        sleep(delay)
        result = check().model_copy(update={"checks": n})
        if on_check:
            on_check(n, len(backoff), delay, result)
        if result.verdict is not Verdict.ABSENT:
            return result
    assert result is not None, "backoff must have at least one step"
    return result.model_copy(update={"reason": f"nothing found after {len(backoff)} checks over {sum(backoff):.1f}s"})
