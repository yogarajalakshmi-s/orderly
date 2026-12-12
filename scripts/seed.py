"""Seed the local HAPI FHIR server with synthetic patients.

All data here is invented. Safe to run repeatedly: patients are matched on their
synthetic MRN, and the look-alike order on its legacy identifier.

    uv run python -m scripts.seed                 # patients only
    uv run python -m scripts.seed --lookalike     # + a 7-day-old MRI order for Sarah Miller
"""

from __future__ import annotations

import argparse
import sys
import time
from datetime import timedelta

from pydantic import BaseModel

from orderly import codes
from orderly.fhir_client import DEFAULT_BASE_URL, FhirClient
from orderly.models import Identifier, OrderRequest, PatientRecord, ServiceRequestRecord, utc_now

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


def wait_for_server(client: FhirClient, timeout_s: float) -> None:
    deadline = time.monotonic() + timeout_s
    while not client.ping():
        if time.monotonic() > deadline:
            sys.exit(f"FHIR server at {client.base_url} not ready after {timeout_s:.0f}s")
        print("waiting for HAPI FHIR to start...")
        time.sleep(3)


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
    sarah = next(p for p in patients if p.mrn == "SYN-0001")
    return SeedResult(patients=patients, lookalike=seed_lookalike(client, sarah.id) if lookalike else None)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--lookalike", action="store_true", help="also create the look-alike MRI order")
    parser.add_argument("--wait", type=float, default=180, help="seconds to wait for the server")
    args = parser.parse_args()

    with FhirClient(args.base_url) as client:
        wait_for_server(client, args.wait)
        result = seed(client, lookalike=args.lookalike)
        for p in result.patients:
            print(f"Patient/{p.id:<6} {p.mrn}  {p.name}")
        if result.lookalike:
            sr = result.lookalike
            print(f"look-alike order: ServiceRequest/{sr.id} authoredOn={sr.authored_on}")


if __name__ == "__main__":
    main()
