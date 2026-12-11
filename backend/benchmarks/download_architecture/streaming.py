from __future__ import annotations

import time
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING

import httpx

if TYPE_CHECKING:
    from .app import RequestTiming


async def proxy_signed_url(
    client: httpx.AsyncClient,
    signed_url: str,
    timing: RequestTiming,
    *,
    chunk_bytes: int,
) -> AsyncIterator[bytes]:
    """Yield one bounded upstream chunk at a time and record stage timings."""
    started = time.perf_counter()
    try:
        async with client.stream("GET", signed_url) as upstream:
            timing.upstream_connection_seconds = time.perf_counter() - started
            upstream.raise_for_status()
            first = True
            async for chunk in upstream.aiter_bytes(chunk_size=chunk_bytes):
                if first:
                    timing.first_byte_seconds = time.perf_counter() - started
                    first = False
                timing.bytes_sent += len(chunk)
                yield chunk
            timing.completed = True
    finally:
        timing.total_download_seconds = time.perf_counter() - started
