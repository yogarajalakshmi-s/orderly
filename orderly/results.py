"""Stored results of demo scenario runs (SQLite), read by the Overview and Run demo tabs.

Only stdlib sqlite3 with plain SQL, so another database could replace it behind the same
two methods.
"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

from orderly.models import utc_now

DEFAULT_DB_PATH = os.environ.get("ORDERLY_DB", "orderly.db")


class TimelineEntry(BaseModel):
    """One ledger state the action passed through, for the Run demo timeline."""

    state: str
    at: datetime
    evidence: dict[str, Any] | None = None


class ScenarioResult(BaseModel):
    scenario: str
    agent: str
    orders_created: int = Field(ge=0, description="MRI orders found in HAPI after the run")
    notifications_sent: int = Field(default=0, ge=0)
    ran_at: datetime = Field(default_factory=utc_now)
    workflow_id: str | None = None
    outcome: str | None = Field(default=None, description='e.g. "needs_human" when a person must decide')
    timeline: list[TimelineEntry] = Field(default_factory=list)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS scenario_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scenario TEXT NOT NULL,
    agent TEXT NOT NULL,
    ran_at TEXT NOT NULL,
    result_json TEXT NOT NULL
)
"""


class ResultStore:
    def __init__(self, path: str = DEFAULT_DB_PATH) -> None:
        self.path = path
        with self._connect() as db:
            db.execute(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path)

    def record(self, result: ScenarioResult) -> None:
        with self._connect() as db:
            db.execute(
                "INSERT INTO scenario_runs (scenario, agent, ran_at, result_json) VALUES (?, ?, ?, ?)",
                (result.scenario, result.agent, result.ran_at.isoformat(), result.model_dump_json()),
            )

    def latest(self) -> dict[tuple[str, str], ScenarioResult]:
        """The most recent result for each (scenario, agent) pair."""
        with self._connect() as db:
            rows = db.execute(
                "SELECT result_json FROM scenario_runs r WHERE id = "
                "(SELECT MAX(id) FROM scenario_runs WHERE scenario = r.scenario AND agent = r.agent)"
            ).fetchall()
        results = [ScenarioResult(**json.loads(row[0])) for row in rows]
        return {(r.scenario, r.agent): r for r in results}
