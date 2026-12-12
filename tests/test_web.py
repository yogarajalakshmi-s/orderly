"""Demo UI tests. Results come from a temporary SQLite file; runners are injected fakes.
Only the Reset test talks to HAPI (it is the one thing the UI does to the EMR today)."""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from orderly import codes
from orderly.fhir_client import FhirClient
from orderly.models import Identifier, OrderRequest
from orderly.results import ResultStore, ScenarioResult
from orderly.scenarios import SCENARIOS, Agent
from orderly.web.app import create_app
from orderly.web.summary import build_summary
from orderly.seeding import seed


@pytest.fixture
def store(tmp_path: Path) -> ResultStore:
    return ResultStore(str(tmp_path / "results.db"))


def _result(scenario: str, agent: Agent, orders: int) -> ScenarioResult:
    return ScenarioResult(scenario=scenario, agent=agent.value, orders_created=orders)


# ---- summary logic -------------------------------------------------------------


def test_empty_summary_states_nothing_and_invents_nothing(store: ResultStore) -> None:
    s = build_summary(store.latest(), runners={})
    assert s.headline == "Nothing to compare yet: no scenario has been run."
    assert s.source == "Source: local HAPI FHIR R4, synthetic patients"
    assert not s.has_results
    assert [c.value for c in s.cards] == ["—"] * 4 and all(c.pending for c in s.cards)
    assert [r.label for r in s.chart] == ["drop_after_commit", "slow_commit", "fail_before_commit", "look-alike", "crash recovery"]
    assert all(r.naive is None and r.orderly is None for r in s.chart)
    notes = {r.scenario: r.note for r in s.chart}
    assert notes["drop_after_commit"] == "naive not built yet (phase 3) · Orderly not built yet (phase 4)"
    assert notes["lookalike"] == "not built yet (phase 5)"
    assert notes["crash_recovery"] == "not built yet (phase 6)"


def test_summary_with_both_agents(store: ResultStore) -> None:
    store.record(_result("drop_after_commit", Agent.NAIVE, 2))
    store.record(_result("drop_after_commit", Agent.ORDERLY, 1))
    store.record(_result("slow_commit", Agent.NAIVE, 2))
    store.record(_result("slow_commit", Agent.ORDERLY, 1))
    store.record(_result("fail_before_commit", Agent.NAIVE, 1))  # no duplicate to prevent
    store.record(_result("fail_before_commit", Agent.ORDERLY, 1))

    s = build_summary(store.latest(), runners={})
    assert s.headline == "The naive agent placed 2 MRI orders. Orderly placed exactly 1."
    assert s.source.endswith(", scenario drop_after_commit")
    dup = s.cards[0]
    assert (dup.value, dup.caption, dup.pending) == ("2", "Orders the naive agent would have doubled", False)
    row = s.chart[0]
    assert (row.naive, row.orderly, row.note) == (2, 1, None)


def test_summary_with_only_the_naive_agent(store: ResultStore) -> None:
    store.record(_result("drop_after_commit", Agent.NAIVE, 2))
    fake = lambda: _result("drop_after_commit", Agent.NAIVE, 2)  # noqa: E731
    runners = {("drop_after_commit", Agent.NAIVE): fake, ("slow_commit", Agent.NAIVE): fake}
    s = build_summary(store.latest(), runners=runners)
    assert s.headline == "The naive agent placed 2 MRI orders. Orderly hasn't run yet."
    assert s.cards[0].value == "—"  # nothing paired, so nothing proven
    assert s.chart[0].note == "Orderly not built yet (phase 4)"
    assert s.chart[1].note == "naive not run yet · Orderly not built yet (phase 4)"


def test_orderly_placing_more_than_one_is_not_called_exactly_1(store: ResultStore) -> None:
    store.record(_result("drop_after_commit", Agent.NAIVE, 2))
    store.record(_result("drop_after_commit", Agent.ORDERLY, 2))
    s = build_summary(store.latest(), runners={})
    assert s.headline == "The naive agent placed 2 MRI orders. Orderly placed 2."
    assert s.cards[0].value == "0"


def test_headline_falls_back_to_a_scenario_with_results(store: ResultStore) -> None:
    store.record(_result("slow_commit", Agent.ORDERLY, 1))
    s = build_summary(store.latest(), runners={})
    assert s.headline == "Orderly placed 1 MRI order. The naive agent hasn't run yet."
    assert s.source.endswith(", scenario slow_commit")


def test_store_returns_the_latest_result_per_pair(store: ResultStore) -> None:
    store.record(_result("drop_after_commit", Agent.NAIVE, 3))
    store.record(_result("drop_after_commit", Agent.NAIVE, 2))
    store.record(_result("drop_after_commit", Agent.ORDERLY, 1))
    latest = store.latest()
    assert latest[("drop_after_commit", "naive")].orders_created == 2
    assert latest[("drop_after_commit", "orderly")].orders_created == 1
    assert len(latest) == 2


# ---- pages and API -------------------------------------------------------------


@pytest.fixture
def web(store: ResultStore) -> TestClient:
    return TestClient(create_app(store=store, runners={}))


@pytest.mark.parametrize("path,tab", [("/", "Overview"), ("/run", "Run demo"), ("/actions", "Actions"), ("/review", "Review")])
def test_every_tab_renders_with_its_pill_active(web: TestClient, path: str, tab: str) -> None:
    resp = web.get(path)
    assert resp.status_code == 200
    assert f'class="tab active"\n             aria-current="page">{tab}</a>' in resp.text


def test_overview_empty_state(web: TestClient) -> None:
    html = web.get("/").text
    assert "Nothing to compare yet" in html
    assert "No scenario has been run yet." in html
    assert "not built yet (phase 6)" in html
    assert "<canvas" not in html and "chart.js" not in html


def test_overview_with_results_draws_the_chart(store: ResultStore, web: TestClient) -> None:
    store.record(_result("drop_after_commit", Agent.NAIVE, 2))
    store.record(_result("drop_after_commit", Agent.ORDERLY, 1))
    html = web.get("/").text
    assert "The naive agent placed 2 MRI orders. Orderly placed exactly 1." in html
    assert '<canvas id="orders-chart"' in html
    assert '"naive": 2' in html and '"orderly": 1' in html


def test_run_is_refused_until_a_runner_exists(web: TestClient) -> None:
    resp = web.post("/api/run", json={"scenario": "drop_after_commit", "agent": "naive"})
    assert resp.status_code == 409
    assert resp.json()["detail"] == "Naive agent can't run drop_after_commit yet: it arrives in build phase 3."
    assert web.post("/api/run", json={"scenario": "nope", "agent": "naive"}).status_code == 404
    assert web.post("/api/run", json={"scenario": "drop_after_commit", "agent": "nope"}).status_code == 422


def test_run_with_a_registered_runner_stores_the_result(store: ResultStore) -> None:
    runner = lambda: _result("drop_after_commit", Agent.ORDERLY, 1)  # noqa: E731
    web = TestClient(create_app(store=store, runners={("drop_after_commit", Agent.ORDERLY): runner}))

    resp = web.post("/api/run", json={"scenario": "drop_after_commit", "agent": "orderly"})

    assert resp.status_code == 200 and resp.json()["orders_created"] == 1
    assert store.latest()[("drop_after_commit", "orderly")].orders_created == 1
    assert web.get("/api/summary").json()["headline"] == "Orderly placed 1 MRI order. The naive agent hasn't run yet."
    assert '"ready": true' in web.get("/run").text


def test_actions_and_review_are_empty_until_built(web: TestClient) -> None:
    assert web.get("/api/actions").json() == {"available": False, "phase": 4, "items": []}
    assert web.get("/api/review").json() == {"available": False, "phase": 5, "items": []}
    assert web.post("/api/review/abc", json={"decision": "confirm_present"}).status_code == 409
    assert "The action ledger arrives in build phase 4" in web.get("/actions").text
    assert "The review queue arrives in build phase 5" in web.get("/review").text


def test_reset_cleans_sarahs_record_but_keeps_the_lookalike(client: FhirClient, store: ResultStore) -> None:
    seeded = seed(client, lookalike=True)
    sarah = next(p for p in seeded.patients if p.mrn == "SYN-0001")
    stray = client.create_service_request(OrderRequest(
        patient_id=sarah.id, identifiers=[Identifier(system=codes.ACTION_ID_SYSTEM, value=str(uuid.uuid4()))],
    ))
    web = TestClient(create_app(store=store, runners={}))

    resp = web.post("/api/reset")

    assert resp.status_code == 200
    body = resp.json()
    assert body["deleted_orders"] >= 1
    assert "kept the 7-day-old look-alike" in body["message"]
    remaining = client.search_service_requests(patient_id=sarah.id)
    assert [sr.id for sr in remaining] == [seeded.lookalike.id]
    assert stray.id not in {sr.id for sr in remaining}


def test_scenarios_cover_the_chart_spec() -> None:
    assert [s.key for s in SCENARIOS] == ["drop_after_commit", "slow_commit", "fail_before_commit", "lookalike", "crash_recovery"]
