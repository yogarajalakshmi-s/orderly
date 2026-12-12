"""Orderly's demo dashboard.

    uv run uvicorn orderly.web.app:app --port 8000     # then open http://localhost:8000
"""

from __future__ import annotations

import inspect
import threading
import uuid
from datetime import datetime
from pathlib import Path
from collections.abc import Callable
from typing import Any

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from orderly.demo_env import DEFAULT_PROXY_URL, EnvironmentNotReady, reset_demo_patient
from orderly.engine import Engine
from orderly.fhir_client import DEFAULT_BASE_URL, FhirClient
from orderly.progress import RunProgress
from orderly.reconcile import CheckPolicy
from orderly.results import DEFAULT_DB_PATH, ResultStore, ScenarioResult, TimelineEntry
from orderly.scenarios import AGENT_LABELS, RUNNERS, SCENARIOS, SCENARIOS_BY_KEY, Agent, Runner
from orderly.ledger import Action, ActionType, Ledger, WorkflowStatus
from orderly.review import Decision, Resolution, ReviewError, pending_reviews, resolve
from orderly.web.busy import EmrLock
from orderly.web.ratelimit import RateLimiter
from orderly.web.summary import REVIEW_PHASE, Summary, build_summary

HERE = Path(__file__).parent

TABS = [("overview", "Overview", "/"), ("run", "Run demo", "/run"),
        ("actions", "Actions", "/actions"), ("review", "Review", "/review")]


class RunRequest(BaseModel):
    scenario: str
    agent: Agent
    checks: CheckPolicy | None = None  # Orderly's verification checks; default from env


class RunStatus(BaseModel):
    """GET /api/run/{run_id}: a run's progress, polled by the Run demo page."""

    run_id: str
    scenario: str
    agent: Agent
    status: str  # "running", "done" or "error"
    timeline: list[TimelineEntry]
    waiting: str | None = None  # e.g. "Waiting 2s before check 3 of 4…"
    result: ScenarioResult | None = None
    error: str | None = None


class RunAllRequest(BaseModel):
    checks: CheckPolicy | None = None


class RunAllStatus(BaseModel):
    """GET /api/run-all/{batch_id}: Run all's progress. `current` is the step running now."""

    batch_id: str
    status: str  # "running", "done" or "error"
    step: int  # 1-based; the step running now, or the last one
    total: int
    current: RunStatus | None
    results: list[ScenarioResult]  # finished steps, in order
    needs_person: int
    error: str | None = None


class BusyStatus(BaseModel):
    busy: bool
    what: str | None
    message: str | None


class _Job:
    def __init__(self, run_id: str, req: RunRequest) -> None:
        self.run_id, self.req = run_id, req
        self.progress = RunProgress()
        self.result: ScenarioResult | None = None
        self.error: str | None = None
        self.done = threading.Event()

    def status(self) -> RunStatus:
        finished = self.done.is_set()
        return RunStatus(
            run_id=self.run_id, scenario=self.req.scenario, agent=self.req.agent,
            status="error" if self.error else "done" if finished else "running",
            timeline=self.result.timeline if self.result else self.progress.timeline(),
            waiting=None if finished else self.progress.waiting(),
            result=self.result, error=self.error,
        )


def _call_runner(runner: Runner, policy: CheckPolicy | None, progress: RunProgress | None) -> ScenarioResult:
    """Pass `policy` and `progress` only to runners that take them (the naive agent has
    no checks; test fakes take nothing)."""
    params = inspect.signature(runner).parameters
    kwargs: dict[str, Any] = {}
    if policy is not None and "policy" in params:
        kwargs["policy"] = policy
    if progress is not None and "progress" in params:
        kwargs["progress"] = progress
    return runner(**kwargs)


class ReviewRequest(BaseModel):
    decision: Decision  # confirm_present = "This is ours", confirm_absent = "Not ours"
    resolved_by: str = Field(min_length=1, max_length=80, description="who is deciding")
    candidate: str | None = Field(default=None, description='confirm_present: e.g. "ServiceRequest/123"')


class ResetResult(BaseModel):
    deleted_orders: int
    deleted_notifications: int
    message: str


ACTION_LABELS = {ActionType.CREATE_ORDER: "Place MRI order", ActionType.NOTIFY_PATIENT: "Notify patient"}


class ActionRow(BaseModel):
    time: datetime
    workflow: str
    action: str
    state: str
    attempts: int
    fhir_id: str | None
    decided_by: str | None = None  # e.g. "Dana · This is ours"
    decided_at: datetime | None = None


DECISION_LABELS = {"confirm_present": "This is ours", "confirm_absent": "Not ours"}


def _current_outcome(ledger: Ledger, workflow_id: str, stored: str | None) -> str | None:
    try:
        wf = ledger.workflow(workflow_id)
    except KeyError:
        return stored
    if wf.status is WorkflowStatus.BLOCKED:
        return "needs_human"
    if ledger.decisions([a.id for a in ledger.actions(workflow_id=workflow_id)]):
        return "decided_by_person"
    return stored


def _fhir_ref(action: Action) -> str | None:
    if not action.external_id:
        return None
    kind = "ServiceRequest" if action.action_type is ActionType.CREATE_ORDER else "Communication"
    return f"{kind}/{action.external_id}"


class PendingList(BaseModel):
    """A list a later build phase fills. Same shape now and after."""

    available: bool
    phase: int
    items: list[dict[str, Any]]


def create_app(
    store: ResultStore | None = None,
    runners: dict[tuple[str, Agent], Runner] | None = None,
    fhir_base_url: str = DEFAULT_BASE_URL,
    ledger: Ledger | None = None,
    emr_url: str | None = None,
    rate_limiter: RateLimiter | None = None,
) -> FastAPI:
    """`emr_url` is where Orderly writes when resuming after a review: through the fault
    proxy by default, like every other Orderly write. `rate_limiter` limits runs, Run all,
    resets and review decisions per address (off unless given; the served app turns it on)."""
    emr_url = emr_url or f"{DEFAULT_PROXY_URL}/fhir"
    emr_lock = EmrLock()  # one run, Run all, reset or review decision at a time
    store = store or ResultStore(DEFAULT_DB_PATH)
    ledger = ledger or Ledger(DEFAULT_DB_PATH)
    runners = RUNNERS if runners is None else runners
    templates = Jinja2Templates(directory=HERE / "templates")

    app = FastAPI(title="Orderly demo")
    app.state.emr_lock = emr_lock
    app.state.rate_limiter = rate_limiter
    limited = [Depends(rate_limiter.dependency)] if rate_limiter else []
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

    def summary() -> Summary:
        latest = store.latest()
        # A run's stored outcome is a snapshot; a review decided since then changes it.
        for key, r in latest.items():
            if key[1] == Agent.ORDERLY and r.workflow_id:
                latest[key] = r.model_copy(update={"outcome": _current_outcome(ledger, r.workflow_id, r.outcome)})
        orderly_runs = [r.workflow_id for (_, agent), r in latest.items() if agent == Agent.ORDERLY and r.workflow_id]
        stats = ledger.stats(orderly_runs) if orderly_runs else None
        return build_summary(latest, runners, stats)

    def page(request: Request, name: str, active: str, **ctx: Any) -> HTMLResponse:
        return templates.TemplateResponse(request, name, {"tabs": TABS, "active": active, **ctx})

    # ---- pages ---------------------------------------------------------------

    @app.get("/", response_class=HTMLResponse)
    def overview(request: Request) -> HTMLResponse:
        s = summary()
        return page(request, "overview.html", "overview", s=s,
                    chart_data=[row.model_dump(mode="json", exclude={"note"}) for row in s.chart])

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
                    default_checks=CheckPolicy.from_env().model_dump(),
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

    jobs: dict[str, _Job] = {}
    jobs_lock = threading.Lock()
    batch_runs: dict[str, Callable[[], RunAllStatus]] = {}

    def busy() -> HTTPException:
        return HTTPException(409, emr_lock.busy_message())

    def what(req: RunRequest) -> str:
        return f"“{SCENARIOS_BY_KEY[req.scenario].label}” with {AGENT_LABELS[req.agent]}"

    def register(job: _Job) -> None:
        with jobs_lock:
            jobs[job.run_id] = job
            for old in list(jobs)[:-50]:  # keep the last 50
                jobs.pop(old)

    def execute(job: _Job, runner: Runner) -> None:
        """Run one job to the end; errors are kept on the job, shown on the page."""
        try:
            job.result = _call_runner(runner, job.req.checks, job.progress)
            store.record(job.result)
        except EnvironmentNotReady as exc:
            job.error = str(exc)
        except Exception as exc:  # shown on the page instead of vanishing in a thread
            job.error = f"The run failed: {type(exc).__name__}: {exc}"
        finally:
            job.done.set()

    def runner_for(req: RunRequest) -> Runner:
        scenario = SCENARIOS_BY_KEY.get(req.scenario)
        if scenario is None:
            raise HTTPException(404, f"Unknown scenario {req.scenario!r}")
        runner = runners.get((scenario.key, req.agent))
        if runner is None:
            raise HTTPException(
                409,
                f"{AGENT_LABELS[req.agent]} can't run “{scenario.label}” yet: "
                f"it arrives in build phase {scenario.phase_for(req.agent)}.",
            )
        return runner

    @app.post("/api/run", dependencies=limited)
    def run(req: RunRequest) -> ScenarioResult:
        """Run and wait for the result (scripts and tests)."""
        runner = runner_for(req)
        if not emr_lock.try_acquire(what(req)):
            raise busy()
        try:
            result = _call_runner(runner, req.checks, None)
        except EnvironmentNotReady as exc:
            raise HTTPException(503, str(exc)) from exc
        finally:
            emr_lock.release()
        store.record(result)
        return result

    @app.post("/api/run/start", dependencies=limited)
    def start_run(req: RunRequest) -> RunStatus:
        """Start a run in the background; poll GET /api/run/{run_id} to watch it."""
        runner = runner_for(req)
        if not emr_lock.try_acquire(what(req)):
            raise busy()
        job = _Job(str(uuid.uuid4()), req)
        register(job)

        def work() -> None:
            try:
                execute(job, runner)
            finally:
                emr_lock.release()

        threading.Thread(target=work, daemon=True, name=f"run-{job.run_id[:8]}").start()
        return job.status()

    def run_all_plan(checks: CheckPolicy | None) -> list[RunRequest]:
        """Every scenario, naive then Orderly. The look-alike goes last: each run resets
        Sarah's record, which would wipe the orders its review card shows."""
        keys = [sc.key for sc in SCENARIOS if sc.key != "lookalike"]
        keys += [sc.key for sc in SCENARIOS if sc.key == "lookalike"]
        return [RunRequest(scenario=k, agent=a, checks=checks if a is Agent.ORDERLY else None)
                for k in keys for a in (Agent.NAIVE, Agent.ORDERLY) if (k, a) in runners]

    @app.post("/api/run-all/start", dependencies=limited)
    def start_run_all(req: RunAllRequest) -> RunAllStatus:
        """Run every scenario with both agents, holding the lock from first step to last,
        so no other visitor's run can slip in between. Poll GET /api/run-all/{batch_id}."""
        plan = run_all_plan(req.checks)
        if not plan:
            raise HTTPException(409, "No scenario can run yet.")
        if not emr_lock.try_acquire(f"Run all scenarios, step 1 of {len(plan)}: {what(plan[0])}"):
            raise busy()
        batch_id = str(uuid.uuid4())
        state = {"step": 1, "job": None, "results": [], "error": None, "done": False}

        def status() -> RunAllStatus:
            results: list[ScenarioResult] = list(state["results"])
            job: _Job | None = state["job"]
            return RunAllStatus(
                batch_id=batch_id,
                status="error" if state["error"] else "done" if state["done"] else "running",
                step=state["step"], total=len(plan),
                current=job.status() if job else None,
                results=results,
                needs_person=sum(r.outcome == "needs_human" for r in results),
                error=state["error"],
            )

        def work() -> None:
            try:
                for i, step in enumerate(plan, start=1):
                    emr_lock.describe(f"Run all scenarios, step {i} of {len(plan)}: {what(step)}")
                    job = _Job(str(uuid.uuid4()), step)
                    register(job)
                    state["step"], state["job"] = i, job
                    execute(job, runners[(step.scenario, step.agent)])
                    if job.error:
                        state["error"] = f"Step {i} of {len(plan)} ({what(step)}) failed: {job.error}"
                        return
                    state["results"].append(job.result)
            finally:
                state["done"] = True
                emr_lock.release()

        batch_runs[batch_id] = status
        for old in list(batch_runs)[:-10]:
            batch_runs.pop(old)
        threading.Thread(target=work, daemon=True, name=f"run-all-{batch_id[:8]}").start()
        return status()

    @app.get("/api/run-all/{batch_id}")
    def run_all_status(batch_id: str) -> RunAllStatus:
        status = batch_runs.get(batch_id)
        if status is None:
            raise HTTPException(404, "Unknown Run all")
        return status()

    @app.get("/api/busy")
    def get_busy() -> BusyStatus:
        holder = emr_lock.holder
        return BusyStatus(busy=holder is not None, what=holder, message=emr_lock.busy_message() if holder else None)

    @app.get("/api/run/{run_id}")
    def run_status(run_id: str) -> RunStatus:
        job = jobs.get(run_id)
        if job is None:
            raise HTTPException(404, "Unknown run")
        return job.status()

    @app.post("/api/reset", dependencies=limited)
    def reset() -> ResetResult:
        """Give Sarah Miller a clean record: remove her notifications and MRI orders,
        keeping the 7-day-old look-alike (which the look-alike scenario needs)."""
        if not emr_lock.try_acquire("a reset of Sarah Miller's record"):
            raise busy()
        try:
            with FhirClient(fhir_base_url) as fhir:
                report = reset_demo_patient(fhir)
            ledger.abandon_unfinished("reset: the patient's record was cleared")
        except EnvironmentNotReady as exc:
            raise HTTPException(503, str(exc)) from exc
        except httpx.HTTPError as exc:
            raise HTTPException(503, f"Can't reach HAPI FHIR at {fhir_base_url} ({exc.__class__.__name__}).") from exc
        finally:
            emr_lock.release()
        o, n = report.deleted_orders, report.deleted_notifications
        message = (f"Removed {o} order{'s' if o != 1 else ''} and {n} notification{'s' if n != 1 else ''} "
                   "from Sarah Miller's record (kept the 7-day-old look-alike).")
        return ResetResult(deleted_orders=o, deleted_notifications=n, message=message)

    @app.get("/api/actions")
    def get_actions() -> PendingList:
        actions = ledger.actions(limit=200)
        decisions = ledger.decisions([a.id for a in actions])
        rows = []
        for a in actions:
            d = decisions.get(a.id)
            rows.append(ActionRow(
                time=a.updated_at, workflow=a.workflow_id[:8], action=ACTION_LABELS[a.action_type],
                state=a.state.value, attempts=a.attempts, fhir_id=_fhir_ref(a),
                decided_by=f"{d.resolved_by} · {DECISION_LABELS[d.decision]}" if d else None,
                decided_at=d.resolved_at if d else None,
            ).model_dump(mode="json"))
        return PendingList(available=True, phase=4, items=rows)

    @app.get("/api/review")
    def get_review() -> PendingList:
        with FhirClient(fhir_base_url) as hapi:
            items = pending_reviews(ledger, hapi)
        return PendingList(available=True, phase=REVIEW_PHASE, items=[i.model_dump(mode="json") for i in items])

    @app.post("/api/review/{action_id}", dependencies=limited)
    def decide(action_id: str, req: ReviewRequest) -> Resolution:
        # It writes through the fault proxy, so it can't share the EMR with a run.
        if not emr_lock.try_acquire("a review decision"):
            raise busy()
        with FhirClient(emr_url, timeout=10.0) as emr:
            factory = lambda **kw: Engine(ledger, emr, backoff=CheckPolicy.from_env().delays(), **kw)  # noqa: E731
            try:
                return resolve(ledger, factory, action_id, req.decision, req.resolved_by, req.candidate)
            except ReviewError as exc:
                raise HTTPException(exc.status, str(exc)) from exc
            except httpx.HTTPError as exc:
                raise HTTPException(503, f"Can't reach the EMR at {emr_url} ({type(exc).__name__}). "
                                         "Is the fault proxy running?") from exc
            finally:
                emr_lock.release()

    return app


app = create_app(rate_limiter=RateLimiter.from_env())
