from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import statistics
import time
from dataclasses import asdict, dataclass
from urllib.parse import urlparse

import httpx


@dataclass
class DownloadResult:
    candidate: str
    status_code: int
    bytes_received: int
    sha256: str
    checksum_matches_generated_payload: bool
    expected_bytes: int
    ttfb_seconds: float
    total_seconds: float
    authorization_seconds: float | None = None
    signing_seconds: float | None = None
    upstream_connection_seconds: float | None = None
    upstream_first_byte_seconds: float | None = None
    upstream_total_seconds: float | None = None
    throughput_mib_per_second: float = 0.0


def _parse_timing(value: object) -> float | None:
    return float(value) if isinstance(value, (int, float)) else None


async def _download_one(
    client: httpx.AsyncClient,
    base_url: str,
    candidate: str,
    code: str,
    file_id: str,
) -> DownloadResult:
    started = time.perf_counter()
    path = f"/candidate-{candidate}/{code}/files/{file_id}"
    if candidate == "a":
        redirect = await client.get(path, follow_redirects=False)
        if redirect.status_code != 307:
            redirect.raise_for_status()
            raise RuntimeError(
                f"Expected direct candidate redirect, got {redirect.status_code}"
            )
        request_id = redirect.headers["x-benchmark-request-id"]
        location = urlparse(redirect.headers["location"])
        # Local mode maps the mock signed-URL path back onto the same local app.
        mock_url = f"{base_url.rstrip('/')}{location.path}?{location.query}"
        stream_request = client.build_request("GET", mock_url)
    else:
        stream_request = client.build_request("GET", path)
        request_id = ""

    digest = hashlib.sha256()
    byte_count = 0
    ttfb = 0.0
    upstream_connection_seconds = None
    upstream_first_byte_seconds = None
    upstream_total_seconds = None
    upstream_started = time.perf_counter()
    async with client.stream(
        stream_request.method, stream_request.url, headers=stream_request.headers
    ) as response:
        response.raise_for_status()
        upstream_connection_seconds = time.perf_counter() - upstream_started
        request_id = request_id or response.headers["x-benchmark-request-id"]
        first = True
        async for chunk in response.aiter_bytes():
            if first:
                ttfb = time.perf_counter() - started
                upstream_first_byte_seconds = time.perf_counter() - upstream_started
                first = False
            digest.update(chunk)
            byte_count += len(chunk)
        upstream_total_seconds = time.perf_counter() - upstream_started
    total = time.perf_counter() - started
    timing_response = await client.get(f"/__benchmark__/metrics/{request_id}")
    timing_response.raise_for_status()
    timing = timing_response.json()
    expected_bytes = int(response.headers.get("content-length", "-1"))
    expected_digest = hashlib.sha256()
    remaining = max(0, expected_bytes)
    expected_block = b"d" * (1024 * 1024)
    while remaining:
        block_size = min(remaining, len(expected_block))
        expected_digest.update(expected_block[:block_size])
        remaining -= block_size
    actual_digest = digest.hexdigest()
    result = DownloadResult(
        candidate="direct" if candidate == "a" else "gateway",
        status_code=response.status_code,
        bytes_received=byte_count,
        sha256=actual_digest,
        checksum_matches_generated_payload=(
            byte_count == expected_bytes
            and actual_digest == expected_digest.hexdigest()
        ),
        expected_bytes=expected_bytes,
        ttfb_seconds=ttfb,
        total_seconds=total,
        authorization_seconds=_parse_timing(timing.get("authorization_seconds")),
        signing_seconds=_parse_timing(timing.get("signing_seconds")),
        upstream_connection_seconds=(
            _parse_timing(timing.get("upstream_connection_seconds"))
            if candidate == "b"
            else upstream_connection_seconds
        ),
        upstream_first_byte_seconds=(
            _parse_timing(timing.get("first_byte_seconds"))
            if candidate == "b"
            else upstream_first_byte_seconds
        ),
        upstream_total_seconds=(
            _parse_timing(timing.get("total_download_seconds"))
            if candidate == "b"
            else upstream_total_seconds
        ),
        throughput_mib_per_second=byte_count / (1024 * 1024) / max(total, 1e-9),
    )
    return result


async def run_trial(
    base_url: str,
    candidate: str,
    concurrency: int,
    code: str,
    file_id: str,
) -> tuple[list[DownloadResult], dict[str, object]]:
    timeout = httpx.Timeout(180.0, connect=10.0)
    async with httpx.AsyncClient(base_url=base_url, timeout=timeout) as client:
        reset = await client.post("/__benchmark__/process/reset")
        reset.raise_for_status()
        results = await asyncio.gather(
            *(
                _download_one(client, base_url, candidate, code, file_id)
                for _ in range(concurrency)
            )
        )
        process = await client.get("/__benchmark__/process")
        process.raise_for_status()
        return results, process.json()


def summarize(results: list[DownloadResult]) -> dict[str, object]:
    totals = [item.total_seconds for item in results]
    ttfbs = [item.ttfb_seconds for item in results]
    throughputs = [item.throughput_mib_per_second for item in results]
    return {
        "candidate": results[0].candidate if results else "unknown",
        "downloads": len(results),
        "all_checksums_match": all(
            item.checksum_matches_generated_payload for item in results
        ),
        "all_byte_counts_match": len({item.bytes_received for item in results}) <= 1,
        "ttfb_median_seconds": statistics.median(ttfbs) if ttfbs else None,
        "total_median_seconds": statistics.median(totals) if totals else None,
        "total_max_seconds": max(totals, default=0.0),
        "throughput_aggregate_mib_per_second": sum(throughputs),
        "requests": [asdict(item) for item in results],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Run a local-only benchmark trial")
    parser.add_argument("--base-url", default="http://127.0.0.1:8010")
    parser.add_argument("--candidate", choices=("a", "b"), required=True)
    parser.add_argument("--concurrency", type=int, choices=(1, 10, 15), default=1)
    parser.add_argument("--code", default="ABC234")
    parser.add_argument("--file-id", default="file-0001")
    args = parser.parse_args()
    parsed = urlparse(args.base_url)
    if parsed.scheme != "http" or parsed.hostname not in {
        "127.0.0.1",
        "localhost",
        "::1",
    }:
        parser.error("Only localhost benchmark targets are allowed")
    results, process = asyncio.run(
        run_trial(
            args.base_url, args.candidate, args.concurrency, args.code, args.file_id
        )
    )
    print(json.dumps({"summary": summarize(results), "process": process}, indent=2))


if __name__ == "__main__":
    main()
