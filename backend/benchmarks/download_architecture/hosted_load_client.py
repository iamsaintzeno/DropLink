from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import statistics
import sys
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from urllib.parse import parse_qs, quote, urlparse
from uuid import UUID

import httpx

from .hosted_config import validate_storage_identity

STAGES = (1, 10, 15)
MAX_ATTEMPTS = sum(STAGES)
MAX_BYTES_PER_CANDIDATE = 26 * 50_000_000


@dataclass(frozen=True)
class HostedDownload:
    candidate: str
    status_code: int
    byte_count: int
    sha256: str
    checksum_matches: bool
    ttfb_seconds: float
    total_seconds: float
    throughput_mib_per_second: float
    authorization_seconds: float | None = None
    signing_seconds: float | None = None
    upstream_connection_seconds: float | None = None
    upstream_first_byte_seconds: float | None = None
    upstream_total_seconds: float | None = None


def validate_hosted_target(target: str, configured: str, confirmed: str) -> None:
    if not os.environ.get("DROPLINK_RUN_HOSTED_BENCHMARK") == "1":
        raise ValueError("Hosted benchmark opt-in is required")
    parsed = urlparse(target)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
        or target.rstrip("/") != configured.rstrip("/")
        or target.rstrip("/") != confirmed.rstrip("/")
    ):
        raise ValueError(
            "Target must exactly match the confirmed HTTPS benchmark origin"
        )


def _expected_signed_path(bucket: str, object_key: str) -> str:
    return (
        f"/storage/v1/object/sign/{quote(bucket, safe='')}"
        f"/{quote(object_key, safe='/')}"
    )


def _validate_signed_location(
    location: str, supabase_origin: str, bucket: str, object_key: str, project_ref: str
) -> None:
    validate_storage_identity(supabase_origin, project_ref, bucket)
    expected = urlparse(supabase_origin)
    parsed = urlparse(location)
    expected_port = expected.port or 443
    parsed_port = parsed.port or 443
    if (
        parsed.scheme != "https"
        or parsed.hostname != expected.hostname
        or parsed_port != expected_port
        or parsed.path != _expected_signed_path(bucket, object_key)
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or len(parse_qs(parsed.query).get("token", [])) != 1
    ):
        raise RuntimeError("Candidate A returned an unexpected signed download target")


async def _stream_result(
    client: httpx.AsyncClient,
    request: httpx.Request,
    candidate: str,
    expected_size: int,
    expected_sha256: str,
    started: float,
    request_id: str = "",
) -> tuple[HostedDownload, str]:
    digest = hashlib.sha256()
    byte_count = 0
    ttfb = 0.0
    upstream_started = time.perf_counter()
    upstream_connection = 0.0
    upstream_first_byte = 0.0
    async with client.stream(
        request.method, request.url, headers=request.headers
    ) as response:
        upstream_connection = time.perf_counter() - upstream_started
        if response.is_redirect:
            raise RuntimeError("Unexpected redirect chain during benchmark download")
        if response.status_code != 200:
            raise RuntimeError(f"Download returned HTTP {response.status_code}")
        first = True
        async for chunk in response.aiter_bytes():
            if first:
                ttfb = time.perf_counter() - started
                upstream_first_byte = time.perf_counter() - upstream_started
                first = False
            byte_count += len(chunk)
            if byte_count > expected_size:
                raise RuntimeError("Download exceeded the configured object size")
            digest.update(chunk)
        status = response.status_code
        headers = dict(response.headers)
    total = time.perf_counter() - started
    upstream_total = time.perf_counter() - upstream_started
    checksum = digest.hexdigest()
    if byte_count != expected_size or checksum != expected_sha256:
        raise RuntimeError(
            "Download byte count or checksum mismatch; candidate sweep aborted"
        )
    request_id = request_id or headers.get("x-benchmark-request-id", "")
    return (
        HostedDownload(
            candidate=candidate,
            status_code=status,
            byte_count=byte_count,
            sha256=checksum,
            checksum_matches=True,
            ttfb_seconds=ttfb,
            total_seconds=total,
            upstream_connection_seconds=upstream_connection,
            upstream_first_byte_seconds=upstream_first_byte,
            upstream_total_seconds=upstream_total,
            throughput_mib_per_second=byte_count / (1024 * 1024) / max(total, 1e-9),
        ),
        request_id,
    )


async def download_one(
    *,
    target: str,
    token: str,
    candidate: str,
    code: str,
    file_id: str,
    object_key: str,
    bucket: str,
    supabase_origin: str,
    expected_project_ref: str,
    expected_size: int,
    expected_sha256: str,
    run_id: str,
    benchmark_transport: httpx.AsyncBaseTransport | None = None,
    storage_transport: httpx.AsyncBaseTransport | None = None,
) -> HostedDownload:
    validate_storage_identity(supabase_origin, expected_project_ref, bucket)
    started = time.perf_counter()
    path = (
        f"/candidate-{candidate}/{quote(code, safe='')}/files/{quote(file_id, safe='')}"
    )
    auth = {
        "Authorization": f"Bearer {token}",
        "X-Benchmark-Run-ID": run_id,
    }
    timeout = httpx.Timeout(240.0, connect=15.0)
    async with httpx.AsyncClient(
        base_url=target,
        timeout=timeout,
        follow_redirects=False,
        transport=benchmark_transport,
    ) as benchmark_client:
        if candidate == "a":
            response = await benchmark_client.get(
                path, headers=auth, follow_redirects=False
            )
            if response.status_code != 307:
                raise RuntimeError(
                    "Candidate A authorization/signing returned HTTP "
                    f"{response.status_code}"
                )
            location = response.headers.get("location", "")
            request_id = response.headers.get("x-benchmark-request-id", "")
            if not request_id:
                raise RuntimeError(
                    "Candidate A response omitted its request identifier"
                )
            _validate_signed_location(
                location, supabase_origin, bucket, object_key, expected_project_ref
            )
            # Never send the benchmark bearer credential to Supabase.
            async with httpx.AsyncClient(
                timeout=timeout,
                follow_redirects=False,
                transport=storage_transport,
            ) as storage_client:
                request = storage_client.build_request("GET", location)
                (result, request_id) = await _stream_result(
                    storage_client,
                    request,
                    "a",
                    expected_size,
                    expected_sha256,
                    started,
                    request_id,
                )
        else:
            request = benchmark_client.build_request("GET", path, headers=auth)
            result, request_id = await _stream_result(
                benchmark_client,
                request,
                "b",
                expected_size,
                expected_sha256,
                started,
            )
        if not request_id:
            raise RuntimeError("Benchmark response omitted its request identifier")
        metrics_response = await benchmark_client.get(
            f"/__benchmark__/metrics/{quote(request_id, safe='')}", headers=auth
        )
        if metrics_response.status_code != 200:
            raise RuntimeError("Could not retrieve authenticated benchmark timings")
        metrics = metrics_response.json()
        result = HostedDownload(
            **{
                **asdict(result),
                "authorization_seconds": metrics.get("authorization_seconds"),
                "signing_seconds": metrics.get("signing_seconds"),
                "upstream_connection_seconds": metrics.get(
                    "upstream_connection_seconds"
                )
                if candidate == "b"
                else result.upstream_connection_seconds,
                "upstream_first_byte_seconds": metrics.get("first_byte_seconds")
                if candidate == "b"
                else result.upstream_first_byte_seconds,
                "upstream_total_seconds": metrics.get("total_download_seconds")
                if candidate == "b"
                else result.upstream_total_seconds,
            }
        )
        return result


async def run_candidate(
    *,
    candidate: str,
    target: str,
    token: str,
    code: str,
    file_id: str,
    object_key: str,
    bucket: str,
    supabase_origin: str,
    expected_project_ref: str,
    expected_size: int,
    expected_sha256: str,
    run_id: str,
) -> dict[str, object]:
    results: list[HostedDownload] = []
    attempts = 0
    reserved_bytes = 0
    for concurrency in STAGES:
        try:
            async with asyncio.TaskGroup() as group:
                tasks = [
                    group.create_task(
                        download_one(
                            target=target,
                            token=token,
                            candidate=candidate,
                            code=code,
                            file_id=file_id,
                            object_key=object_key,
                            bucket=bucket,
                            supabase_origin=supabase_origin,
                            expected_project_ref=expected_project_ref,
                            expected_size=expected_size,
                            expected_sha256=expected_sha256,
                            run_id=run_id,
                        )
                    )
                    for _ in range(concurrency)
                ]
            batch = [task.result() for task in tasks]
        except BaseException:
            # Every started/partial request consumes one of the 26 slots. The
            # run terminates at the first failure; no request is retried.
            attempts += concurrency
            reserved_bytes += concurrency * expected_size
            raise
        attempts += concurrency
        reserved_bytes += concurrency * expected_size
        if attempts > MAX_ATTEMPTS or reserved_bytes > MAX_BYTES_PER_CANDIDATE:
            raise RuntimeError("Local hard download budget exceeded")
        results.extend(batch)
    if attempts != MAX_ATTEMPTS:
        raise RuntimeError("Candidate sweep did not complete exactly 26 attempts")
    totals = [item.total_seconds for item in results]
    ttfb = [item.ttfb_seconds for item in results]
    return {
        "candidate": candidate,
        "attempts": attempts,
        "successful_downloads": len(results),
        "reserved_bytes": reserved_bytes,
        "ttfb_median_seconds": statistics.median(ttfb),
        "total_median_seconds": statistics.median(totals),
        "total_max_seconds": max(totals),
        "all_checksums_valid": all(result.checksum_matches for result in results),
        "downloads": [asdict(result) for result in results],
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Opt-in hosted DropLink benchmark client"
    )
    parser.add_argument("--candidate", choices=("a", "b"), required=True)
    parser.add_argument("--target", required=True)
    parser.add_argument("--confirm-target", required=True)
    parser.add_argument("--run-id", required=True)
    args = parser.parse_args()
    configured_target = os.environ.get("DROPLINK_BENCHMARK_EXPECTED_TARGET_URL", "")
    validate_hosted_target(args.target, configured_target, args.confirm_target)
    try:
        run_id = str(UUID(args.run_id))
    except ValueError:
        parser.error("--run-id must be a UUID shared by the sequential A and B sweeps")
    required = (
        "DROPLINK_BENCHMARK_AUTH_TOKEN",
        "DROPLINK_BENCHMARK_FIXTURE_CODE",
        "DROPLINK_BENCHMARK_FIXTURE_FILE_ID",
        "DROPLINK_BENCHMARK_FIXTURE_OBJECT_KEY",
        "DROPLINK_BENCHMARK_BUCKET",
        "DROPLINK_BENCHMARK_SUPABASE_URL",
        "DROPLINK_BENCHMARK_EXPECTED_PROJECT_REF",
        "DROPLINK_BENCHMARK_FIXTURE_SHA256",
    )
    values = {name: os.environ.get(name, "") for name in required}
    if not all(values.values()):
        parser.error("Missing hosted benchmark client configuration")
    with _exclusive_run_lock():
        try:
            report = asyncio.run(
                run_candidate(
                    candidate=args.candidate,
                    target=args.target,
                    token=values["DROPLINK_BENCHMARK_AUTH_TOKEN"],
                    code=values["DROPLINK_BENCHMARK_FIXTURE_CODE"],
                    file_id=values["DROPLINK_BENCHMARK_FIXTURE_FILE_ID"],
                    object_key=values["DROPLINK_BENCHMARK_FIXTURE_OBJECT_KEY"],
                    bucket=values["DROPLINK_BENCHMARK_BUCKET"],
                    supabase_origin=values["DROPLINK_BENCHMARK_SUPABASE_URL"],
                    expected_project_ref=values[
                        "DROPLINK_BENCHMARK_EXPECTED_PROJECT_REF"
                    ],
                    expected_size=50_000_000,
                    expected_sha256=values["DROPLINK_BENCHMARK_FIXTURE_SHA256"],
                    run_id=run_id,
                )
            )
        except Exception as exc:
            # Exception strings may contain request URLs and signed tokens.
            print(
                f"benchmark aborted without retry ({type(exc).__name__})",
                file=sys.stderr,
            )
            raise SystemExit(1) from None
    print(json.dumps(report, indent=2))


@contextmanager
def _exclusive_run_lock():
    lock_path = os.path.join(
        os.path.abspath(os.getenv("TEMP", "/tmp")), "droplink-hosted-benchmark.lock"
    )
    handle = open(lock_path, "a+b")
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            if not handle.read(1):
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise RuntimeError(
                    "Another local hosted benchmark run is active"
                ) from exc
        else:
            import fcntl

            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise RuntimeError(
                    "Another local hosted benchmark run is active"
                ) from exc
        yield
    finally:
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


if __name__ == "__main__":
    main()
