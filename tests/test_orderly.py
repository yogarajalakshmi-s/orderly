"""Orderly (phase 4): ledger, engine, reconciliation. Runs for real against HAPI in Docker
and the fault proxy on a free port, with a temporary ledger and fast check backoff.
Order and notification counts always come from HAPI directly."""

from __future__ import annotations

from datetime import timedelta
from functools import partial
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from orderly import codes
from orderly.demo_env import configure_proxy, count_demo_patient, reset_demo_patient
from orderly.engine import Engine
from orderly.errors import CallOutcome, classify_error
from orderly.fault_proxy import FaultConfig, FaultMode
from orderly.fhir_client import FhirClient, FhirError
from orderly.ledger import DONE_OK, ActionState, ActionType, Ledger, WorkflowStatus
from orderly.models import Identifier, OrderRequest, utc_now
from orderly.naive_agent import run_naive_scenario
from orderly.orderly_runner import run_orderly_scenario
from orderly.reconcile import Verdict, check_order_once
from orderly.results import ResultStore
from orderly.scenarios import SCENARIOS, Agent
from orderly.web.app import create_app
from scripts import demo

FAST = (0.2, 0.4, 0.8, 1.6)  # same shape as the default backoff, ~3s instead of ~7.5s
SLOW_DELAY_S = 1.0  # slow_commit lands after 1s: found on the 3rd check (at 1.4s)
SAFE_SCENARIOS = ["pass", "drop_after_commit", "slow_commit", "fail_before_commit", "crash_recovery"]


@pytest.fixture
def ledger_path(tmp_path: Path) -> str:
    return str(tmp_path / "orderly.db")


def run(scenario: str, proxy_url: str, ledger_path: str):
    result = run_orderly_scenario(scenario, proxy_url=proxy_url, ledger_path=ledger_path,
                                  slow_delay_s=SLOW_DELAY_S, backoff=FAST)
    return result, Ledger(ledger_path)


def order_action(ledger: Ledger, workflow_id: str):
    action = ledger.action_for_step(workflow_id, 0)
    assert action is not None and action.action_type is ActionType.CREATE_ORDER
    return action


def states(ledger: Ledger, action_id: str) -> list[str]:
    return [e.state.value for e in ledger.events(action_id=action_id)]


# ---- the headline guarantees -------------------------------------------------------


@pytest.mark.parametrize("scenario", SAFE_SCENARIOS)
def test_exactly_one_order_and_one_notification(client: FhirClient, proxy_url: str, ledger_path: str, scenario: str) -> None:
    result, ledger = run(scenario, proxy_url, ledger_path)

    assert (result.orders_created, result.notifications_sent) == (1, 1)
    assert result.outcome is None
    assert ledger.workflow(result.workflow_id).status is WorkflowStatus.DONE
    # Re-count straight from HAPI, independent of the runner.
    sarah = client.find_patients(mrn="SYN-0001")[0].id
    counts = count_demo_patient(client, sarah)
    assert (counts.mri_orders, counts.notifications) == (1, 1)


@pytest.mark.parametrize("scenario", SAFE_SCENARIOS + ["lookalike"])
def test_notification_is_never_sent_before_the_order_is_verified(proxy_url: str, ledger_path: str, scenario: str) -> None:
    result, ledger = run(scenario, proxy_url, ledger_path)
    order = order_action(ledger, result.workflow_id)
    notify = ledger.action_for_step(result.workflow_id, 1)

    if order.state not in DONE_OK:
        assert notify is None, "no notification may even be planned for an unverified order"
        assert result.notifications_sent == 0
        return
    order_ok_seq = next(e.seq for e in ledger.events(action_id=order.id) if e.state in DONE_OK)
    first_notify_seq = ledger.events(action_id=notify.id)[0].seq
    assert order_ok_seq < first_notify_seq
    assert notify.payload["service_request_id"] == order.external_id


def test_lookalike_ends_in_needs_human_with_both_candidates(client: FhirClient, proxy_url: str, ledger_path: str) -> None:
    result, ledger = run("lookalike", proxy_url, ledger_path)
    order = order_action(ledger, result.workflow_id)
    sarah = client.find_patients(mrn="SYN-0001")[0].id
    in_emr = {f"ServiceRequest/{sr.id}": sr for sr in client.search_service_requests(patient_id=sarah)}
    seven_day_old = next(ref for ref, sr in in_emr.items() if sr.identifier(codes.LEGACY_ORDER_SYSTEM) == "LEGACY-SYN-0001-MRI-1")
    manual = next(ref for ref, sr in in_emr.items() if (sr.identifier(codes.LEGACY_ORDER_SYSTEM) or "").startswith("MANUAL-"))
    ours = next(ref for ref, sr in in_emr.items() if not sr.identifiers)  # the EMR dropped our identifier

    assert order.state is ActionState.NEEDS_HUMAN
    assert result.outcome == "needs_human"
    assert ledger.workflow(result.workflow_id).status is WorkflowStatus.BLOCKED
    candidates = {c["reference"] for c in order.evidence["candidates"]}
    assert candidates == {manual, ours}
    assert seven_day_old not in candidates
    assert order.evidence["matched_by"] == "fingerprint"

    # No new order: dispatched once, never retried; nothing notified.
    assert order.attempts == 1
    assert states(ledger, order.id).count("DISPATCHED") == 1
    assert len(in_emr) == 3  # the 7-day-old one, the manual one, and the one original dispatch
    assert result.orders_created == 1 and result.notifications_sent == 0
    assert client.search_communications(patient_id=sarah) == []


# ---- how each scenario gets to its result -------------------------------------------


def test_drop_after_commit_is_verified_by_identifier_not_retried(proxy_url: str, ledger_path: str) -> None:
    result, ledger = run("drop_after_commit", proxy_url, ledger_path)
    order = order_action(ledger, result.workflow_id)
    assert states(ledger, order.id) == ["PLANNED", "DISPATCHED", "OUTCOME_UNKNOWN", "VERIFIED_PRESENT"]
    assert order.attempts == 1
    assert order.evidence["matched_by"] == "identifier"


def test_slow_commit_keeps_checking_until_the_order_lands(proxy_url: str, ledger_path: str) -> None:
    result, ledger = run("slow_commit", proxy_url, ledger_path)
    order = order_action(ledger, result.workflow_id)
    assert states(ledger, order.id) == ["PLANNED", "DISPATCHED", "OUTCOME_UNKNOWN", "VERIFIED_PRESENT"]
    assert order.evidence["checks"] >= 2, "a single early check would have wrongly found nothing"
    assert order.attempts == 1


def test_fail_before_commit_checks_then_retries_safely(proxy_url: str, ledger_path: str) -> None:
    result, ledger = run("fail_before_commit", proxy_url, ledger_path)
    order = order_action(ledger, result.workflow_id)
    assert states(ledger, order.id) == [
        "PLANNED", "DISPATCHED", "OUTCOME_UNKNOWN", "VERIFIED_ABSENT", "DISPATCHED", "SUCCEEDED",
    ]
    absent = next(e for e in ledger.events(action_id=order.id) if e.state is ActionState.VERIFIED_ABSENT)
    assert absent.evidence["checks"] == len(FAST)  # every check ran before deciding "absent"
    assert order.attempts == 2


def test_crash_recovery_resumes_from_the_ledger_without_a_duplicate(proxy_url: str, ledger_path: str) -> None:
    result, ledger = run("crash_recovery", proxy_url, ledger_path)
    order = order_action(ledger, result.workflow_id)
    events = ledger.events(action_id=order.id)
    assert [e.state.value for e in events] == ["PLANNED", "DISPATCHED", "OUTCOME_UNKNOWN", "VERIFIED_PRESENT"]
    assert "found DISPATCHED on restart" in events[2].evidence["reason"]
    assert order.attempts == 1
    timeline = [e.state for e in result.timeline]
    assert timeline.index("ENGINE KILLED") < timeline.index("Order · OUTCOME_UNKNOWN")


# ---- engine rules ------------------------------------------------------------------


def test_400_is_a_definite_failure_and_is_not_retried(client: FhirClient, proxy_url: str, ledger_path: str) -> None:
    ledger = Ledger(ledger_path)
    with FhirClient(f"{proxy_url}/fhir") as emr:
        engine = Engine(ledger, emr, backoff=FAST)
        wf = engine.run(engine.start("no-such-patient-zz9").id)  # HAPI answers 400
    order = order_action(ledger, wf.id)
    assert wf.status is WorkflowStatus.FAILED
    assert states(ledger, order.id) == ["PLANNED", "DISPATCHED", "FAILED"]
    assert order.attempts == 1 and order.evidence["status"] == 400
    assert ledger.action_for_step(wf.id, 1) is None


@pytest.mark.parametrize("exc, expected", [
    (FhirError(400, {}), CallOutcome.DEFINITELY_FAILED),
    (FhirError(422, {}), CallOutcome.DEFINITELY_FAILED),
    (FhirError(500, {}), CallOutcome.UNKNOWN),
    (FhirError(502, {}), CallOutcome.UNKNOWN),
    (FhirError(503, {}), CallOutcome.UNKNOWN),
    (FhirError(504, {}), CallOutcome.UNKNOWN),
    (FhirError(409, {}), CallOutcome.UNKNOWN),  # anything not clearly "rejected" gets checked
    (httpx.ReadTimeout("timed out"), CallOutcome.UNKNOWN),
    (httpx.RemoteProtocolError("peer closed connection"), CallOutcome.UNKNOWN),
    (httpx.ConnectError("refused"), CallOutcome.UNKNOWN),
])
def test_error_classification(exc: Exception, expected: CallOutcome) -> None:
    assert classify_error(exc) is expected


class LedgerCheckingClient(FhirClient):
    """Asserts, at the moment of every external call, what the ledger already says."""

    def __init__(self, base_url: str, ledger: Ledger) -> None:
        super().__init__(base_url)
        self.ledger = ledger
        self.seen: list[tuple[str, str]] = []

    def _current(self) -> str:
        """State of the action being worked on (the most recently planned one)."""
        return self.ledger.actions(limit=1)[0].state.value

    def create_service_request(self, order):  # type: ignore[override]
        self.seen.append(("create_order", self._current()))
        return super().create_service_request(order)

    def create_communication(self, notification):  # type: ignore[override]
        self.seen.append(("notify", self._current()))
        return super().create_communication(notification)

    def search_service_requests(self, **kw):  # type: ignore[override]
        self.seen.append(("check_order", self._current()))
        return super().search_service_requests(**kw)


def test_state_is_written_to_the_ledger_before_every_external_call(proxy_url: str, ledger_path: str) -> None:
    ledger = Ledger(ledger_path)
    with FhirClient() as hapi:
        report = reset_demo_patient(hapi)
    configure_proxy(proxy_url, FaultConfig(mode=FaultMode.FAIL_BEFORE_COMMIT, times=1))
    try:
        emr = LedgerCheckingClient(f"{proxy_url}/fhir", ledger)
        engine = Engine(ledger, emr, backoff=FAST)
        engine.run(engine.start(report.patient_id).id)
    finally:
        configure_proxy(proxy_url, FaultConfig())
    assert ("create_order", "DISPATCHED") in emr.seen
    assert ("check_order", "OUTCOME_UNKNOWN") in emr.seen
    assert ("notify", "DISPATCHED") in emr.seen
    assert all(state == "DISPATCHED" for call, state in emr.seen if call in {"create_order", "notify"})
    assert all(state == "OUTCOME_UNKNOWN" for call, state in emr.seen if call == "check_order")


def test_resume_checks_an_action_that_never_reached_the_emr_then_sends_it(client: FhirClient, proxy_url: str, ledger_path: str) -> None:
    """Crash between writing DISPATCHED and the POST: resume must check, find nothing, retry once."""
    ledger = Ledger(ledger_path)
    report = reset_demo_patient(client)
    with FhirClient(f"{proxy_url}/fhir") as emr:
        engine = Engine(ledger, emr, backoff=FAST)
        wf = engine.start(report.patient_id)
        action_id = "11111111-2222-3333-4444-" + utc_now().strftime("%H%M%S") + "000000"
        payload = OrderRequest(patient_id=report.patient_id,
                               identifiers=[Identifier(system=codes.ACTION_ID_SYSTEM, value=action_id)]).model_dump(mode="json")
        ledger.plan(wf.id, 0, ActionType.CREATE_ORDER, payload, action_id=action_id)
        ledger.transition(action_id, ActionState.DISPATCHED, count_attempt=True)  # ...and then the process died

        [resumed] = Engine(ledger, emr, backoff=FAST).resume_all()

    assert resumed.status is WorkflowStatus.DONE
    assert states(ledger, action_id) == ["PLANNED", "DISPATCHED", "OUTCOME_UNKNOWN", "VERIFIED_ABSENT", "DISPATCHED", "SUCCEEDED"]
    counts = count_demo_patient(client, report.patient_id)
    assert (counts.mri_orders, counts.notifications) == (1, 1)


def test_resume_leaves_finished_and_abandoned_workflows_alone(proxy_url: str, ledger_path: str) -> None:
    result, ledger = run("pass", proxy_url, ledger_path)
    with FhirClient(f"{proxy_url}/fhir") as emr:
        assert Engine(ledger, emr, backoff=FAST).resume_all() == []
    assert ledger.workflow(result.workflow_id).status is WorkflowStatus.DONE


# ---- reconciliation details --------------------------------------------------------


def test_matching_uses_authored_on_not_last_updated(client: FhirClient) -> None:
    """Reset re-seeds the 7-day-old order, so its meta.lastUpdated is *now*. A matcher that
    used lastUpdated would see it as a fresh candidate; authoredOn correctly says 7 days old."""
    report = reset_demo_patient(client)
    seeded = client.get_service_request(report.lookalike_id)
    assert seeded.last_updated is not None and abs(seeded.last_updated - utc_now()).total_seconds() < 120

    order = OrderRequest(patient_id=report.patient_id)
    result = check_order_once(client, "no-such-action", order, planned_at=utc_now(), now=utc_now())
    assert result.verdict is Verdict.ABSENT
    assert result.candidates == []


def test_one_exact_detail_match_counts_as_present_one_inexact_needs_a_person(client: FhirClient) -> None:
    report = reset_demo_patient(client)
    order = OrderRequest(patient_id=report.patient_id)
    planned = utc_now()

    exact = client.create_service_request(order)  # same details, same authoredOn, no identifier
    found = check_order_once(client, "stripped-id", order, planned_at=planned, now=utc_now())
    assert (found.verdict, found.matched_by, found.external_id) == (Verdict.PRESENT, "fingerprint", exact.id)

    client.delete_service_request(exact.id)
    client.create_service_request(order.model_copy(update={"authored_on": order.authored_on - timedelta(minutes=1)}))
    unsure = check_order_once(client, "stripped-id", order, planned_at=planned, now=utc_now())
    assert unsure.verdict is Verdict.AMBIGUOUS
    reset_demo_patient(client)


def test_orders_of_other_orderly_actions_are_never_candidates(client: FhirClient) -> None:
    report = reset_demo_patient(client)
    order = OrderRequest(patient_id=report.patient_id)
    client.create_service_request(order.model_copy(update={
        "identifiers": [Identifier(system=codes.ACTION_ID_SYSTEM, value="someone-elses-action")]}))
    result = check_order_once(client, "my-action", order, planned_at=utc_now(), now=utc_now())
    assert result.verdict is Verdict.ABSENT
    reset_demo_patient(client)


# ---- dashboard and demo script -------------------------------------------------------


def test_dashboard_cards_count_the_ledger(proxy_url: str, ledger_path: str) -> None:
    store, ledger = ResultStore(ledger_path), Ledger(ledger_path)
    runners = {}
    for s in SCENARIOS:
        runners[(s.key, Agent.ORDERLY)] = partial(run_orderly_scenario, s.key, proxy_url=proxy_url,
                                                  ledger_path=ledger_path, slow_delay_s=SLOW_DELAY_S, backoff=FAST)
    runners[("drop_after_commit", Agent.NAIVE)] = partial(run_naive_scenario, "drop_after_commit", proxy_url=proxy_url)
    web = TestClient(create_app(store=store, runners=runners, ledger=ledger))

    for s in SCENARIOS:
        assert web.post("/api/run", json={"scenario": s.key, "agent": "orderly"}).status_code == 200
    assert web.post("/api/run", json={"scenario": "drop_after_commit", "agent": "naive"}).status_code == 200

    summary = web.get("/api/summary").json()
    cards = {c["label"]: c["value"] for c in summary["cards"]}
    assert cards == {
        "Duplicates prevented": "1",           # drop_after_commit: naive 2, Orderly 1
        "Uncertain outcomes resolved": "4",    # drop, slow, fail (absent), crash; the look-alike wasn't
        "Sent to a person": "1",               # the look-alike
        "Notifications held back": "5",        # every scenario whose order had to be checked first
    }
    assert summary["headline"] == "The naive agent placed 2 MRI orders. Orderly placed exactly 1."
    assert {r["label"]: r["orderly"] for r in summary["chart"]} == {
        "Saved, but the confirmation was lost": 1, "Saved late": 1, "Failed before saving": 1,
        "A similar order already exists": 1, "The agent crashed mid-task": 1,
    }
    html = web.get("/").text
    assert "We break the connection on purpose to see what each agent does. The correct result is always exactly one order." in html
    assert "not built yet" not in html
    actions = web.get("/api/actions").json()["items"]
    assert {"NEEDS_HUMAN", "VERIFIED_PRESENT", "SUCCEEDED"} <= {a["state"] for a in actions}


def test_demo_script_runs_orderly(proxy_url: str, ledger_path: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert demo.main(["orderly", "drop_after_commit", "--proxy-url", proxy_url, "--db", ledger_path]) == 0
    out = capsys.readouterr().out
    assert "MRI orders for Sarah Miller: 1\n" in out
    assert "Notifications for Sarah Miller: 1\n" in out
    assert "Order · VERIFIED_PRESENT" in out
