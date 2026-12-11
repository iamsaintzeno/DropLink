from __future__ import annotations

import asyncio
import tracemalloc
from threading import Lock
from time import time

import httpx
from fastapi.testclient import TestClient

from benchmarks.download_architecture.app import (
    CHUNK_BYTES,
    LOCAL_CODE,
    LOCAL_FILE_ID,
    RequestTiming,
    TransferRecord,
    create_app,
)
from benchmarks.download_architecture.process_metrics import current_rss_bytes
from benchmarks.download_architecture.storage_mock import LocalStorageMock
from benchmarks.download_architecture.streaming import proxy_signed_url


class FakeClock:
    def __init__(self, value: float = 1_000.0) -> None:
        self.value = value
        self.lock = Lock()

    def __call__(self) -> float:
        with self.lock:
            return self.value

    def advance(self, seconds: float) -> None:
        with self.lock:
            self.value += seconds


def _consume(iterator) -> bytes:
    async def collect() -> bytes:
        return b"".join([chunk async for chunk in iterator])

    return asyncio.run(collect())


def test_both_candidates_share_authorization_and_expiry_rules() -> None:
    clock = FakeClock()
    record = TransferRecord(
        code=LOCAL_CODE,
        transfer_id="transfer-1",
        status="active",
        expires_at=clock() + 600,
        files={LOCAL_FILE_ID: "transfers/transfer-1/item-1"},
    )
    storage = LocalStorageMock(
        clock=clock,
        object_sizes={"transfers/transfer-1/item-1": 512},
        chunk_bytes=128,
    )
    app = create_app(clock=clock, records=[record], storage=storage)

    with TestClient(app) as client:
        direct = client.get(
            f"/candidate-a/{LOCAL_CODE}/files/{LOCAL_FILE_ID}",
            follow_redirects=False,
        )
        gateway = client.get(f"/candidate-b/{LOCAL_CODE}/files/{LOCAL_FILE_ID}")
        assert direct.status_code == 307
        assert gateway.status_code == 200
        assert gateway.content == b"d" * 512

        wrong_file_a = client.get(
            f"/candidate-a/{LOCAL_CODE}/files/other", follow_redirects=False
        )
        wrong_file_b = client.get(f"/candidate-b/{LOCAL_CODE}/files/other")
        assert wrong_file_a.status_code == wrong_file_b.status_code == 404
        gateway_timing = next(
            timing
            for timing in app.state.benchmark_timings.values()
            if timing.candidate == "gateway"
        )
        assert gateway_timing.authorization_seconds >= 0
        assert gateway_timing.signing_seconds >= 0
        assert gateway_timing.upstream_connection_seconds is not None
        assert gateway_timing.first_byte_seconds is not None
        assert gateway_timing.total_download_seconds is not None
        assert gateway_timing.bytes_sent == 512
        assert gateway_timing.completed

        record.claim_state = "cleanup"
        cleanup_claim_a = client.get(
            f"/candidate-a/{LOCAL_CODE}/files/{LOCAL_FILE_ID}",
            follow_redirects=False,
        )
        cleanup_claim_b = client.get(f"/candidate-b/{LOCAL_CODE}/files/{LOCAL_FILE_ID}")
        assert cleanup_claim_a.status_code == cleanup_claim_b.status_code == 404

        clock.advance(601)
        expired_a = client.get(
            f"/candidate-a/{LOCAL_CODE}/files/{LOCAL_FILE_ID}",
            follow_redirects=False,
        )
        expired_b = client.get(f"/candidate-b/{LOCAL_CODE}/files/{LOCAL_FILE_ID}")
        assert expired_a.status_code == expired_b.status_code == 404

    assert storage.opened == ["transfers/transfer-1/item-1"]


def test_gateway_open_stream_continues_after_signed_url_expires() -> None:
    async def scenario() -> None:
        clock = FakeClock()
        key = "transfers/local/item"
        storage = LocalStorageMock(
            clock=clock, object_sizes={key: 1024}, chunk_bytes=128
        )
        signed_url = storage.create_signed_download_url(key, 2)
        client = httpx.AsyncClient(transport=httpx.MockTransport(storage.http_handler))
        timing = RequestTiming("stream-1", "gateway")
        iterator = proxy_signed_url(client, signed_url, timing, chunk_bytes=128)
        first = await anext(iterator)
        assert len(first) == 128
        clock.advance(3)
        rest = b"".join([chunk async for chunk in iterator])
        assert first + rest == b"d" * 1024
        assert timing.completed
        assert timing.bytes_sent == 1024
        assert timing.upstream_connection_seconds is not None
        assert timing.first_byte_seconds is not None
        assert timing.total_download_seconds is not None
        await client.aclose()

    asyncio.run(scenario())


def test_open_gateway_stream_crosses_transfer_expiry_separately() -> None:
    async def scenario() -> None:
        clock = FakeClock()
        key = "transfers/local/item"
        record = TransferRecord(
            code=LOCAL_CODE,
            transfer_id="transfer-1",
            status="active",
            expires_at=clock() + 1,
            files={LOCAL_FILE_ID: key},
        )
        storage = LocalStorageMock(
            clock=clock, object_sizes={key: 1024}, chunk_bytes=128
        )
        from benchmarks.download_architecture.app import LocalAuthorizer

        authorizer = LocalAuthorizer(clock, [record])
        authorized = authorizer.authorize(LOCAL_CODE, LOCAL_FILE_ID)
        assert authorized is not None
        signed_url = storage.create_signed_download_url(key, 10)
        client = httpx.AsyncClient(transport=httpx.MockTransport(storage.http_handler))
        iterator = proxy_signed_url(
            client, signed_url, RequestTiming("stream-2", "gateway"), chunk_bytes=128
        )
        first = await anext(iterator)
        clock.advance(2)
        assert authorizer.authorize(LOCAL_CODE, LOCAL_FILE_ID) is None
        rest = b"".join([chunk async for chunk in iterator])
        assert first + rest == b"d" * 1024
        await client.aclose()

    asyncio.run(scenario())


def test_gateway_streaming_is_bounded_and_applies_backpressure() -> None:
    async def scenario() -> tuple[int, int]:
        key = "transfers/local/item"
        storage = LocalStorageMock(
            clock=time,
            object_sizes={key: 50 * 1024 * 1024},
            chunk_bytes=CHUNK_BYTES,
        )
        url = storage.create_signed_download_url(key, 300)
        client = httpx.AsyncClient(transport=httpx.MockTransport(storage.http_handler))
        timing = RequestTiming("stream-3", "gateway")
        iterator = proxy_signed_url(client, url, timing, chunk_bytes=CHUNK_BYTES)
        tracemalloc.start()
        first = await anext(iterator)
        assert len(first) <= CHUNK_BYTES
        assert storage.last_stream is not None
        pulled_after_first = storage.last_stream.chunks_yielded
        await asyncio.sleep(0.02)
        assert storage.last_stream.chunks_yielded == pulled_after_first
        count = 1
        async for _chunk in iterator:
            count += 1
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        await client.aclose()
        return count, peak

    chunks, peak_bytes = asyncio.run(scenario())
    assert chunks == (50 * 1024 * 1024 + CHUNK_BYTES - 1) // CHUNK_BYTES
    assert peak_bytes < 4 * 1024 * 1024


def test_process_rss_sampler_returns_real_local_measurement() -> None:
    assert current_rss_bytes() > 0
