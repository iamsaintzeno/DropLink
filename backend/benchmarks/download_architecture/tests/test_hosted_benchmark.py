"""Opt-in hosted checks; collection and ordinary runs perform no network I/O."""

from __future__ import annotations

import asyncio
import hashlib
import os
import time
from datetime import UTC, datetime
from urllib.parse import quote, urlparse

import httpx
import pytest

from benchmarks.download_architecture.hosted_config import validate_storage_identity
from benchmarks.download_architecture.hosted_load_client import (
    _validate_signed_location,
)

HOSTED_OPT_IN = os.environ.get("DROPLINK_RUN_HOSTED_BENCHMARK_TESTS") == "1"
pytestmark = pytest.mark.skipif(
    not HOSTED_OPT_IN,
    reason=(
        "Hosted benchmark tests require explicit DROPLINK_RUN_HOSTED_BENCHMARK_TESTS=1"
    ),
)


def _hosted_configuration(candidate: str) -> dict[str, str]:
    target = os.environ.get("DROPLINK_BENCHMARK_TEST_TARGET_URL", "")
    expected = os.environ.get("DROPLINK_BENCHMARK_EXPECTED_TARGET_URL", "")
    confirmation = os.environ.get("DROPLINK_BENCHMARK_CONFIRM_TARGET", "")
    parsed_target = urlparse(target)
    if (
        not target
        or parsed_target.scheme != "https"
        or not parsed_target.hostname
        or parsed_target.username is not None
        or parsed_target.password is not None
        or parsed_target.path not in {"", "/"}
        or parsed_target.query
        or parsed_target.fragment
        or target.rstrip("/") != expected.rstrip("/")
        or target.rstrip("/") != confirmation.rstrip("/")
    ):
        pytest.fail("Hosted target did not match its configured and confirmed origin")
    prefix = f"DROPLINK_BENCHMARK_EXPIRY_{candidate.upper()}_"
    names = ("CODE", "FILE_ID", "OBJECT_KEY", "EXPIRES_AT", "SHA256")
    values = {name: os.environ.get(prefix + name, "") for name in names}
    if not all(values.values()):
        pytest.fail("Dedicated candidate expiry fixture configuration is incomplete")
    required = (
        "DROPLINK_BENCHMARK_AUTH_TOKEN",
        "DROPLINK_BENCHMARK_BUCKET",
        "DROPLINK_BENCHMARK_SUPABASE_URL",
        "DROPLINK_BENCHMARK_EXPECTED_PROJECT_REF",
        "DROPLINK_BENCHMARK_EXPIRY_RUN_ID",
    )
    if not all(os.environ.get(name) for name in required):
        pytest.fail(
            "Hosted benchmark authentication or Storage identity is not configured"
        )
    validate_storage_identity(
        os.environ["DROPLINK_BENCHMARK_SUPABASE_URL"],
        os.environ["DROPLINK_BENCHMARK_EXPECTED_PROJECT_REF"],
        os.environ["DROPLINK_BENCHMARK_BUCKET"],
    )
    expiry = datetime.fromisoformat(values["EXPIRES_AT"].replace("Z", "+00:00"))
    if expiry.tzinfo is None:
        pytest.fail("Expiry fixture timestamp must include a timezone")
    remaining = (expiry - datetime.now(UTC)).total_seconds()
    if not 0 < remaining <= 360:
        pytest.fail(
            "Dedicated expiry fixture must be active and expire within six minutes"
        )
    return {
        **values,
        "target": target.rstrip("/"),
        "token": os.environ["DROPLINK_BENCHMARK_AUTH_TOKEN"],
        "bucket": os.environ["DROPLINK_BENCHMARK_BUCKET"],
        "project_ref": os.environ["DROPLINK_BENCHMARK_EXPECTED_PROJECT_REF"],
        "supabase": os.environ["DROPLINK_BENCHMARK_SUPABASE_URL"].rstrip("/"),
        "expiry_epoch": str(expiry.timestamp()),
    }


async def _consume_after_expiry(candidate: str, config: dict[str, str]) -> None:
    token = config["token"]
    auth = {
        "Authorization": f"Bearer {token}",
        "X-Benchmark-Run-ID": os.environ["DROPLINK_BENCHMARK_EXPIRY_RUN_ID"],
    }
    code = config["CODE"]
    file_id = config["FILE_ID"]
    object_key = config["OBJECT_KEY"]
    bucket = config["bucket"]
    expiry = float(config["expiry_epoch"])
    route = (
        f"/__benchmark__/expiry/{candidate}/{quote(code, safe='')}"
        f"/files/{quote(file_id, safe='')}"
    )
    expected_hash = hashlib.sha256()
    expected_bytes = 50_000_000
    byte_count = 0
    timeout = httpx.Timeout(420.0, connect=15.0)

    async with httpx.AsyncClient(
        base_url=config["target"], timeout=timeout, follow_redirects=False
    ) as benchmark_client:
        if candidate == "a":
            initial = await benchmark_client.get(
                route, headers=auth, follow_redirects=False
            )
            if initial.status_code != 307:
                raise AssertionError(
                    "Candidate A did not start while transfer was active"
                )
            request_id = initial.headers.get("x-benchmark-request-id", "")
            ttl = int(initial.headers.get("x-benchmark-signed-url-ttl", "0"))
            if not request_id or not 1 <= ttl <= 300:
                raise AssertionError("Download initiation omitted safe timing metadata")
            if time.time() + ttl > expiry:
                raise AssertionError(
                    "Signed URL is not scheduled to expire before transfer expiry"
                )
            location = initial.headers.get("location", "")
            _validate_signed_location(
                location, config["supabase"], bucket, object_key, config["project_ref"]
            )
            # This client has no benchmark Authorization header.
            async with httpx.AsyncClient(
                timeout=timeout, follow_redirects=False
            ) as storage_client:
                async with storage_client.stream("GET", location) as response:
                    if response.status_code != 200:
                        raise AssertionError(
                            "Direct Storage download did not open while URL was valid"
                        )
                    iterator = response.aiter_bytes()
                    first = await anext(iterator)
                    byte_count += len(first)
                    expected_hash.update(first)
                    if time.time() >= expiry:
                        raise AssertionError(
                            "Direct download did not begin before transfer expiry"
                        )
                    await asyncio.sleep(max(0.0, expiry + 1.0 - time.time()))
                    async for chunk in iterator:
                        byte_count += len(chunk)
                        expected_hash.update(chunk)
        else:
            async with benchmark_client.stream("GET", route, headers=auth) as initial:
                if initial.status_code != 200:
                    raise AssertionError(
                        "Candidate B did not start while transfer was active"
                    )
                if initial.headers.get("content-length") != str(expected_bytes):
                    raise AssertionError(
                        "Gateway response size did not match fixture size"
                    )
                request_id = initial.headers.get("x-benchmark-request-id", "")
                ttl = int(initial.headers.get("x-benchmark-signed-url-ttl", "0"))
                if not request_id or not 1 <= ttl <= 300 or time.time() + ttl > expiry:
                    raise AssertionError(
                        "Gateway omitted valid signed URL timing metadata"
                    )
                iterator = initial.aiter_bytes()
                first = await anext(iterator)
                byte_count += len(first)
                expected_hash.update(first)
                if time.time() >= expiry:
                    raise AssertionError(
                        "Gateway stream did not begin before transfer expiry"
                    )
                await asyncio.sleep(max(0.0, expiry + 1.0 - time.time()))
                async for chunk in iterator:
                    byte_count += len(chunk)
                    expected_hash.update(chunk)

        if (
            byte_count != expected_bytes
            or expected_hash.hexdigest() != config["SHA256"]
        ):
            raise AssertionError(
                "Expiry-crossing download did not complete with the fixture checksum"
            )

        denied = await benchmark_client.get(route, headers=auth, follow_redirects=False)
        if denied.status_code != 404:
            raise AssertionError(
                "A new download request was not rejected after transfer expiry"
            )
        metrics = await benchmark_client.get(
            f"/__benchmark__/metrics/{quote(request_id, safe='')}", headers=auth
        )
        if metrics.status_code != 200:
            raise AssertionError(
                "Could not retrieve authenticated expiry-check metrics"
            )
        details = metrics.json()
        if candidate == "b":
            if (
                details.get("completed") is not True
                or details.get("bytes_sent") != expected_bytes
            ):
                raise AssertionError(
                    "Server did not record completed expiry-crossing transfer"
                )
            if details.get("upstream_closed") is not True:
                raise AssertionError(
                    "Gateway upstream was not confirmed closed after stream completion"
                )


def test_candidate_a_open_download_crosses_signed_url_and_transfer_expiry() -> None:
    config = _hosted_configuration("a")
    asyncio.run(_consume_after_expiry("a", config))


def test_candidate_b_open_gateway_stream_crosses_expiry_and_closes_upstream() -> None:
    config = _hosted_configuration("b")
    asyncio.run(_consume_after_expiry("b", config))
