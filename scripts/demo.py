"""Run a demo scenario and print what Sarah Miller's record really holds afterwards.

    uv run python -m scripts.demo naive drop_after_commit
    uv run python -m scripts.demo naive pass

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
from orderly.naive_agent import NAIVE_SCENARIOS, run_naive_scenario
from orderly.results import DEFAULT_DB_PATH, ResultStore, ScenarioResult
from orderly.scenarios import SCENARIOS_BY_KEY


def print_result(result: ScenarioResult) -> None:
    print(f"Naive agent · scenario {result.scenario}\n")
    for entry in result.timeline:
        details = ", ".join(f"{k}={v}" for k, v in (entry.evidence or {}).items())
        print(f"  {entry.at:%H:%M:%S}  {entry.state:<24} {details}")
    print()
    print(f"MRI orders for Sarah Miller: {result.orders_created}")
    print(f"Notifications for Sarah Miller: {result.notifications_sent}")
    print("(not counting the 7-day-old look-alike order)")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("agent", choices=["naive"], help="which agent to run (Orderly arrives in phase 4)")
    parser.add_argument("scenario", choices=NAIVE_SCENARIOS)
    parser.add_argument("--proxy-url", default=DEFAULT_PROXY_URL)
    parser.add_argument("--hapi-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--db", default=DEFAULT_DB_PATH, help="where run results are stored")
    args = parser.parse_args(argv)

    try:
        result = run_naive_scenario(args.scenario, proxy_url=args.proxy_url, hapi_url=args.hapi_url)
    except EnvironmentNotReady as exc:
        print(exc, file=sys.stderr)
        return 1
    if args.scenario in SCENARIOS_BY_KEY:
        ResultStore(args.db).record(result)
    print_result(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
