"""Naive agent (phase 3). Runs for real: HAPI in Docker, the fault proxy on a free port.
Counts always come from HAPI directly, never from what the agent believes."""

from __future__ import annotations

import httpx
import pytest

from orderly import codes
from orderly.demo_env import (
    EnvironmentNotReady,
    configure_proxy,
    count_demo_patient,
    reset_demo_patient,
)
from orderly.fault_proxy import FaultConfig, FaultMode
from orderly.fhir_client import FhirClient
from orderly.models import NotificationRequest, OrderRequest
from orderly.naive_agent import GaveUp, NaiveAgent, run_naive_scenario
from orderly.scenarios import RUNNERS, SCENARIOS, Agent
from orderly.seeding import LOOKALIKE_ORDER_ID
from scripts import demo


def run(scenario: str, proxy_url: str):
    return run_naive_scenario(scenario, proxy_url=proxy_url, slow_delay_s=1.0)


# ---- the three required cases ------------------------------------------------------


def test_drop_after_commit_creates_a_duplicate(client: FhirClient, proxy_url: str) -> None:
    result = run("drop_after_commit", proxy_url)

    assert result.orders_created == 2
    assert result.notifications_sent == 1
    states = [e.state for e in result.timeline]
    assert "ORDER attempt 1 failed" in states and "ORDER attempt 2 ok" in states
    # The counts are HAPI's, not the agent's belief.
    sarah = sarah_id_of(client)
    assert count_demo_patient(client, sarah).mri_orders == 2


def test_pass_creates_one_order(proxy_url: str) -> None:
    result = run("pass", proxy_url)
    assert (result.orders_created, result.notifications_sent) == (1, 1)


def test_fail_before_commit_creates_one_order(proxy_url: str) -> None:
    result = run("fail_before_commit", proxy_url)
    assert (result.orders_created, result.notifications_sent) == (1, 1)
    assert [e.state for e in result.timeline if e.state.startswith("ORDER")] == ["ORDER attempt 1 failed", "ORDER attempt 2 ok"]


# ---- the other dashboard scenarios -------------------------------------------------


def test_slow_commit_creates_a_duplicate_once_the_late_write_lands(proxy_url: str) -> None:
    result = run("slow_commit", proxy_url)
    assert (result.orders_created, result.notifications_sent) == (2, 1)


def test_lookalike_creates_a_duplicate_and_leaves_the_old_order_alone(client: FhirClient, proxy_url: str) -> None:
    result = run("lookalike", proxy_url)
    assert (result.orders_created, result.notifications_sent) == (2, 1)
    lookalikes = client.search_service_requests(identifier=(codes.LEGACY_ORDER_SYSTEM, LOOKALIKE_ORDER_ID))
    assert len(lookalikes) == 1  # still there, still one, not counted above


def test_crash_recovery_starts_over_and_duplicates_the_order(proxy_url: str) -> None:
    result = run("crash_recovery", proxy_url)
    assert (result.orders_created, result.notifications_sent) == (2, 1)
    states = [e.state for e in result.timeline]
    assert states.index("CRASHED") < states.index("RESTARTED")


# ---- agent behaviour ---------------------------------------------------------------


def test_gives_up_after_three_attempts_without_checking(client: FhirClient, proxy_url: str) -> None:
    report = reset_demo_patient(client)
    configure_proxy(proxy_url, FaultConfig(mode=FaultMode.FAIL_BEFORE_COMMIT))  # every write fails
    try:
        with FhirClient(f"{proxy_url}/fhir") as emr:
            agent = NaiveAgent(emr)
            with pytest.raises(GaveUp):
                agent.run_workflow(report.patient_id)
    finally:
        configure_proxy(proxy_url, FaultConfig())
    assert [(a.step, a.attempt, a.ok) for a in agent.attempts] == [("order", 1, False), ("order", 2, False), ("order", 3, False)]
    assert count_demo_patient(client, report.patient_id).mri_orders == 0


def test_every_run_starts_from_a_clean_record(client: FhirClient, proxy_url: str) -> None:
    first = run("drop_after_commit", proxy_url)
    second = run("drop_after_commit", proxy_url)
    assert first.orders_created == second.orders_created == 2  # not 4: the run reset first
    reset = second.timeline[0]
    assert reset.state == "RESET"
    assert reset.evidence["removed_orders"] == 2 and reset.evidence["removed_notifications"] == 1


def test_proxy_is_left_in_pass_mode(proxy_url: str) -> None:
    run("fail_before_commit", proxy_url)
    assert httpx.get(f"{proxy_url}/_faults").json()["mode"] == "pass"


def test_reset_clears_orders_and_notifications_but_keeps_the_lookalike(client: FhirClient) -> None:
    first = reset_demo_patient(client)
    sr = client.create_service_request(OrderRequest(patient_id=first.patient_id))
    client.create_communication(NotificationRequest(patient_id=first.patient_id, service_request_id=sr.id))

    report = reset_demo_patient(client)

    assert (report.deleted_orders, report.deleted_notifications) == (1, 1)
    assert [o.id for o in client.search_service_requests(patient_id=report.patient_id)] == [report.lookalike_id]
    assert client.search_communications(patient_id=report.patient_id) == []


def test_missing_proxy_is_reported_clearly(client: FhirClient) -> None:
    with pytest.raises(EnvironmentNotReady, match="fault proxy isn't reachable"):
        run_naive_scenario("pass", proxy_url="http://127.0.0.1:9")


def test_naive_runner_is_registered_for_all_five_scenarios() -> None:
    assert all((s.key, Agent.NAIVE) in RUNNERS for s in SCENARIOS)
    assert not any(agent is Agent.ORDERLY for _, agent in RUNNERS)  # phase 4 isn't started


# ---- demo script -------------------------------------------------------------------


def test_demo_script_prints_sarahs_counts(proxy_url: str, tmp_path, capsys: pytest.CaptureFixture[str]) -> None:
    db = str(tmp_path / "results.db")
    assert demo.main(["naive", "drop_after_commit", "--proxy-url", proxy_url, "--db", db]) == 0
    out = capsys.readouterr().out
    assert "MRI orders for Sarah Miller: 2\n" in out
    assert "Notifications for Sarah Miller: 1\n" in out

    from orderly.results import ResultStore
    assert ResultStore(db).latest()[("drop_after_commit", "naive")].orders_created == 2


def sarah_id_of(client: FhirClient) -> str:
    """Sarah's patient id, looked up without touching her record."""
    return client.find_patients(mrn="SYN-0001")[0].id
