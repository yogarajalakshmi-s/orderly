"""Only one run (or Run all, reset, or review decision) touches the demo EMR at a time.
Fake runners that wait on a gate keep this fast and independent of HAPI."""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from orderly.ledger import Ledger
from orderly.results import ResultStore, ScenarioResult
from orderly.scenarios import SCENARIOS, Agent
from orderly.web.app import create_app


class Gate:
    def __init__(self) -> None:
        self.started = threading.Event()
        self.go = threading.Event()


def gated(scenario: str, agent: Agent, gate: Gate, orders: int = 1):
    def run() -> ScenarioResult:
        gate.started.set()
        assert gate.go.wait(10), "test never opened the gate"
        return ScenarioResult(scenario=scenario, agent=agent.value, orders_created=orders)
    return run


@pytest.fixture
def gates() -> dict[tuple[str, Agent], Gate]:
    return {(s.key, a): Gate() for s in SCENARIOS for a in Agent}


@pytest.fixture
def web(tmp_path: Path, gates) -> TestClient:
    runners = {key: gated(key[0], key[1], gate) for key, gate in gates.items()}
    db = str(tmp_path / "orderly.db")
    app = create_app(store=ResultStore(db), runners=runners, ledger=Ledger(db),
                     fhir_base_url="http://127.0.0.1:9/fhir", emr_url="http://127.0.0.1:9/fhir")
    return TestClient(app)


def wait_until(check, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def refused(resp) -> str:
    assert resp.status_code == 409, resp.text
    return resp.json()["detail"]


def everything_else_is_refused(web: TestClient) -> str:
    """Every way in to the EMR answers 409 with the same 'in progress' message."""
    messages = {
        refused(web.post("/api/run/start", json={"scenario": "slow_commit", "agent": "naive"})),
        refused(web.post("/api/run", json={"scenario": "slow_commit", "agent": "orderly"})),
        refused(web.post("/api/run-all/start", json={})),
        refused(web.post("/api/reset")),
        refused(web.post("/api/review/any-action", json={"decision": "confirm_absent", "resolved_by": "Dana"})),
    }
    assert len(messages) == 1
    return messages.pop()


def test_a_second_run_waits_for_the_first(web: TestClient, gates) -> None:
    assert web.get("/api/busy").json() == {"busy": False, "what": None, "message": None}
    gate = gates[("drop_after_commit", Agent.ORDERLY)]
    started = web.post("/api/run/start", json={"scenario": "drop_after_commit", "agent": "orderly"})
    assert started.status_code == 200
    gate.started.wait(5)

    message = everything_else_is_refused(web)
    assert message.startswith("A run is in progress: “Saved, but the confirmation was lost” with Orderly.")
    busy = web.get("/api/busy").json()
    assert busy["busy"] and busy["message"] == message

    gate.go.set()
    wait_until(lambda: not web.get("/api/busy").json()["busy"])
    assert web.get(f"/api/run/{started.json()['run_id']}").json()["status"] == "done"
    # Free again: the next visitor's run goes ahead.
    gates[("slow_commit", Agent.NAIVE)].go.set()
    assert web.post("/api/run", json={"scenario": "slow_commit", "agent": "naive"}).status_code == 200


def test_run_all_holds_the_lock_from_first_step_to_last(web: TestClient, gates) -> None:
    resp = web.post("/api/run-all/start", json={})
    assert resp.status_code == 200
    batch = resp.json()
    assert batch["total"] == 10
    order = []
    for step in range(1, 11):
        # Find the step that is waiting, check that nothing else can run, then let it finish.
        wait_until(lambda: any(g.started.is_set() and not g.go.is_set() for g in gates.values()))
        key, gate = next((k, g) for k, g in gates.items() if g.started.is_set() and not g.go.is_set())
        order.append(key)
        message = everything_else_is_refused(web)
        assert message.startswith(f"A run is in progress: Run all scenarios, step {step} of 10:")
        status = web.get(f"/api/run-all/{batch['batch_id']}").json()
        assert (status["status"], status["step"], len(status["results"])) == ("running", step, step - 1)
        gate.go.set()

    wait_until(lambda: web.get(f"/api/run-all/{batch['batch_id']}").json()["status"] == "done")
    assert not web.get("/api/busy").json()["busy"]
    # Naive then Orderly for each scenario; the look-alike last.
    assert order[-2:] == [("lookalike", Agent.NAIVE), ("lookalike", Agent.ORDERLY)]
    assert order[::2] == [(k, Agent.NAIVE) for k, _ in order[1::2]]


def test_a_failed_step_stops_run_all_and_frees_the_lock(tmp_path: Path) -> None:
    def boom() -> ScenarioResult:
        raise RuntimeError("EMR on fire")

    runners = {(s.key, a): boom for s in SCENARIOS for a in Agent}
    db = str(tmp_path / "orderly.db")
    web = TestClient(create_app(store=ResultStore(db), runners=runners, ledger=Ledger(db)))
    batch = web.post("/api/run-all/start", json={}).json()
    wait_until(lambda: web.get(f"/api/run-all/{batch['batch_id']}").json()["status"] != "running")
    status = web.get(f"/api/run-all/{batch['batch_id']}").json()
    assert status["status"] == "error" and "Step 1 of 10" in status["error"] and "EMR on fire" in status["error"]
    assert not web.get("/api/busy").json()["busy"]


def test_run_page_has_the_busy_note(web: TestClient) -> None:
    html = web.get("/run").text
    assert 'id="busy-note"' in html
