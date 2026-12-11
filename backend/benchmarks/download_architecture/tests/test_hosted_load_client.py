from __future__ import annotations

import asyncio
import hashlib

import httpx
import pytest

from benchmarks.download_architecture.hosted_load_client import (
    MAX_ATTEMPTS,
    MAX_BYTES_PER_CANDIDATE,
    _validate_signed_location,
    download_one,
    validate_hosted_target,
)

RUN_ID = "00000000-0000-4000-8000-000000000001"


def test_candidate_a_location_requires_exact_origin_bucket_and_object_path() -> None:
    origin = "https://devref.supabase.co"
    key = "transfers/transfer-1/file-1"
    _validate_signed_location(
        origin + "/storage/v1/object/sign/droplink-benchmark/" + key + "?token=opaque",
        origin,
        "droplink-benchmark",
        key,
        "devref",
    )
    for url in (
        "https://evil.example/storage/v1/object/sign/droplink-benchmark/"
        + key
        + "?token=x",
        origin + "/storage/v1/object/sign/other/" + key + "?token=x",
        origin
        + "/storage/v1/object/sign/droplink-benchmark/transfers/other/file?token=x",
        "http://devref.supabase.co/storage/v1/object/sign/droplink-benchmark/"
        + key
        + "?token=x",
    ):
        with pytest.raises(RuntimeError):
            _validate_signed_location(url, origin, "droplink-benchmark", key, "devref")


def test_hosted_target_requires_opt_in_exact_config_and_confirmation(
    monkeypatch,
) -> None:
    monkeypatch.setenv("DROPLINK_RUN_HOSTED_BENCHMARK", "1")
    target = "https://benchmark-dev.onrender.com"
    validate_hosted_target(target, target, target)
    with pytest.raises(ValueError):
        validate_hosted_target(target, "https://other.onrender.com", target)
    with pytest.raises(ValueError):
        validate_hosted_target(target, target, "https://other.onrender.com")
    monkeypatch.delenv("DROPLINK_RUN_HOSTED_BENCHMARK")
    with pytest.raises(ValueError):
        validate_hosted_target(target, target, target)


def test_candidate_a_client_never_sends_benchmark_auth_to_storage() -> None:
    payload = b"fixture"
    digest = hashlib.sha256(payload).hexdigest()
    key = "transfers/transfer-main/file-main"
    supabase = "https://devref.supabase.co"
    storage_headers = []
    request_paths = []

    def benchmark_handler(request: httpx.Request) -> httpx.Response:
        request_paths.append(request.url.path)
        if request.url.path == "/candidate-a/MAIN12/files/file-main":
            assert request.headers["authorization"] == "Bearer benchmark-secret"
            return httpx.Response(
                307,
                headers={
                    "location": supabase
                    + "/storage/v1/object/sign/droplink-benchmark/"
                    + key
                    + "?token=opaque",
                    "x-benchmark-request-id": "request-1",
                },
            )
        assert request.url.path == "/__benchmark__/metrics/request-1"
        assert request.headers["authorization"] == "Bearer benchmark-secret"
        return httpx.Response(
            200,
            json={
                "authorization_seconds": 0.01,
                "signing_seconds": 0.02,
                "upstream_connection_seconds": None,
                "first_byte_seconds": None,
                "total_download_seconds": None,
            },
        )

    def storage_handler(request: httpx.Request) -> httpx.Response:
        storage_headers.append(dict(request.headers))
        return httpx.Response(200, content=payload)

    async def scenario():
        return await download_one(
            target="https://benchmark-dev.onrender.com",
            token="benchmark-secret",
            candidate="a",
            code="MAIN12",
            file_id="file-main",
            object_key=key,
            bucket="droplink-benchmark",
            supabase_origin=supabase,
            expected_project_ref="devref",
            expected_size=len(payload),
            expected_sha256=digest,
            run_id=RUN_ID,
            benchmark_transport=httpx.MockTransport(benchmark_handler),
            storage_transport=httpx.MockTransport(storage_handler),
        )

    result = asyncio.run(scenario())
    assert result.checksum_matches
    assert result.byte_count == len(payload)
    assert len(storage_headers) == 1
    assert "authorization" not in storage_headers[0]
    assert "x-benchmark-run-id" not in storage_headers[0]
    assert "benchmark-secret" not in str(storage_headers[0])
    assert request_paths == [
        "/candidate-a/MAIN12/files/file-main",
        "/__benchmark__/metrics/request-1",
    ]


def test_download_caps_are_exactly_26_attempts_and_26_fixture_payloads() -> None:
    assert MAX_ATTEMPTS == 1 + 10 + 15
    assert MAX_BYTES_PER_CANDIDATE == 26 * 50_000_000


@pytest.mark.parametrize(
    "origin,bucket,project",
    [
        ("https://prodref.supabase.co", "droplink-benchmark", "devref"),
        ("https://devref.supabase.co", "droplink-files", "devref"),
        ("http://devref.supabase.co", "droplink-benchmark", "devref"),
        ("https://devref.supabase.co:444", "droplink-benchmark", "devref"),
        ("https://devref.supabase.co", "droplink-benchmark", ""),
    ],
)
def test_client_storage_identity_fails_before_any_request(origin, bucket, project):
    def no_requests(_request):
        pytest.fail("Identity mismatch must not make requests")

    async def scenario():
        await download_one(
            target="https://benchmark-dev.onrender.com",
            token="fake-auth",
            candidate="a",
            code="MAIN12",
            file_id="file-main",
            object_key="transfers/transfer-main/file-main",
            bucket=bucket,
            supabase_origin=origin,
            expected_project_ref=project,
            expected_size=7,
            expected_sha256="a" * 64,
            run_id=RUN_ID,
            benchmark_transport=httpx.MockTransport(no_requests),
            storage_transport=httpx.MockTransport(no_requests),
        )

    with pytest.raises(ValueError, match="identity"):
        asyncio.run(scenario())


def test_unexpected_storage_redirect_is_not_followed_or_authenticated():
    key = "transfers/transfer-main/file-main"
    requests = []

    def benchmark(request):
        assert request.headers["authorization"] == "Bearer fake-auth"
        return httpx.Response(
            307,
            headers={
                "location": "https://devref.supabase.co/storage/v1/object/sign/droplink-benchmark/"
                + key
                + "?token=fake-token",
                "x-benchmark-request-id": "id",
            },
        )

    def storage(request):
        requests.append(request)
        assert "authorization" not in request.headers
        assert "x-benchmark-run-id" not in request.headers
        return httpx.Response(302, headers={"location": "https://unexpected.example/"})

    async def scenario():
        await download_one(
            target="https://benchmark-dev.onrender.com",
            token="fake-auth",
            candidate="a",
            code="MAIN12",
            file_id="file-main",
            object_key=key,
            bucket="droplink-benchmark",
            supabase_origin="https://devref.supabase.co",
            expected_project_ref="devref",
            expected_size=7,
            expected_sha256="a" * 64,
            run_id=RUN_ID,
            benchmark_transport=httpx.MockTransport(benchmark),
            storage_transport=httpx.MockTransport(storage),
        )

    with pytest.raises(RuntimeError, match="redirect chain"):
        asyncio.run(scenario())
    assert len(requests) == 1
