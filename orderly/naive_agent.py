"""The naive agent: the comparison baseline for the demo.

It runs the workflow "create MRI order for Sarah Miller, then send a Communication
notifying her". On any error it retries the same call, up to 3 attempts, without ever
checking whether the earlier attempt actually took effect. That is the bug Orderly exists
to fix, so it is deliberate here: do not make this agent smarter.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable
from datetime import datetime
from typing import TypeVar

import httpx
from pydantic import BaseModel

from orderly.demo_env import (
    DEFAULT_PROXY_URL,
    EnvironmentNotReady,
    configure_proxy,
    count_demo_patient,
    reset_demo_patient,
)
from orderly.fault_proxy import FaultConfig, FaultMode
from orderly.fhir_client import DEFAULT_BASE_URL, FhirClient, FhirError
from orderly.models import NotificationRequest, OrderRequest, utc_now
from orderly.results import ScenarioResult, TimelineEntry

T = TypeVar("T")
MAX_ATTEMPTS = 3


class Attempt(BaseModel):
    step: str  # "order" or "notify"
    attempt: int
    at: datetime
    ok: bool
    detail: str  # FHIR reference on success, error on failure


class GaveUp(Exception):
    def __init__(self, step: str, attempts: int) -> None:
        super().__init__(f"{step} failed {attempts} times; giving up")
        self.step = step


class SimulatedCrash(Exception):
    """Raised by the crash-recovery scenario between placing the order and notifying."""


class NaiveAgent:
    def __init__(self, emr: FhirClient, *, max_attempts: int = MAX_ATTEMPTS) -> None:
        self.emr = emr
        self.max_attempts = max_attempts
        self.attempts: list[Attempt] = []

    def _retry(self, step: str, call: Callable[[], T], describe: Callable[[T], str]) -> T:
        for n in range(1, self.max_attempts + 1):
            try:
                result = call()
            except (httpx.HTTPError, FhirError) as exc:
                # Naive: no check of what the EMR now holds, just try again.
                self.attempts.append(Attempt(step=step, attempt=n, at=utc_now(), ok=False, detail=_short(exc)))
                continue
            self.attempts.append(Attempt(step=step, attempt=n, at=utc_now(), ok=True, detail=describe(result)))
            return result
        raise GaveUp(step, self.max_attempts)

    def run_workflow(self, patient_id: str, *, crash_after_order: bool = False) -> None:
        order = self._retry(
            "order",
            lambda: self.emr.create_service_request(OrderRequest(patient_id=patient_id)),
            lambda sr: f"ServiceRequest/{sr.id}",
        )
        if crash_after_order:
            raise SimulatedCrash("agent process died after placing the order")
        self._retry(
            "notify",
            lambda: self.emr.create_communication(NotificationRequest(patient_id=patient_id, service_request_id=order.id)),
            lambda c: f"Communication/{c.id}",
        )


def _short(exc: Exception) -> str:
    text = str(exc).split("\n", 1)[0]
    return f"{type(exc).__name__}: {text[:120]}"


# ---- scenarios -----------------------------------------------------------------

NAIVE_SCENARIOS = ["pass", "drop_after_commit", "slow_commit", "fail_before_commit", "lookalike", "crash_recovery"]


def fault_for(scenario: str, slow_delay_s: float) -> FaultConfig:
    """The proxy fault for each scenario. Only the first write is faulted (times=1), so a
    retry gets through, as it would once a real network blip passes."""
    match scenario:
        case "drop_after_commit" | "lookalike":
            # look-alike: the naive agent never searches, so the closest naive version is
            # the main scenario with Sarah's 7-day-old MRI order present.
            return FaultConfig(mode=FaultMode.DROP_AFTER_COMMIT, times=1)
        case "slow_commit":
            return FaultConfig(mode=FaultMode.SLOW_COMMIT, delay_s=slow_delay_s, times=1)
        case "fail_before_commit":
            return FaultConfig(mode=FaultMode.FAIL_BEFORE_COMMIT, times=1)
        case "pass" | "crash_recovery":
            # crash recovery: no network fault; the agent process itself dies (see below).
            return FaultConfig(mode=FaultMode.PASS)
    raise ValueError(f"unknown scenario {scenario!r}; expected one of {NAIVE_SCENARIOS}")


def run_naive_scenario(
    scenario: str,
    *,
    proxy_url: str = DEFAULT_PROXY_URL,
    hapi_url: str = DEFAULT_BASE_URL,
    slow_delay_s: float = 3.0,
) -> ScenarioResult:
    """Reset Sarah's record, set the scenario's fault, run the naive agent through the
    proxy, then count what HAPI really holds."""
    fault = fault_for(scenario, slow_delay_s)
    timeline: list[TimelineEntry] = []

    with FhirClient(hapi_url) as hapi:
        report = reset_demo_patient(hapi)
        configure_proxy(proxy_url, fault)
        timeline.append(TimelineEntry(state="RESET", at=utc_now(), evidence={
            "removed_orders": report.deleted_orders,
            "removed_notifications": report.deleted_notifications,
            "kept": f"ServiceRequest/{report.lookalike_id} (look-alike)",
            "fault": fault.mode.value + (" (first write only)" if fault.times else ""),
        }))

        agents: list[NaiveAgent] = []
        try:
            with FhirClient(f"{proxy_url}/fhir", timeout=10.0) as emr:
                agent = NaiveAgent(emr)
                agents.append(agent)
                try:
                    agent.run_workflow(report.patient_id, crash_after_order=scenario == "crash_recovery")
                except SimulatedCrash as crash:
                    timeline.extend(_attempt_entries(agent))
                    timeline.append(TimelineEntry(state="CRASHED", at=utc_now(), evidence={"reason": str(crash)}))
                    # A restarted naive agent has no memory of what it did: it starts over.
                    agent = NaiveAgent(emr)
                    agents.append(agent)
                    timeline.append(TimelineEntry(state="RESTARTED", at=utc_now(), evidence={"memory": "none, so the workflow starts over"}))
                    agent.run_workflow(report.patient_id)
        except GaveUp as gave_up:
            timeline.extend(_attempt_entries(agents[-1]))
            timeline.append(TimelineEntry(state="GAVE_UP", at=utc_now(), evidence={"step": gave_up.step}))
        else:
            timeline.extend(_attempt_entries(agents[-1]))
        finally:
            try:
                configure_proxy(proxy_url, FaultConfig())  # leave the proxy clean
            except EnvironmentNotReady:
                pass

        if fault.mode is FaultMode.SLOW_COMMIT:
            # The delayed write is still in flight: count only after it has landed.
            time.sleep(slow_delay_s + 1.0)

        counts = count_demo_patient(hapi, report.patient_id)
        timeline.append(TimelineEntry(state="COUNTED_IN_EMR", at=utc_now(), evidence={
            "mri_orders": counts.mri_orders, "notifications": counts.notifications,
        }))

    return ScenarioResult(
        scenario=scenario,
        agent="naive",
        orders_created=counts.mri_orders,
        notifications_sent=counts.notifications,
        workflow_id=str(uuid.uuid4()),
        timeline=timeline,
    )


def _attempt_entries(agent: NaiveAgent) -> list[TimelineEntry]:
    return [
        TimelineEntry(
            state=f"{a.step.upper()} attempt {a.attempt} {'ok' if a.ok else 'failed'}",
            at=a.at,
            evidence={"result" if a.ok else "error": a.detail},
        )
        for a in agent.attempts
    ]
