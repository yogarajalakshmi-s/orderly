"""Builds the Overview (headline, stat cards, chart) from stored scenario results.

Nothing here invents numbers: a figure with nothing to count yet is reported as pending,
and the UI shows an empty state for it. The three Orderly cards count the ledger, over
the latest Orderly run of each scenario (so repeated clicks don't inflate them).
"""

from __future__ import annotations

from pydantic import BaseModel

from orderly.ledger import LedgerStats
from orderly.results import ScenarioResult
from orderly.scenarios import SCENARIOS, Agent, Runner, Scenario

REVIEW_PHASE = 5


class StatCard(BaseModel):
    label: str
    value: str  # "—" while pending
    caption: str
    pending: bool = False


class ChartRow(BaseModel):
    scenario: str
    label: str
    naive: int | None
    orderly: int | None
    orderly_outcome: str | None = None  # "needs_human": the bar is labelled "· sent to a person"
    note: str | None  # e.g. "not built yet (phase 5)" when a side has no result


class Summary(BaseModel):
    headline: str
    source: str
    has_results: bool
    cards: list[StatCard]
    chart: list[ChartRow]
    runs: list[ScenarioResult]  # latest per (scenario, agent), for the Run demo tab


def _orders(n: int) -> str:
    return f"{n} MRI order" + ("" if n == 1 else "s")


def _headline(naive: ScenarioResult | None, orderly: ScenarioResult | None) -> str:
    if naive and orderly:
        o = "exactly 1" if orderly.orders_created == 1 else str(orderly.orders_created)
        return f"The naive agent placed {_orders(naive.orders_created)}. Orderly placed {o}."
    if naive:
        return f"The naive agent placed {_orders(naive.orders_created)}. Orderly hasn't run yet."
    if orderly:
        return f"Orderly placed {_orders(orderly.orders_created)}. The naive agent hasn't run yet."
    return "Nothing to compare yet: no scenario has been run."


def _ledger_cards(stats: LedgerStats | None) -> list[StatCard]:
    specs = [
        ("Uncertain outcomes resolved", "uncertain_resolved", "Checked in the EMR, not guessed"),
        ("Sent to a person", "needs_human", "Too close to call, so a human decides"),
        ("Notifications held back", "notifications_held", "Not sent until the order was verified"),
    ]
    if stats is None:
        return [StatCard(label=label, value="—", pending=True, caption="Appears once Orderly has run a scenario")
                for label, _, _ in specs]
    return [StatCard(label=label, value=str(getattr(stats, field)), caption=caption) for label, field, caption in specs]


def _pending_note(scenario: Scenario, agent: Agent, runners: dict[tuple[str, Agent], Runner]) -> str:
    if (scenario.key, agent) in runners:
        return "not run yet"
    return f"not built yet (phase {scenario.phase_for(agent)})"


def build_summary(
    latest: dict[tuple[str, str], ScenarioResult],
    runners: dict[tuple[str, Agent], Runner],
    ledger_stats: LedgerStats | None = None,
) -> Summary:
    """`ledger_stats` covers the latest Orderly run of each scenario; None if Orderly
    hasn't run (or the ledger isn't available)."""
    def get(s: Scenario, a: Agent) -> ScenarioResult | None:
        return latest.get((s.key, a.value))

    # Headline: the main scenario if it has results, else the first scenario that does.
    featured = next(
        (s for s in SCENARIOS if get(s, Agent.NAIVE) or get(s, Agent.ORDERLY)),
        None,
    )
    main = SCENARIOS[0]
    if get(main, Agent.NAIVE) or get(main, Agent.ORDERLY):
        featured = main
    source = "Source: local HAPI FHIR R4, synthetic patients"
    if featured:
        headline = _headline(get(featured, Agent.NAIVE), get(featured, Agent.ORDERLY))
        source += f", scenario “{featured.label}”"
    else:
        headline = _headline(None, None)

    paired = [
        (get(s, Agent.NAIVE), get(s, Agent.ORDERLY))
        for s in SCENARIOS
        if get(s, Agent.NAIVE) and get(s, Agent.ORDERLY)
    ]
    prevented = sum(1 for n, o in paired if n and o and n.orders_created > 1 and o.orders_created == 1)
    cards = [
        StatCard(
            label="Duplicates prevented",
            value=str(prevented) if paired else "—",
            caption="Orders the naive agent would have doubled" if paired
            else "Appears once both agents have run a scenario",
            pending=not paired,
        ),
        *_ledger_cards(ledger_stats),
    ]

    chart: list[ChartRow] = []
    for s in SCENARIOS:
        n, o = get(s, Agent.NAIVE), get(s, Agent.ORDERLY)
        missing = [
            f"{'naive' if a is Agent.NAIVE else 'Orderly'} {_pending_note(s, a, runners)}"
            for a, r in ((Agent.NAIVE, n), (Agent.ORDERLY, o))
            if r is None
        ]
        if len(missing) == 2 and missing[0].split(" ", 1)[1] == missing[1].split(" ", 1)[1]:
            note: str | None = missing[0].split(" ", 1)[1]  # same reason for both sides
        else:
            note = " · ".join(missing) or None
        chart.append(ChartRow(
            scenario=s.key, label=s.label,
            naive=n.orders_created if n else None,
            orderly=o.orders_created if o else None,
            orderly_outcome=o.outcome if o else None,
            note=note,
        ))

    return Summary(
        headline=headline,
        source=source,
        has_results=bool(latest),
        cards=cards,
        chart=chart,
        runs=sorted(latest.values(), key=lambda r: (r.scenario, r.agent)),
    )
