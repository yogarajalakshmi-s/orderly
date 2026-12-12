"""Seed script tests. They run against the Docker HAPI instance and use the real seed
data (Sarah Miller etc.), which is safe because seeding is idempotent."""

from __future__ import annotations

from datetime import timedelta

from orderly import codes
from orderly.fhir_client import FhirClient
from orderly.models import OrderRequest, utc_now
from orderly.seeding import LOOKALIKE_ORDER_ID, PATIENTS, seed


def test_seeding_twice_creates_no_duplicates(client: FhirClient) -> None:
    first = seed(client, lookalike=True)
    sarah_id = next(p.id for p in first.patients if p.mrn == "SYN-0001")
    sarah_orders_before = {sr.id for sr in client.search_service_requests(patient_id=sarah_id)}

    second = seed(client, lookalike=True)

    assert [p.id for p in second.patients] == [p.id for p in first.patients]
    for mrn, *_ in PATIENTS:
        assert len(client.find_patients(mrn=mrn)) == 1, f"duplicate patient for {mrn}"
    lookalikes = client.search_service_requests(identifier=(codes.LEGACY_ORDER_SYSTEM, LOOKALIKE_ORDER_ID))
    assert [sr.id for sr in lookalikes] == [first.lookalike.id]
    assert second.lookalike is not None and second.lookalike.id == first.lookalike.id
    assert {sr.id for sr in client.search_service_requests(patient_id=sarah_id)} == sarah_orders_before


def test_lookalike_is_seven_days_old_and_has_no_orderly_identifier(client: FhirClient) -> None:
    result = seed(client, lookalike=True)
    sr = client.get_service_request(result.lookalike.id)  # read back what the EMR stored
    sarah_id = next(p.id for p in result.patients if p.mrn == "SYN-0001")

    # Dated 7 days ago (the tolerance covers the time between seeding and this check).
    assert sr.authored_on is not None
    assert abs(sr.authored_on - (utc_now() - timedelta(days=7))) < timedelta(minutes=2)

    # Not created by Orderly: no identifier in the urn:orderly: namespace at all.
    assert sr.identifiers, "look-alike should carry its own (legacy) identifier"
    assert not [i for i in sr.identifiers if i.system.startswith("urn:orderly:")]
    assert sr.identifier(codes.ACTION_ID_SYSTEM) is None

    # And it really is a look-alike: same patient, same MRI, same knee as a new order.
    expected = OrderRequest(patient_id=sarah_id)
    assert sr.patient_id == sarah_id
    assert (sr.codes[0].system, sr.codes[0].code) == (expected.code.system, expected.code.code)
    assert (sr.body_sites[0].system, sr.body_sites[0].code) == (expected.body_site.system, expected.body_site.code)
