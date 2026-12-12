"""The human review queue: NEEDS_HUMAN actions in plain English, and a person's decision.

"This is ours" (confirm_present): the person picks the candidate that is Orderly's order.
    The action becomes VERIFIED_PRESENT with that order, and the workflow resumes, so the
    notification is sent about exactly that order.
"Not ours" (confirm_absent): none of the candidates is Orderly's. The action is replanned
    with a fresh correlation id, placed once more, read back to confirm it, then notified.

Nothing is sent to the patient until a person has decided.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel

from orderly import codes
from orderly.engine import Engine, correlation_id
from orderly.fhir_client import FhirClient
from orderly.ledger import Action, ActionState, Ledger, ReviewDecision, WorkflowStatus
from orderly.models import Identifier, OrderRequest
from orderly.reconcile import Candidate, Verification, check_summary

PROCEDURES = {codes.CPT_MRI_LOWER_EXTREMITY_JOINT_NO_CONTRAST: "MRI of a leg joint, without contrast (CPT 73721)"}
BODY_SIDES = {codes.SNOMED_LEFT_KNEE: "Left knee"}


class Decision(StrEnum):
    CONFIRM_PRESENT = "confirm_present"  # "This is ours"
    CONFIRM_ABSENT = "confirm_absent"  # "Not ours"


class ReviewError(Exception):
    """The decision can't be applied; `status` is the HTTP status to answer with."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class CandidateView(BaseModel):
    reference: str
    placed: datetime | None
    placed_note: str  # e.g. "1 minute before Orderly's order"
    identifiers: list[str]
    procedure: str
    body_side: str
    source: str


class ReviewItem(BaseModel):
    action_id: str
    workflow_id: str
    patient: str
    tried: str  # what Orderly tried to do
    what_happened: str  # what went wrong with the attempt
    why: str  # why it stopped, e.g. "2 possible matches, so a person decides"
    detail: str  # the checker's own reason
    stopped_at: datetime
    candidates: list[CandidateView]


class Resolution(BaseModel):
    action_id: str
    decision: Decision
    resolved_by: str
    resolved_at: datetime
    workflow_status: WorkflowStatus
    order: str | None
    notification: str | None
    message: str


# ---- reading the queue ---------------------------------------------------------------


def _source(identifiers: list[str]) -> str:
    for ident in identifiers:
        system, _, value = ident.partition("|")
        if system == codes.ACTION_ID_SYSTEM:
            return "Placed by Orderly"
        if system == codes.LEGACY_ORDER_SYSTEM and value.startswith("MANUAL-"):
            return f"Placed by hand in the EMR (order {value})"
        if system == codes.LEGACY_ORDER_SYSTEM:
            return f"Placed in the EMR (order {value})"
    return "Unknown: the EMR kept no identifier"


def _relative(placed: datetime | None, ours: datetime) -> str:
    if placed is None:
        return "date unknown"
    seconds = round((placed - ours).total_seconds())
    if seconds == 0:
        return "same second as Orderly's order"
    minutes, rest = divmod(abs(seconds), 60)
    span = (f"{minutes} minute{'s' if minutes != 1 else ''}" if minutes and not rest
            else f"{abs(seconds)} seconds" if not minutes else f"{minutes} min {rest} s")
    return f"{span} {'before' if seconds < 0 else 'after'} Orderly's order"


def _sentence(text: str) -> str:
    return f"{text[0].upper()}{text[1:]}." if text else ""


def _candidate_view(c: Candidate, ours: datetime) -> CandidateView:
    return CandidateView(
        reference=c.reference,
        placed=c.authored_on,
        placed_note=_relative(c.authored_on, ours),
        identifiers=c.identifiers,
        procedure=PROCEDURES.get(c.code or "", c.code or "unknown"),
        body_side=BODY_SIDES.get(c.body_site_code or "", c.body_site or "unknown"),
        source=_source(c.identifiers),
    )


def review_item(ledger: Ledger, action: Action, patient_name: Callable[[str], str]) -> ReviewItem:
    order = OrderRequest(**action.payload)
    verification = Verification(**(action.evidence or {"verdict": "ambiguous", "reason": ""}))
    events = ledger.events(action_id=action.id)
    unknown = next((e for e in events if e.state is ActionState.OUTCOME_UNKNOWN), None)
    error = (unknown.evidence or {}).get("error") if unknown else None
    procedure = PROCEDURES.get(order.code.code, order.code.display or order.code.code)
    side = BODY_SIDES.get(order.body_site.code, order.body_site.display or order.body_site.code)
    return ReviewItem(
        action_id=action.id,
        workflow_id=action.workflow_id,
        patient=patient_name(order.patient_id),
        tried=f"Place an order for an {procedure}, {side.lower()}, for {patient_name(order.patient_id)}.",
        what_happened=(f"The EMR's answer never arrived ({error}), so Orderly checked the record instead of guessing."
                       if error else "Orderly couldn't confirm the result, so it checked the record instead of guessing."),
        why=_sentence(check_summary(verification)),
        detail=_sentence(verification.reason),
        stopped_at=action.updated_at,
        candidates=[_candidate_view(c, order.authored_on) for c in verification.candidates],
    )


def pending_reviews(ledger: Ledger, hapi: FhirClient | None) -> list[ReviewItem]:
    names: dict[str, str] = {}

    def patient_name(patient_id: str) -> str:
        if patient_id not in names:
            try:
                names[patient_id] = hapi.get_patient(patient_id).name if hapi else f"patient {patient_id}"
            except Exception:  # the card still shows; the name is a nicety
                names[patient_id] = f"patient {patient_id}"
        return names[patient_id]

    return [review_item(ledger, a, patient_name) for a in ledger.awaiting_review()]


# ---- deciding ----------------------------------------------------------------------------


def resolve(
    ledger: Ledger,
    engine_factory: Callable[..., Engine],
    action_id: str,
    decision: Decision,
    resolved_by: str,
    candidate: str | None = None,
) -> Resolution:
    """Apply a person's decision and resume the workflow. `engine_factory(**options)`
    returns an Engine talking to the EMR."""
    resolved_by = resolved_by.strip()
    if not resolved_by:
        raise ReviewError(422, "Say who is deciding.")
    try:
        action = ledger.action(action_id)
    except KeyError:
        raise ReviewError(404, "No such action.") from None
    workflow = ledger.workflow(action.workflow_id)
    if action.state is not ActionState.NEEDS_HUMAN or workflow.status is not WorkflowStatus.BLOCKED:
        raise ReviewError(409, "This action is not waiting for a person (already decided, or its record was reset).")

    evidence_candidates = [c["reference"] for c in (action.evidence or {}).get("candidates", [])]
    if decision is Decision.CONFIRM_PRESENT:
        if candidate is None and len(evidence_candidates) == 1:
            candidate = evidence_candidates[0]
        if candidate not in evidence_candidates:
            raise ReviewError(400, "Pick one of the candidate orders shown on the card.")
        record = ledger.record_decision(action.id, decision.value, resolved_by, chosen_reference=candidate)
        ledger.transition(action.id, ActionState.VERIFIED_PRESENT, external_id=candidate.split("/", 1)[1], evidence={
            "decided_by": resolved_by, "decision": "this is ours", "order": candidate})
        engine = engine_factory()
    else:
        fresh = str(uuid.uuid4())
        payload = dict(action.payload)
        payload["identifiers"] = [i for i in payload.get("identifiers", []) if i.get("system") != codes.ACTION_ID_SYSTEM]
        payload["identifiers"].append(Identifier(system=codes.ACTION_ID_SYSTEM, value=fresh).model_dump())
        record = ledger.record_decision(action.id, decision.value, resolved_by, new_correlation_id=fresh)
        ledger.replan(action.id, payload, evidence={
            "decided_by": resolved_by, "decision": "not ours", "old_correlation_id": correlation_id(action),
            "new_correlation_id": fresh})
        engine = engine_factory(read_back_after_success=True)

    ledger.reopen(workflow.id)
    workflow = engine.run(workflow.id)
    return _resolution(ledger, record, workflow.status)


def _resolution(ledger: Ledger, record: ReviewDecision, status: WorkflowStatus) -> Resolution:
    action = ledger.action(record.action_id)
    notify = ledger.action_for_step(action.workflow_id, 1)
    order = f"ServiceRequest/{action.external_id}" if action.external_id else None
    notification = f"Communication/{notify.external_id}" if notify and notify.external_id else None
    if status is WorkflowStatus.DONE:
        what = "Notification sent" if record.decision == Decision.CONFIRM_PRESENT else "Order placed again, confirmed, and the patient notified"
        message = f"{what}: {order} · {notification}."
    else:
        message = f"Decision recorded; the workflow is now {status.value}."
    return Resolution(
        action_id=record.action_id, decision=Decision(record.decision), resolved_by=record.resolved_by,
        resolved_at=record.resolved_at, workflow_status=status, order=order, notification=notification, message=message,
    )
