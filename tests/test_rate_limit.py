"""Per-IP rate limit on the endpoints that act on the demo EMR, and the public-demo footer."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from orderly.ledger import Ledger
from orderly.results import ResultStore, ScenarioResult
from orderly.scenarios import SCENARIOS, Agent
from orderly.web.app import create_app
from orderly.web.ratelimit import RateLimiter


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def test_limiter_allows_ten_a_minute_per_address_on_a_sliding_window() -> None:
    clock = Clock()
    limiter = RateLimiter(10, 60.0, clock)
    for _ in range(10):
        assert limiter.hit("203.0.113.1") is None
        clock.t += 1
    assert limiter.hit("203.0.113.1") == pytest.approx(50.0)  # the first hit ages out at t=1060
    assert limiter.hit("203.0.113.2") is None  # other addresses have their own budget
    clock.t = 1060.0
    assert limiter.hit("203.0.113.1") is None
    assert limiter.hit("203.0.113.1") is not None


def test_limiter_forgets_quiet_addresses() -> None:
    clock = Clock()
    limiter = RateLimiter(10, 60.0, clock)
    for i in range(100):
        limiter.hit(f"198.51.100.{i}")
    clock.t += 61
    limiter.hit("203.0.113.9")
    assert list(limiter._hits) == ["203.0.113.9"]


def test_limiter_from_env(monkeypatch) -> None:
    monkeypatch.delenv("ORDERLY_RATE_LIMIT", raising=False)
    assert RateLimiter.from_env().limit == 10
    monkeypatch.setenv("ORDERLY_RATE_LIMIT", "3")
    assert RateLimiter.from_env().limit == 3
    monkeypatch.setenv("ORDERLY_RATE_LIMIT", "0")
    assert RateLimiter.from_env() is None


@pytest.fixture
def web(tmp_path: Path) -> TestClient:
    def fake(scenario: str, agent: Agent):
        return lambda: ScenarioResult(scenario=scenario, agent=agent.value, orders_created=1)

    runners = {(s.key, a): fake(s.key, a) for s in SCENARIOS for a in Agent}
    db = str(tmp_path / "orderly.db")
    app = create_app(store=ResultStore(db), runners=runners, ledger=Ledger(db),
                     fhir_base_url="http://127.0.0.1:9/fhir", rate_limiter=RateLimiter(10))
    return TestClient(app)


def test_the_eleventh_action_in_a_minute_is_refused(web: TestClient) -> None:
    for _ in range(10):
        assert web.post("/api/run", json={"scenario": "slow_commit", "agent": "naive"}).status_code == 200
    # One budget across runs, Run all, resets and review decisions.
    for method, url, body in [
        ("post", "/api/run", {"scenario": "slow_commit", "agent": "naive"}),
        ("post", "/api/run/start", {"scenario": "slow_commit", "agent": "naive"}),
        ("post", "/api/run-all/start", {}),
        ("post", "/api/reset", None),
        ("post", "/api/review/abc", {"decision": "confirm_absent", "resolved_by": "Dana"}),
    ]:
        resp = web.request(method, url, json=body)
        assert resp.status_code == 429, url
        assert resp.json()["detail"].startswith("Too many requests from your address: at most 10")
        assert 1 <= int(resp.headers["Retry-After"]) <= 60
    # Reading is never limited.
    for url in ["/", "/run", "/actions", "/api/summary", "/api/busy", "/api/actions"]:
        assert web.get(url).status_code == 200, url


def test_the_served_app_is_rate_limited_and_test_apps_are_not() -> None:
    from orderly.web import app as served

    assert served.app.state.rate_limiter.limit == 10
    assert create_app(store=ResultStore(":memory:")).state.rate_limiter is None


def test_every_page_says_it_is_a_public_demo_with_synthetic_data(web: TestClient) -> None:
    for url in ["/", "/run", "/actions"]:
        assert "Public demo · synthetic data only." in web.get(url).text
