from __future__ import annotations

from collections.abc import Iterator

import pytest

from orderly.fhir_client import FhirClient


@pytest.fixture(scope="session")
def client() -> Iterator[FhirClient]:
    """Client for the Docker HAPI instance; skips the test if it isn't running."""
    c = FhirClient()
    if not c.ping():
        pytest.skip(f"HAPI FHIR not reachable at {c.base_url}; run `docker compose up -d`")
    yield c
    c.close()
