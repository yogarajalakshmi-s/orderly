"""Fault-injecting reverse proxy in front of HAPI FHIR.

    uv run uvicorn orderly.fault_proxy:app --port 8081
    curl -X POST localhost:8081/_faults -H 'content-type: application/json' \\
         -d '{"mode": "drop_after_commit", "times": 1}'

Point a client at http://localhost:8081/fhir instead of http://localhost:8080/fhir.

Modes (applied to writes only: POST, PUT, PATCH, DELETE; reads always pass, so
reconciliation can search through the proxy while a fault is active):

- pass                forward normally.
- drop_after_commit   forward to HAPI and wait for it to commit, then drop the
                      connection: the order IS saved but the caller gets a transport error.
- slow_commit         drop the connection immediately, and forward to HAPI only after
                      delay_s seconds: the order appears late.
- fail_before_commit  answer 503 without forwarding: nothing is saved.

"Drop the connection" means: send response headers, then close the socket before the
body. The caller sees a transport error (httpx.RemoteProtocolError) at once, never an
HTTP response it could mistake for an answer.

`times` limits how many writes are faulted before the proxy reverts to pass
(omit it to fault every write). `strip_identifiers` makes the proxy drop the
`identifier` of every resource written, like an EMR that ignores custom identifiers. Config also comes from env vars at startup:
ORDERLY_UPSTREAM_URL, ORDERLY_FAULT_MODE, ORDERLY_FAULT_DELAY_S, ORDERLY_FAULT_TIMES,
ORDERLY_STRIP_IDENTIFIERS.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from enum import StrEnum
from typing import Any

import httpx
from fastapi import FastAPI, Request, Response
from pydantic import BaseModel, Field
from starlette.types import Receive, Scope, Send

log = logging.getLogger("orderly.fault_proxy")

WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
# Headers that describe one hop or the encoding of the body, so they must not be copied.
HOP_HEADERS = {
    "host", "connection", "keep-alive", "transfer-encoding", "te", "trailer", "upgrade",
    "proxy-authorization", "proxy-authenticate", "content-length", "content-encoding",
}


class FaultMode(StrEnum):
    PASS = "pass"
    DROP_AFTER_COMMIT = "drop_after_commit"
    SLOW_COMMIT = "slow_commit"
    FAIL_BEFORE_COMMIT = "fail_before_commit"


class FaultConfig(BaseModel):
    mode: FaultMode = FaultMode.PASS
    delay_s: float = Field(default=5.0, ge=0, description="slow_commit: seconds before forwarding")
    times: int | None = Field(default=None, ge=1, description="writes to fault, then revert to pass")
    strip_identifiers: bool = Field(
        default=False,
        description="drop `identifier` from every resource written, like an EMR that ignores "
        "custom identifiers. Independent of mode and `times`: stays on until reconfigured.",
    )

    @classmethod
    def from_env(cls) -> FaultConfig:
        times = os.environ.get("ORDERLY_FAULT_TIMES")
        return cls(
            mode=FaultMode(os.environ.get("ORDERLY_FAULT_MODE", "pass")),
            delay_s=float(os.environ.get("ORDERLY_FAULT_DELAY_S", "5")),
            times=int(times) if times else None,
            strip_identifiers=os.environ.get("ORDERLY_STRIP_IDENTIFIERS", "") in {"1", "true", "yes"},
        )


class FaultState(BaseModel):
    """What GET/POST /_faults return."""

    mode: FaultMode
    delay_s: float
    remaining: int | None
    faulted_writes: int
    strip_identifiers: bool
    pending_forwards: int  # slow_commit writes not yet completed in HAPI


class DropConnection(Exception):
    """Raised after the response has started, which makes uvicorn close the socket."""


class DroppedResponse(Response):
    """Starts a response, then aborts it: the caller never gets a complete answer."""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # 504 only labels the access log; the caller never gets a usable response.
        await send({"type": "http.response.start", "status": 504, "headers": [(b"content-length", b"1024")]})
        raise DropConnection("fault proxy dropped the connection")


class _HideDropTracebacks(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        exc = record.exc_info[1] if record.exc_info else None
        return not isinstance(exc, DropConnection)


def _operation_outcome(status: int, text: str) -> Response:
    body = {
        "resourceType": "OperationOutcome",
        "issue": [{"severity": "error", "code": "transient", "diagnostics": text}],
    }
    return Response(json.dumps(body), status_code=status, media_type="application/fhir+json")


def _strip_identifiers(body: bytes) -> bytes:
    """Remove the top-level `identifier` of a JSON resource; anything else passes untouched."""
    try:
        resource = json.loads(body)
    except ValueError:
        return body
    if isinstance(resource, dict) and "identifier" in resource:
        del resource["identifier"]
        return json.dumps(resource).encode()
    return body


class _Proxy:
    def __init__(self, upstream: str, config: FaultConfig, http: httpx.AsyncClient | None) -> None:
        self.upstream = upstream.rstrip("/")
        self.config = config
        self.remaining = config.times
        self.faulted_writes = 0
        self._http = http
        self._background: set[asyncio.Task[Any]] = set()

    @property
    def http(self) -> httpx.AsyncClient:
        assert self._http is not None, "proxy not started"
        return self._http

    def state(self) -> FaultState:
        return FaultState(
            mode=self.config.mode, delay_s=self.config.delay_s,
            remaining=self.remaining, faulted_writes=self.faulted_writes,
            strip_identifiers=self.config.strip_identifiers,
            pending_forwards=len(self._background),
        )

    def configure(self, config: FaultConfig) -> None:
        self.config = config
        self.remaining = config.times

    def _take_fault(self, method: str) -> FaultMode:
        """The mode to apply to this request, consuming one use of `times`."""
        if method not in WRITE_METHODS or self.config.mode is FaultMode.PASS:
            return FaultMode.PASS
        mode = self.config.mode
        self.faulted_writes += 1
        if self.remaining is not None:
            self.remaining -= 1
            if self.remaining == 0:
                self.configure(FaultConfig(
                    mode=FaultMode.PASS, delay_s=self.config.delay_s,
                    strip_identifiers=self.config.strip_identifiers,
                ))
        return mode

    async def _forward(self, method: str, path: str, query: bytes, headers: dict[str, str], body: bytes) -> httpx.Response:
        url = f"{self.upstream}/{path}" + (f"?{query.decode()}" if query else "")
        return await self.http.request(method, url, headers=headers, content=body)

    async def _forward_later(self, delay_s: float, *args: Any) -> None:
        await asyncio.sleep(delay_s)
        try:
            resp = await self._forward(*args)
            log.info("slow_commit: forwarded %s /%s after %.1fs -> %s", args[0], args[1], delay_s, resp.status_code)
        except httpx.HTTPError:
            log.exception("slow_commit: delayed forward failed")

    def _to_client(self, resp: httpx.Response, proxy_base: str) -> Response:
        headers = {k: v for k, v in resp.headers.items() if k.lower() not in HOP_HEADERS}
        # Keep the caller on the proxy when HAPI points at a resource.
        for name in ("location", "content-location"):
            if name in headers:
                headers[name] = headers[name].replace(self.upstream, proxy_base)
        return Response(resp.content, status_code=resp.status_code, headers=headers)

    async def handle(self, request: Request, path: str) -> Response:
        body = await request.body()
        if self.config.strip_identifiers and request.method in WRITE_METHODS:
            body = _strip_identifiers(body)
        headers = {k: v for k, v in request.headers.items() if k.lower() not in HOP_HEADERS}
        args = (request.method, path, request.url.query.encode(), headers, body)
        mode = self._take_fault(request.method)
        if mode is not FaultMode.PASS:
            log.warning("fault %s on %s /%s", mode, request.method, path)

        match mode:
            case FaultMode.FAIL_BEFORE_COMMIT:
                return _operation_outcome(503, "fault proxy: fail_before_commit (request not forwarded)")
            case FaultMode.SLOW_COMMIT:
                task = asyncio.create_task(self._forward_later(self.config.delay_s, *args))
                self._background.add(task)
                task.add_done_callback(self._background.discard)
                return DroppedResponse()
            case FaultMode.DROP_AFTER_COMMIT:
                await self._forward(*args)  # HAPI has committed once this returns
                return DroppedResponse()
            case _:
                return self._to_client(await self._forward(*args), str(request.base_url).rstrip("/"))

    async def drain(self) -> None:
        """Wait for pending slow_commit forwards (used on shutdown)."""
        if self._background:
            await asyncio.gather(*self._background, return_exceptions=True)


def create_app(upstream: str | None = None, config: FaultConfig | None = None) -> FastAPI:
    proxy = _Proxy(
        upstream or os.environ.get("ORDERLY_UPSTREAM_URL", "http://localhost:8080"),
        config or FaultConfig.from_env(),
        http=None,
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI):  # type: ignore[no-untyped-def]
        logging.getLogger("uvicorn.error").addFilter(_HideDropTracebacks())
        async with httpx.AsyncClient(timeout=30.0) as http:
            proxy._http = http
            yield
            await proxy.drain()

    app = FastAPI(title="Orderly fault proxy", lifespan=lifespan)
    app.state.proxy = proxy

    @app.get("/_faults")
    async def get_faults() -> FaultState:
        return proxy.state()

    @app.post("/_faults")
    async def set_faults(config: FaultConfig) -> FaultState:
        proxy.configure(config)
        log.warning("fault mode set: %s", config)
        return proxy.state()

    @app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
    async def forward(request: Request, path: str) -> Response:
        return await proxy.handle(request, path)

    return app


app = create_app()
