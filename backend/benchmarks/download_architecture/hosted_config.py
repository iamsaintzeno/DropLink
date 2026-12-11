from __future__ import annotations

import base64
import json
import os
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import parse_qs, urlparse
from uuid import UUID

from psycopg.conninfo import conninfo_to_dict

BENCHMARK_BUCKET_ID = "droplink-benchmark"


def _service_key_matches_project(service_key: str, project_ref: str) -> bool:
    parts = service_key.split(".")
    if len(parts) != 3:
        return False
    try:
        payload = parts[1] + "=" * (-len(parts[1]) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload.encode("ascii")))
    except (ValueError, UnicodeError, json.JSONDecodeError):
        return False
    return (
        isinstance(claims, dict)
        and claims.get("role") == "service_role"
        and claims.get("ref") == project_ref
    )


@dataclass(frozen=True)
class ExpiryFixture:
    code: str
    transfer_id: str
    file_id: str
    object_key: str
    expires_at: datetime
    sha256: str


@dataclass(frozen=True)
class HostedSettings:
    enabled: bool
    auth_token: str = field(repr=False)
    project_ref: str
    supabase_url: str
    service_role_key: str = field(repr=False)
    bucket: str
    database_url: str = field(repr=False)
    database_host: str
    database_port: int
    database_name: str
    database_user: str
    fixture_code: str
    fixture_transfer_id: str
    fixture_file_id: str
    fixture_object_key: str
    fixture_size_bytes: int
    fixture_sha256: str
    expiry_a: ExpiryFixture
    expiry_b: ExpiryFixture
    database_role: str = ""
    request_cap_per_candidate: int = 26
    concurrency_cap: int = 15

    @classmethod
    def from_env(cls, environ: dict[str, str] | None = None) -> HostedSettings:
        values = os.environ if environ is None else environ

        def required(name: str) -> str:
            value = values.get(name, "").strip()
            if not value:
                raise ValueError(f"Missing required benchmark setting: {name}")
            return value

        enabled = required("DROPLINK_BENCHMARK_ENABLED").lower() == "true"
        if not enabled:
            raise ValueError("Hosted benchmark service is disabled")
        project_ref = required("DROPLINK_BENCHMARK_EXPECTED_PROJECT_REF")
        supabase_url = required("DROPLINK_BENCHMARK_SUPABASE_URL")
        parsed_supabase = urlparse(supabase_url)
        if (
            parsed_supabase.scheme != "https"
            or parsed_supabase.path
            or parsed_supabase.query
            or parsed_supabase.fragment
            or parsed_supabase.hostname != f"{project_ref}.supabase.co"
            or parsed_supabase.port not in {None, 443}
            or parsed_supabase.username is not None
            or parsed_supabase.password is not None
        ):
            raise ValueError(
                "Supabase URL does not match the pinned development project"
            )
        service_role_key = required("DROPLINK_BENCHMARK_SERVICE_ROLE_KEY")
        if not _service_key_matches_project(service_role_key, project_ref):
            raise ValueError(
                "Service-role credential does not identify the pinned "
                "development project"
            )
        bucket = required("DROPLINK_BENCHMARK_BUCKET")
        if bucket != BENCHMARK_BUCKET_ID:
            raise ValueError(
                "Hosted benchmark must use the private droplink-benchmark bucket"
            )

        database_url = required("DROPLINK_BENCHMARK_DATABASE_URL")
        database_host = required("DROPLINK_BENCHMARK_DATABASE_HOST").lower()
        database_port = int(required("DROPLINK_BENCHMARK_DATABASE_PORT"))
        database_name = required("DROPLINK_BENCHMARK_DATABASE_NAME")
        database_user = required("DROPLINK_BENCHMARK_DATABASE_USER")
        database_role = required("DROPLINK_BENCHMARK_DATABASE_ROLE")
        validate_database_configuration(
            database_url,
            database_host,
            database_port,
            database_name,
            database_user,
            database_role,
            project_ref,
        )

        code = required("DROPLINK_BENCHMARK_FIXTURE_CODE")
        if (
            len(code) != 6
            or not code.isascii()
            or not code.isalnum()
            or code.upper() != code
        ):
            raise ValueError(
                "Benchmark fixture code must be six uppercase alphanumeric characters"
            )
        transfer_id = required("DROPLINK_BENCHMARK_FIXTURE_TRANSFER_ID")
        file_id = required("DROPLINK_BENCHMARK_FIXTURE_FILE_ID")
        object_key = required("DROPLINK_BENCHMARK_FIXTURE_OBJECT_KEY")
        try:
            transfer_hex = UUID(transfer_id).hex
            file_hex = UUID(file_id).hex
        except ValueError as exc:
            raise ValueError("Benchmark fixture IDs must be UUIDs") from exc
        if object_key != f"transfers/{transfer_hex}/{file_hex}":
            raise ValueError(
                "Fixture object key does not match the pinned benchmark transfer"
            )
        fixture_size = int(required("DROPLINK_BENCHMARK_FIXTURE_SIZE_BYTES"))
        if fixture_size != 50_000_000:
            raise ValueError(
                "Hosted benchmark fixture must be exactly 50,000,000 bytes"
            )

        def expiry_fixture(candidate: str) -> ExpiryFixture:
            prefix = f"DROPLINK_BENCHMARK_EXPIRY_{candidate}_"
            expiry_code = required(prefix + "CODE")
            if (
                len(expiry_code) != 6
                or not expiry_code.isascii()
                or not expiry_code.isalnum()
                or expiry_code.upper() != expiry_code
            ):
                raise ValueError(
                    "Expiry fixture code must be six uppercase alphanumeric characters"
                )
            expiry_transfer_id = required(prefix + "TRANSFER_ID")
            expiry_file_id = required(prefix + "FILE_ID")
            expiry_key = required(prefix + "OBJECT_KEY")
            try:
                expiry_transfer_hex = UUID(expiry_transfer_id).hex
                expiry_file_hex = UUID(expiry_file_id).hex
            except ValueError as exc:
                raise ValueError("Expiry fixture IDs must be UUIDs") from exc
            if expiry_key != f"transfers/{expiry_transfer_hex}/{expiry_file_hex}":
                raise ValueError(
                    "Expiry fixture object key does not match its transfer"
                )
            expires_at = datetime.fromisoformat(
                required(prefix + "EXPIRES_AT").replace("Z", "+00:00")
            )
            if expires_at.tzinfo is None:
                raise ValueError("Expiry fixture timestamp must include a timezone")
            sha256 = validate_checksum(required(prefix + "SHA256"))
            return ExpiryFixture(
                expiry_code,
                expiry_transfer_id,
                expiry_file_id,
                expiry_key,
                expires_at,
                sha256,
            )

        expiry_a = expiry_fixture("A")
        expiry_b = expiry_fixture("B")
        if len({code, expiry_a.code, expiry_b.code}) != 3:
            raise ValueError("Benchmark fixture codes must be distinct")

        return cls(
            enabled=enabled,
            auth_token=required("DROPLINK_BENCHMARK_AUTH_TOKEN"),
            project_ref=project_ref,
            supabase_url=supabase_url.rstrip("/"),
            service_role_key=service_role_key,
            bucket=bucket,
            database_url=database_url,
            database_host=database_host,
            database_port=database_port,
            database_name=database_name,
            database_user=database_user,
            fixture_code=code,
            fixture_transfer_id=transfer_id,
            fixture_file_id=file_id,
            fixture_object_key=object_key,
            fixture_size_bytes=fixture_size,
            fixture_sha256=validate_checksum(
                required("DROPLINK_BENCHMARK_FIXTURE_SHA256")
            ),
            database_role=database_role,
            expiry_a=expiry_a,
            expiry_b=expiry_b,
        )


def validate_checksum(value: str) -> str:
    value = value.lower()
    if len(value) != 64 or any(c not in "0123456789abcdef" for c in value):
        raise ValueError("Benchmark checksum must be a SHA-256 hex digest")
    return value


def validate_storage_identity(origin: str, project_ref: str, bucket: str) -> None:
    if (
        not project_ref
        or origin != f"https://{project_ref}.supabase.co"
        or bucket != BENCHMARK_BUCKET_ID
    ):
        raise ValueError("Storage identity must match the expected benchmark project")


def validate_database_configuration(
    url: str,
    host: str,
    port: int,
    database: str,
    login: str,
    role: str,
    project_ref: str,
) -> dict[str, str]:
    # Parse locally only. Never include the URI or libpq's parser error in errors.
    try:
        parsed = urlparse(url)
        query = parse_qs(parsed.query, keep_blank_values=True, strict_parsing=True)
        if (
            parsed.scheme not in {"postgres", "postgresql"}
            or parsed.fragment
            or query != {"sslmode": ["verify-full"]}
        ):
            raise ValueError()
        params = conninfo_to_dict(url)
        expected = {
            "host": host,
            "port": str(port),
            "dbname": database,
            "user": login,
            "sslmode": "verify-full",
        }
        if (
            set(params) != set(expected) | {"password"}
            or not params.get("password")
            or any(params.get(k) != v for k, v in expected.items())
            or not host
            or "," in host
            or "/" in host
            or port != 5432
            or not role
            or not project_ref
            or login != f"{role}.{project_ref}"
        ):
            raise ValueError()
    except Exception:
        raise ValueError(
            "Database identity, connection options or TLS mismatch"
        ) from None
    return params
