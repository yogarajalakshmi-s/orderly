"""Setting up a demo scenario: the same for the naive agent and for Orderly, so the two
are compared under identical conditions."""

from __future__ import annotations

import uuid
from datetime import timedelta

from pydantic import BaseModel

from orderly import codes
from orderly.demo_env import ResetReport, configure_proxy, reset_demo_patient
from orderly.fault_proxy import FaultConfig, FaultMode
from orderly.fhir_client import FhirClient
from orderly.models import Identifier, OrderRequest, utc_now
from orderly.results import TimelineEntry

# "pass" is a baseline for the demo script and tests; the other five are the dashboard's.
SCENARIO_KEYS = ["pass", "drop_after_commit", "slow_commit", "fail_before_commit", "lookalike", "crash_recovery"]
MANUAL_ORDER_LEAD = timedelta(minutes=1)


def fault_for(scenario: str, slow_delay_s: float) -> FaultConfig:
    """The proxy fault for each scenario. Only the first write is faulted (times=1), so a
    retry gets through, as it would once a real network blip passes."""
    match scenario:
        case "drop_after_commit":
            return FaultConfig(mode=FaultMode.DROP_AFTER_COMMIT, times=1)
        case "lookalike":
            # The EMR drops custom identifiers, and the first answer is lost: the agent's
            # order exists but can only be found by its details, next to a manual one.
            return FaultConfig(mode=FaultMode.DROP_AFTER_COMMIT, times=1, strip_identifiers=True)
        case "slow_commit":
            return FaultConfig(mode=FaultMode.SLOW_COMMIT, delay_s=slow_delay_s, times=1)
        case "fail_before_commit":
            return FaultConfig(mode=FaultMode.FAIL_BEFORE_COMMIT, times=1)
        case "pass" | "crash_recovery":
            # crash recovery: no network fault; the agent's process dies instead.
            return FaultConfig(mode=FaultMode.PASS)
    raise ValueError(f"unknown scenario {scenario!r}; expected one of {SCENARIO_KEYS}")


class Prepared(BaseModel):
    scenario: str
    reset: ResetReport
    fault: FaultConfig
    manual_order_id: str | None = None

    def timeline_entry(self) -> TimelineEntry:
        evidence: dict[str, object] = {
            "removed_orders": self.reset.deleted_orders,
            "removed_notifications": self.reset.deleted_notifications,
            "kept": f"ServiceRequest/{self.reset.lookalike_id} (7-day-old order)",
            "fault": self.fault.mode.value + (" (first write only)" if self.fault.times else ""),
        }
        if self.fault.strip_identifiers:
            evidence["emr"] = "drops custom identifiers"
        if self.manual_order_id:
            evidence["manual_order"] = f"ServiceRequest/{self.manual_order_id} (placed 1 minute earlier)"
        return TimelineEntry(state="RESET", at=utc_now(), evidence=evidence)


def prepare_scenario(scenario: str, hapi: FhirClient, proxy_url: str, slow_delay_s: float) -> Prepared:
    """Clean Sarah's record, add the scenario's extra data, then set the proxy's fault."""
    fault = fault_for(scenario, slow_delay_s)
    report = reset_demo_patient(hapi)
    manual_id = None
    if scenario == "lookalike":
        # A person placed the identical order by hand a minute ago, straight in the EMR.
        manual = hapi.create_service_request(OrderRequest(
            patient_id=report.patient_id,
            authored_on=utc_now() - MANUAL_ORDER_LEAD,
            identifiers=[Identifier(system=codes.LEGACY_ORDER_SYSTEM, value=f"MANUAL-{uuid.uuid4().hex[:8]}")],
        ))
        manual_id = manual.id
    configure_proxy(proxy_url, fault)
    return Prepared(scenario=scenario, reset=report, fault=fault, manual_order_id=manual_id)
