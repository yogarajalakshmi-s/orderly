"""Orderly's demo dashboard.

    uv run uvicorn orderly.web.app:app --port 8000     # then open http://localhost:8000
"""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from orderly import codes
from orderly.fhir_client import DEFAULT_BASE_URL, FhirClient
from orderly.results import DEFAULT_DB_PATH, ResultStore, ScenarioResult
from orderly.scenarios import AGENT_LABELS, RUNNERS, SCENARIOS, SCENARIOS_BY_KEY, Agent, Runner
from orderly.web.summary import LEDGER_PHASE, REVIEW_PHASE, Summary, build_summary

HERE = Path(__file__).parent
DEMO_PATIENT_MRN = "SYN-0001"  # Sarah Miller

TABS = [("overview", "Overview", "/"), ("run", "Run demo", "/run"),
        ("actions", "Actions", "/actions"), ("review", "Review", "/review")]


class RunRequest(BaseModel):
    scenario: str
    agent: Agent


class ReviewDecision(StrEnum):
    CONFIRM_PRESENT = "confirm_present"
    CONFIRM_ABSENT = "confirm_absent"


class ReviewRequest(BaseModel):
    decision: ReviewDecision


class ResetResult(BaseModel):
    deleted: int
    kept_lookalike: bool
    message: str


class PendingList(BaseModel):
    """A list a later build phase fills. Same shape now and after."""

    available: bool
    phase: int
    items: list[dict[str, Any]]


def create_app(
    store: ResultStore | None = None,
    runners: dict[tuple[str, Agent], Runner] | None = None,
    fhir_base_url: str = DEFAULT_BASE_URL,
) -> FastAPI:
    store = store or ResultStore(DEFAULT_DB_PATH)
    runners = RUNNERS if runners is None else runners
    templates = Jinja2Templates(directory=HERE / "templates")

    app = FastAPI(title="Orderly demo")
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

    def summary() -> Summary:
        return build_summary(store.latest(), runners)

    def page(request: Request, name: str, active: str, **ctx: Any) -> HTMLResponse:
        return templates.TemplateResponse(request, name, {"tabs": TABS, "active": active, **ctx})

    # ---- pages ---------------------------------------------------------------

    @app.get("/", response_class=HTMLResponse)
    def overview(request: Request) -> HTMLResponse:
        s = summary()
        return page(request, "overview.html", "overview", s=s,
                    chart_data=[row.model_dump(mode="json") for row in s.chart])

    @app.get("/run", response_class=HTMLResponse)
    def run_page(request: Request) -> HTMLResponse:
        availability = {
            sc.key: {
                a.value: {"ready": (sc.key, a) in runners, "phase": sc.phase_for(a), "label": AGENT_LABELS[a]}
                for a in Agent
            }
            for sc in SCENARIOS
        }
        return page(request, "run.html", "run", scenarios=SCENARIOS, availability=availability,
                    scenarios_data=[sc.model_dump() for sc in SCENARIOS],
                    runs=[r.model_dump(mode="json") for r in summary().runs])

    @app.get("/actions", response_class=HTMLResponse)
    def actions_page(request: Request) -> HTMLResponse:
        return page(request, "actions.html", "actions", data=get_actions())

    @app.get("/review", response_class=HTMLResponse)
    def review_page(request: Request) -> HTMLResponse:
        return page(request, "review.html", "review", data=get_review())

    # ---- JSON API ------------------------------------------------------------

    @app.get("/api/summary")
    def get_summary() -> Summary:
        return summary()

    @app.post("/api/run")
    def run(req: RunRequest) -> ScenarioResult:
        scenario = SCENARIOS_BY_KEY.get(req.scenario)
        if scenario is None:
            raise HTTPException(404, f"Unknown scenario {req.scenario!r}")
        runner = runners.get((scenario.key, req.agent))
        if runner is None:
            raise HTTPException(
                409,
                f"{AGENT_LABELS[req.agent]} can't run {scenario.label} yet: "
                f"it arrives in build phase {scenario.phase_for(req.agent)}.",
            )
        result = runner()
        store.record(result)
        return result

    @app.post("/api/reset")
    def reset() -> ResetResult:
        """Give the demo patient a clean record again: remove every MRI order on Sarah
        Miller except the seeded look-alike (which the look-alike scenario needs)."""
        try:
            with FhirClient(fhir_base_url) as fhir:
                patients = fhir.find_patients(mrn=DEMO_PATIENT_MRN)
                if len(patients) != 1:
                    raise HTTPException(409, "Demo patient not found. Run `uv run python -m scripts.seed --lookalike`.")
                orders = fhir.search_service_requests(patient_id=patients[0].id)
                to_delete = [o for o in orders if o.identifier(codes.LEGACY_ORDER_SYSTEM) is None]
                for o in to_delete:
                    fhir.delete_service_request(o.id)
        except httpx.HTTPError as exc:
            raise HTTPException(503, f"Can't reach HAPI FHIR at {fhir_base_url} ({exc.__class__.__name__}).") from exc
        kept = len(orders) > len(to_delete)
        n = len(to_delete)
        message = f"Removed {n} order{'s' if n != 1 else ''} from Sarah Miller's record"
        message += " (kept the 7-day-old look-alike)." if kept else "."
        return ResetResult(deleted=n, kept_lookalike=kept, message=message)

    @app.get("/api/actions")
    def get_actions() -> PendingList:
        return PendingList(available=False, phase=LEDGER_PHASE, items=[])

    @app.get("/api/review")
    def get_review() -> PendingList:
        return PendingList(available=False, phase=REVIEW_PHASE, items=[])

    @app.post("/api/review/{action_id}")
    def decide(action_id: str, req: ReviewRequest) -> None:
        raise HTTPException(409, f"The review queue arrives in build phase {REVIEW_PHASE}.")

    return app


app = create_app()
