from __future__ import annotations

import asyncio
import hmac
import time
from collections import OrderedDict, deque
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from typing import AsyncIterator
from uuid import UUID, uuid4

import anyio
import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import RedirectResponse, StreamingResponse

from .hosted_adapters import (
    AuthorizedFile,
    PostgresAuthorizer,
    SignedDownloadStorage,
    verify_fixture_metadata,
)
from .hosted_config import HostedSettings
from .process_metrics import ProcessSampler, container_limits

CHUNK_BYTES = 64 * 1024
MAX_DOWNLOADS_PER_CANDIDATE = 26
MAX_RESERVED_BYTES_PER_CANDIDATE = 26 * 50_000_000
MAX_IN_FLIGHT_PER_CANDIDATE = 15
MAX_REQUESTS_PER_MINUTE = 120
MAX_REQUESTS_PER_PROCESS = 256
MAX_ADMITTED_REQUESTS = 32
MAX_TIMING_RECORDS = 128


@dataclass
class HostedTiming:
    request_id: str
    candidate: str
    authorization_seconds: float
    signing_seconds: float = 0.0
    upstream_connection_seconds: float | None = None
    first_byte_seconds: float | None = None
    total_download_seconds: float | None = None
    bytes_sent: int = 0
    completed: bool = False
    upstream_closed: bool = False
    transfer_expires_at: str | None = None
    signed_url_expires_in_seconds: int | None = None


class ProcessBudget:
    """Defense in depth only; one Render instance/worker is still required."""

    def __init__(self, size_bytes: int, run_gate=None) -> None:
        self.size_bytes = size_bytes
        self.run_gate = run_gate
        self._lock = asyncio.Lock()
        self.attempts = {"a": 0, "b": 0}
        self.reserved_bytes = {"a": 0, "b": 0}
        self.in_flight = {"a": 0, "b": 0}

    async def reserve(
        self, candidate: str, run_id: str | None = None
    ) -> DownloadReservation:
        if self.run_gate is not None:
            await self.run_gate.claim(run_id)
        async with self._lock:
            if self.in_flight[candidate] >= MAX_IN_FLIGHT_PER_CANDIDATE:
                raise HTTPException(429, "Candidate concurrency cap reached")
            if self.attempts[candidate] >= MAX_DOWNLOADS_PER_CANDIDATE:
                raise HTTPException(429, "Candidate download attempt cap reached")
            if (
                self.reserved_bytes[candidate] + self.size_bytes
                > MAX_RESERVED_BYTES_PER_CANDIDATE
            ):
                raise HTTPException(429, "Candidate reserved byte cap reached")
            # Only a successful reservation consumes attempts and bytes. Later
            # signing/streaming failures do not refund that consumption.
            self.attempts[candidate] += 1
            self.reserved_bytes[candidate] += self.size_bytes
            self.in_flight[candidate] += 1
            return DownloadReservation(self, candidate)

    async def _release(self, candidate: str) -> None:
        async with self._lock:
            if self.in_flight[candidate] <= 0:
                raise RuntimeError("Download reservation accounting mismatch")
            self.in_flight[candidate] -= 1


class DownloadReservation:
    """One successful reservation owns one idempotent, cancellation-safe release."""

    def __init__(self, budget: ProcessBudget, candidate: str) -> None:
        self.budget = budget
        self.candidate = candidate
        self._released = False
        self._lock = asyncio.Lock()

    async def release(self) -> None:
        with anyio.CancelScope(shield=True):
            async with self._lock:
                if not self._released:
                    await self.budget._release(self.candidate)
                    self._released = True


class RequestAdmission:
    """Process-local HTTP resource admission, separate from download slots."""

    def __init__(self, clock=time.monotonic) -> None:
        self.clock = clock
        self.recent = deque()
        self.total = 0
        self.active = 0
        self.lock = asyncio.Lock()

    async def enter(self) -> None:
        async with self.lock:
            now = self.clock()
            while self.recent and now - self.recent[0] >= 60:
                self.recent.popleft()
            if (
                self.total >= MAX_REQUESTS_PER_PROCESS
                or len(self.recent) >= MAX_REQUESTS_PER_MINUTE
                or self.active >= MAX_ADMITTED_REQUESTS
            ):
                raise HTTPException(429, "Benchmark request admission limit reached")
            self.recent.append(now)
            self.total += 1
            self.active += 1

    async def leave(self) -> None:
        with anyio.CancelScope(shield=True):
            async with self.lock:
                self.active -= 1


class SingleRunGate:
    """Process-lifetime admission lock; it is not a durable/global quota."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._run_id: str | None = None

    async def claim(self, run_id: str | None) -> None:
        try:
            normalized = str(UUID(run_id or ""))
        except ValueError as exc:
            raise HTTPException(400, "A valid benchmark run ID is required") from exc
        async with self._lock:
            if self._run_id is None:
                self._run_id = normalized
            elif self._run_id != normalized:
                raise HTTPException(
                    409, "Another benchmark run already owns this process"
                )


async def require_benchmark_auth(request: Request):
    settings: HostedSettings = request.app.state.settings
    supplied = request.headers.get("authorization", "")
    prefix = "Bearer "
    if not supplied.startswith(prefix) or not hmac.compare_digest(
        supplied[len(prefix) :], settings.auth_token
    ):
        raise HTTPException(401, "Benchmark authentication required")
    admission = request.app.state.admission
    await admission.enter()
    try:
        yield
    finally:
        await admission.leave()


async def _make_gateway_response(
    upstream: httpx.Response,
    timing: HostedTiming,
    candidate: str,
    budget: ProcessBudget,
    response_factory=None,
    reservation: DownloadReservation | None = None,
) -> StreamingResponse:
    started = time.perf_counter()
    if reservation is None:
        raise RuntimeError("Gateway response requires an owned reservation")
    cleanup_lock = asyncio.Lock()
    closed = False

    async def cleanup() -> None:
        nonlocal closed
        with anyio.CancelScope(shield=True):
            async with cleanup_lock:
                if closed:
                    return
                try:
                    await upstream.aclose()
                    timing.upstream_closed = True
                finally:
                    closed = True
                    await reservation.release()

    async def body() -> AsyncIterator[bytes]:
        first = True
        try:
            try:
                async for chunk in upstream.aiter_bytes(chunk_size=CHUNK_BYTES):
                    if first:
                        timing.first_byte_seconds = time.perf_counter() - started
                        first = False
                    timing.bytes_sent += len(chunk)
                    yield chunk
            except httpx.HTTPError:
                raise RuntimeError("Benchmark upstream stream failed") from None
            timing.completed = True
        finally:
            timing.total_download_seconds = time.perf_counter() - started
            await cleanup()

    class ManagedStreamingResponse(StreamingResponse):
        async def __call__(self, scope, receive, send) -> None:
            try:
                await super().__call__(scope, receive, send)
            finally:
                await cleanup()

    try:
        factory = response_factory or ManagedStreamingResponse
        return factory(
            body(),
            status_code=200,
            media_type="application/octet-stream",
            headers={
                "Content-Length": str(upstream.headers.get("content-length", "")),
                "X-Benchmark-Request-ID": timing.request_id,
                "X-Benchmark-Signed-URL-TTL": str(timing.signed_url_expires_in_seconds),
            },
        )
    except BaseException:
        # Covers response construction failure before the downstream body starts.
        await cleanup()
        raise


def create_hosted_app(
    *,
    settings: HostedSettings | None = None,
    authorizer: PostgresAuthorizer | None = None,
    storage: SignedDownloadStorage | None = None,
    upstream_client: httpx.AsyncClient | None = None,
    response_factory=None,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        active_settings = settings or HostedSettings.from_env()
        active_authorizer = authorizer or PostgresAuthorizer(active_settings)
        active_storage = storage or SignedDownloadStorage(active_settings)
        try:
            active_authorizer.verify_identity()
            if hasattr(active_storage, "verify_private_bucket"):
                await active_storage.verify_private_bucket()
        except Exception:
            raise RuntimeError(
                "Benchmark development-project identity check failed"
            ) from None
        app.state.settings = active_settings
        app.state.authorizer = active_authorizer
        app.state.storage = active_storage
        app.state.run_gate = SingleRunGate()
        app.state.budget = ProcessBudget(
            active_settings.fixture_size_bytes, app.state.run_gate
        )
        app.state.expiry_budget_b = ProcessBudget(
            active_settings.fixture_size_bytes, app.state.run_gate
        )
        app.state.timings = OrderedDict()
        app.state.admission = RequestAdmission()
        app.state.upstream_client = upstream_client or httpx.AsyncClient(
            timeout=httpx.Timeout(120.0, connect=10.0),
            follow_redirects=False,
        )
        app.state.owns_storage = storage is None
        app.state.owns_upstream = upstream_client is None
        sampler_task = None
        app.state.process_sampler = ProcessSampler()
        app.state.container_limits = container_limits()
        try:
            sampler_task = app.state.process_sampler.start()
            yield
        finally:
            if sampler_task is not None:
                sampler_task.cancel()
                try:
                    await sampler_task
                except asyncio.CancelledError:
                    pass
            if app.state.owns_upstream:
                await app.state.upstream_client.aclose()
            if app.state.owns_storage:
                await app.state.storage.close()

    app = FastAPI(
        title="DropLink isolated hosted download benchmark",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.response_factory = response_factory
    auth = [Depends(require_benchmark_auth)]

    async def authorize(
        request: Request,
        code: str,
        file_id: str,
        candidate: str,
        expiry_fixture=None,
    ) -> tuple[AuthorizedFile, HostedTiming]:
        settings: HostedSettings = request.app.state.settings
        if expiry_fixture is None and (
            code != settings.fixture_code or file_id != settings.fixture_file_id
        ):
            raise HTTPException(404, "Transfer unavailable")
        if expiry_fixture is not None and (
            code != expiry_fixture.code or file_id != expiry_fixture.file_id
        ):
            raise HTTPException(404, "Transfer unavailable")
        started = time.perf_counter()
        try:
            authorized = await asyncio.to_thread(
                request.app.state.authorizer.authorize, code, file_id
            )
        except Exception:
            raise HTTPException(
                503, "Benchmark authorization service unavailable"
            ) from None
        authorization_seconds = time.perf_counter() - started
        if authorized is None:
            raise HTTPException(404, "Transfer unavailable")
        try:
            if expiry_fixture is None:
                verify_fixture_metadata(settings, authorized)
            else:
                from .hosted_adapters import verify_expiry_fixture

                verify_expiry_fixture(expiry_fixture, authorized)
        except RuntimeError as exc:
            raise HTTPException(404, "Transfer unavailable") from exc
        timing = HostedTiming(
            request_id=str(uuid4()),
            candidate=candidate,
            authorization_seconds=authorization_seconds,
            transfer_expires_at=authorized.expires_at.isoformat(),
        )
        timings = request.app.state.timings
        while len(timings) >= MAX_TIMING_RECORDS:
            timings.popitem(last=False)
        timings[timing.request_id] = timing
        return authorized, timing

    async def sign(
        request: Request, authorized: AuthorizedFile, timing: HostedTiming
    ) -> str:
        started = time.perf_counter()
        url, ttl = await request.app.state.storage.create_signed_download_url(
            authorized.object_key, authorized.remaining_ttl_seconds
        )
        timing.signing_seconds = time.perf_counter() - started
        timing.signed_url_expires_in_seconds = ttl
        return url

    @app.get("/candidate-a/{code}/files/{file_id}", dependencies=auth)
    async def candidate_a(
        code: str, file_id: str, request: Request
    ) -> RedirectResponse:
        authorized, timing = await authorize(request, code, file_id, "a")
        reservation = await request.app.state.budget.reserve(
            "a", request.headers.get("x-benchmark-run-id")
        )
        try:
            signed_url = await sign(request, authorized, timing)
        except asyncio.CancelledError:
            await reservation.release()
            raise
        except Exception:
            await reservation.release()
            raise HTTPException(502, "Benchmark Storage signing failed") from None
        # Never log the URL. Candidate A reservation is not refunded because
        # the service cannot observe the browser's eventual download result.
        await reservation.release()
        return RedirectResponse(
            signed_url,
            status_code=307,
            headers={
                "X-Benchmark-Request-ID": timing.request_id,
                "X-Benchmark-Signed-URL-TTL": str(timing.signed_url_expires_in_seconds),
            },
        )

    @app.get("/candidate-b/{code}/files/{file_id}", dependencies=auth)
    async def candidate_b(
        code: str, file_id: str, request: Request
    ) -> StreamingResponse:
        authorized, timing = await authorize(request, code, file_id, "b")
        reservation = await request.app.state.budget.reserve(
            "b", request.headers.get("x-benchmark-run-id")
        )
        try:
            signed_url = await sign(request, authorized, timing)
            started = time.perf_counter()
            upstream_request = request.app.state.upstream_client.build_request(
                "GET", signed_url
            )
            upstream = await request.app.state.upstream_client.send(
                upstream_request, stream=True
            )
            timing.upstream_connection_seconds = time.perf_counter() - started
            upstream.raise_for_status()
            if upstream.headers.get("content-length") != str(authorized.size_bytes):
                raise HTTPException(502, "Upstream object size mismatch")
            return await _make_gateway_response(
                upstream,
                timing,
                "b",
                request.app.state.budget,
                request.app.state.response_factory,
                reservation=reservation,
            )
        except BaseException as exc:
            with anyio.CancelScope(shield=True):
                try:
                    upstream_value = locals().get("upstream")
                    if isinstance(upstream_value, httpx.Response):
                        await upstream_value.aclose()
                finally:
                    await reservation.release()
            if isinstance(exc, (asyncio.CancelledError, HTTPException)):
                raise
            if not isinstance(exc, Exception):
                raise
            raise HTTPException(502, "Benchmark Storage request failed") from None

    @app.get("/__benchmark__/metrics/{request_id}", dependencies=auth)
    async def request_metrics(request_id: str, request: Request) -> dict[str, object]:
        timing = request.app.state.timings.get(request_id)
        if timing is None:
            raise HTTPException(404, "Unknown benchmark request")
        return asdict(timing)

    @app.get("/__benchmark__/process", dependencies=auth)
    async def process_snapshot(request: Request) -> dict[str, object]:
        return {
            **request.app.state.process_sampler.snapshot(),
            "container_limits": request.app.state.container_limits,
            "peak_kind": "sampled_process_rss_not_absolute_maximum",
        }

    @app.post("/__benchmark__/process/reset", dependencies=auth)
    async def reset_process_snapshot(request: Request) -> dict[str, object]:
        await request.app.state.run_gate.claim(
            request.headers.get("x-benchmark-run-id")
        )
        budgets = (request.app.state.budget, request.app.state.expiry_budget_b)
        if any(any(budget.in_flight.values()) for budget in budgets):
            raise HTTPException(
                409, "Cannot reset metrics during an active gateway stream"
            )
        return request.app.state.process_sampler.reset()

    @app.get("/__benchmark__/budget", dependencies=auth)
    async def budget_snapshot(request: Request) -> dict[str, object]:
        budget: ProcessBudget = request.app.state.budget
        return {
            "attempts": dict(budget.attempts),
            "reserved_bytes": dict(budget.reserved_bytes),
            "in_flight": dict(budget.in_flight),
            "limit_per_candidate": MAX_DOWNLOADS_PER_CANDIDATE,
            "concurrency_limit": MAX_IN_FLIGHT_PER_CANDIDATE,
            "scope": "single-process defense in depth; not a global quota",
        }

    @app.get("/healthz", dependencies=auth)
    async def health(request: Request) -> dict[str, str]:
        return {
            "status": "ready",
            "project_ref": request.app.state.settings.project_ref,
        }

    # Expiry checks use distinct records and a one-download cap, independently
    # of the main 1+10+15 concurrency sweep.
    app.state.expiry_attempts = {"a": 0, "b": 0}
    app.state.expiry_lock = asyncio.Lock()

    async def reserve_expiry(request: Request, candidate: str) -> None:
        await request.app.state.run_gate.claim(
            request.headers.get("x-benchmark-run-id")
        )
        async with request.app.state.expiry_lock:
            if request.app.state.expiry_attempts[candidate] >= 1:
                raise HTTPException(429, "Expiry-check download attempt already used")
            request.app.state.expiry_attempts[candidate] += 1

    @app.get("/__benchmark__/expiry/a/{code}/files/{file_id}", dependencies=auth)
    async def expiry_candidate_a(
        code: str, file_id: str, request: Request
    ) -> RedirectResponse:
        fixture = request.app.state.settings.expiry_a
        authorized, timing = await authorize(request, code, file_id, "a", fixture)
        await reserve_expiry(request, "a")
        try:
            signed_url = await sign(request, authorized, timing)
        except Exception:
            raise HTTPException(502, "Benchmark Storage signing failed") from None
        return RedirectResponse(
            signed_url,
            status_code=307,
            headers={
                "X-Benchmark-Request-ID": timing.request_id,
                "X-Benchmark-Signed-URL-TTL": str(timing.signed_url_expires_in_seconds),
            },
        )

    @app.get("/__benchmark__/expiry/b/{code}/files/{file_id}", dependencies=auth)
    async def expiry_candidate_b(
        code: str, file_id: str, request: Request
    ) -> StreamingResponse:
        fixture = request.app.state.settings.expiry_b
        authorized, timing = await authorize(request, code, file_id, "b", fixture)
        await reserve_expiry(request, "b")
        reservation = await request.app.state.expiry_budget_b.reserve(
            "b", request.headers.get("x-benchmark-run-id")
        )
        upstream = None
        try:
            signed_url = await sign(request, authorized, timing)
            started = time.perf_counter()
            upstream_request = request.app.state.upstream_client.build_request(
                "GET", signed_url
            )
            upstream = await request.app.state.upstream_client.send(
                upstream_request, stream=True
            )
            timing.upstream_connection_seconds = time.perf_counter() - started
            upstream.raise_for_status()
            if upstream.headers.get("content-length") != str(authorized.size_bytes):
                raise HTTPException(502, "Upstream object size mismatch")
            return await _make_gateway_response(
                upstream,
                timing,
                "b",
                request.app.state.expiry_budget_b,
                request.app.state.response_factory,
                reservation=reservation,
            )
        except BaseException as exc:
            with anyio.CancelScope(shield=True):
                try:
                    if isinstance(upstream, httpx.Response):
                        await upstream.aclose()
                finally:
                    await reservation.release()
            if isinstance(exc, (asyncio.CancelledError, HTTPException)):
                raise
            if not isinstance(exc, Exception):
                raise
            raise HTTPException(502, "Benchmark Storage request failed") from None

    return app


app = create_hosted_app()
