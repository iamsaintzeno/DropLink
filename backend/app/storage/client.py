from __future__ import annotations

import re
from dataclasses import dataclass
from math import floor
from urllib.parse import parse_qs, quote, unquote, urljoin, urlparse

import httpx


class StorageError(RuntimeError):
    def __init__(self, safe_code: str, diagnostic: str | None = None) -> None:
        message = f"{safe_code} ({diagnostic})" if diagnostic else safe_code
        super().__init__(message)
        self.safe_code = safe_code


class ObjectDeletionUnconfirmed(StorageError):
    def __init__(self) -> None:
        super().__init__("OBJECT_DELETION_UNCONFIRMED")


@dataclass(frozen=True)
class SignedUrl:
    url: str
    expires_in_seconds: int


SIGNED_UPLOAD_URL_LIFETIME_SECONDS = 2 * 60 * 60


class SupabaseStorage:
    def __init__(
        self,
        project_url: str,
        service_role_key: str,
        bucket: str,
        *,
        client: httpx.Client | None = None,
    ) -> None:
        parsed_project_url = urlparse(project_url)
        if parsed_project_url.scheme != "https" or not parsed_project_url.hostname:
            raise ValueError("Supabase project URL must be an HTTPS origin")
        self._project_origin = (
            f"{parsed_project_url.scheme}://{parsed_project_url.netloc}"
        )
        self._storage_url = f"{self._project_origin}/storage/v1/"
        self._bucket = bucket
        self._client = client or httpx.Client(
            timeout=httpx.Timeout(15.0, connect=5.0),
            headers={
                "apikey": service_role_key,
                "Authorization": f"Bearer {service_role_key}",
            },
        )

        self._client.headers["apikey"] = service_role_key
        self._client.headers["Authorization"] = "Bearer " + service_role_key

    def close(self) -> None:
        self._client.close()

    def create_signed_upload_url(
        self, object_key: str, expires_in_seconds: int = 300
    ) -> SignedUrl:
        """Create a Supabase upload URL (whose lifetime is fixed at two hours).

        ``expires_in_seconds`` is retained as a caller-side bound for compatibility;
        Supabase does not apply it to upload URL expiry.
        """
        if not 1 <= expires_in_seconds <= 300:
            raise ValueError("Upload URL lifetime must be between 1 and 300 seconds")
        response = self._client.post(
            self._endpoint(
                f"object/upload/sign/{quote(self._bucket, safe='')}/"
                f"{_quote_key(object_key)}"
            ),
            json={},
        )
        self._raise_for_storage(response)
        body = self._response_json(response)
        return SignedUrl(
            url=self._absolute_signed_url(
                body,
                f"/storage/v1/object/upload/sign/{quote(self._bucket, safe='')}/"
                f"{_quote_key(object_key)}",
                response_fields=("url",),
            ),
            expires_in_seconds=SIGNED_UPLOAD_URL_LIFETIME_SECONDS,
        )

    def create_signed_download_url(
        self, object_key: str, remaining_ttl_seconds: int | float
    ) -> SignedUrl:
        try:
            whole_remaining_seconds = floor(remaining_ttl_seconds)
        except (OverflowError, TypeError, ValueError) as exc:
            raise ValueError(
                "Remaining transfer lifetime must be finite seconds"
            ) from exc
        expires_in_seconds = min(300, whole_remaining_seconds - 30)
        if expires_in_seconds <= 0:
            raise ValueError(
                "Transfer has insufficient remaining lifetime for a signed URL"
            )
        response = self._client.post(
            self._endpoint(
                f"object/sign/{quote(self._bucket, safe='')}/{_quote_key(object_key)}"
            ),
            json={"expiresIn": expires_in_seconds},
        )
        self._raise_for_storage(response)
        body = self._response_json(response)
        return SignedUrl(
            url=self._absolute_signed_url(
                body,
                f"/storage/v1/object/sign/{quote(self._bucket, safe='')}/"
                f"{_quote_key(object_key)}",
                response_fields=("signedURL", "signedUrl"),
            ),
            expires_in_seconds=expires_in_seconds,
        )

    def delete_object_confirmed(self, bucket: str, object_key: str) -> None:
        if bucket != self._bucket:
            raise StorageError("UNEXPECTED_STORAGE_BUCKET")
        response = self._client.request(
            "DELETE",
            self._endpoint(f"object/{bucket}"),
            json={"prefixes": [object_key]},
        )
        if response.is_error and response.status_code != 404:
            self._raise_for_storage(response)
        if self.object_exists(bucket, object_key):
            raise ObjectDeletionUnconfirmed()

    def object_exists(self, bucket: str, object_key: str) -> bool:
        if bucket != self._bucket:
            raise StorageError("UNEXPECTED_STORAGE_BUCKET")
        parent, _, name = object_key.rpartition("/")
        response = self._client.post(
            self._endpoint(f"object/list/{bucket}"),
            json={
                "prefix": f"{parent}/" if parent else "",
                "limit": 1000,
                "offset": 0,
                "search": name,
            },
        )
        self._raise_for_storage(response)
        objects = self._response_json(response)
        if not isinstance(objects, list):
            raise StorageError("INVALID_STORAGE_LIST_RESPONSE")
        return any(
            isinstance(item, dict) and item.get("name") == name for item in objects
        )

    def _absolute_signed_url(
        self,
        body: object,
        expected_path: str,
        *,
        response_fields: tuple[str, ...],
    ) -> str:
        if not isinstance(body, dict):
            raise StorageError("INVALID_SIGNED_URL_RESPONSE")
        known_url_fields = {"url", "signedURL", "signedUrl"}
        if any(
            field not in response_fields for field in known_url_fields & body.keys()
        ):
            raise StorageError("INVALID_SIGNED_URL_RESPONSE")
        present_fields = [field for field in response_fields if field in body]
        if len(present_fields) != 1:
            raise StorageError("INVALID_SIGNED_URL_RESPONSE")
        signed = body[present_fields[0]]
        if not isinstance(signed, str) or not signed:
            raise StorageError("INVALID_SIGNED_URL_RESPONSE")
        try:
            absolute_url = urljoin(self._storage_url, signed.lstrip("/"))
            parsed = urlparse(absolute_url)
            project = urlparse(self._project_origin)
            parsed_port = parsed.port or 443
            project_port = project.port or 443
            tokens = parse_qs(parsed.query).get("token", [])
        except ValueError as exc:
            raise StorageError("INVALID_SIGNED_URL_ORIGIN") from exc
        if (
            parsed.scheme != "https"
            or parsed.hostname != project.hostname
            or parsed_port != project_port
            or parsed.path != expected_path
            or parsed.username is not None
            or parsed.password is not None
            or parsed.fragment
        ):
            raise StorageError("INVALID_SIGNED_URL_ORIGIN")
        if len(tokens) != 1 or not tokens[0]:
            raise StorageError("INVALID_SIGNED_URL_RESPONSE")
        return absolute_url

    def _endpoint(self, path: str) -> str:
        return urljoin(self._storage_url, path)

    def _raise_for_storage(self, response: httpx.Response) -> None:
        if response.is_error:
            diagnostic = _safe_storage_error_diagnostic(
                response,
                self._client.headers.get("apikey", ""),
            )
            raise StorageError(f"STORAGE_HTTP_{response.status_code}", diagnostic)

    @staticmethod
    def _response_json(response: httpx.Response) -> object:
        try:
            return response.json()
        except ValueError as exc:
            raise StorageError("INVALID_STORAGE_RESPONSE") from exc


def _quote_key(object_key: str) -> str:
    segments = object_key.split("/")
    if (
        not object_key
        or object_key.startswith("/")
        or any(segment in {"", ".", ".."} for segment in segments)
        or "\\" in object_key
        or any(ord(character) < 32 for character in object_key)
    ):
        raise ValueError("Invalid generated Storage key")
    return quote(object_key, safe="/")


_JWT_LIKE = re.compile(
    r"(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{8,}\."
    r"[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
    r"(?![A-Za-z0-9_-])"
)
_BEARER = re.compile(r"(?i)\bBearer\s+[^\s,;\"']+")
_URL = re.compile(r"(?i)\b(?:https?://|www\.)[^\s<>\"]+")
_SECRET_ASSIGNMENT = re.compile(
    r"""(?ix)
    (?<![A-Za-z0-9])[\"']?
    (password|passwd|secret|secret_key|token|access_token|refresh_token|
     service_role_key|anon_key|api[_-]?key|authorization)
    (?![A-Za-z0-9])
    \s*[\"']?\s*[:=]\s*
    (?:\"[^\"]*\"|'[^']*'|[^\s,;&}]+)
    """
)
_KNOWN_API_KEY = re.compile(
    r"(?i)\b(?:sb_secret|sb_publishable|sbp|service_role)_"
    r"[A-Za-z0-9._~-]{8,}"
)
_DIAGNOSTIC_FIELDS = (
    "statusCode",
    "status",
    "code",
    "errorCode",
    "error_code",
    "error",
    "message",
)


def _sanitize_provider_text(value: str, api_key: str) -> str:
    # Decode twice to catch percent-encoded URLs and credential assignments.
    for _ in range(2):
        decoded = unquote(value)
        if decoded == value:
            break
        value = decoded

    if api_key:
        value = value.replace(api_key, "[REDACTED]")
    value = _BEARER.sub("Bearer [REDACTED]", value)
    value = _URL.sub("[REDACTED_URL]", value)
    value = _JWT_LIKE.sub("[REDACTED_JWT]", value)
    value = _KNOWN_API_KEY.sub("[REDACTED_API_KEY]", value)
    return _SECRET_ASSIGNMENT.sub(
        lambda match: f"{match.group(1)}=[REDACTED]",
        value,
    )


def _safe_storage_error_diagnostic(response: httpx.Response, api_key: str) -> str:
    body_bytes = response.content
    safe_headers: dict[str, str] = {}
    for name in (
        "content-type",
        "content-length",
        "server",
        "x-request-id",
        "cf-ray",
    ):
        value = response.headers.get(name)
        if value is None:
            continue
        if name == "content-length":
            safe_headers[name] = (
                value[:20] if re.fullmatch(r"[0-9]{1,20}", value) else "[INVALID]"
            )
        else:
            safe_headers[name] = _sanitize_provider_text(value, api_key)[:120]

    try:
        body = response.json()
        is_json = True
    except ValueError:
        body = None
        is_json = False

    body_type = type(body).__name__
    fields: dict[str, str] = {}
    if isinstance(body, dict):
        for field in _DIAGNOSTIC_FIELDS:
            value = body.get(field)
            if isinstance(value, (str, int, float)):
                fields[field] = _sanitize_provider_text(str(value), api_key)[:160]

    diagnostic = (
        f"status={response.status_code}, body_bytes={len(body_bytes)}, "
        f"headers={safe_headers!r}, body_type={body_type}, fields={fields!r}"
    )

    if not is_json and body_bytes:
        body_prefix = body_bytes[:4096]
        encoding = response.encoding or "utf-8"
        raw_content_type = response.headers.get("content-type", "")
        media_type = raw_content_type.split(";", 1)[0].strip().lower()
        text_media_type = (
            not media_type
            or media_type.startswith("text/")
            or media_type in {"application/json", "application/xml"}
            or media_type.endswith(("+json", "+xml"))
        )
        if text_media_type and _looks_like_text_body(body_prefix, encoding):
            text_body = body_prefix.decode(encoding, errors="strict")
            safe_text = _sanitize_provider_text(text_body, api_key)[:240]
            diagnostic += f", text_body={safe_text!r}"

    return diagnostic[:800]


def _looks_like_text_body(value: bytes, encoding: str) -> bool:
    prefix = value[:4096]
    if not prefix or b"\x00" in prefix:
        return False
    try:
        text = prefix.decode(encoding, errors="strict")
    except (LookupError, UnicodeDecodeError):
        return False
    if not text or "\ufffd" in text:
        return False
    printable = sum(
        character.isprintable() or character.isspace() for character in text
    )
    return printable / len(text) >= 0.85
