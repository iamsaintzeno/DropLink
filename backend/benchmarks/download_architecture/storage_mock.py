from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

import httpx


@dataclass(frozen=True)
class MockSignedUrl:
    url: str
    expires_at: float


class GeneratedByteStream(httpx.AsyncByteStream):
    def __init__(self, size: int, chunk_bytes: int, on_chunk=None) -> None:
        self.size = size
        self.chunk_bytes = chunk_bytes
        self.on_chunk = on_chunk
        self.chunks_yielded = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        remaining = self.size
        while remaining:
            size = min(self.chunk_bytes, remaining)
            self.chunks_yielded += 1
            if self.on_chunk:
                self.on_chunk(size)
            yield b"d" * size
            remaining -= size

    async def aclose(self) -> None:
        return None


class LocalStorageMock:
    """Supabase-like signed URL mock; never makes network requests."""

    def __init__(
        self, *, clock, object_sizes: dict[str, int], chunk_bytes: int
    ) -> None:
        self.clock = clock
        self.object_sizes = dict(object_sizes)
        self.chunk_bytes = chunk_bytes
        self._tokens: dict[str, tuple[str, float]] = {}
        self.opened: list[str] = []
        self.last_stream: GeneratedByteStream | None = None

    def create_signed_download_url(self, object_key: str, ttl_seconds: int) -> str:
        if object_key not in self.object_sizes:
            raise ValueError("Unknown generated benchmark object")
        token = uuid4().hex
        expires_at = self.clock() + ttl_seconds
        self._tokens[token] = (object_key, expires_at)
        return f"http://benchmark.local/mock-storage/{object_key}?token={token}"

    def _object_for_url(self, url: str) -> str:
        parsed = urlparse(url)
        token_values = parse_qs(parsed.query).get("token", [])
        if len(token_values) != 1:
            raise ValueError("Signed URL token is missing")
        token = token_values[0]
        token_info = self._tokens.get(token)
        if token_info is None or self.clock() >= token_info[1]:
            raise ValueError("Signed URL is invalid or expired")
        object_key = token_info[0]
        if parsed.path != f"/mock-storage/{object_key}":
            raise ValueError("Signed URL path mismatch")
        return object_key

    def open_url(self, url: str) -> GeneratedByteStream:
        object_key = self._object_for_url(url)
        self.opened.append(object_key)
        stream = GeneratedByteStream(self.object_sizes[object_key], self.chunk_bytes)
        self.last_stream = stream
        return stream

    def http_handler(self, request: httpx.Request) -> httpx.Response:
        try:
            object_key = self._object_for_url(str(request.url))
        except ValueError:
            return httpx.Response(403, json={"error": "Invalid or expired signed URL"})
        self.opened.append(object_key)
        stream = GeneratedByteStream(self.object_sizes[object_key], self.chunk_bytes)
        self.last_stream = stream
        return httpx.Response(
            200,
            headers={
                "content-type": "application/octet-stream",
                "content-length": str(self.object_sizes[object_key]),
            },
            stream=stream,
        )
