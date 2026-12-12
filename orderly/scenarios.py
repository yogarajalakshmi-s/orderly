"""The demo scenarios, the two agents, and the registry that runs them.

Each scenario has a code name (`key`, used internally and in the API) and a plain-English
`label` (shown in the dashboard). RUNNERS maps (scenario, agent) to a function that runs
it; both agents are registered for all five scenarios. `phase` only matters for a pair
with no runner: the UI then says which build phase adds it.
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
    key: str  # code name, used internally and in URLs/APIs
    label: str  # plain English, shown in the dashboard
    description: str
    phase: int  # earliest build phase in which this scenario can run at all

    def phase_for(self, agent: Agent) -> int:
        return max(self.phase, AGENT_PHASE[agent])


SCENARIOS: list[Scenario] = [
    Scenario(key="drop_after_commit", label="Saved, but the confirmation was lost", phase=3,
             description="The EMR saves the order, but the response never reaches the agent."),
    Scenario(key="slow_commit", label="Saved late", phase=3,
             description="The agent gets a timeout at once; the order appears in the EMR seconds later."),
    Scenario(key="fail_before_commit", label="Failed before saving", phase=3,
             description="The request fails before the EMR saves anything, so a retry is safe."),
    Scenario(key="lookalike", label="A similar order already exists", phase=5,
             description="The EMR drops custom identifiers, the confirmation is lost, and someone placed "
                         "the same MRI by hand a minute earlier. Which order is the agent's?"),
    Scenario(key="crash_recovery", label="The agent crashed mid-task", phase=6,
             description="The agent's process is killed right after placing the order, then restarted."),
]
SCENARIOS_BY_KEY = {s.key: s for s in SCENARIOS}

Runner = Callable[[], ScenarioResult]
"""Runs one scenario with one agent against HAPI (via the fault proxy) and returns the
result. It must leave the EMR in a state where Reset gives a clean patient again."""

RUNNERS: dict[tuple[str, Agent], Runner] = {}


def _register_runners() -> None:
    from functools import partial

    from orderly.naive_agent import run_naive_scenario
    from orderly.orderly_runner import run_orderly_scenario

    for scenario in SCENARIOS:
        RUNNERS[(scenario.key, Agent.NAIVE)] = partial(run_naive_scenario, scenario.key)
        RUNNERS[(scenario.key, Agent.ORDERLY)] = partial(run_orderly_scenario, scenario.key)


_register_runners()
