from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from threading import Event, Lock, Thread
from uuid import uuid4

import httpx
import pytest

import app.cleanup.service as cleanup_module
from app.cleanup.service import CleanupService
from app.config import Settings
from app.migration_runner import load_migrations
from app.migration_runner import run as run_migrations
from app.repositories import (
    MAX_FILE_BYTES,
    MAX_FILES_PER_TRANSFER,
    MAX_TRANSFER_BYTES,
    CleanupJob,
    CleanupObject,
    FileMetadata,
    _validate_files,
    activate_transfer,
    activate_transfer_with_public_code,
    final_verification_deadline,
)
from app.storage.client import (
    ObjectDeletionUnconfirmed,
    StorageError,
    SupabaseStorage,
    _safe_storage_error_diagnostic,
    _sanitize_provider_text,
)
from app.storage.keys import generate_storage_key
from app.transfers import TransferNotUploadable, issue_signed_upload_urls


def _storage(handler) -> SupabaseStorage:
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return SupabaseStorage(
        "https://project.supabase.co",
        "unit-test-key",
        "droplink-files",
        client=client,
    )


@pytest.mark.parametrize(
    ("provider_text", "expected"),
    [
        ("Invalid JWT", "Invalid JWT"),
        ("token=plain-secret-value", "token=[REDACTED]"),
        ('"password":"quoted secret"', "password=[REDACTED]"),
        ("Bearer abc.def.ghi", "Bearer [REDACTED]"),
        (
            "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjMifQ.signature_value_123",
            "[REDACTED_JWT]",
        ),
        (
            "https://storage.example/path?token=signed-token-value",
            "[REDACTED_URL]",
        ),
        (
            "https%3A%2F%2Fstorage.example%2Fpath%3Ftoken%3Dsigned-token-value",
            "[REDACTED_URL]",
        ),
        ("access_token%3Dencoded-access-value", "access_token=[REDACTED]"),
        (
            "provider echoed exact-test-api-key",
            "provider echoed [REDACTED]",
        ),
        ("sb_secret_1234567890abcdef", "[REDACTED_API_KEY]"),
    ],
)
def test_storage_error_text_sanitizes_secrets(
    provider_text: str, expected: str
) -> None:
    assert _sanitize_provider_text(provider_text, "exact-test-api-key") == expected


@pytest.mark.parametrize(
    "assignment",
    [
        "password=secret-value",
        "secret:secret-value",
        "token='secret value'",
        'api_key="secret-value"',
        "authorization:Bearer secret-value",
        "access_token=secret-value",
        "refresh_token='secret value'",
        'service_role_key="secret-value"',
        "anon_key=secret-value",
        "secret_key='secret value'",
        "access_token%3Dencoded-secret-value",
        "%22refresh_token%22%3A%22encoded-secret-value%22",
    ],
)
def test_storage_error_text_redacts_credential_assignments(assignment: str) -> None:
    sanitized = _sanitize_provider_text(assignment, "")
    assert "secret-value" not in sanitized
    assert "secret value" not in sanitized
    assert "encoded-secret-value" not in sanitized
    assert "[REDACTED]" in sanitized


def test_storage_error_diagnostic_omits_unrelated_response_fields() -> None:
    response = httpx.Response(
        400,
        headers={"content-type": "application/json"},
        json={
            "statusCode": 400,
            "errorCode": "InvalidJWT",
            "message": "Invalid JWT",
            "debug_details": "private diagnostic payload",
            "request": {"authorization": "private header value"},
        },
    )

    diagnostic = _safe_storage_error_diagnostic(response, "")

    assert "status=400" in diagnostic
    assert "InvalidJWT" in diagnostic
    assert "Invalid JWT" in diagnostic
    assert "debug_details" not in diagnostic
    assert "private diagnostic payload" not in diagnostic
    assert "authorization" not in diagnostic
    assert "private header value" not in diagnostic


def test_storage_error_diagnostic_is_limited_to_800_characters() -> None:
    response = httpx.Response(
        400,
        json={"message": "provider message " + ("x" * 10_000)},
    )

    diagnostic = _safe_storage_error_diagnostic(response, "")

    assert len(diagnostic) <= 800
    assert len(diagnostic) < 10_000


def test_empty_storage_error_response_reports_body_length_without_text() -> None:
    response = httpx.Response(400, content=b"")

    diagnostic = _safe_storage_error_diagnostic(response, "test-api-key")

    assert "body_bytes=0" in diagnostic
    assert "text_body=" not in diagnostic


def test_non_json_text_response_is_bounded_sanitized_and_binary_is_omitted() -> None:
    body = (
        "Invalid JWT; password=plain-secret; Bearer bearer-secret; "
        "https://storage.invalid/path?token=signed-secret; "
        "access_token%3Dencoded-secret"
    ).encode()
    response = httpx.Response(
        400,
        headers={"content-type": "text/plain"},
        content=body,
    )

    diagnostic = _safe_storage_error_diagnostic(response, "test-api-key")

    assert f"body_bytes={len(body)}" in diagnostic
    assert "Invalid JWT" in diagnostic
    for secret in (
        "plain-secret",
        "bearer-secret",
        "signed-secret",
        "encoded-secret",
        "https://storage.invalid",
    ):
        assert secret not in diagnostic
    assert len(diagnostic) <= 800

    binary_response = httpx.Response(
        400,
        headers={"content-type": "application/octet-stream"},
        content=b"\x00\xff\x10binary response bytes",
    )
    binary_diagnostic = _safe_storage_error_diagnostic(binary_response, "")
    assert f"body_bytes={len(binary_response.content)}" in binary_diagnostic
    assert "text_body=" not in binary_diagnostic
    assert "binary response bytes" not in binary_diagnostic


def test_storage_error_diagnostic_includes_only_safe_allowlisted_headers() -> None:
    response = httpx.Response(
        400,
        headers={
            "content-type": "text/plain",
            "content-length": "11",
            "server": "cloudflare",
            "x-request-id": "request-123",
            "cf-ray": "ray-456",
            "set-cookie": "session=private-secret",
            "location": "https://private.invalid/?token=private-secret",
        },
        content=b"Bad Request",
    )

    diagnostic = _safe_storage_error_diagnostic(response, "")

    assert f"body_bytes={len(response.content)}" in diagnostic
    for header in (
        "content-type",
        "content-length",
        "server",
        "x-request-id",
        "cf-ray",
    ):
        assert header in diagnostic
    assert "set-cookie" not in diagnostic
    assert "private-secret" not in diagnostic
    assert "location" not in diagnostic
    assert "private.invalid" not in diagnostic


def test_storage_http_error_preserves_safe_code_with_diagnostic() -> None:
    storage = _storage(
        lambda request: httpx.Response(
            400,
            json={"code": "InvalidJWT", "message": "Invalid JWT"},
        )
    )

    with pytest.raises(StorageError) as raised:
        storage.create_signed_upload_url("key", 120)

    assert raised.value.safe_code == "STORAGE_HTTP_400"
    assert "InvalidJWT" in str(raised.value)
    assert "Invalid JWT" in str(raised.value)
    storage.close()


def test_signed_download_lifetime_is_capped_and_authorization_is_backend_only() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "signedURL": ("/object/sign/droplink-files/transfers/a/file?token=x")
            },
        )

    storage = _storage(handler)
    signed = storage.create_signed_download_url("transfers/a/file", 45)

    assert signed.expires_in_seconds == 15
    assert signed.url == (
        "https://project.supabase.co/storage/v1/object/sign/droplink-files/"
        "transfers/a/file?token=x"
    )
    assert json.loads(requests[0].content) == {"expiresIn": 15}
    assert requests[0].headers["Authorization"] == "Bearer unit-test-key"
    storage.close()


def test_signed_url_response_must_stay_on_project_storage_origin() -> None:
    storage = _storage(
        lambda request: httpx.Response(
            200, json={"signedURL": "https://attacker.example/steal?token=x"}
        )
    )

    with pytest.raises(StorageError, match="INVALID_SIGNED_URL_ORIGIN"):
        storage.create_signed_download_url("transfers/a/file", 45)

    storage.close()


def test_signed_url_response_must_match_requested_object_path() -> None:
    storage = _storage(
        lambda request: httpx.Response(
            200,
            json={"signedURL": "/object/sign/other-bucket/other-key"},
        )
    )

    with pytest.raises(StorageError, match="INVALID_SIGNED_URL_ORIGIN"):
        storage.create_signed_download_url("transfers/a/file", 45)

    storage.close()


@pytest.mark.parametrize("key", ["../secret", "transfers/../secret", "a//b", "a\\b"])
def test_storage_signing_rejects_unsafe_object_paths(key: str) -> None:
    storage = _storage(lambda request: httpx.Response(500))

    with pytest.raises(ValueError, match="Invalid generated Storage key"):
        storage.create_signed_download_url(key, 45)

    storage.close()


@pytest.mark.parametrize("remaining", [301, 300, 31])
def test_signed_download_expiry_never_exceeds_five_minutes(remaining: int) -> None:
    request_payload: list[dict[str, int]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        request_payload.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={"signedUrl": "/object/sign/droplink-files/key?token=x"},
        )

    storage = _storage(handler)
    signed = storage.create_signed_download_url("key", remaining)

    expected = min(300, remaining - 30)
    assert signed.expires_in_seconds == expected
    assert request_payload == [{"expiresIn": expected}]
    storage.close()


@pytest.mark.parametrize(
    ("remaining", "expected"),
    [
        (29, None),
        (30, None),
        (30.999, None),
        (31, 1),
        (31.999, 1),
        (329, 299),
        (330, 300),
        (900, 300),
    ],
)
def test_signed_download_safety_margin_boundaries(
    remaining: float, expected: int | None
) -> None:
    storage = _storage(
        lambda request: httpx.Response(
            200, json={"signedURL": "/object/sign/droplink-files/key?token=x"}
        )
    )

    if expected is None:
        with pytest.raises(ValueError, match="insufficient remaining lifetime"):
            storage.create_signed_download_url("key", remaining)
    else:
        signed = storage.create_signed_download_url("key", remaining)
        assert signed.expires_in_seconds == expected
    storage.close()


@pytest.mark.parametrize("remaining", [float("inf"), float("-inf"), float("nan")])
def test_signed_download_rejects_non_finite_remaining_lifetime(
    remaining: float,
) -> None:
    storage = _storage(lambda request: httpx.Response(500))

    with pytest.raises(ValueError, match="finite seconds"):
        storage.create_signed_download_url("key", remaining)

    storage.close()


def test_signed_upload_uses_url_response_and_empty_request_body() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "url": "/object/upload/sign/droplink-files/key?token=x",
                "token": "x",
                "path": "key",
            },
        )

    storage = _storage(handler)
    signed = storage.create_signed_upload_url("key", 120)

    assert signed.url == (
        "https://project.supabase.co/storage/v1/object/upload/sign/"
        "droplink-files/key?token=x"
    )
    assert signed.expires_in_seconds == 7200
    assert json.loads(requests[0].content) == {}
    storage.close()


def test_default_supabase_client_has_bounded_network_timeouts() -> None:
    storage = SupabaseStorage(
        "https://project.supabase.co",
        "unit-test-key",
        "droplink-files",
    )

    timeout = storage._client.timeout
    assert timeout.connect == 5.0
    assert timeout.read == 15.0
    assert timeout.write == 15.0
    assert timeout.pool == 15.0
    storage.close()


@pytest.mark.parametrize(
    ("body", "error_code"),
    [
        ({}, "INVALID_SIGNED_URL_RESPONSE"),
        (
            {"signedURL": "/object/upload/sign/droplink-files/key?token=x"},
            "INVALID_SIGNED_URL_RESPONSE",
        ),
        ({"url": ""}, "INVALID_SIGNED_URL_RESPONSE"),
        ({"url": None}, "INVALID_SIGNED_URL_RESPONSE"),
        (
            {"url": "/object/upload/sign/other-bucket/key?token=x"},
            "INVALID_SIGNED_URL_ORIGIN",
        ),
        (
            {
                "url": "/object/upload/sign/droplink-files/key?token=x",
                "signedURL": "/object/upload/sign/droplink-files/key?token=x",
            },
            "INVALID_SIGNED_URL_RESPONSE",
        ),
        (
            {"url": "/object/upload/sign/droplink-files/key"},
            "INVALID_SIGNED_URL_RESPONSE",
        ),
    ],
)
def test_signed_upload_rejects_invalid_or_unexpected_response(
    body: dict[str, object], error_code: str
) -> None:
    storage = _storage(lambda request: httpx.Response(200, json=body))

    with pytest.raises(StorageError, match=error_code):
        storage.create_signed_upload_url("key", 120)

    storage.close()


def test_signed_upload_still_rejects_too_large_caller_lifetime_hint() -> None:
    storage = _storage(lambda request: httpx.Response(500))

    with pytest.raises(ValueError, match="between 1 and 300 seconds"):
        storage.create_signed_upload_url("key", 301)

    storage.close()


def test_delete_requires_confirmed_absence() -> None:
    requests: list[httpx.Request] = []
    object_key = generate_storage_key(uuid4(), uuid4())

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.method == "DELETE":
            return httpx.Response(200, json={"message": "deleted"})
        return httpx.Response(200, json=[])

    storage = _storage(handler)
    storage.delete_object_confirmed("droplink-files", object_key)

    assert requests[0].method == "DELETE"
    assert requests[0].url == (
        "https://project.supabase.co/storage/v1/object/droplink-files"
    )
    assert json.loads(requests[0].content) == {"prefixes": [object_key]}
    assert requests[1].url.path.endswith("/object/list/droplink-files")
    storage.close()


def test_delete_http_400_raises_safe_error_without_existence_check(
    monkeypatch,
) -> None:
    object_key = generate_storage_key(uuid4(), uuid4())
    storage = _storage(
        lambda request: httpx.Response(
            400,
            json={
                "statusCode": 400,
                "code": "InvalidKey",
                "message": (
                    "Invalid key; Bearer bearer-secret-value; "
                    "https://storage.invalid/path?token=signed-secret-value; "
                    "password=plain-secret-value; "
                    "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjMifQ.signature_value_123"
                ),
                "debug_details": "unapproved-provider-detail",
            },
        )
    )

    def unexpected_existence_check(*_args) -> bool:
        pytest.fail("HTTP 400 must be raised before the independent list check")

    monkeypatch.setattr(storage, "object_exists", unexpected_existence_check)
    try:
        with pytest.raises(StorageError) as raised:
            storage.delete_object_confirmed("droplink-files", object_key)
    finally:
        storage.close()

    assert raised.value.safe_code == "STORAGE_HTTP_400"
    diagnostic = str(raised.value)
    assert "InvalidKey" in diagnostic
    assert "Invalid key" in diagnostic
    for sensitive_value in (
        "bearer-secret-value",
        "storage.invalid",
        "signed-secret-value",
        "plain-secret-value",
        "signature_value_123",
        "unapproved-provider-detail",
    ):
        assert sensitive_value not in diagnostic
    assert len(diagnostic) <= 820


def test_delete_http_400_malformed_oversized_response_is_bounded() -> None:
    object_key = generate_storage_key(uuid4(), uuid4())
    body = b'{"message":"' + (b"x" * 10_000)
    storage = _storage(
        lambda request: httpx.Response(
            400,
            headers={"content-type": "application/json"},
            content=body,
        )
    )
    try:
        with pytest.raises(StorageError) as raised:
            storage.delete_object_confirmed("droplink-files", object_key)
    finally:
        storage.close()

    assert raised.value.safe_code == "STORAGE_HTTP_400"
    diagnostic = str(raised.value)
    assert f"body_bytes={len(body)}" in diagnostic
    assert len(diagnostic) <= 820
    assert "x" * 1000 not in diagnostic


def test_delete_http_400_records_retryable_safe_code_and_retains_locator(
    monkeypatch, caplog
) -> None:
    object_key = generate_storage_key(uuid4(), uuid4())
    now = datetime.now(timezone.utc)
    locator = CleanupObject("droplink-files", object_key)
    lease_token = uuid4()
    job = CleanupJob(
        id=uuid4(),
        lease_token=lease_token,
        code="ABC123",
        objects=(locator,),
        stage="final",
        final_verification_at=now - timedelta(seconds=1),
    )
    persisted = {
        "attempt_count": 0,
        "next_attempt_at": now - timedelta(seconds=1),
        "lease_until": now + timedelta(minutes=2),
        "lease_token": lease_token,
        "last_error_code": None,
        "objects": [locator],
    }

    class Result:
        def fetchone(self):
            return (job.id,)

    class Connection:
        @contextmanager
        def transaction(self):
            yield self

        def execute(self, query: str, params: tuple[object, ...]):
            assert "UPDATE droplink.cleanup_jobs" in query
            error_code, job_id, token = params
            assert job_id == job.id
            if token != persisted["lease_token"]:
                return type("EmptyResult", (), {"fetchone": lambda self: None})()
            persisted["attempt_count"] += 1
            persisted["next_attempt_at"] = now + timedelta(seconds=5)
            persisted["lease_until"] = None
            persisted["lease_token"] = None
            persisted["last_error_code"] = error_code
            return Result()

    class Database:
        @contextmanager
        def connection(self):
            yield Connection()

    settings = Settings(
        database_url="postgresql://unused",
        supabase_url="https://project.supabase.co",
        service_role_key="unit-test-key",
        storage_bucket="droplink-files",
    )
    storage = _storage(
        lambda request: httpx.Response(
            400,
            json={
                "code": "InvalidKey",
                "message": (
                    "Invalid object key; access_token=fake-access-secret; "
                    "Bearer fake-bearer-secret; "
                    "https://storage.invalid/object?token=fake-signed-token; "
                    "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjMifQ.fake_signature_value; "
                    "password=fake-password-secret"
                ),
            },
        )
    )
    monkeypatch.setattr(cleanup_module, "renew_cleanup_lease", lambda *a, **k: True)
    monkeypatch.setattr(
        cleanup_module,
        "finalize_cleanup_job",
        lambda *_args: pytest.fail("A failed DELETE must not finalize the job"),
    )

    try:
        complete = CleanupService(Database(), storage, settings)._process_claimed_job(
            job
        )
    finally:
        storage.close()

    assert not complete
    log_output = caplog.text
    assert str(job.id) in log_output
    assert "STORAGE_HTTP_400" in log_output
    assert "InvalidKey" in log_output
    assert "Invalid object key" in log_output
    for sensitive_value in (
        "fake-access-secret",
        "fake-bearer-secret",
        "storage.invalid",
        "fake-signed-token",
        "fake_signature_value",
        "fake-password-secret",
    ):
        assert sensitive_value not in log_output
    assert persisted["attempt_count"] == 1
    assert persisted["last_error_code"] == "STORAGE_HTTP_400"
    assert persisted["next_attempt_at"] > now
    assert persisted["lease_until"] is None
    assert persisted["lease_token"] is None
    assert persisted["objects"] == [locator]


def test_cleanup_logs_only_exception_class_for_non_storage_errors(
    monkeypatch, caplog
) -> None:
    now = datetime.now(timezone.utc)
    locator = CleanupObject("droplink-files", generate_storage_key(uuid4(), uuid4()))
    job = CleanupJob(
        id=uuid4(),
        lease_token=uuid4(),
        code="ABC123",
        objects=(locator,),
        stage="final",
        final_verification_at=now - timedelta(seconds=1),
    )
    raw_message = "private https://storage.invalid/?token=do-not-log"

    class Database:
        @contextmanager
        def connection(self):
            yield object()

    class FailingStorage:
        def delete_object_confirmed(self, bucket: str, key: str) -> None:
            raise httpx.ConnectError(raw_message)

    settings = Settings(
        database_url="postgresql://unused",
        supabase_url="https://project.supabase.co",
        service_role_key="unit-test-key",
        storage_bucket="droplink-files",
    )
    recorded_codes: list[str] = []
    monkeypatch.setattr(cleanup_module, "renew_cleanup_lease", lambda *a, **k: True)
    monkeypatch.setattr(
        cleanup_module,
        "record_cleanup_failure",
        lambda _connection, _job_id, _lease_token, error_code: (
            recorded_codes.append(error_code) or True
        ),
    )

    complete = CleanupService(
        Database(), FailingStorage(), settings
    )._process_claimed_job(job)

    assert not complete
    assert "STORAGE_UNAVAILABLE" in caplog.text
    assert "ConnectError" in caplog.text
    assert raw_message not in caplog.text
    assert "storage.invalid" not in caplog.text
    assert "do-not-log" not in caplog.text
    assert recorded_codes == ["STORAGE_UNAVAILABLE"]


def test_delete_does_not_treat_unconfirmed_object_as_absent() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "DELETE":
            return httpx.Response(200)
        return httpx.Response(200, json=[{"name": "file.txt"}])

    storage = _storage(handler)

    with pytest.raises(ObjectDeletionUnconfirmed):
        storage.delete_object_confirmed("droplink-files", "transfers/a/file.txt")

    storage.close()


def test_storage_key_is_generated_from_opaque_identifiers() -> None:
    transfer_id = uuid4()
    item_id = uuid4()

    assert generate_storage_key(transfer_id, item_id) == (
        f"transfers/{transfer_id.hex}/{item_id.hex}"
    )


def test_transfer_limits_accept_maximum_and_reject_overflow() -> None:
    _validate_files(
        [FileMetadata(f"file-{index}", 0) for index in range(MAX_FILES_PER_TRANSFER)]
    )
    _validate_files([FileMetadata("maximum.bin", MAX_FILE_BYTES)])

    with pytest.raises(ValueError, match="Too many files"):
        _validate_files(
            [
                FileMetadata(f"file-{index}", 0)
                for index in range(MAX_FILES_PER_TRANSFER + 1)
            ]
        )
    with pytest.raises(ValueError, match="Transfer exceeds total size"):
        _validate_files(
            [
                FileMetadata("first.bin", MAX_FILE_BYTES),
                FileMetadata("second.bin", 1),
            ]
        )
    assert MAX_TRANSFER_BYTES == MAX_FILE_BYTES


def test_migration_pair_and_private_bucket_policy_are_versioned() -> None:
    migrations = load_migrations()

    assert [(migration.version, migration.name) for migration in migrations] == [
        ("0001", "phase3_foundation"),
        ("0002", "fix_transfer_item_totals_trigger"),
        ("0003", "delayed_cleanup_verification"),
    ]
    up_sql = migrations[0].up_path.read_text(encoding="utf-8")
    down_sql = migrations[0].down_path.read_text(encoding="utf-8")
    assert "public = false" in up_sql
    assert "file_size_limit = 52428800" in up_sql
    assert (
        "Cannot roll back Phase 3 while DropLink transfer or cleanup data exists"
        in down_sql
    )
    assert "DROP SCHEMA" not in down_sql
    assert "DROP SCHEMA droplink CASCADE" not in down_sql
    assert migrations[0].checksum != migrations[0].down_checksum
    delayed_cleanup_up = migrations[2].up_path.read_text(encoding="utf-8")
    delayed_cleanup_down = migrations[2].down_path.read_text(encoding="utf-8")
    assert "ADD COLUMN cleanup_stage" in delayed_cleanup_up
    assert "ADD COLUMN final_verification_at" in delayed_cleanup_up
    assert "ADD COLUMN lease_token uuid" in delayed_cleanup_up
    assert "cleanup_jobs_lease_pair_check" in delayed_cleanup_up
    assert "(lease_until IS NULL) = (lease_token IS NULL)" in delayed_cleanup_up
    assert "lease_token = NULL" in delayed_cleanup_up
    assert "migration_time + interval '2 hours 60 seconds'" in delayed_cleanup_up
    assert "next_attempt_at = migration_time" in delayed_cleanup_up
    assert "lease_until = NULL" in delayed_cleanup_up
    assert "Cannot roll back delayed cleanup verification" in delayed_cleanup_down
    assert "DROP COLUMN lease_token" in delayed_cleanup_down


def test_migration_runner_rejects_unknown_direction() -> None:
    with pytest.raises(ValueError, match="Migration direction"):
        run_migrations("sideways")


def test_settings_hide_secrets_and_require_complete_configuration(monkeypatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://test:test@localhost:5432/test")
    monkeypatch.setenv("SUPABASE_URL", "https://project.supabase.co")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "unit-test-key")
    monkeypatch.setenv("SUPABASE_STORAGE_BUCKET", "droplink-files")
    settings = Settings.from_env()

    assert settings is not None
    assert "unit-test-key" not in repr(settings)
    monkeypatch.delenv("SUPABASE_STORAGE_BUCKET")

    with pytest.raises(RuntimeError, match="SUPABASE_STORAGE_BUCKET"):
        Settings.from_env()


@pytest.mark.parametrize("ttl", ["", "invalid", "1.5", "0", "-1", "2147483648"])
def test_settings_reject_invalid_transfer_ttl_even_when_worker_is_disabled(
    monkeypatch, ttl: str
) -> None:
    monkeypatch.setenv("CLEANUP_WORKER_ENABLED", "false")
    monkeypatch.setenv("TRANSFER_TTL_MINUTES", ttl)

    with pytest.raises(RuntimeError, match="TRANSFER_TTL_MINUTES"):
        Settings.from_env()


def test_settings_loads_default_and_configured_transfer_ttl(monkeypatch) -> None:
    monkeypatch.setenv("CLEANUP_WORKER_ENABLED", "true")
    monkeypatch.setenv("DATABASE_URL", "postgresql://test:test@localhost:5432/test")
    monkeypatch.setenv("SUPABASE_URL", "https://project.supabase.co")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "unit-test-key")
    monkeypatch.setenv("SUPABASE_STORAGE_BUCKET", "droplink-files")
    monkeypatch.delenv("TRANSFER_TTL_MINUTES", raising=False)
    settings = Settings.from_env()
    assert settings is not None
    assert settings.transfer_ttl_minutes == 120

    monkeypatch.setenv("TRANSFER_TTL_MINUTES", "45")
    settings = Settings.from_env()
    assert settings is not None
    assert settings.transfer_ttl_minutes == 45


def test_final_cleanup_deadline_uses_transfer_expiry_or_upload_terminal_time() -> None:
    activated_at = datetime(2026, 11, 21, 12, 0, tzinfo=timezone.utc)
    expires_at = activated_at + timedelta(minutes=120)
    terminal_at = datetime(2026, 11, 21, 13, 0, tzinfo=timezone.utc)

    assert final_verification_deadline("active", expires_at, terminal_at) == (
        expires_at + timedelta(seconds=60)
    )
    expected_upload_deadline = terminal_at + timedelta(hours=2, seconds=60)
    assert final_verification_deadline("uploading", None, terminal_at) == (
        expected_upload_deadline
    )
    assert final_verification_deadline("failed", None, terminal_at) == (
        expected_upload_deadline
    )


def test_final_cleanup_deadline_rejects_active_transfer_without_expiry() -> None:
    with pytest.raises(ValueError, match="expiry timestamp"):
        final_verification_deadline("active", None, datetime.now(timezone.utc))


def test_final_cleanup_deadline_rejects_unknown_transfer_state() -> None:
    with pytest.raises(ValueError, match="terminal transfer state"):
        final_verification_deadline("unknown", None, datetime.now(timezone.utc))


def test_signed_upload_url_issuance_rejects_non_uploading_transfer() -> None:
    class Transaction:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, traceback):
            return False

    class Connection:
        def transaction(self):
            return Transaction()

        def execute(self, query, params):
            if "SELECT status" in query:
                return type("Result", (), {"fetchone": lambda self: ("active",)})()
            raise AssertionError(
                "Items must not be queried for a non-uploading transfer"
            )

    class Storage:
        def create_signed_upload_url(self, object_key):
            raise AssertionError("No URL may be created for an active transfer")

    with pytest.raises(TransferNotUploadable):
        issue_signed_upload_urls(Connection(), Storage(), uuid4())


def test_partial_signed_upload_issuance_returns_no_partial_result() -> None:
    class Transaction:
        def __init__(self) -> None:
            self.exception: BaseException | None = None

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, traceback):
            self.exception = exc
            return False

    class Result:
        def __init__(self, rows):
            self.rows = rows

        def fetchone(self):
            return self.rows[0] if self.rows else None

        def fetchall(self):
            return self.rows

    class Connection:
        def __init__(self) -> None:
            self.tx = Transaction()

        def transaction(self):
            return self.tx

        def execute(self, query, params):
            if "SELECT status" in query:
                return Result([("uploading",)])
            if "SELECT storage_key" in query:
                return Result([("transfers/first",), ("transfers/second",)])
            raise AssertionError(f"Unexpected query: {query}")

    class Storage:
        def __init__(self) -> None:
            self.attempted: list[str] = []

        def create_signed_upload_url(self, object_key):
            self.attempted.append(object_key)
            if object_key == "transfers/second":
                raise StorageError("STORAGE_UNAVAILABLE")
            return type(
                "SignedUrl",
                (),
                {"url": "https://storage.invalid", "expires_in_seconds": 7200},
            )()

    connection = Connection()
    storage = Storage()

    with pytest.raises(StorageError, match="STORAGE_UNAVAILABLE"):
        issue_signed_upload_urls(connection, storage, uuid4())

    assert storage.attempted == ["transfers/first", "transfers/second"]
    assert connection.tx.exception is not None


def test_upload_url_issuance_serializes_with_activation() -> None:
    transfer_id = uuid4()
    state = {"status": "uploading"}
    row_lock = Lock()
    signer_started = Event()
    release_signer = Event()
    activation_attempted = Event()
    activation_finished = Event()
    issued_status: list[str] = []

    class Transaction:
        def __init__(self, role: str) -> None:
            self.role = role

        def __enter__(self):
            if self.role == "activate":
                activation_attempted.set()
            row_lock.acquire()
            return self

        def __exit__(self, exc_type, exc, traceback):
            row_lock.release()
            return False

    class Connection:
        def __init__(self, role: str) -> None:
            self.role = role

        def transaction(self):
            return Transaction(self.role)

        def execute(self, query, params):
            if "SELECT status" in query:
                return type(
                    "Result", (), {"fetchone": lambda self: (state["status"],)}
                )()
            if "SELECT storage_key" in query:
                return type(
                    "Result", (), {"fetchall": lambda self: [("transfers/key",)]}
                )()
            if "UPDATE droplink.transfers" in query:
                state["status"] = "active"
                return type("Result", (), {"fetchone": lambda self: (transfer_id,)})()
            raise AssertionError(f"Unexpected query: {query}")

    class Storage:
        def create_signed_upload_url(self, object_key):
            issued_status.append(state["status"])
            signer_started.set()
            if not release_signer.wait(timeout=3):
                raise TimeoutError("Test did not release the URL signer")
            return type(
                "SignedUrl",
                (),
                {"url": "https://storage.invalid", "expires_in_seconds": 7200},
            )()

    results: list[object] = []

    def issue() -> None:
        results.append(
            issue_signed_upload_urls(Connection("issue"), Storage(), transfer_id)
        )

    def activate() -> None:
        activate_transfer(Connection("activate"), transfer_id, transfer_ttl_minutes=120)
        activation_finished.set()

    issuer = Thread(target=issue)
    activator = Thread(target=activate)
    issuer.start()
    assert signer_started.wait(timeout=3)
    activator.start()
    assert activation_attempted.wait(timeout=3)
    assert not activation_finished.wait(timeout=0.05)
    release_signer.set()
    issuer.join(timeout=3)
    activator.join(timeout=3)

    assert not issuer.is_alive()
    assert not activator.is_alive()
    assert issued_status == ["uploading"]
    assert state["status"] == "active"
    assert len(results) == 1


def test_activation_helpers_pass_configured_ttl_and_fail_closed(monkeypatch) -> None:
    import app.repositories as repositories

    transfer_id = uuid4()

    class Transaction:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, traceback):
            return False

    class Connection:
        def __init__(self):
            self.calls = []

        def transaction(self):
            return Transaction()

        def execute(self, query, params):
            self.calls.append((query, params))
            return type("Result", (), {"fetchone": lambda self: (transfer_id,)})()

    connection = Connection()
    activate_transfer(connection, transfer_id, transfer_ttl_minutes=120)
    update_query, update_params = connection.calls[0]
    assert "make_interval(mins => %s)" in update_query
    assert "clock_timestamp()" in update_query
    assert update_params == (120, transfer_id)

    forwarded = {}

    def fake_activate(conn, item_id, *, transfer_ttl_minutes):
        forwarded["ttl"] = transfer_ttl_minutes

    def fake_claim(conn, item_id, candidates, *, attempts):
        forwarded["attempts"] = attempts
        return "ABC123"

    monkeypatch.setattr(repositories, "activate_transfer", fake_activate)
    monkeypatch.setattr(repositories, "claim_public_code", fake_claim)
    result = activate_transfer_with_public_code(
        connection,
        transfer_id,
        ["ABC123"],
        transfer_ttl_minutes=120,
        attempts=7,
    )
    assert result == "ABC123"
    assert forwarded == {"ttl": 120, "attempts": 7}

    with pytest.raises(ValueError, match="positive integer"):
        activate_transfer(connection, transfer_id, transfer_ttl_minutes=0)
