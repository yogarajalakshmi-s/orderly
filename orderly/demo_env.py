"""The demo's environment: Sarah Miller's record in HAPI and the fault proxy's mode.

Resetting and counting talk to HAPI directly, never through the proxy, so they are never
faulted and always see what the EMR really holds.
"""

from __future__ import annotations

import os
import time

import httpx
from pydantic import BaseModel

from orderly import codes
from orderly.fault_proxy import FaultConfig
from orderly.fhir_client import FhirClient
from orderly.models import Coding
from orderly.seeding import DEMO_PATIENT_MRN, seed

DEFAULT_PROXY_URL = os.environ.get("ORDERLY_PROXY_URL", "http://localhost:8081")
MRI_CODE = Coding(system=codes.CPT_SYSTEM, code=codes.CPT_MRI_LOWER_EXTREMITY_JOINT_NO_CONTRAST)


class EnvironmentNotReady(Exception):
    """HAPI or the fault proxy isn't running. The message says how to start it."""


class ResetReport(BaseModel):
    patient_id: str
    lookalike_id: str
    deleted_orders: int
    deleted_notifications: int


class Counts(BaseModel):
    mri_orders: int  # not counting the seeded look-alike
    notifications: int


def require_hapi(hapi: FhirClient) -> None:
    if not hapi.ping():
        raise EnvironmentNotReady(f"HAPI FHIR isn't reachable at {hapi.base_url}. Start it with `docker compose up -d`.")


def reset_demo_patient(hapi: FhirClient) -> ResetReport:
    """Give Sarah Miller a clean record: delete her notifications and every MRI order
    except the look-alike, which is (re)seeded so it exists and is dated 7 days ago."""
    require_hapi(hapi)
    seeded = seed(hapi, lookalike=True)
    assert seeded.lookalike is not None
    sarah = next(p for p in seeded.patients if p.mrn == DEMO_PATIENT_MRN)

    # Notifications first: they reference the orders, and HAPI refuses to delete a
    # resource that something still points at.
    comms = hapi.search_communications(patient_id=sarah.id)
    for c in comms:
        hapi.delete_communication(c.id)
    orders = [o for o in hapi.search_service_requests(patient_id=sarah.id) if o.id != seeded.lookalike.id]
    for o in orders:
        hapi.delete_service_request(o.id)

    return ResetReport(
        patient_id=sarah.id,
        lookalike_id=seeded.lookalike.id,
        deleted_orders=len(orders),
        deleted_notifications=len(comms),
    )


def count_demo_patient(hapi: FhirClient, patient_id: str) -> Counts:
    """What HAPI actually holds for the patient: MRI orders (minus the look-alike) and
    notifications."""
    orders = hapi.search_service_requests(patient_id=patient_id, code=MRI_CODE)
    mri = [o for o in orders if o.identifier(codes.LEGACY_ORDER_SYSTEM) is None]
    return Counts(mri_orders=len(mri), notifications=len(hapi.search_communications(patient_id=patient_id)))


def wait_for_proxy_idle(proxy_url: str, timeout_s: float = 60.0) -> None:
    """Block until the proxy has no delayed (slow_commit) write still on its way to HAPI,
    so a count taken afterwards sees everything that will ever land."""
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            pending = httpx.get(f"{proxy_url}/_faults", timeout=5.0).json()["pending_forwards"]
        except httpx.HTTPError as exc:
            raise EnvironmentNotReady(f"The fault proxy isn't reachable at {proxy_url}.") from exc
        if pending == 0:
            return
        if time.monotonic() > deadline:
            raise TimeoutError(f"{pending} delayed write(s) still pending in the fault proxy after {timeout_s:.0f}s")
        time.sleep(0.1)


def configure_proxy(proxy_url: str, config: FaultConfig) -> None:
    try:
        httpx.post(f"{proxy_url}/_faults", json=config.model_dump(mode="json"), timeout=5.0).raise_for_status()
    except httpx.HTTPError as exc:
        raise EnvironmentNotReady(
            f"The fault proxy isn't reachable at {proxy_url}. "
            "Start it with `uv run uvicorn orderly.fault_proxy:app --port 8081`."
        ) from exc
