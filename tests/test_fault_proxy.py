"""Fault proxy tests. The proxy runs for real (uvicorn on a free port, in a thread) in
front of the Docker HAPI instance. Every check of "what did HAPI actually save" goes to
HAPI directly (the `client` fixture), never through the proxy.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterator

import httpx
import pytest

from orderly import codes
from orderly.fault_proxy import FaultConfig, FaultMode
from orderly.fhir_client import FhirClient, FhirError
from orderly.models import Identifier, OrderRequest


@pytest.fixture
def set_fault(proxy_url: str) -> Iterator[object]:
    def _set(mode: FaultMode, **kw: object) -> dict:
        resp = httpx.post(f"{proxy_url}/_faults", json={"mode": mode, **kw})
        resp.raise_for_status()
        return resp.json()

    yield _set
    _set(FaultMode.PASS)


@pytest.fixture
def via_proxy(proxy_url: str) -> Iterator[FhirClient]:
    c = FhirClient(f"{proxy_url}/fhir", timeout=5.0)
    yield c
    c.close()


@pytest.fixture
def patient_id(client: FhirClient) -> str:
    return client.ensure_patient(f"TEST-{uuid.uuid4().hex[:10]}", "Proxy", "Test", "unknown", "1990-01-01").id


def _order(patient_id: str) -> tuple[OrderRequest, str]:
    action_id = str(uuid.uuid4())
    order = OrderRequest(patient_id=patient_id, identifiers=[Identifier(system=codes.ACTION_ID_SYSTEM, value=action_id)])
    return order, action_id


def _in_hapi(client: FhirClient, action_id: str) -> list[str]:
    """Ids of ServiceRequests carrying this action id, read from HAPI directly."""
    return [sr.id for sr in client.search_service_requests(identifier=(codes.ACTION_ID_SYSTEM, action_id))]


# ---- the four modes ------------------------------------------------------------


def test_pass_forwards_normally(client: FhirClient, via_proxy: FhirClient, set_fault, patient_id: str) -> None:
    set_fault(FaultMode.PASS)
    order, action_id = _order(patient_id)

    created = via_proxy.create_service_request(order)

    assert _in_hapi(client, action_id) == [created.id]
    assert [sr.id for sr in via_proxy.search_service_requests(identifier=(codes.ACTION_ID_SYSTEM, action_id))] == [created.id]


def test_pass_rewrites_location_to_the_proxy(proxy_url: str, set_fault, patient_id: str) -> None:
    set_fault(FaultMode.PASS)
    order, _ = _order(patient_id)
    resp = httpx.post(f"{proxy_url}/fhir/ServiceRequest", json=order.to_fhir(), headers={"Content-Type": "application/fhir+json"})
    assert resp.status_code == 201
    assert resp.headers["location"].startswith(f"{proxy_url}/fhir/ServiceRequest/")


def test_drop_after_commit_saves_the_order_but_the_caller_gets_an_error(
    client: FhirClient, via_proxy: FhirClient, set_fault, patient_id: str
) -> None:
    set_fault(FaultMode.DROP_AFTER_COMMIT)
    order, action_id = _order(patient_id)
    assert _in_hapi(client, action_id) == []

    # The caller gets no response at all: a transport error, not an HTTP status.
    with pytest.raises(httpx.TransportError):
        via_proxy.create_service_request(order)

    # Yet HAPI committed the order: it is there right away, exactly once, as sent.
    hits = client.search_service_requests(identifier=(codes.ACTION_ID_SYSTEM, action_id))
    assert len(hits) == 1
    saved = hits[0]
    assert saved.patient_id == patient_id
    assert saved.status == "active"
    assert saved.codes[0].code == codes.CPT_MRI_LOWER_EXTREMITY_JOINT_NO_CONTRAST


def test_slow_commit_errors_at_once_and_the_order_appears_late(
    client: FhirClient, via_proxy: FhirClient, set_fault, patient_id: str
) -> None:
    delay_s = 2.0
    set_fault(FaultMode.SLOW_COMMIT, delay_s=delay_s)
    order, action_id = _order(patient_id)

    started = time.monotonic()
    with pytest.raises(httpx.TransportError):
        via_proxy.create_service_request(order)
    assert time.monotonic() - started < 1.0, "the error should come immediately, not after the delay"

    # Checking too early finds nothing...
    assert _in_hapi(client, action_id) == []

    # ...but the order lands after the delay.
    deadline = started + delay_s + 5
    while not _in_hapi(client, action_id):
        assert time.monotonic() < deadline, "order never appeared in HAPI"
        time.sleep(0.25)
    assert time.monotonic() - started >= delay_s
    assert len(_in_hapi(client, action_id)) == 1


def test_fail_before_commit_returns_an_error_and_saves_nothing(
    client: FhirClient, via_proxy: FhirClient, set_fault, patient_id: str
) -> None:
    set_fault(FaultMode.FAIL_BEFORE_COMMIT)
    order, action_id = _order(patient_id)

    with pytest.raises(FhirError) as exc:
        via_proxy.create_service_request(order)
    assert exc.value.status_code == 503

    time.sleep(0.5)  # nothing is on its way either
    assert _in_hapi(client, action_id) == []
    assert client.search_service_requests(patient_id=patient_id) == []


# ---- behaviour shared by the modes ---------------------------------------------


@pytest.mark.parametrize("mode", [FaultMode.DROP_AFTER_COMMIT, FaultMode.SLOW_COMMIT, FaultMode.FAIL_BEFORE_COMMIT])
def test_reads_pass_through_while_a_fault_is_set(
    client: FhirClient, via_proxy: FhirClient, set_fault, patient_id: str, mode: FaultMode
) -> None:
    order, action_id = _order(patient_id)
    created = client.create_service_request(order)  # straight into HAPI
    set_fault(mode)

    assert [sr.id for sr in via_proxy.search_service_requests(identifier=(codes.ACTION_ID_SYSTEM, action_id))] == [created.id]
    assert via_proxy.get_service_request(created.id).id == created.id


def test_times_limits_the_fault_then_reverts_to_pass(
    client: FhirClient, via_proxy: FhirClient, set_fault, proxy_url: str, patient_id: str
) -> None:
    set_fault(FaultMode.FAIL_BEFORE_COMMIT, times=1)

    first, first_id = _order(patient_id)
    with pytest.raises(FhirError):
        via_proxy.create_service_request(first)
    assert httpx.get(f"{proxy_url}/_faults").json()["mode"] == "pass"

    second, second_id = _order(patient_id)
    created = via_proxy.create_service_request(second)
    assert _in_hapi(client, first_id) == []
    assert _in_hapi(client, second_id) == [created.id]


def test_invalid_mode_is_rejected(proxy_url: str) -> None:
    assert httpx.post(f"{proxy_url}/_faults", json={"mode": "explode"}).status_code == 422


def test_config_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ORDERLY_FAULT_MODE", "slow_commit")
    monkeypatch.setenv("ORDERLY_FAULT_DELAY_S", "3.5")
    monkeypatch.setenv("ORDERLY_FAULT_TIMES", "2")
    assert FaultConfig.from_env() == FaultConfig(mode=FaultMode.SLOW_COMMIT, delay_s=3.5, times=2)


def test_strip_identifiers_drops_them_on_write_and_outlives_times(
    client: FhirClient, via_proxy: FhirClient, set_fault, proxy_url: str, patient_id: str
) -> None:
    set_fault(FaultMode.FAIL_BEFORE_COMMIT, times=1, strip_identifiers=True)
    first, _ = _order(patient_id)
    with pytest.raises(FhirError):
        via_proxy.create_service_request(first)  # uses up `times`

    state = httpx.get(f"{proxy_url}/_faults").json()
    assert (state["mode"], state["strip_identifiers"]) == ("pass", True)

    second, action_id = _order(patient_id)
    created = via_proxy.create_service_request(second)
    assert created.identifiers == []  # the EMR never saw the identifier
    assert _in_hapi(client, action_id) == []
    assert client.get_service_request(created.id).identifiers == []



def test_pending_forwards_counts_delayed_writes_until_they_land(
    client: FhirClient, via_proxy: FhirClient, set_fault, proxy_url: str, patient_id: str
) -> None:
    from orderly.demo_env import wait_for_proxy_idle

    set_fault(FaultMode.SLOW_COMMIT, delay_s=1.0, times=1)
    order, action_id = _order(patient_id)
    with pytest.raises(httpx.TransportError):
        via_proxy.create_service_request(order)
    assert httpx.get(f"{proxy_url}/_faults").json()["pending_forwards"] == 1

    wait_for_proxy_idle(proxy_url)

    assert httpx.get(f"{proxy_url}/_faults").json()["pending_forwards"] == 0
    assert len(_in_hapi(client, action_id)) == 1  # landed by the time "idle" returned
