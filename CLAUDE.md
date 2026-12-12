# Orderly

Bringing order to uncertain orders.

Reliable execution and reconciliation for AI agents that write into EMRs.

Note: this project was renamed from "MiraSync". The package, the correlation identifier
system (`urn:orderly:action-id`) and all docs use "orderly".

## The problem

An agent places an order in an EMR (e.g. "MRI, left knee, for Sarah Miller") and then
notifies the patient. Sometimes the EMR saves the order but the response never reaches the
agent (timeout, dropped connection, frozen UI). The agent now doesn't know if the order exists:

- Retry blindly -> possible duplicate medical order.
- Assume success -> the patient may never get the order.
- Give up -> a staff member has to investigate by hand.

Orderly never treats "the agent thinks it worked" as proof. It records every action in a
durable ledger, verifies the result against the EMR's actual state, and only then moves on.
If it can't tell, it asks a human instead of guessing.

## Stack

- Python 3.12, FastAPI, httpx, pydantic, pytest
- SQLite for the action ledger (single file, easy to demo; keep the code DB-agnostic)
- HAPI FHIR R4 server run locally in Docker as the "EMR"
- docker compose for HAPI; the Python services run locally

All data is synthetic. Never use real patient information.

## Architecture

```
scripted agent ──> Orderly engine ──> fault proxy (:8081) ──> HAPI FHIR (:8080/fhir)
                        │
                        ├── action ledger (SQLite)
                        └── human review queue
```

### 1. HAPI FHIR (the EMR)
- `docker-compose.yml` runs `hapiproject/hapi:latest` on port 8080. Base URL: `http://localhost:8080/fhir`.
- `scripts/seed.py` creates synthetic patients (incl. Sarah Miller) and, optionally, a
  "look-alike" order: same patient, same MRI, placed 7 days ago, to test ambiguous matches.

### 2. Fault proxy (`orderly/fault_proxy.py`)
A small FastAPI reverse proxy in front of HAPI. Mode is set via `POST /_faults` or env var.
- `pass`: forward normally.
- `drop_after_commit`: forward the request to HAPI (so the order IS saved), then return a
  timeout / connection error to the caller. This is the main demo scenario.
- `slow_commit`: return a timeout to the caller immediately, and forward to HAPI only after
  N seconds (the order appears late, which tests "don't check too early").
- `fail_before_commit`: return an error without forwarding (nothing saved; retry is safe).

### 3. Orders as FHIR resources
- Order = `ServiceRequest`: status `active`, intent `order`, subject = Patient,
  code = CPT `73721` (MRI lower extremity joint without contrast), bodySite = left knee
  (look up and use the correct SNOMED CT code for laterality), `authoredOn` = now.
- Every order Orderly creates carries a correlation identifier:
  `identifier: [{system: "urn:orderly:action-id", value: <action_id>}]`.
- Patient notification = `Communication` resource referencing the ServiceRequest. It is
  created only after the order is verified.

### 4. Action ledger (`orderly/ledger.py`)
One row per action: id, workflow_id, action_type, payload (JSON), state, attempts,
external_id, evidence (JSON), timestamps.

States:
```
PLANNED -> DISPATCHED -> SUCCEEDED
                      -> OUTCOME_UNKNOWN -> VERIFIED_PRESENT  (treat as success, no retry)
                                         -> VERIFIED_ABSENT   (safe to retry)
                                         -> NEEDS_HUMAN       (ambiguous)
```
The state is written BEFORE each external call, so a crash at any point can be resumed.

### 5. Verification / reconciliation (`orderly/reconcile.py`)
After any non-clean outcome:
1. Search by correlation identifier: `ServiceRequest?identifier=urn:orderly:action-id|<id>`.
   Exactly one hit -> VERIFIED_PRESENT.
2. If the identifier isn't usable (some EMRs drop custom identifiers), fall back to a
   fingerprint: same patient + code + bodySite + authoredOn within the action's time window.
3. Check several times with backoff before concluding "absent" (handles `slow_commit`).
4. Zero hits after all checks -> VERIFIED_ABSENT -> retry.
   More than one hit, or a fingerprint-only match that could be an older legitimate order
   -> NEEDS_HUMAN with the evidence attached.

### 6. Engine (`orderly/engine.py`)
Runs a workflow as ordered steps (create order -> notify patient). Each step goes through the
ledger + verification. On startup it resumes any action not in a terminal state.

### 7. Human review queue
- `GET /review` lists NEEDS_HUMAN actions with evidence (candidate orders, timestamps).
- `POST /review/{id}` with `confirm_present` / `confirm_absent` resolves it and resumes the workflow.

### 8. Naive agent (for comparison)
`orderly/naive_agent.py`: same workflow, but on any error it simply retries. Used in the demo
to show the duplicate.

## Demo (`scripts/demo.py`)
Runs the same scenario twice against a clean patient with `drop_after_commit`:
- Naive agent -> prints "MRI orders for Sarah Miller: 2" (duplicate).
- Orderly -> prints "MRI orders: 1, notifications: 1", plus the ledger trail.
Extra scenarios: `slow_commit`, `fail_before_commit`, look-alike order -> NEEDS_HUMAN, and
crash recovery (kill the engine mid-workflow, restart, it resumes without duplicating).

## Conventions
- Small modules, type hints, pydantic models for payloads.
- Every scenario above has a pytest test (tests run against the Docker HAPI instance).
- `README.md` explains the problem, how to run it, and the design trade-offs
  (correlation identifier vs fingerprint matching, why check before retry, when to escalate).
- Don't add features beyond this spec without asking. Out of scope for now: real EMR vendor
  sandboxes, LLM planning, browser automation, concurrent-edit handling. Keep adapters behind
  an interface so a browser or vendor-API adapter could be added later.

## Build phases
1. Docker HAPI + seed script + a tiny FHIR client (create/search ServiceRequest).
2. Fault proxy with the four modes.
3. Naive agent + demo showing the duplicate.
4. Ledger + engine + reconciliation; demo showing exactly one order.
5. Human review queue + look-alike scenario.
6. Crash recovery, tests for every scenario, README.