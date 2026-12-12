from __future__ import annotations

import socket
import threading
import time
from collections.abc import Iterator

import pytest
import uvicorn

from orderly.fault_proxy import FaultConfig, create_app
from orderly.fhir_client import DEFAULT_BASE_URL, FhirClient

HAPI_ROOT = DEFAULT_BASE_URL.removesuffix("/fhir")


@pytest.fixture(scope="session")
def client() -> Iterator[FhirClient]:
    """Client for the Docker HAPI instance; skips the test if it isn't running."""
    c = FhirClient()
    if not c.ping():
        pytest.skip(f"HAPI FHIR not reachable at {c.base_url}; run `docker compose up -d`")
    yield c
    c.close()


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="session")
def proxy_url(client: FhirClient) -> Iterator[str]:  # `client` skips if HAPI is down
    """A real fault proxy (uvicorn on a free port, in a thread) in front of HAPI."""
    port = _free_port()
    config = uvicorn.Config(create_app(HAPI_ROOT, FaultConfig()), host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        if time.monotonic() > deadline:
            pytest.fail("fault proxy did not start")
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=10)
