"""Configurable verification checks, recorded in the ledger and shown live on Run demo."""

from __future__ import annotations

import re
import time
from functools import partial
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from orderly.ledger import Ledger
from orderly.naive_agent import run_naive_scenario
from orderly.orderly_runner import run_orderly_scenario
from orderly.reconcile import CheckPolicy
from orderly.results import ResultStore, ScenarioResult
from orderly.scenarios import SCENARIOS, Agent
from orderly.web.app import create_app

WEB = Path(__file__).resolve().parent.parent / "orderly" / "web"


@pytest.fixture
def ledger_path(tmp_path: Path) -> str:
    return str(tmp_path / "orderly.db")


def run(scenario: str, proxy_url: str, ledger_path: str, policy: CheckPolicy) -> ScenarioResult:
    return run_orderly_scenario(scenario, proxy_url=proxy_url, ledger_path=ledger_path, slow_delay_s=1.0, policy=policy)


def check_lines(result: ScenarioResult) -> list[str]:
    return [e.state for e in result.timeline if re.match(r"(Notification check|Check) \d+ of \d+", e.state)]


# ---- the policy ------------------------------------------------------------------


def test_policy_delays_and_description() -> None:
    assert CheckPolicy().delays() == (0.5, 1.0, 2.0, 4.0)
    assert CheckPolicy().describe() == "4 checks, waiting 0.5s, 1s, 2s, 4s (7.5s in all)"
    assert CheckPolicy(checks=3, first_delay_s=0.4, factor=1).delays() == (0.4, 0.4, 0.4)


def test_policy_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ORDERLY_CHECKS", "6")
    monkeypatch.setenv("ORDERLY_CHECK_FIRST_DELAY_S", "0.25")
    monkeypatch.setenv("ORDERLY_CHECK_BACKOFF", "1.5")
    assert CheckPolicy.from_env() == CheckPolicy(checks=6, first_delay_s=0.25, factor=1.5)


# ---- checks in the ledger and the timeline ------------------------------------------


def test_every_check_is_recorded_with_its_result(proxy_url: str, ledger_path: str) -> None:
    policy = CheckPolicy(checks=3, first_delay_s=0.1, factor=2)
    result = run("fail_before_commit", proxy_url, ledger_path, policy)

    assert check_lines(result) == ["Check 1 of 3: not found", "Check 2 of 3: not found", "Check 3 of 3: not found"]
    checks = Ledger(ledger_path).checks(workflow_id=result.workflow_id)
    assert [c.waited_s for c in checks] == [0.1, 0.2, 0.4]
    # The checks sit between OUTCOME_UNKNOWN and VERIFIED_ABSENT in the timeline.
    states = [e.state for e in result.timeline]
    assert states.index("Order · OUTCOME_UNKNOWN") < states.index("Check 1 of 3: not found")
    assert states.index("Check 3 of 3: not found") < states.index("Order · VERIFIED_ABSENT")


@pytest.mark.parametrize("scenario, expected", [
    ("drop_after_commit", ["Check 1 of 4: found by correlation identifier"]),
    ("lookalike", ["Check 1 of 4: 2 possible matches, so a person decides"]),
])
def test_check_wording(proxy_url: str, ledger_path: str, scenario: str, expected: list[str]) -> None:
    result = run(scenario, proxy_url, ledger_path, CheckPolicy(first_delay_s=0.1))
    assert check_lines(result) == expected


def test_crash_recovery_checks_come_after_the_restart(proxy_url: str, ledger_path: str) -> None:
    result = run("crash_recovery", proxy_url, ledger_path, CheckPolicy(first_delay_s=0.1))
    states = [e.state for e in result.timeline]
    assert states.index("ENGINE RESTARTED") < states.index("Check 1 of 4: found by correlation identifier")


# ---- why the backoff matters --------------------------------------------------------


def test_too_few_checks_make_orderly_retry_into_a_duplicate_on_a_late_save(proxy_url: str, ledger_path: str) -> None:
    """The order lands after 1s. One check at 0.1s decides "absent" too early."""
    hasty = run("slow_commit", proxy_url, ledger_path, CheckPolicy(checks=1, first_delay_s=0.1))
    assert hasty.orders_created == 2

    patient = run("slow_commit", proxy_url, ledger_path, CheckPolicy(checks=4, first_delay_s=0.2, factor=2))
    assert patient.orders_created == 1


# ---- live on the dashboard ---------------------------------------------------------


@pytest.fixture
def web(proxy_url: str, ledger_path: str) -> TestClient:
    runners = {}
    for s in SCENARIOS:
        runners[(s.key, Agent.ORDERLY)] = partial(run_orderly_scenario, s.key, proxy_url=proxy_url,
                                                  ledger_path=ledger_path, slow_delay_s=1.0)
        runners[(s.key, Agent.NAIVE)] = partial(run_naive_scenario, s.key, proxy_url=proxy_url, slow_delay_s=1.0)
    return TestClient(create_app(store=ResultStore(ledger_path), runners=runners, ledger=Ledger(ledger_path)))


def test_run_demo_shows_checks_while_the_run_is_going(web: TestClient) -> None:
    checks = {"checks": 3, "first_delay_s": 0.5, "factor": 1}
    status = web.post("/api/run/start", json={"scenario": "fail_before_commit", "agent": "orderly", "checks": checks}).json()
    assert status["status"] == "running"

    seen_running: list[dict] = []
    deadline = time.monotonic() + 30
    while status["status"] == "running":
        assert time.monotonic() < deadline, "run never finished"
        seen_running.append(status)
        time.sleep(0.1)
        status = web.get(f"/api/run/{status['run_id']}").json()

    assert status["status"] == "done", status.get("error")
    assert status["result"]["orders_created"] == 1
    live_states = {e["state"] for s in seen_running for e in s["timeline"]}
    assert "Check 1 of 3: not found" in live_states  # seen before the run finished
    waits = {s["waiting"] for s in seen_running if s["waiting"]}
    assert "Waiting 0.5s before check 2 of 3…" in waits
    assert any(st["state"] == "Check 3 of 3: not found" for st in status["timeline"])
    assert web.get("/api/summary").json()["chart"][2]["orderly"] == 1  # stored for the Overview


def test_naive_runs_live_too_and_ignores_check_settings(web: TestClient) -> None:
    status = web.post("/api/run/start", json={"scenario": "drop_after_commit", "agent": "naive",
                                              "checks": {"checks": 2, "first_delay_s": 0.1, "factor": 1}}).json()
    while status["status"] == "running":
        time.sleep(0.1)
        status = web.get(f"/api/run/{status['run_id']}").json()
    assert status["status"] == "done" and status["result"]["orders_created"] == 2


def test_bad_check_settings_are_rejected(web: TestClient) -> None:
    for bad in ({"checks": 0}, {"checks": 11}, {"first_delay_s": -1}, {"factor": 0.5}):
        resp = web.post("/api/run/start", json={"scenario": "pass", "agent": "orderly", "checks": bad})
        assert resp.status_code == 422, bad
    assert web.get("/api/run/no-such-run").status_code == 404


def test_run_page_has_the_check_controls(web: TestClient) -> None:
    html = web.get("/run").text
    for control in ('id="check-count"', 'id="check-first"', 'id="check-factor"', 'id="check-schedule"'):
        assert control in html


# ---- the chart label -----------------------------------------------------------------


def test_lookalike_bar_says_sent_to_a_person(ledger_path: str) -> None:
    store = ResultStore(ledger_path)
    store.record(ScenarioResult(scenario="lookalike", agent="naive", orders_created=2))
    store.record(ScenarioResult(scenario="lookalike", agent="orderly", orders_created=1, outcome="needs_human"))
    store.record(ScenarioResult(scenario="drop_after_commit", agent="orderly", orders_created=1))
    web = TestClient(create_app(store=store, runners={}, ledger=Ledger(ledger_path)))

    chart = {r["scenario"]: r for r in web.get("/api/summary").json()["chart"]}
    assert chart["lookalike"]["orderly_outcome"] == "needs_human"
    assert chart["drop_after_commit"]["orderly_outcome"] is None
    assert '"orderly_outcome": "needs_human"' in web.get("/").text
    js = (WEB / "static" / "app.js").read_text()
    assert "needs_human: \" · sent to a person\"" in js


def test_live_timeline_survives_an_action_planned_while_it_reads(tmp_path) -> None:
    """Regression: an action planned between reading actions and events raised KeyError."""
    from orderly.ledger import ActionType, Ledger
    from orderly.orderly_runner import ledger_timeline

    ledger = Ledger(str(tmp_path / "l.db"))
    wf = ledger.create_workflow("mri_then_notify", "p1")
    ledger.plan(wf.id, 0, ActionType.CREATE_ORDER, {})
    real_events = ledger.events

    def events_after_a_new_plan(**kw):
        if not ledger.action_for_step(wf.id, 1):
            ledger.plan(wf.id, 1, ActionType.NOTIFY_PATIENT, {})  # the engine, mid-read
        return real_events(**kw)

    ledger.events = events_after_a_new_plan
    states = [e.state for e in ledger_timeline(ledger, wf.id)]
    assert states == ["Order · PLANNED", "Notification · PLANNED"]
