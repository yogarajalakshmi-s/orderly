"""Synthetic seed data: the demo patients and the look-alike order. All data is invented."""

from __future__ import annotations

from datetime import timedelta

from pydantic import BaseModel

from orderly import codes
from orderly.fhir_client import FhirClient
from orderly.models import Identifier, OrderRequest, PatientRecord, ServiceRequestRecord, utc_now

DEMO_PATIENT_MRN = "SYN-0001"  # Sarah Miller

# (mrn, given, family, gender, birthDate). Synthetic people only.
PATIENTS = [
    ("SYN-0001", "Sarah", "Miller", "female", "1984-03-12"),
    ("SYN-0002", "James", "Okafor", "male", "1971-11-02"),
    ("SYN-0003", "Priya", "Raman", "female", "1992-06-25"),
    ("SYN-0004", "Tomas", "Lindqvist", "male", "1958-01-30"),
    ("SYN-0005", "Mei", "Tanaka", "female", "2001-09-14"),
]

LOOKALIKE_ORDER_ID = "LEGACY-SYN-0001-MRI-1"


class SeedResult(BaseModel):
    patients: list[PatientRecord]
    lookalike: ServiceRequestRecord | None = None


def seed_lookalike(client: FhirClient, sarah_id: str) -> ServiceRequestRecord:
    """Same patient, same MRI, same knee, placed 7 days ago by 'someone else'.

    Upserted on its legacy identifier: re-seeding keeps one order and resets its date to
    7 days before now, so the fixture never drifts older. It carries no urn:orderly:
    identifier, because Orderly did not create it.
    """
    order = OrderRequest(
        patient_id=sarah_id,
        authored_on=utc_now() - timedelta(days=7),
        identifiers=[Identifier(system=codes.LEGACY_ORDER_SYSTEM, value=LOOKALIKE_ORDER_ID)],
    )
    return client.upsert_service_request(order, match=(codes.LEGACY_ORDER_SYSTEM, LOOKALIKE_ORDER_ID))


def seed(client: FhirClient, *, lookalike: bool = False) -> SeedResult:
    """Create the synthetic patients (and optionally the look-alike order). Idempotent."""
    patients = [client.ensure_patient(*row) for row in PATIENTS]
    sarah = next(p for p in patients if p.mrn == DEMO_PATIENT_MRN)
    return SeedResult(patients=patients, lookalike=seed_lookalike(client, sarah.id) if lookalike else None)
