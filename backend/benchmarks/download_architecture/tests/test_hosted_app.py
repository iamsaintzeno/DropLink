from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from benchmarks.download_architecture.hosted_adapters import AuthorizedFile
from benchmarks.download_architecture.hosted_app import (
    HostedTiming,
    ProcessBudget,
    SingleRunGate,
    _make_gateway_response,
    create_hosted_app,
)
from benchmarks.download_architecture.hosted_config import ExpiryFixture, HostedSettings


class TrackingStream(httpx.AsyncByteStream):
    def __init__(self, chunks=(b"first", b"second"), *, wait_after_first=False):
        self.chunks = chunks
        self.closed = False
        self.wait_after_first = wait_after_first
        self.waiter = asyncio.Event()

    async def __aiter__(self):
        yield self.chunks[0]
        if self.wait_after_first:
            await self.waiter.wait()
        for chunk in self.chunks[1:]:
            yield chunk

    async def aclose(self):
        self.closed = True
        self.waiter.set()


def config() -> HostedSettings:
    expiry = ExpiryFixture(
        "EXP123",
        "transfer-exp",
        "file-exp",
        "transfers/transfer-exp/file-exp",
        datetime.now(UTC) + timedelta(minutes=2),
        "a" * 64,
    )
    return HostedSettings(
        True,
        "auth-secret",
        "devref",
        "https://devref.supabase.co",
        "service-secret",
        "droplink-benchmark",
        "postgresql://reader:pw@pooler:5432/postgres?sslmode=verify-full",
        "pooler",
        5432,
        "postgres",
        "reader",
        "MAIN12",
        "transfer-main",
        "file-main",
        "transfers/transfer-main/file-main",
        1024,
        "b" * 64,
        expiry,
        expiry,
    )


class FakeAuthorizer:
    def __init__(self):
        self.calls = []

    def verify_identity(self):
        return None

    def authorize(self, code, file_id):
        self.calls.append((code, file_id))
        return AuthorizedFile(
            file_id,
            "transfers/transfer-main/file-main",
            "fixture.bin",
            "application/octet-stream",
            1024,
            300.0,
            datetime.now(UTC) + timedelta(minutes=5),
        )


class FakeStorage:
    def __init__(self):
        self.sign_calls = 0

    async def create_signed_download_url(self, object_key, ttl):
        self.sign_calls += 1
        assert object_key == "transfers/transfer-main/file-main"
        assert ttl > 0
        return (
            "https://devref.supabase.co/storage/v1/object/sign/droplink-benchmark/transfers/transfer-main/file-main?token=opaque",
            300,
        )

    async def close(self):
        return None

    async def verify_private_bucket(self):
        return None


def test_gateway_stream_closes_upstream_after_normal_completion() -> None:
    async def scenario():
        expected = b"a" * 65536 + b"b" * 65536
        stream = TrackingStream((expected[:65536], expected[65536:]))
        upstream = httpx.Response(
            200, headers={"content-length": str(len(expected))}, stream=stream
        )
        budget = ProcessBudget(len(expected))
        reservation = await budget.reserve("b")
        timing = HostedTiming("id", "b", 0.01)
        response = await _make_gateway_response(
            upstream, timing, "b", budget, reservation=reservation
        )
        chunks = [chunk async for chunk in response.body_iterator]
        assert b"".join(chunks) == expected
        assert stream.closed and timing.completed and timing.upstream_closed
        assert budget.in_flight["b"] == 0

    asyncio.run(scenario())


def test_gateway_stream_closes_upstream_when_client_disconnects_midway() -> None:
    async def scenario():
        stream = TrackingStream((b"a" * 65536, b"b" * 65536, b"c" * 65536))
        upstream = httpx.Response(
            200, headers={"content-length": str(3 * 65536)}, stream=stream
        )
        budget = ProcessBudget(3 * 65536)
        reservation = await budget.reserve("b")
        response = await _make_gateway_response(
            upstream,
            HostedTiming("id", "b", 0.01),
            "b",
            budget,
            reservation=reservation,
        )
        iterator = response.body_iterator
        assert await anext(iterator) == b"a" * 65536
        await iterator.aclose()
        assert stream.closed
        assert budget.in_flight["b"] == 0

    asyncio.run(scenario())


def test_gateway_stream_closes_upstream_when_downstream_generator_is_cancelled() -> (
    None
):
    async def scenario():
        stream = TrackingStream((b"a" * 65536, b"b" * 65536), wait_after_first=True)
        upstream = httpx.Response(
            200, headers={"content-length": str(2 * 65536)}, stream=stream
        )
        budget = ProcessBudget(2 * 65536)
        reservation = await budget.reserve("b")
        response = await _make_gateway_response(
            upstream,
            HostedTiming("id", "b", 0.01),
            "b",
            budget,
            reservation=reservation,
        )
        iterator = response.body_iterator
        assert await anext(iterator) == b"a" * 65536
        pending = asyncio.create_task(anext(iterator))
        await asyncio.sleep(0)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert stream.closed
        assert budget.in_flight["b"] == 0

    asyncio.run(scenario())


def test_gateway_response_construction_failure_closes_already_open_upstream() -> None:
    async def scenario():
        stream = TrackingStream()
        upstream = httpx.Response(200, headers={"content-length": "11"}, stream=stream)
        budget = ProcessBudget(11)
        reservation = await budget.reserve("b")

        def fail_response(*_args, **_kwargs):
            raise RuntimeError("downstream response factory failed")

        with pytest.raises(RuntimeError):
            await _make_gateway_response(
                upstream,
                HostedTiming("id", "b", 0.01),
                "b",
                budget,
                fail_response,
                reservation=reservation,
            )
        assert stream.closed
        assert budget.in_flight["b"] == 0

    asyncio.run(scenario())


def test_gateway_response_closes_upstream_when_downstream_never_starts() -> None:
    async def scenario():
        stream = TrackingStream((b"a" * 65536, b"b" * 65536))
        upstream = httpx.Response(
            200, headers={"content-length": str(2 * 65536)}, stream=stream
        )
        budget = ProcessBudget(2 * 65536)
        reservation = await budget.reserve("b")
        response = await _make_gateway_response(
            upstream,
            HostedTiming("id", "b", 0.01),
            "b",
            budget,
            reservation=reservation,
        )

        async def receive():
            await asyncio.sleep(10)
            return {"type": "http.disconnect"}

        async def send(_message):
            raise RuntimeError("downstream failed before response start")

        with pytest.raises(RuntimeError):
            await response(
                {"type": "http", "asgi": {"version": "3.0"}, "method": "GET"},
                receive,
                send,
            )
        assert stream.closed
        assert budget.in_flight["b"] == 0

    asyncio.run(scenario())


def test_gateway_upstream_http_error_closes_response_and_releases_budget() -> None:
    async def scenario():
        closed_stream = TrackingStream(())

        def handler(_request):
            return httpx.Response(
                503, headers={"content-length": "0"}, stream=closed_stream
            )

        upstream_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        authorizer = FakeAuthorizer()
        app = create_hosted_app(
            settings=config(),
            authorizer=authorizer,
            storage=FakeStorage(),
            upstream_client=upstream_client,
        )
        with TestClient(app) as client:
            response = client.get(
                "/candidate-b/MAIN12/files/file-main",
                headers={
                    "Authorization": "Bearer auth-secret",
                    "X-Benchmark-Run-ID": "00000000-0000-4000-8000-000000000001",
                },
            )
            assert response.status_code == 502
            assert closed_stream.closed
            assert app.state.budget.in_flight["b"] == 0
        await upstream_client.aclose()

    asyncio.run(scenario())


def test_gateway_upstream_timeout_releases_attempt_concurrency_and_returns_error() -> (
    None
):
    async def scenario():
        def handler(_request):
            raise httpx.ReadTimeout("private timeout detail")

        upstream_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        app = create_hosted_app(
            settings=config(),
            authorizer=FakeAuthorizer(),
            storage=FakeStorage(),
            upstream_client=upstream_client,
        )
        with TestClient(app, raise_server_exceptions=False) as client:
            response = client.get(
                "/candidate-b/MAIN12/files/file-main",
                headers={
                    "Authorization": "Bearer auth-secret",
                    "X-Benchmark-Run-ID": "00000000-0000-4000-8000-000000000001",
                },
            )
            assert response.status_code == 502
            assert "private timeout detail" not in response.text
            assert app.state.budget.in_flight["b"] == 0
        await upstream_client.aclose()

    asyncio.run(scenario())


def test_all_hosted_http_endpoints_require_auth_before_authorization_or_storage() -> (
    None
):
    authorizer = FakeAuthorizer()
    app = create_hosted_app(
        settings=config(), authorizer=authorizer, storage=FakeStorage()
    )
    with TestClient(app) as client:
        for path in (
            "/healthz",
            "/__benchmark__/budget",
            "/__benchmark__/metrics/unknown",
            "/__benchmark__/expiry/a/EXP123/files/file-exp",
            "/__benchmark__/expiry/b/EXP123/files/file-exp",
            "/candidate-a/MAIN12/files/file-main",
            "/candidate-b/MAIN12/files/file-main",
        ):
            response = client.get(path)
            assert response.status_code == 401
    assert authorizer.calls == []


def test_denied_authorization_does_not_consume_storage_download_budget() -> None:
    authorizer = FakeAuthorizer()
    app = create_hosted_app(
        settings=config(), authorizer=authorizer, storage=FakeStorage()
    )
    with TestClient(app) as client:
        response = client.get(
            "/candidate-a/OTHER1/file-main",
            headers={"Authorization": "Bearer auth-secret"},
        )
        assert response.status_code == 404
        assert app.state.budget.attempts["a"] == 0
        assert authorizer.calls == []


def test_expired_database_authorization_never_signs_or_consumes_a_download_slot() -> (
    None
):
    class ExpiredAuthorizer(FakeAuthorizer):
        def authorize(self, code, file_id):
            self.calls.append((code, file_id))
            return None

    authorizer = ExpiredAuthorizer()
    storage = FakeStorage()
    app = create_hosted_app(settings=config(), authorizer=authorizer, storage=storage)
    with TestClient(app) as client:
        response = client.get(
            "/candidate-a/MAIN12/files/file-main",
            headers={
                "Authorization": "Bearer auth-secret",
                "X-Benchmark-Run-ID": "00000000-0000-4000-8000-000000000001",
            },
        )
        assert response.status_code == 404
        assert authorizer.calls == [("MAIN12", "file-main")]
        assert storage.sign_calls == 0
        assert app.state.budget.attempts["a"] == 0


def test_single_process_gate_allows_one_shared_run_id_and_rejects_overlap() -> None:
    async def scenario():
        gate = SingleRunGate()
        await gate.claim("00000000-0000-4000-8000-000000000001")
        await gate.claim("00000000-0000-4000-8000-000000000001")
        with pytest.raises(HTTPException) as overlap:
            await gate.claim("00000000-0000-4000-8000-000000000002")
        assert overlap.value.status_code == 409
        with pytest.raises(HTTPException) as invalid:
            await gate.claim("not-a-uuid")
        assert invalid.value.status_code == 400

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "ending", ["complete", "disconnect", "cancel", "timeout", "start_error"]
)
def test_complete_asgi_overlapping_streams_release_only_their_own_slot(ending):
    async def scenario():
        class CountingBudget(ProcessBudget):
            def __init__(self):
                super().__init__(131072)
                self.releases = 0

            async def _release(self, candidate):
                self.releases += 1
                await super()._release(candidate)

        class GatedStream(httpx.AsyncByteStream):
            def __init__(self):
                self.gate = asyncio.Event()
                self.sent = asyncio.Event()
                self.disconnect = asyncio.Event()
                self.close_count = 0
                self.fail = False

            async def __aiter__(self):
                yield b"a" * 65536
                await self.gate.wait()
                if self.fail:
                    raise httpx.ReadTimeout("private upstream detail")
                yield b"b" * 65536

            async def aclose(self):
                await asyncio.sleep(0)  # Cleanup must survive ASGI cancel scopes.
                self.close_count += 1

        budget = CountingBudget()
        streams = [GatedStream(), GatedStream()]
        responses = []
        timings = []
        for stream in streams:
            reservation = await budget.reserve("b")
            timing = HostedTiming("id", "b", 0)
            timings.append(timing)
            responses.append(
                await _make_gateway_response(
                    httpx.Response(
                        200, headers={"content-length": "131072"}, stream=stream
                    ),
                    timing,
                    "b",
                    budget,
                    reservation=reservation,
                )
            )

        async def run(index):
            stream = streams[index]

            async def receive():
                await stream.disconnect.wait()
                return {"type": "http.disconnect"}

            async def send(message):
                if index == 0 and ending == "start_error":
                    raise RuntimeError("downstream never started")
                if message["type"] == "http.response.body" and message.get("body"):
                    stream.sent.set()
                    await asyncio.sleep(0)

            await responses[index](
                {
                    "type": "http",
                    "method": "GET",
                    "asgi": {"version": "3.0", "spec_version": "2.0"},
                },
                receive,
                send,
            )

        second = asyncio.create_task(run(1))
        first = None
        try:
            await asyncio.wait_for(streams[1].sent.wait(), 2)
            first = asyncio.create_task(run(0))
            if ending != "start_error":
                await asyncio.wait_for(streams[0].sent.wait(), 2)
                assert budget.in_flight["b"] == 2
            if ending == "disconnect":
                streams[0].disconnect.set()
            elif ending == "cancel":
                first.cancel()
            else:
                streams[0].fail = ending == "timeout"
                streams[0].gate.set()
            if ending == "cancel":
                with pytest.raises(asyncio.CancelledError):
                    await first
            elif ending in {"timeout", "start_error"}:
                with pytest.raises((RuntimeError, ExceptionGroup)):
                    await first
            else:
                await first
            assert budget.in_flight["b"] == 1
            assert budget.releases == 1
            assert streams[0].close_count == 1
            assert streams[1].close_count == 0
            assert timings[0].upstream_closed
            assert timings[0].completed is (ending == "complete")
            streams[1].gate.set()
            await second
            assert budget.in_flight["b"] == 0
            assert budget.releases == 2
            assert streams[1].close_count == 1
        finally:
            for task in (first, second):
                if task is not None and not task.done():
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass

    asyncio.run(scenario())


def test_concurrency_rejection_does_not_own_or_release_an_active_slot():
    async def scenario():
        budget = ProcessBudget(50_000_000)
        reservations = [await budget.reserve("b") for _ in range(15)]
        with pytest.raises(HTTPException) as error:
            await budget.reserve("b")
        assert error.value.status_code == 429
        assert budget.in_flight["b"] == 15
        assert budget.attempts["b"] == 15
        assert budget.reserved_bytes["b"] == 15 * 50_000_000
        await reservations[0].release()
        await reservations[0].release()
        assert budget.in_flight["b"] == 14
        replacement = await budget.reserve("b")
        assert budget.in_flight["b"] == 15
        await replacement.release()
        for reservation in reservations[1:]:
            await reservation.release()
        assert budget.in_flight["b"] == 0
        for _ in range(10):
            reservation = await budget.reserve("b")
            await reservation.release()
        assert budget.attempts["b"] == 26
        with pytest.raises(HTTPException):
            await budget.reserve("b")
        assert budget.reserved_bytes["b"] == 26 * 50_000_000

    asyncio.run(scenario())


def test_request_admission_bounds_rate_concurrency_and_process_total():
    from benchmarks.download_architecture.hosted_app import RequestAdmission

    async def scenario():
        clock = [0.0]
        admission = RequestAdmission(lambda: clock[0])
        for _ in range(32):
            await admission.enter()
        with pytest.raises(HTTPException):
            await admission.enter()
        assert admission.total == 32
        for _ in range(32):
            await admission.leave()
        for _ in range(88):
            await admission.enter()
            await admission.leave()
        with pytest.raises(HTTPException):
            await admission.enter()
        assert admission.total == 120 and admission.active == 0
        clock[0] = 60
        for _ in range(120):
            await admission.enter()
            await admission.leave()
        clock[0] = 120
        for _ in range(16):
            await admission.enter()
            await admission.leave()
        with pytest.raises(HTTPException):
            await admission.enter()
        assert admission.total == 256 and admission.active == 0

    asyncio.run(scenario())


def test_excess_requests_stop_before_database_and_metrics_remain_bounded(monkeypatch):
    import benchmarks.download_architecture.hosted_app as module

    monkeypatch.setattr(module, "MAX_REQUESTS_PER_MINUTE", 12)
    monkeypatch.setattr(module, "MAX_TIMING_RECORDS", 3)

    class FailingStorage(FakeStorage):
        async def create_signed_download_url(self, *_args):
            self.sign_calls += 1
            raise RuntimeError("private signing error")

    authorizer = FakeAuthorizer()
    storage = FailingStorage()
    app = create_hosted_app(settings=config(), authorizer=authorizer, storage=storage)
    headers = {
        "Authorization": "Bearer auth-secret",
        "X-Benchmark-Run-ID": "00000000-0000-4000-8000-000000000001",
    }
    with TestClient(app) as client:
        ids = []
        for _ in range(12):
            assert (
                client.get(
                    "/candidate-a/MAIN12/files/file-main", headers=headers
                ).status_code
                == 502
            )
            ids.append(next(reversed(app.state.timings)))
            assert len(app.state.timings) <= 3
            assert app.state.admission.active == 0
        retained = list(app.state.timings)
        assert retained == ids[-3:]
        for _ in range(20):
            assert (
                client.get(
                    "/candidate-a/MAIN12/files/file-main", headers=headers
                ).status_code
                == 429
            )
        assert len(authorizer.calls) == 12
        assert storage.sign_calls == 12
        assert list(app.state.timings) == retained
        assert app.state.budget.in_flight["a"] == 0


def test_request_admission_allows_the_unchanged_sweep_and_operational_requests():
    from benchmarks.download_architecture.hosted_app import RequestAdmission

    async def scenario():
        admission = RequestAdmission(lambda: 0)
        for _candidate in ("a", "b"):
            for concurrency in (1, 10, 15):
                for _ in range(concurrency):
                    await admission.enter()  # download authorization
                for _ in range(concurrency):
                    await admission.leave()
                    await admission.enter()  # one metrics request per download
                    await admission.leave()
        for _ in range(6):  # health/budget and the separately controlled expiry checks
            await admission.enter()
            await admission.leave()
        assert admission.total == 110

    asyncio.run(scenario())


@pytest.mark.parametrize("cap", ["attempt", "byte"])
def test_attempt_and_byte_limits_independently_reject_without_mutation(cap):
    from benchmarks.download_architecture.hosted_app import (
        MAX_RESERVED_BYTES_PER_CANDIDATE,
    )

    async def scenario():
        budget = ProcessBudget(50_000_000)
        if cap == "attempt":
            budget.attempts["b"] = 26
        else:
            budget.reserved_bytes["b"] = MAX_RESERVED_BYTES_PER_CANDIDATE
        before = (
            dict(budget.attempts),
            dict(budget.reserved_bytes),
            dict(budget.in_flight),
        )
        with pytest.raises(HTTPException) as error:
            await budget.reserve("b")
        assert error.value.status_code == 429
        assert cap in error.value.detail
        assert (budget.attempts, budget.reserved_bytes, budget.in_flight) == before

    asyncio.run(scenario())


def test_candidate_a_signing_cancellation_releases_only_concurrency():
    import anyio

    async def scenario():
        entered = asyncio.Event()

        class CancellingStorage(FakeStorage):
            async def create_signed_download_url(self, *_args):
                entered.set()
                await asyncio.Event().wait()

        app = create_hosted_app(
            settings=config(), authorizer=FakeAuthorizer(), storage=CancellingStorage()
        )
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                async with anyio.create_task_group() as group:
                    group.start_soon(
                        lambda: client.get(
                            "/candidate-a/MAIN12/files/file-main",
                            headers={
                                "Authorization": "Bearer auth-secret",
                                "X-Benchmark-Run-ID": (
                                    "00000000-0000-4000-8000-000000000001"
                                ),
                            },
                        )
                    )
                    await entered.wait()
                    assert app.state.budget.in_flight["a"] == 1
                    group.cancel_scope.cancel()
                assert app.state.budget.in_flight["a"] == 0
                assert app.state.budget.attempts["a"] == 1
                assert (
                    app.state.budget.reserved_bytes["a"] == config().fixture_size_bytes
                )
                assert app.state.admission.total == 1
                assert app.state.admission.active == 0

    asyncio.run(scenario())


def test_candidate_a_expiry_signing_failure_is_safe_and_consumes_reservation():
    class ExpiringStorage(FakeStorage):
        async def create_signed_download_url(self, *_args):
            raise ValueError("Insufficient transfer lifetime for signed URL")

    app = create_hosted_app(
        settings=config(), authorizer=FakeAuthorizer(), storage=ExpiringStorage()
    )
    with TestClient(app) as client:
        response = client.get(
            "/candidate-a/MAIN12/files/file-main",
            headers={
                "Authorization": "Bearer auth-secret",
                "X-Benchmark-Run-ID": "00000000-0000-4000-8000-000000000001",
            },
        )
        assert response.status_code == 502
        assert response.json() == {"detail": "Benchmark Storage signing failed"}
        assert app.state.budget.in_flight["a"] == 0
        assert app.state.budget.attempts["a"] == 1
        assert app.state.budget.reserved_bytes["a"] == config().fixture_size_bytes
        assert app.state.admission.active == 0
        assert app.state.admission.total == 1


def test_candidate_a_expiry_endpoint_signing_failure_is_safe_and_not_retried():
    fixture = config().expiry_a

    class ExpiryAuthorizer(FakeAuthorizer):
        def authorize(self, code, file_id):
            return AuthorizedFile(
                file_id,
                fixture.object_key,
                "fixture.bin",
                "application/octet-stream",
                50_000_000,
                120.0,
                fixture.expires_at,
            )

    class FailingStorage(FakeStorage):
        async def create_signed_download_url(self, *_args):
            self.sign_calls += 1
            raise ValueError("private expiry signing failure")

    storage = FailingStorage()
    app = create_hosted_app(
        settings=config(), authorizer=ExpiryAuthorizer(), storage=storage
    )
    headers = {
        "Authorization": "Bearer auth-secret",
        "X-Benchmark-Run-ID": "00000000-0000-4000-8000-000000000001",
    }
    with TestClient(app) as client:
        path = f"/__benchmark__/expiry/a/{fixture.code}/files/{fixture.file_id}"
        response = client.get(path, headers=headers)
        assert response.status_code == 502
        assert response.json() == {"detail": "Benchmark Storage signing failed"}
        assert client.get(path, headers=headers).status_code == 429
        assert storage.sign_calls == 1
        assert app.state.expiry_attempts["a"] == 1
        assert app.state.admission.total == 2
        assert app.state.admission.active == 0


def test_hosted_sampler_auth_reset_and_lifespan_shutdown(monkeypatch):
    import benchmarks.download_architecture.hosted_app as module

    tasks = []
    original = module.ProcessSampler.start

    def start(sampler):
        task = original(sampler)
        tasks.append(task)
        return task

    monkeypatch.setattr(module.ProcessSampler, "start", start)

    async def scenario():
        app = create_hosted_app(
            settings=config(), authorizer=FakeAuthorizer(), storage=FakeStorage()
        )
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                assert (await client.get("/__benchmark__/process")).status_code == 401
                assert (
                    await client.post("/__benchmark__/process/reset")
                ).status_code == 401
                headers = {
                    "Authorization": "Bearer auth-secret",
                    "X-Benchmark-Run-ID": "00000000-0000-4000-8000-000000000001",
                }
                assert (
                    await client.post("/__benchmark__/process/reset", headers=headers)
                ).status_code == 200
                response = await client.get("/__benchmark__/process", headers=headers)
                assert response.status_code == 200
                body = response.json()
                assert body["baseline_rss_bytes"] > 0
                assert body["sampling_interval_seconds"] == 0.05
                assert body["peak_kind"] == "sampled_process_rss_not_absolute_maximum"
                reservation = await app.state.budget.reserve(
                    "b", headers["X-Benchmark-Run-ID"]
                )
                assert (
                    await client.post("/__benchmark__/process/reset", headers=headers)
                ).status_code == 409
                await reservation.release()
                assert not tasks[0].done()
        assert tasks[0].done() and tasks[0].cancelled()

    asyncio.run(scenario())
