"""Human review queue (phase 5): the Review tab's cards and its two buttons.
Runs for real: HAPI in Docker, the fault proxy on a free port, a temporary ledger."""

from __future__ import annotations

import time
from functools import partial
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from orderly import codes
from orderly.demo_env import count_demo_patient
from orderly.engine import Engine
from orderly.fhir_client import FhirClient
from orderly.ledger import ActionState, Ledger, WorkflowStatus
from orderly.orderly_runner import run_orderly_scenario
from orderly.results import ResultStore
from orderly.scenarios import SCENARIOS, Agent
from orderly.web.app import create_app

FAST = (0.2, 0.4, 0.8, 1.6)


@pytest.fixture
def ledger_path(tmp_path: Path) -> str:
    return str(tmp_path / "orderly.db")


@pytest.fixture
def web(proxy_url: str, ledger_path: str) -> TestClient:
    runners = {(s.key, Agent.ORDERLY): partial(run_orderly_scenario, s.key, proxy_url=proxy_url,
                                               ledger_path=ledger_path, slow_delay_s=1.0, backoff=FAST)
               for s in SCENARIOS}
    app = create_app(store=ResultStore(ledger_path), runners=runners, ledger=Ledger(ledger_path),
                     emr_url=f"{proxy_url}/fhir")
    return TestClient(app)


@pytest.fixture
def waiting(web: TestClient) -> dict:
    """Run the look-alike with Orderly; return its one review card."""
    assert web.post("/api/run", json={"scenario": "lookalike", "agent": "orderly"}).status_code == 200
    [item] = web.get("/api/review").json()["items"]
    return item


def sarah(client: FhirClient) -> str:
    return client.find_patients(mrn="SYN-0001")[0].id


def candidate_by_source(item: dict, prefix: str) -> dict:
    return next(c for c in item["candidates"] if c["source"].startswith(prefix))


# ---- the card ------------------------------------------------------------------------


def test_card_explains_in_plain_english(waiting: dict) -> None:
    assert waiting["tried"] == ("Place an order for an MRI of a leg joint, without contrast (CPT 73721), "
                                "left knee, for Sarah Miller.")
    assert waiting["what_happened"].startswith("The EMR's answer never arrived (RemoteProtocolError)")
    assert waiting["why"] == "2 possible matches, so a person decides."
    assert len(waiting["candidates"]) == 2
    for c in waiting["candidates"]:
        assert c["procedure"] == "MRI of a leg joint, without contrast (CPT 73721)"
        assert c["body_side"] == "Left knee"
        assert c["placed"]
    manual = candidate_by_source(waiting, "Placed by hand in the EMR")
    ours = candidate_by_source(waiting, "Unknown: the EMR kept no identifier")
    assert manual["placed_note"] == "1 minute before Orderly's order"
    assert ours["placed_note"] == "same second as Orderly's order"
    assert ours["identifiers"] == [] and manual["identifiers"][0].startswith(codes.LEGACY_ORDER_SYSTEM)


def test_review_page_shows_one_card_with_its_buttons(web: TestClient, waiting: dict) -> None:
    html = web.get("/review").text
    assert "1 order needs a person to decide." in html
    assert html.count('class="card review-card"') == 1
    assert html.count('data-decision="confirm_present"') == 2  # "This is ours" under each candidate
    assert html.count('data-decision="confirm_absent"') == 1
    assert "What Orderly tried" in html and "Why it stopped" in html


def test_friendly_empty_state(web: TestClient) -> None:
    assert web.get("/api/review").json()["items"] == []
    html = web.get("/review").text
    assert "Nothing needs a person right now." in html and "All clear." in html


# ---- nothing is sent before a person decides -----------------------------------------


def test_no_notification_while_waiting_for_a_person(client: FhirClient, proxy_url: str, ledger_path: str, waiting: dict) -> None:
    ledger = Ledger(ledger_path)
    assert ledger.action_for_step(waiting["workflow_id"], 1) is None
    # An engine restart doesn't push past a person either.
    with FhirClient(f"{proxy_url}/fhir") as emr:
        assert Engine(ledger, emr, backoff=FAST).resume_all() == []
    time.sleep(0.5)
    assert client.search_communications(patient_id=sarah(client)) == []
    assert ledger.workflow(waiting["workflow_id"]).status is WorkflowStatus.BLOCKED


# ---- "This is ours" --------------------------------------------------------------------


def test_this_is_ours_verifies_the_chosen_order_and_notifies(client: FhirClient, web: TestClient, ledger_path: str, waiting: dict) -> None:
    ledger = Ledger(ledger_path)
    ours = candidate_by_source(waiting, "Unknown")["reference"]
    orders_before = count_demo_patient(client, sarah(client)).mri_orders

    resp = web.post(f"/api/review/{waiting['action_id']}",
                    json={"decision": "confirm_present", "resolved_by": "Dana", "candidate": ours})

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["resolved_by"], body["workflow_status"], body["order"]) == ("Dana", "DONE", ours)
    action = ledger.action(waiting["action_id"])
    assert action.state is ActionState.VERIFIED_PRESENT and f"ServiceRequest/{action.external_id}" == ours

    # Notified exactly once, about exactly the order the person picked; nothing new placed.
    [comm] = client.search_communications(patient_id=sarah(client))
    assert comm.about == [ours]
    assert count_demo_patient(client, sarah(client)).mri_orders == orders_before

    # The notification came only after the decision.
    decided = next(e for e in ledger.events(action_id=action.id) if e.state is ActionState.VERIFIED_PRESENT)
    assert decided.evidence["decided_by"] == "Dana"
    notify = ledger.action_for_step(waiting["workflow_id"], 1)
    assert ledger.events(action_id=notify.id)[0].seq > decided.seq

    # Who and when: in the ledger and on the Actions tab.
    record = ledger.decisions([action.id])[action.id]
    assert (record.decision, record.resolved_by, record.chosen_reference) == ("confirm_present", "Dana", ours)
    row = next(r for r in web.get("/api/actions").json()["items"] if r["action"] == "Place MRI order"
               and r["workflow"] == waiting["workflow_id"][:8])
    assert row["decided_by"] == "Dana · This is ours" and row["decided_at"]
    assert "Dana · This is ours" in web.get("/actions").text

    # The card is gone, and it can't be decided twice.
    assert web.get("/api/review").json()["items"] == []
    again = web.post(f"/api/review/{waiting['action_id']}", json={"decision": "confirm_present", "resolved_by": "Sam", "candidate": ours})
    assert again.status_code == 409


# ---- "Not ours" ----------------------------------------------------------------------------


def test_not_ours_places_the_order_again_with_a_fresh_id_verifies_then_notifies(
    client: FhirClient, web: TestClient, ledger_path: str, waiting: dict
) -> None:
    ledger = Ledger(ledger_path)
    old_ids = {c["reference"] for c in waiting["candidates"]}

    resp = web.post(f"/api/review/{waiting['action_id']}", json={"decision": "confirm_absent", "resolved_by": "Priya"})

    assert resp.status_code == 200, resp.text
    assert resp.json()["workflow_status"] == "DONE"
    action = ledger.action(waiting["action_id"])
    record = ledger.decisions([action.id])[action.id]
    fresh = record.new_correlation_id
    assert fresh and fresh != action.id  # a new correlation id, not the one the EMR dropped

    # Exactly one order carries the fresh id; it is new, verified by reading it back.
    [new_order] = client.search_service_requests(identifier=(codes.ACTION_ID_SYSTEM, fresh))
    assert f"ServiceRequest/{new_order.id}" not in old_ids
    assert action.state is ActionState.VERIFIED_PRESENT and action.external_id == new_order.id
    states = [e.state.value for e in ledger.events(action_id=action.id)]
    assert states[-5:] == ["NEEDS_HUMAN", "PLANNED", "DISPATCHED", "SUCCEEDED", "VERIFIED_PRESENT"]
    read_back = ledger.checks(action_id=action.id)[-1]
    assert (read_back.n, read_back.total, read_back.summary) == (1, 1, "found by correlation identifier")

    # Then, and only then, the notification, about the new order.
    [comm] = client.search_communications(patient_id=sarah(client))
    assert comm.about == [f"ServiceRequest/{new_order.id}"]
    verified_seq = ledger.events(action_id=action.id)[-1].seq
    notify = ledger.action_for_step(waiting["workflow_id"], 1)
    assert ledger.events(action_id=notify.id)[0].seq > verified_seq
    assert web.get("/api/review").json()["items"] == []
    assert any(r["decided_by"] == "Priya · Not ours" for r in web.get("/api/actions").json()["items"])


# ---- the Overview follows ------------------------------------------------------------


@pytest.mark.parametrize("decision", ["confirm_present", "confirm_absent"])
def test_overview_updates_after_a_decision(web: TestClient, waiting: dict, decision: str) -> None:
    def view() -> tuple[str, str, str | None]:
        s = web.get("/api/summary").json()
        cards = {c["label"]: c["value"] for c in s["cards"]}
        row = next(r for r in s["chart"] if r["scenario"] == "lookalike")
        return cards["Sent to a person"], cards["Uncertain outcomes resolved"], row["orderly_outcome"]

    assert view() == ("1", "0", "needs_human")
    body = {"decision": decision, "resolved_by": "Dana"}
    if decision == "confirm_present":
        body["candidate"] = candidate_by_source(waiting, "Unknown")["reference"]
    assert web.post(f"/api/review/{waiting['action_id']}", json=body).status_code == 200
    # A person settled it, not Orderly's checks: "Uncertain outcomes resolved" stays at 0.
    assert view() == ("0", "0", "decided_by_person")


# ---- refusals --------------------------------------------------------------------------


def test_bad_decisions_are_refused(web: TestClient, waiting: dict) -> None:
    url = f"/api/review/{waiting['action_id']}"
    assert web.post(url, json={"decision": "confirm_present", "candidate": "x"}).status_code == 422  # no name
    assert web.post(url, json={"decision": "confirm_absent", "resolved_by": "   "}).status_code == 422
    assert web.post(url, json={"decision": "confirm_present", "resolved_by": "Dana",
                               "candidate": "ServiceRequest/not-a-candidate"}).status_code == 400
    assert web.post(url, json={"decision": "maybe", "resolved_by": "Dana"}).status_code == 422
    assert web.post("/api/review/no-such-action", json={"decision": "confirm_absent", "resolved_by": "Dana"}).status_code == 404
    assert len(web.get("/api/review").json()["items"]) == 1  # still waiting


def test_reset_closes_a_pending_review(web: TestClient, waiting: dict) -> None:
    assert web.post("/api/reset").status_code == 200
    assert web.get("/api/review").json()["items"] == []
    resp = web.post(f"/api/review/{waiting['action_id']}", json={"decision": "confirm_absent", "resolved_by": "Dana"})
    assert resp.status_code == 409


def test_run_demo_has_run_all(web: TestClient) -> None:
    html = web.get("/run").text
    assert 'id="run-all"' in html and "Run all scenarios" in html
