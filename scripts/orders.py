"""Create and search MRI ServiceRequests by hand, through orderly.fhir_client.

    uv run python -m scripts.orders create --mrn SYN-0001 [--action-id abc123]
    uv run python -m scripts.orders search --mrn SYN-0001
    uv run python -m scripts.orders search --action-id abc123
"""

from __future__ import annotations

import argparse
import sys
import uuid

from orderly import codes
from orderly.fhir_client import DEFAULT_BASE_URL, FhirClient
from orderly.models import Identifier, OrderRequest, ServiceRequestRecord


def patient_id_for(client: FhirClient, mrn: str) -> str:
    matches = client.find_patients(mrn=mrn)
    if len(matches) != 1:
        sys.exit(f"expected 1 patient with MRN {mrn}, found {len(matches)} (did you run scripts.seed?)")
    return matches[0].id


def show(sr: ServiceRequestRecord) -> None:
    code = sr.codes[0].code if sr.codes else "-"
    site = sr.body_sites[0].display if sr.body_sites else "-"
    ids = ", ".join(f"{i.system}|{i.value}" for i in sr.identifiers) or "-"
    print(f"ServiceRequest/{sr.id:<6} {sr.status:<7} Patient/{sr.patient_id}  CPT {code}  {site}  "
          f"authoredOn={sr.authored_on}  ids=[{ids}]")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    sub = parser.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("create", help="create an MRI left-knee order")
    c.add_argument("--mrn", required=True)
    c.add_argument("--action-id", help="correlation id (default: random uuid)")
    s = sub.add_parser("search", help="search orders")
    s.add_argument("--mrn")
    s.add_argument("--action-id")
    args = parser.parse_args()

    with FhirClient(args.base_url) as client:
        if args.cmd == "create":
            action_id = args.action_id or str(uuid.uuid4())
            order = OrderRequest(
                patient_id=patient_id_for(client, args.mrn),
                identifiers=[Identifier(system=codes.ACTION_ID_SYSTEM, value=action_id)],
            )
            show(client.create_service_request(order))
        else:
            if not (args.mrn or args.action_id):
                sys.exit("search needs --mrn and/or --action-id")
            results = client.search_service_requests(
                patient_id=patient_id_for(client, args.mrn) if args.mrn else None,
                identifier=(codes.ACTION_ID_SYSTEM, args.action_id) if args.action_id else None,
            )
            for sr in results:
                show(sr)
            print(f"{len(results)} ServiceRequest(s)")


if __name__ == "__main__":
    main()
