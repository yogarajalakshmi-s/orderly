"""The Orderly engine: runs a workflow as ordered steps, each through the ledger and,
after any unclear outcome, verification in the EMR.

Workflow "order_and_notify":
    step 0  create_order    POST ServiceRequest (carries urn:orderly:action-id)
    step 1  notify_patient  POST Communication about the verified order

Step 1 is planned only once step 0 is SUCCEEDED or VERIFIED_PRESENT, so a notification
can never go out for an order that hasn't been confirmed.

Command line (used by the crash-recovery scenario to run and kill a real process):
    python -m orderly.engine run <workflow-id> --ledger orderly.db --emr-url http://localhost:8081/fhir
    python -m orderly.engine resume --ledger orderly.db --emr-url http://localhost:8081/fhir
"""

from __future__ import annotations

import argparse
import os
import time
import uuid
from collections.abc import Callable, Sequence

import httpx

from orderly import codes
from orderly.errors import CallOutcome, classify_error, describe_error
from orderly.fhir_client import FhirClient, FhirError
from orderly.ledger import (
    DONE_OK,
    TERMINAL,
    Action,
    ActionState,
    ActionType,
    Ledger,
    Workflow,
    WorkflowStatus,
    now,
)
from orderly.models import Identifier, NotificationRequest, OrderRequest
from orderly.reconcile import (
    DEFAULT_BACKOFF,
    Verdict,
    Verification,
    check_notification_once,
    check_summary,
    check_order_once,
    verify,
)

WORKFLOW_KIND = "order_and_notify"
STEPS = [ActionType.CREATE_ORDER, ActionType.NOTIFY_PATIENT]
MAX_ATTEMPTS = 3
CRASH_EXIT_CODE = 137  # what a SIGKILLed process reports


class Engine:
    def __init__(
        self,
        ledger: Ledger,
        emr: FhirClient,
        *,
        max_attempts: int = MAX_ATTEMPTS,
        backoff: Sequence[float] = DEFAULT_BACKOFF,
        sleep: Callable[[float], None] = time.sleep,
        crash_after_order_placed: bool = False,
        read_back_after_success: bool = False,
    ) -> None:
        self.ledger = ledger
        self.emr = emr
        self.max_attempts = max_attempts
        self.backoff = tuple(backoff)
        self.sleep = sleep
        self.crash_after_order_placed = crash_after_order_placed
        # After a person said "not ours", confirm the new order by reading it back before
        # notifying, instead of trusting the create response alone.
        self.read_back_after_success = read_back_after_success

    # ---- workflows -------------------------------------------------------------------

    def start(self, patient_id: str) -> Workflow:
        return self.ledger.create_workflow(WORKFLOW_KIND, patient_id)

    def resume_all(self) -> list[Workflow]:
        """Run every workflow the ledger still has as RUNNING (call this on startup)."""
        return [self.run(wf.id) for wf in self.ledger.unfinished_workflows()]

    def run(self, workflow_id: str) -> Workflow:
        wf = self.ledger.workflow(workflow_id)
        if wf.status is not WorkflowStatus.RUNNING:
            return wf
        previous: Action | None = None
        for step, action_type in enumerate(STEPS):
            action = self.ledger.action_for_step(wf.id, step) or self._plan(wf, step, action_type, previous)
            action = self._drive(action)
            if action.state in DONE_OK:
                previous = action
                continue
            if action.state is ActionState.NEEDS_HUMAN:
                self.ledger.set_workflow_status(wf.id, WorkflowStatus.BLOCKED)
            elif action.state is ActionState.FAILED:
                self.ledger.set_workflow_status(wf.id, WorkflowStatus.FAILED)
            # else: still unresolved (e.g. the EMR was unreachable while checking); stays RUNNING
            return self.ledger.workflow(wf.id)
        self.ledger.set_workflow_status(wf.id, WorkflowStatus.DONE)
        return self.ledger.workflow(wf.id)

    def _plan(self, wf: Workflow, step: int, action_type: ActionType, previous: Action | None) -> Action:
        action_id = str(uuid.uuid4())
        correlation = [Identifier(system=codes.ACTION_ID_SYSTEM, value=action_id)]
        if action_type is ActionType.CREATE_ORDER:
            payload = OrderRequest(patient_id=wf.patient_id, identifiers=correlation).model_dump(mode="json")
        else:
            assert previous is not None and previous.external_id, "notify needs a verified order"
            payload = NotificationRequest(
                patient_id=wf.patient_id, service_request_id=previous.external_id, identifiers=correlation,
            ).model_dump(mode="json")
        return self.ledger.plan(wf.id, step, action_type, payload, action_id=action_id)

    # ---- one action ------------------------------------------------------------------

    def _drive(self, action: Action) -> Action:
        while action.state not in TERMINAL:
            match action.state:
                case ActionState.PLANNED | ActionState.VERIFIED_ABSENT:
                    if action.attempts >= self.max_attempts:
                        action = self.ledger.transition(action.id, ActionState.FAILED, evidence={
                            "reason": f"gave up after {action.attempts} attempts, each verified absent"})
                        continue
                    action = self._dispatch(action)
                case ActionState.DISPATCHED:
                    # Only seen on resume: the engine stopped during the call, so it may
                    # or may not have reached the EMR.
                    action = self.ledger.transition(action.id, ActionState.OUTCOME_UNKNOWN, evidence={
                        "reason": "found DISPATCHED on restart: the engine stopped mid-call"})
                case ActionState.OUTCOME_UNKNOWN:
                    try:
                        result = self._verify(action)
                    except (httpx.HTTPError, FhirError):
                        return action  # can't check right now; stays OUTCOME_UNKNOWN for the next resume
                    action = self._apply(action, result)
        return action

    def _dispatch(self, action: Action) -> Action:
        attempt = action.attempts + 1
        # Written before the call: a crash from here on leaves DISPATCHED for resume to check.
        action = self.ledger.transition(action.id, ActionState.DISPATCHED, count_attempt=True, evidence={"attempt": attempt})
        try:
            external_id = self._send(action)
        except (httpx.HTTPError, FhirError) as exc:
            detail = {"attempt": attempt, **describe_error(exc)}
            if classify_error(exc) is CallOutcome.DEFINITELY_FAILED:
                return self.ledger.transition(action.id, ActionState.FAILED, evidence={
                    **detail, "reason": "the EMR rejected the request; retrying would be rejected again"})
            return self.ledger.transition(action.id, ActionState.OUTCOME_UNKNOWN, evidence={
                **detail, "reason": "no clear answer from the EMR; check before any retry"})
        if self.crash_after_order_placed and action.action_type is ActionType.CREATE_ORDER:
            os._exit(CRASH_EXIT_CODE)  # die like a killed process: no cleanup, no ledger write
        action = self.ledger.transition(action.id, ActionState.SUCCEEDED, external_id=external_id,
                                        evidence={"attempt": attempt, "result": _reference(action, external_id)})
        if self.read_back_after_success and action.action_type is ActionType.CREATE_ORDER:
            return self._read_back(action)
        return action

    def _read_back(self, action: Action) -> Action:
        """One check by correlation identifier, right after a clean success."""
        result = check_order_once(self.emr, correlation_id(action), OrderRequest(**action.payload), action.created_at, now())
        result = result.model_copy(update={"checks": 1})
        self.ledger.record_check(action.id, 1, 1, 0.0, result.verdict.value, check_summary(result),
                                 {"reason": "read back after placing the order again", "candidates": len(result.candidates)})
        if result.verdict is Verdict.PRESENT and result.external_id == action.external_id:
            return self.ledger.transition(action.id, ActionState.VERIFIED_PRESENT, external_id=action.external_id,
                                          evidence={**result.evidence(), "read_back": True})
        return self.ledger.transition(action.id, ActionState.OUTCOME_UNKNOWN, evidence={
            "reason": "the EMR said it saved the order, but reading it back did not find exactly that order"})

    def _send(self, action: Action) -> str:
        if action.action_type is ActionType.CREATE_ORDER:
            return self.emr.create_service_request(OrderRequest(**action.payload)).id
        return self.emr.create_communication(NotificationRequest(**action.payload)).id

    def _verify(self, action: Action) -> Verification:
        if action.action_type is ActionType.CREATE_ORDER:
            order = OrderRequest(**action.payload)
            planned_at = action.created_at
            check = lambda: check_order_once(self.emr, correlation_id(action), order, planned_at, now())  # noqa: E731
        else:
            note = NotificationRequest(**action.payload)
            check = lambda: check_notification_once(self.emr, correlation_id(action), note.patient_id, note.service_request_id)  # noqa: E731
        def record(n: int, total: int, waited_s: float, result: Verification) -> None:
            self.ledger.record_check(action.id, n, total, waited_s, result.verdict.value, check_summary(result),
                                     {"reason": result.reason, "candidates": len(result.candidates)})

        return verify(check, backoff=self.backoff, sleep=self.sleep, on_check=record)

    def _apply(self, action: Action, result: Verification) -> Action:
        state = {
            Verdict.PRESENT: ActionState.VERIFIED_PRESENT,
            Verdict.ABSENT: ActionState.VERIFIED_ABSENT,
            Verdict.AMBIGUOUS: ActionState.NEEDS_HUMAN,
        }[result.verdict]
        return self.ledger.transition(action.id, state, external_id=result.external_id, evidence=result.evidence())


def correlation_id(action: Action) -> str:
    """The urn:orderly:action-id value the action's payload carries. Usually the action's
    own id; a fresh one after a person said "not ours"."""
    for ident in action.payload.get("identifiers", []):
        if ident.get("system") == codes.ACTION_ID_SYSTEM:
            return ident["value"]
    return action.id


def _reference(action: Action, external_id: str) -> str:
    kind = "ServiceRequest" if action.action_type is ActionType.CREATE_ORDER else "Communication"
    return f"{kind}/{external_id}"


# ---- command line ----------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m orderly.engine")
    parser.add_argument("command", choices=["run", "resume"])
    parser.add_argument("workflow_id", nargs="?")
    parser.add_argument("--ledger", required=True)
    parser.add_argument("--emr-url", required=True)
    parser.add_argument("--backoff", default=",".join(map(str, DEFAULT_BACKOFF)))
    parser.add_argument("--crash-after-order-placed", action="store_true",
                        help="exit hard right after the order POST succeeds, before the ledger records it")
    args = parser.parse_args(argv)

    backoff = tuple(float(x) for x in args.backoff.split(","))
    with FhirClient(args.emr_url, timeout=10.0) as emr:
        engine = Engine(Ledger(args.ledger), emr, backoff=backoff, crash_after_order_placed=args.crash_after_order_placed)
        if args.command == "run":
            if not args.workflow_id:
                parser.error("run needs a workflow id")
            print(engine.run(args.workflow_id).status)
        else:
            for wf in engine.resume_all():
                print(wf.id, wf.status)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
