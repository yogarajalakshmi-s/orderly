"""Run a demo scenario and print what Sarah Miller's record really holds afterwards.

    uv run python -m scripts.demo naive drop_after_commit
    uv run python -m scripts.demo orderly drop_after_commit
    uv run python -m scripts.demo orderly lookalike

Needs HAPI (`docker compose up -d`) and the fault proxy
(`uv run uvicorn orderly.fault_proxy:app --port 8081`). Every run starts by resetting
Sarah's record (the 7-day-old look-alike is kept, and never counted). Results of the five
dashboard scenarios are stored, so the dashboard's Overview shows them too.
"""

from __future__ import annotations

import argparse
import sys

from orderly.demo_env import DEFAULT_PROXY_URL, EnvironmentNotReady
from orderly.fhir_client import DEFAULT_BASE_URL
from orderly.naive_agent import run_naive_scenario
from orderly.orderly_runner import run_orderly_scenario
from orderly.reconcile import CheckPolicy
from orderly.results import DEFAULT_DB_PATH, ResultStore, ScenarioResult
from orderly.scenario_setup import SCENARIO_KEYS
from orderly.scenarios import SCENARIOS_BY_KEY


def print_result(result: ScenarioResult) -> None:
    who = "Naive agent" if result.agent == "naive" else "Orderly"
    label = SCENARIOS_BY_KEY[result.scenario].label if result.scenario in SCENARIOS_BY_KEY else result.scenario
    print(f"{who} · {label} ({result.scenario})\n")
    for entry in result.timeline:
        details = ", ".join(f"{k}={v}" for k, v in (entry.evidence or {}).items())
        print(f"  {entry.at:%H:%M:%S}  {entry.state:<40} {details}")
    print()
    print(f"MRI orders for Sarah Miller: {result.orders_created}")
    print(f"Notifications for Sarah Miller: {result.notifications_sent}")
    print("(not counting the 7-day-old order, or the order placed by hand in the look-alike scenario)")
    if result.outcome == "needs_human":
        print("Outcome: NEEDS_HUMAN. Too close to call, so a person must decide; no notification sent.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("agent", choices=["naive", "orderly"])
    parser.add_argument("scenario", choices=SCENARIO_KEYS)
    parser.add_argument("--proxy-url", default=DEFAULT_PROXY_URL)
    parser.add_argument("--hapi-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--db", default=DEFAULT_DB_PATH, help="SQLite file for run results and the action ledger")
    env_policy = CheckPolicy.from_env()
    parser.add_argument("--checks", type=int, default=env_policy.checks, help="Orderly: checks before deciding 'absent'")
    parser.add_argument("--first-wait", type=float, default=env_policy.first_delay_s, help="Orderly: seconds before check 1")
    parser.add_argument("--backoff", type=float, default=env_policy.factor, help="Orderly: each wait is this many times the last")
    args = parser.parse_args(argv)

    try:
        if args.agent == "naive":
            result = run_naive_scenario(args.scenario, proxy_url=args.proxy_url, hapi_url=args.hapi_url)
        else:
            policy = CheckPolicy(checks=args.checks, first_delay_s=args.first_wait, factor=args.backoff)
            result = run_orderly_scenario(args.scenario, proxy_url=args.proxy_url, hapi_url=args.hapi_url,
                                          ledger_path=args.db, policy=policy)
    except EnvironmentNotReady as exc:
        print(exc, file=sys.stderr)
        return 1
    if args.scenario in SCENARIOS_BY_KEY:
        ResultStore(args.db).record(result)
    print_result(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
