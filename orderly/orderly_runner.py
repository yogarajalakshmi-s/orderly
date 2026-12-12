"""Runs a demo scenario with the Orderly engine, through the fault proxy, and reports what
HAPI really holds afterwards. The counterpart of naive_agent.run_naive_scenario."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

from orderly.demo_env import (
    DEFAULT_PROXY_URL,
    EnvironmentNotReady,
    configure_proxy,
    count_demo_patient,
    wait_for_proxy_idle,
)
from orderly.engine import CRASH_EXIT_CODE, Engine
from orderly.fault_proxy import FaultConfig, FaultMode
from orderly.fhir_client import DEFAULT_BASE_URL, FhirClient
from orderly.ledger import ActionState, ActionType, Ledger, WorkflowStatus, now
from orderly.progress import RunProgress
from orderly.reconcile import CheckPolicy
from orderly.results import DEFAULT_DB_PATH, ScenarioResult, TimelineEntry
from orderly.scenario_setup import prepare_scenario

PROJECT_ROOT = Path(__file__).resolve().parent.parent
STEP_LABEL = {ActionType.CREATE_ORDER: "Order", ActionType.NOTIFY_PATIENT: "Notification"}


def run_orderly_scenario(
    scenario: str,
    *,
    proxy_url: str = DEFAULT_PROXY_URL,
    hapi_url: str = DEFAULT_BASE_URL,
    ledger_path: str = DEFAULT_DB_PATH,
    slow_delay_s: float = 3.0,
    backoff: Sequence[float] | None = None,
    policy: CheckPolicy | None = None,
    progress: RunProgress | None = None,
) -> ScenarioResult:
    """`backoff` (explicit waits) wins over `policy`; with neither, the env's CheckPolicy.
    Pass `progress` to watch the run live (the dashboard polls it)."""
    delays = tuple(backoff) if backoff is not None else (policy or CheckPolicy.from_env()).delays()
    progress = progress or RunProgress()
    ledger = Ledger(ledger_path)
    emr_url = f"{proxy_url}/fhir"

    with FhirClient(hapi_url) as hapi:
        # The reset below wipes Sarah's record, so close any workflow still open on it.
        ledger.abandon_unfinished("demo reset: the patient's record was cleared")
        prepared = prepare_scenario(scenario, hapi, proxy_url, slow_delay_s)
        progress.add(prepared.timeline_entry())
        try:
            with FhirClient(emr_url, timeout=10.0) as emr:
                engine = Engine(ledger, emr, backoff=delays)
                wf = engine.start(prepared.reset.patient_id)
                progress.attach(lambda: ledger_timeline(ledger, wf.id), lambda: _waiting(ledger, wf.id, delays))
                if scenario == "crash_recovery":
                    _run_and_kill(wf.id, ledger_path, emr_url, delays)
                    for entry in _crash_entries():
                        progress.add(entry)
                    # A new engine starts up and resumes whatever the ledger says is unfinished.
                    Engine(ledger, emr, backoff=delays).resume_all()
                else:
                    engine.run(wf.id)
        finally:
            try:
                configure_proxy(proxy_url, FaultConfig())
            except EnvironmentNotReady:
                pass

        if prepared.fault.mode is FaultMode.SLOW_COMMIT:
            # Count only once the delayed write has landed. Otherwise a duplicate caused by
            # deciding "absent" too early would land after the count and go unseen.
            wait_for_proxy_idle(proxy_url)

        counts = count_demo_patient(hapi, prepared.reset.patient_id)

    wf = ledger.workflow(wf.id)
    timeline = progress.timeline() + [TimelineEntry(state="COUNTED_IN_EMR", at=now(), evidence={
        "mri_orders": counts.mri_orders, "notifications": counts.notifications, "workflow": wf.status.value,
    })]
    return ScenarioResult(
        scenario=scenario,
        agent="orderly",
        orders_created=counts.mri_orders,
        notifications_sent=counts.notifications,
        workflow_id=wf.id,
        outcome="needs_human" if wf.status is WorkflowStatus.BLOCKED else None,
        timeline=timeline,
    )


def ledger_timeline(ledger: Ledger, workflow_id: str) -> list[TimelineEntry]:
    """A workflow's state changes and verification checks, oldest first."""
    # Events and checks first, actions last: the engine may plan a new action while this
    # runs, and actions are never deleted, so every action they mention is then present.
    events, checks = ledger.events(workflow_id=workflow_id), ledger.checks(workflow_id=workflow_id)
    actions = {a.id: a for a in ledger.actions(workflow_id=workflow_id)}
    entries = [
        TimelineEntry(state=f"{STEP_LABEL[actions[e.action_id].action_type]} · {e.state.value}", at=e.at, evidence=e.evidence)
        for e in events
    ]
    for c in checks:
        prefix = "Check" if actions[c.action_id].action_type is ActionType.CREATE_ORDER else "Notification check"
        entries.append(TimelineEntry(
            state=f"{prefix} {c.n} of {c.total}: {c.summary}", at=c.at,
            evidence={"waited": f"{c.waited_s:g}s", **(c.detail or {})},
        ))
    return sorted(entries, key=lambda e: e.at)


def _waiting(ledger: Ledger, workflow_id: str, delays: Sequence[float]) -> str | None:
    """While an action is being checked: which check is next, and how long until it."""
    actions = ledger.actions(workflow_id=workflow_id)
    if not actions or actions[0].state is not ActionState.OUTCOME_UNKNOWN:
        return None
    action = actions[0]
    since = max(e.at for e in ledger.events(action_id=action.id) if e.state is ActionState.OUTCOME_UNKNOWN)
    done = sum(1 for c in ledger.checks(action_id=action.id) if c.at >= since)
    if done >= len(delays):
        return None
    return f"Waiting {delays[done]:g}s before check {done + 1} of {len(delays)}…"


def _run_and_kill(workflow_id: str, ledger_path: str, emr_url: str, backoff: Sequence[float]) -> None:
    """Run the engine in its own process, which exits hard right after the order is placed
    (before the ledger hears about it), like a process killed with SIGKILL."""
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, [str(PROJECT_ROOT), os.environ.get("PYTHONPATH")]))}
    proc = subprocess.run(
        [sys.executable, "-m", "orderly.engine", "run", workflow_id,
         "--ledger", os.path.abspath(ledger_path), "--emr-url", emr_url,
         "--backoff", ",".join(map(str, backoff)), "--crash-after-order-placed"],
        cwd=PROJECT_ROOT, env=env, capture_output=True, text=True, timeout=120,
    )
    if proc.returncode != CRASH_EXIT_CODE:
        raise RuntimeError(f"engine process should have been killed (exit {CRASH_EXIT_CODE}), "
                           f"got exit {proc.returncode}: {proc.stderr[-500:]}")


def _crash_entries() -> list[TimelineEntry]:
    t = now()
    return [
        TimelineEntry(state="ENGINE KILLED", at=t, evidence={"when": "right after the order POST returned, before the ledger was updated"}),
        TimelineEntry(state="ENGINE RESTARTED", at=t, evidence={"resumes": "every unfinished action in the ledger"}),
    ]
