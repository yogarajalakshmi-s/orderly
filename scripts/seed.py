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

from orderly.fhir_client import DEFAULT_BASE_URL, FhirClient
from orderly.seeding import LOOKALIKE_ORDER_ID, PATIENTS, SeedResult, seed  # noqa: F401  (re-exported)


def wait_for_server(client: FhirClient, timeout_s: float) -> None:
    deadline = time.monotonic() + timeout_s
    while not client.ping():
        if time.monotonic() > deadline:
            sys.exit(f"FHIR server at {client.base_url} not ready after {timeout_s:.0f}s")
        print("waiting for HAPI FHIR to start...")
        time.sleep(3)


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
