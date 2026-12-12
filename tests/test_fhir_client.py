"""Phase 1 tests. They run against the Docker HAPI instance (docker compose up -d).

Each test uses a fresh, uniquely named synthetic patient so tests don't see each other's
orders and can be re-run without resetting the server.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest

from orderly import codes
from orderly.fhir_client import FhirClient, FhirError
from orderly.models import Identifier, OrderRequest, utc_now


@pytest.fixture
def patient_id(client: FhirClient) -> str:
    mrn = f"TEST-{uuid.uuid4().hex[:10]}"
    return client.ensure_patient(mrn, "Test", "Patient", "unknown", "1990-01-01").id


def test_ensure_patient_is_idempotent(client: FhirClient) -> None:
    mrn = f"TEST-{uuid.uuid4().hex[:10]}"
    first = client.ensure_patient(mrn, "Ada", "Example", "female", "1980-05-05")
    second = client.ensure_patient(mrn, "Ada", "Example", "female", "1980-05-05")
    assert first.id == second.id
    assert [p.id for p in client.find_patients(mrn=mrn)] == [first.id]


def test_create_service_request_shape(client: FhirClient, patient_id: str) -> None:
    action_id = str(uuid.uuid4())
    sr = client.create_service_request(
        OrderRequest(patient_id=patient_id, identifiers=[Identifier(system=codes.ACTION_ID_SYSTEM, value=action_id)])
    )
    assert sr.status == "active"
    assert sr.raw["intent"] == "order"
    assert sr.patient_id == patient_id
    assert (sr.codes[0].system, sr.codes[0].code) == (codes.CPT_SYSTEM, "73721")
    assert (sr.body_sites[0].system, sr.body_sites[0].code) == (codes.SNOMED_SYSTEM, codes.SNOMED_LEFT_KNEE)
    assert sr.identifier(codes.ACTION_ID_SYSTEM) == action_id
    assert client.get_service_request(sr.id).id == sr.id


def test_search_by_correlation_identifier(client: FhirClient, patient_id: str) -> None:
    action_id = str(uuid.uuid4())
    created = client.create_service_request(
        OrderRequest(patient_id=patient_id, identifiers=[Identifier(system=codes.ACTION_ID_SYSTEM, value=action_id)])
    )
    client.create_service_request(OrderRequest(patient_id=patient_id))  # same patient, no correlation id

    hits = client.search_service_requests(identifier=(codes.ACTION_ID_SYSTEM, action_id))
    assert [h.id for h in hits] == [created.id]
    assert client.search_service_requests(identifier=(codes.ACTION_ID_SYSTEM, str(uuid.uuid4()))) == []


def test_search_is_not_served_from_cache(client: FhirClient, patient_id: str) -> None:
    """Reconciliation depends on searches reflecting writes immediately."""
    assert client.search_service_requests(patient_id=patient_id) == []
    client.create_service_request(OrderRequest(patient_id=patient_id))
    assert len(client.search_service_requests(patient_id=patient_id)) == 1


def test_fingerprint_search_by_patient_code_and_time_window(client: FhirClient, patient_id: str) -> None:
    now = utc_now()
    old = client.create_service_request(OrderRequest(patient_id=patient_id, authored_on=now - timedelta(days=7)))
    new = client.create_service_request(OrderRequest(patient_id=patient_id, authored_on=now))
    mri = OrderRequest(patient_id=patient_id).code

    all_mri = client.search_service_requests(patient_id=patient_id, code=mri)
    assert {s.id for s in all_mri} == {old.id, new.id}

    recent = client.search_service_requests(
        patient_id=patient_id, code=mri, authored_from=now - timedelta(minutes=5), authored_to=now + timedelta(minutes=5)
    )
    assert [s.id for s in recent] == [new.id]


def test_server_error_raises_fhir_error(client: FhirClient) -> None:
    with pytest.raises(FhirError) as exc:
        client.get_service_request("does-not-exist-" + uuid.uuid4().hex[:6])
    assert exc.value.status_code == 404
