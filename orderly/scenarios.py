"""The demo scenarios, the two agents, and the registry that runs them.

The UI lists every scenario from the start. A scenario/agent pair can only be run once a
runner for it is registered in RUNNERS; later build phases add them:

    phase 3  naive agent    drop_after_commit, slow_commit, fail_before_commit
    phase 4  Orderly        drop_after_commit, slow_commit, fail_before_commit
    phase 5  both           look-alike
    phase 6  both           crash recovery
"""

from __future__ import annotations

from collections.abc import Callable
from enum import StrEnum

from pydantic import BaseModel

from orderly.results import ScenarioResult


class Agent(StrEnum):
    NAIVE = "naive"
    ORDERLY = "orderly"


AGENT_LABELS = {Agent.NAIVE: "Naive agent", Agent.ORDERLY: "Orderly"}
AGENT_PHASE = {Agent.NAIVE: 3, Agent.ORDERLY: 4}


class Scenario(BaseModel):
    key: str
    label: str
    description: str
    phase: int  # earliest build phase in which this scenario can run at all

    def phase_for(self, agent: Agent) -> int:
        return max(self.phase, AGENT_PHASE[agent])


SCENARIOS: list[Scenario] = [
    Scenario(key="drop_after_commit", label="drop_after_commit", phase=3,
             description="The EMR saves the order, but the response never reaches the agent."),
    Scenario(key="slow_commit", label="slow_commit", phase=3,
             description="The agent gets a timeout at once; the order appears in the EMR seconds later."),
    Scenario(key="fail_before_commit", label="fail_before_commit", phase=3,
             description="The request fails before the EMR saves anything, so a retry is safe."),
    Scenario(key="lookalike", label="look-alike", phase=5,
             description="The patient already has the same MRI from 7 days ago, so a match is ambiguous."),
    Scenario(key="crash_recovery", label="crash recovery", phase=6,
             description="The engine is killed mid-workflow and restarted."),
]
SCENARIOS_BY_KEY = {s.key: s for s in SCENARIOS}

Runner = Callable[[], ScenarioResult]
"""Runs one scenario with one agent against HAPI (via the fault proxy) and returns the
result. It must leave the EMR in a state where Reset gives a clean patient again."""

RUNNERS: dict[tuple[str, Agent], Runner] = {}


def _register_naive_runners() -> None:
    from functools import partial

    from orderly.naive_agent import run_naive_scenario

    for scenario in SCENARIOS:
        RUNNERS[(scenario.key, Agent.NAIVE)] = partial(run_naive_scenario, scenario.key)


_register_naive_runners()
