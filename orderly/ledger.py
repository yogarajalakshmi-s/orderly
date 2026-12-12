"""The action ledger: one row per action, plus an append-only history of its states.

The engine writes an action's new state BEFORE the external call that state describes
(DISPATCHED before the POST, OUTCOME_UNKNOWN before the verification searches), so a
crash at any point leaves a row that says exactly what might have happened.

Plain SQL on stdlib sqlite3; nothing here depends on SQLite beyond the connection.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel

from orderly.results import DEFAULT_DB_PATH


class ActionState(StrEnum):
    PLANNED = "PLANNED"
    DISPATCHED = "DISPATCHED"
    SUCCEEDED = "SUCCEEDED"
    OUTCOME_UNKNOWN = "OUTCOME_UNKNOWN"
    VERIFIED_PRESENT = "VERIFIED_PRESENT"
    VERIFIED_ABSENT = "VERIFIED_ABSENT"
    NEEDS_HUMAN = "NEEDS_HUMAN"
    FAILED = "FAILED"  # definitely failed (400/422), or gave up after max attempts


TERMINAL = {ActionState.SUCCEEDED, ActionState.VERIFIED_PRESENT, ActionState.NEEDS_HUMAN, ActionState.FAILED}
DONE_OK = {ActionState.SUCCEEDED, ActionState.VERIFIED_PRESENT}


class ActionType(StrEnum):
    CREATE_ORDER = "create_order"
    NOTIFY_PATIENT = "notify_patient"


class WorkflowStatus(StrEnum):
    RUNNING = "RUNNING"
    DONE = "DONE"
    BLOCKED = "BLOCKED"  # an action needs a person
    FAILED = "FAILED"
    ABANDONED = "ABANDONED"  # closed by a demo reset that cleared the EMR record


class Workflow(BaseModel):
    id: str
    kind: str
    patient_id: str
    status: WorkflowStatus
    created_at: datetime
    updated_at: datetime


class Action(BaseModel):
    id: str
    workflow_id: str
    step: int
    action_type: ActionType
    payload: dict[str, Any]
    state: ActionState
    attempts: int
    external_id: str | None
    evidence: dict[str, Any] | None
    created_at: datetime
    updated_at: datetime


class ActionEvent(BaseModel):
    seq: int  # global order of events: use this, not timestamps, to compare "before/after"
    action_id: str
    state: ActionState
    at: datetime
    evidence: dict[str, Any] | None


class CheckRecord(BaseModel):
    """One verification check, recorded as it completes (shown live on Run demo)."""

    seq: int
    action_id: str
    n: int
    total: int
    waited_s: float
    verdict: str
    summary: str  # plain words: "not found", "found by correlation identifier", ...
    at: datetime
    detail: dict[str, Any] | None


class ReviewDecision(BaseModel):
    """A person's answer to a NEEDS_HUMAN action."""

    action_id: str
    decision: str  # "confirm_present" (this is ours) or "confirm_absent" (not ours)
    resolved_by: str
    resolved_at: datetime
    chosen_reference: str | None  # confirm_present: the order the person picked
    new_correlation_id: str | None  # confirm_absent: the id of the order placed again


class LedgerStats(BaseModel):
    """What the Overview cards count, over a set of workflows."""

    uncertain_resolved: int  # actions that hit OUTCOME_UNKNOWN and then got VERIFIED_*
    needs_human: int
    notifications_held: int  # workflows whose notification waited for an order check


_SCHEMA = [
    """CREATE TABLE IF NOT EXISTS workflows (
        id TEXT PRIMARY KEY, kind TEXT NOT NULL, patient_id TEXT NOT NULL, status TEXT NOT NULL,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS actions (
        id TEXT PRIMARY KEY, workflow_id TEXT NOT NULL REFERENCES workflows(id), step INTEGER NOT NULL,
        action_type TEXT NOT NULL, payload TEXT NOT NULL, state TEXT NOT NULL, attempts INTEGER NOT NULL,
        external_id TEXT, evidence TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        UNIQUE (workflow_id, step))""",
    """CREATE TABLE IF NOT EXISTS review_decisions (
        action_id TEXT PRIMARY KEY REFERENCES actions(id), decision TEXT NOT NULL, resolved_by TEXT NOT NULL,
        resolved_at TEXT NOT NULL, chosen_reference TEXT, new_correlation_id TEXT)""",
    """CREATE TABLE IF NOT EXISTS verification_checks (
        seq INTEGER PRIMARY KEY AUTOINCREMENT, action_id TEXT NOT NULL REFERENCES actions(id),
        n INTEGER NOT NULL, total INTEGER NOT NULL, waited_s REAL NOT NULL, verdict TEXT NOT NULL,
        summary TEXT NOT NULL, at TEXT NOT NULL, detail TEXT)""",
    """CREATE TABLE IF NOT EXISTS action_events (
        seq INTEGER PRIMARY KEY AUTOINCREMENT, action_id TEXT NOT NULL REFERENCES actions(id),
        state TEXT NOT NULL, at TEXT NOT NULL, evidence TEXT)""",
]


def now() -> datetime:
    return datetime.now(UTC)


def _dump(value: dict[str, Any] | None) -> str | None:
    return None if value is None else json.dumps(value, default=str)


def _load(value: str | None) -> dict[str, Any] | None:
    return None if value is None else json.loads(value)


class Ledger:
    def __init__(self, path: str = DEFAULT_DB_PATH) -> None:
        self.path = path
        with self._connect() as db:
            for stmt in _SCHEMA:
                db.execute(stmt)

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    # ---- workflows -----------------------------------------------------------------

    def create_workflow(self, kind: str, patient_id: str) -> Workflow:
        t = now().isoformat()
        wf_id = str(uuid.uuid4())
        with self._connect() as db:
            db.execute(
                "INSERT INTO workflows (id, kind, patient_id, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                (wf_id, kind, patient_id, WorkflowStatus.RUNNING, t, t),
            )
        return self.workflow(wf_id)

    def workflow(self, wf_id: str) -> Workflow:
        with self._connect() as db:
            row = db.execute("SELECT * FROM workflows WHERE id = ?", (wf_id,)).fetchone()
        if row is None:
            raise KeyError(wf_id)
        return Workflow(**dict(row))

    def set_workflow_status(self, wf_id: str, status: WorkflowStatus) -> None:
        with self._connect() as db:
            db.execute("UPDATE workflows SET status = ?, updated_at = ? WHERE id = ?", (status, now().isoformat(), wf_id))

    def abandon_unfinished(self, reason: str) -> int:
        """Close every RUNNING or BLOCKED workflow: the patient's record was wiped, so
        neither resuming nor reviewing it makes sense any more. Returns how many."""
        with self._connect() as db:
            cur = db.execute(
                "UPDATE workflows SET status = ?, updated_at = ? WHERE status IN (?, ?)",
                (WorkflowStatus.ABANDONED, now().isoformat(), WorkflowStatus.RUNNING, WorkflowStatus.BLOCKED),
            )
        return cur.rowcount

    def unfinished_workflows(self) -> list[Workflow]:
        with self._connect() as db:
            rows = db.execute("SELECT * FROM workflows WHERE status = ? ORDER BY created_at", (WorkflowStatus.RUNNING,)).fetchall()
        return [Workflow(**dict(r)) for r in rows]

    # ---- actions -------------------------------------------------------------------

    def plan(self, workflow_id: str, step: int, action_type: ActionType, payload: dict[str, Any], action_id: str | None = None) -> Action:
        """Record a new action in PLANNED, before anything is sent anywhere."""
        action_id = action_id or str(uuid.uuid4())
        t = now().isoformat()
        with self._connect() as db:
            db.execute(
                "INSERT INTO actions (id, workflow_id, step, action_type, payload, state, attempts, external_id, "
                "evidence, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, 0, NULL, NULL, ?, ?)",
                (action_id, workflow_id, step, action_type, json.dumps(payload), ActionState.PLANNED, t, t),
            )
            db.execute(
                "INSERT INTO action_events (action_id, state, at, evidence) VALUES (?, ?, ?, NULL)",
                (action_id, ActionState.PLANNED, t),
            )
        return self.action(action_id)

    def transition(
        self,
        action_id: str,
        state: ActionState,
        *,
        evidence: dict[str, Any] | None = None,
        external_id: str | None = None,
        count_attempt: bool = False,
    ) -> Action:
        """Move an action to `state` and append the event, in one transaction."""
        t = now().isoformat()
        with self._connect() as db:
            db.execute(
                "UPDATE actions SET state = ?, updated_at = ?, attempts = attempts + ?, "
                "external_id = COALESCE(?, external_id), evidence = COALESCE(?, evidence) WHERE id = ?",
                (state, t, 1 if count_attempt else 0, external_id, _dump(evidence), action_id),
            )
            db.execute(
                "INSERT INTO action_events (action_id, state, at, evidence) VALUES (?, ?, ?, ?)",
                (action_id, state, t, _dump(evidence)),
            )
        return self.action(action_id)

    def action(self, action_id: str) -> Action:
        with self._connect() as db:
            row = db.execute("SELECT * FROM actions WHERE id = ?", (action_id,)).fetchone()
        if row is None:
            raise KeyError(action_id)
        return _action(row)

    def action_for_step(self, workflow_id: str, step: int) -> Action | None:
        with self._connect() as db:
            row = db.execute("SELECT * FROM actions WHERE workflow_id = ? AND step = ?", (workflow_id, step)).fetchone()
        return _action(row) if row else None

    def actions(self, *, workflow_id: str | None = None, limit: int = 200) -> list[Action]:
        """Newest first."""
        sql, args = "SELECT * FROM actions", []
        if workflow_id:
            sql += " WHERE workflow_id = ?"
            args.append(workflow_id)
        sql += " ORDER BY created_at DESC, step DESC LIMIT ?"
        with self._connect() as db:
            rows = db.execute(sql, (*args, limit)).fetchall()
        return [_action(r) for r in rows]

    def events(self, *, workflow_id: str | None = None, action_id: str | None = None) -> list[ActionEvent]:
        """Oldest first."""
        sql = "SELECT e.* FROM action_events e JOIN actions a ON a.id = e.action_id WHERE 1 = 1"
        args: list[str] = []
        if workflow_id:
            sql += " AND a.workflow_id = ?"
            args.append(workflow_id)
        if action_id:
            sql += " AND e.action_id = ?"
            args.append(action_id)
        with self._connect() as db:
            rows = db.execute(sql + " ORDER BY e.seq", args).fetchall()
        return [ActionEvent(seq=r["seq"], action_id=r["action_id"], state=r["state"], at=r["at"], evidence=_load(r["evidence"])) for r in rows]

    def replan(self, action_id: str, payload: dict[str, Any], evidence: dict[str, Any]) -> Action:
        """Replace an action's payload and send it back to PLANNED (used by "Not ours")."""
        with self._connect() as db:
            db.execute("UPDATE actions SET payload = ? WHERE id = ?", (json.dumps(payload), action_id))
        return self.transition(action_id, ActionState.PLANNED, evidence=evidence)

    # ---- review --------------------------------------------------------------------------

    def awaiting_review(self) -> list[Action]:
        """NEEDS_HUMAN actions whose workflow is still waiting for a person, oldest first."""
        with self._connect() as db:
            rows = db.execute(
                "SELECT a.* FROM actions a JOIN workflows w ON w.id = a.workflow_id "
                "WHERE a.state = ? AND w.status = ? ORDER BY a.updated_at",
                (ActionState.NEEDS_HUMAN, WorkflowStatus.BLOCKED),
            ).fetchall()
        return [_action(r) for r in rows]

    def record_decision(self, action_id: str, decision: str, resolved_by: str, *,
                        chosen_reference: str | None = None, new_correlation_id: str | None = None) -> ReviewDecision:
        with self._connect() as db:
            db.execute(
                "INSERT INTO review_decisions (action_id, decision, resolved_by, resolved_at, chosen_reference, "
                "new_correlation_id) VALUES (?, ?, ?, ?, ?, ?)",
                (action_id, decision, resolved_by, now().isoformat(), chosen_reference, new_correlation_id),
            )
        return self.decisions([action_id])[action_id]

    def decisions(self, action_ids: list[str] | None = None) -> dict[str, ReviewDecision]:
        sql, args = "SELECT * FROM review_decisions", []
        if action_ids is not None:
            if not action_ids:
                return {}
            sql += f" WHERE action_id IN ({','.join('?' * len(action_ids))})"
            args = list(action_ids)
        with self._connect() as db:
            rows = db.execute(sql, args).fetchall()
        return {r["action_id"]: ReviewDecision(**dict(r)) for r in rows}

    def reopen(self, workflow_id: str) -> None:
        self.set_workflow_status(workflow_id, WorkflowStatus.RUNNING)

    # ---- verification checks ---------------------------------------------------------

    def record_check(self, action_id: str, n: int, total: int, waited_s: float, verdict: str, summary: str,
                     detail: dict[str, Any] | None = None) -> None:
        with self._connect() as db:
            db.execute(
                "INSERT INTO verification_checks (action_id, n, total, waited_s, verdict, summary, at, detail) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (action_id, n, total, waited_s, verdict, summary, now().isoformat(), _dump(detail)),
            )

    def checks(self, *, workflow_id: str | None = None, action_id: str | None = None) -> list[CheckRecord]:
        """Oldest first."""
        sql = "SELECT c.* FROM verification_checks c JOIN actions a ON a.id = c.action_id WHERE 1 = 1"
        args: list[str] = []
        if workflow_id:
            sql += " AND a.workflow_id = ?"
            args.append(workflow_id)
        if action_id:
            sql += " AND c.action_id = ?"
            args.append(action_id)
        with self._connect() as db:
            rows = db.execute(sql + " ORDER BY c.seq", args).fetchall()
        return [CheckRecord(**{**dict(r), "detail": _load(r["detail"])}) for r in rows]

    # ---- stats for the dashboard -----------------------------------------------------

    def stats(self, workflow_ids: list[str]) -> LedgerStats:
        if not workflow_ids:
            return LedgerStats(uncertain_resolved=0, needs_human=0, notifications_held=0)
        resolved = needs_human = held = 0
        for wf_id in workflow_ids:
            events = self.events(workflow_id=wf_id)
            by_action: dict[str, list[ActionEvent]] = {}
            for e in events:
                by_action.setdefault(e.action_id, []).append(e)
            order_waited = False
            for action in self.actions(workflow_id=wf_id):
                action_events = by_action.get(action.id, [])
                states = [e.state for e in action_events]
                resolved += _settled_by_checking(action_events)
                if action.state is ActionState.NEEDS_HUMAN:
                    needs_human += 1
                if action.action_type is ActionType.CREATE_ORDER and ActionState.OUTCOME_UNKNOWN in states:
                    order_waited = True
            held += order_waited
        return LedgerStats(uncertain_resolved=resolved, needs_human=needs_human, notifications_held=held)


_VERIFIED = (ActionState.VERIFIED_PRESENT, ActionState.VERIFIED_ABSENT)


def _settled_by_checking(events: list[ActionEvent]) -> bool:
    """True if Orderly's own checks in the EMR took this action from OUTCOME_UNKNOWN to
    VERIFIED_*. A person's decision doesn't count, and neither does anything after
    the action was escalated or replanned (e.g. the read-back after "Not ours")."""
    unknown = False
    for e in events:
        if e.state is ActionState.OUTCOME_UNKNOWN:
            unknown = True
        elif e.state in (ActionState.NEEDS_HUMAN, ActionState.PLANNED):
            unknown = False
        elif e.state in _VERIFIED and unknown:
            if "decided_by" not in (e.evidence or {}):
                return True
            unknown = False
    return False


def _action(row: sqlite3.Row) -> Action:
    d = dict(row)
    d["payload"] = json.loads(d["payload"])
    d["evidence"] = _load(d["evidence"])
    return Action(**d)
