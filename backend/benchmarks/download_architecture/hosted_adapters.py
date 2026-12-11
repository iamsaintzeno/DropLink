from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime
from math import floor
from urllib.parse import quote, urljoin, urlparse

import httpx
import psycopg

from .hosted_config import HostedSettings, validate_database_configuration

AUTHORIZATION_SQL = """
WITH auth_now AS MATERIALIZED (
    SELECT clock_timestamp() AS now_at
)
SELECT i.id, i.storage_key, i.original_filename, i.content_type, i.size_bytes,
       t.expires_at,
       EXTRACT(EPOCH FROM (t.expires_at - auth_now.now_at)) AS remaining_ttl_seconds
FROM droplink.public_code_claims AS c
JOIN droplink.transfers AS t ON t.id = c.transfer_id
JOIN droplink.transfer_items AS i ON i.transfer_id = t.id
CROSS JOIN auth_now
WHERE c.code = %s
  AND c.claim_state = 'active'
  AND t.status = 'active'
  AND t.expires_at > auth_now.now_at
  AND i.id = %s
LIMIT 1
"""


@dataclass(frozen=True)
class AuthorizedFile:
    file_id: str
    object_key: str
    filename: str
    content_type: str
    size_bytes: int
    remaining_ttl_seconds: float
    expires_at: datetime


class PostgresAuthorizer:
    """Read-only query adapter. The database role must have SELECT only."""

    def __init__(self, settings: HostedSettings) -> None:
        self.settings = settings

    def _connect(self):
        settings = self.settings
        params = validate_database_configuration(
            settings.database_url,
            settings.database_host,
            settings.database_port,
            settings.database_name,
            settings.database_user,
            settings.database_role,
            settings.project_ref,
        )
        # Fail on ambient libpq configuration rather than silently merging it.
        # Inspect names only, never credential values.
        if any(name.startswith("PG") for name in os.environ):
            raise RuntimeError("Ambient libpq settings are not permitted")
        return psycopg.connect(
            **params,
            connect_timeout=5,
            options="-c default_transaction_read_only=on -c statement_timeout=10000",
        )

    def _verify_connection(self, conn) -> None:
        actual = conn.info.get_parameters()
        # get_parameters() omits libpq defaults, including port 5432. Read the
        # effective identity via properties, without ever reading the password.
        actual.update(
            host=conn.info.host,
            port=str(conn.info.port),
            dbname=conn.info.dbname,
            user=conn.info.user,
        )
        expected = {
            "host": self.settings.database_host,
            "port": str(self.settings.database_port),
            "dbname": self.settings.database_name,
            "user": self.settings.database_user,
            "sslmode": "verify-full",
            "options": "-c default_transaction_read_only=on -c statement_timeout=10000",
        }
        if (
            any(actual.get(key) != value for key, value in expected.items())
            or actual.get("hostaddr")
            or actual.get("service")
            or not conn.pgconn.ssl_in_use
        ):
            raise RuntimeError("Effective database connection identity mismatch")

    def verify_identity(self) -> None:
        with self._connect() as conn:
            self._verify_connection(conn)
            with conn.cursor() as cursor:
                cursor.execute(
                    """
        SELECT current_database(), current_user, inet_server_port(),
               session_user,
               r.rolsuper, r.rolcreatedb, r.rolcreaterole,
               r.rolreplication, r.rolbypassrls,
               has_schema_privilege(current_user, 'droplink', 'USAGE'),
               has_schema_privilege(current_user, 'droplink', 'CREATE'),
               has_database_privilege(current_user, current_database(), 'CREATE'),
               has_table_privilege(
                 current_user, 'droplink.public_code_claims', 'SELECT'
               ),
               has_table_privilege(current_user, 'droplink.transfers', 'SELECT'),
               has_table_privilege(current_user, 'droplink.transfer_items', 'SELECT'),
               (
                 EXISTS (SELECT 1 FROM pg_auth_members WHERE member = r.oid)
                 OR EXISTS (
                   SELECT 1 FROM pg_namespace n
                   WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
                     AND has_schema_privilege(current_user, n.oid, 'CREATE')
                 )
                 OR EXISTS (
                   SELECT 1 FROM pg_class c
                   JOIN pg_namespace n ON n.oid = c.relnamespace
                   WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
                     AND (
                       CASE WHEN c.relkind IN ('r','p','v','m','f') THEN (
                         has_table_privilege(
                            current_user, c.oid,
                            'INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER'
                          )
                          OR has_any_column_privilege(
                            current_user, c.oid, 'INSERT,UPDATE,REFERENCES'
                          )
                         OR (has_any_column_privilege(
                              current_user, c.oid, 'SELECT'
                            )
                             AND c.oid NOT IN (
                               'droplink.public_code_claims'::regclass,
                               'droplink.transfers'::regclass,
                               'droplink.transfer_items'::regclass
                             ))
                       )
                       WHEN c.relkind = 'S' THEN has_sequence_privilege(
                          current_user, c.oid, 'USAGE,SELECT,UPDATE'
                        )
                       ELSE false END
                     )
                 )
               ) AS unsafe_privileges
        FROM pg_roles r WHERE r.rolname = current_user
                    """
                )
                row = cursor.fetchone()
                # Build a separate query only on servers that recognize MAINTAIN.
                if conn.info.server_version >= 170000:
                    cursor.execute(
                        """
                        SELECT EXISTS (
                            SELECT 1 FROM pg_class c
                            JOIN pg_namespace n ON n.oid = c.relnamespace
                            WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f')
                              AND n.nspname !~ '^pg_'
                              AND n.nspname <> 'information_schema'
                              AND has_table_privilege(current_user, c.oid, 'MAINTAIN')
                        )
                        """
                    )
                    maintenance = cursor.fetchone()
                    if maintenance is None or maintenance[0] is not False:
                        raise RuntimeError("Unintended MAINTAIN privilege")
        if (
            row is None
            or row[0] != self.settings.database_name
            or row[1] != self.settings.database_role
            or row[2] != self.settings.database_port
            or row[3] != self.settings.database_role
            or any(row[4:9])
            or not row[9]
            or row[10]
            or row[11]
            or not all(row[12:15])
            or row[15]
        ):
            raise RuntimeError("Connected database identity or read-only role mismatch")

    def authorize(self, code: str, file_id: str) -> AuthorizedFile | None:
        with self._connect() as conn:
            self._verify_connection(conn)
            with conn.cursor() as cursor:
                cursor.execute("SET TRANSACTION READ ONLY")
                cursor.execute(AUTHORIZATION_SQL, (code, file_id))
                row = cursor.fetchone()
        if row is None:
            return None
        return AuthorizedFile(
            file_id=str(row[0]),
            object_key=row[1],
            filename=row[2],
            content_type=row[3],
            size_bytes=row[4],
            remaining_ttl_seconds=float(row[6]),
            expires_at=row[5],
        )


class SignedDownloadStorage:
    """Signing-only adapter; it deliberately exposes no Storage deletion API."""

    def __init__(
        self,
        settings: HostedSettings,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.settings = settings
        self.origin = settings.supabase_url
        self.client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(15.0, connect=5.0),
            headers={
                "apikey": settings.service_role_key,
                "Authorization": f"Bearer {settings.service_role_key}",
            },
            follow_redirects=False,
        )

    async def create_signed_download_url(
        self, object_key: str, remaining_ttl_seconds: float
    ) -> tuple[str, int]:
        segments = object_key.split("/")
        if (
            not object_key
            or object_key.startswith("/")
            or any(segment in {"", ".", ".."} for segment in segments)
            or "\\" in object_key
        ):
            raise ValueError("Invalid benchmark Storage object key")
        lifetime = min(300, floor(remaining_ttl_seconds) - 30)
        if lifetime <= 0:
            raise ValueError("Insufficient transfer lifetime for signed URL")
        bucket = quote(self.settings.bucket, safe="")
        key = quote(object_key, safe="/")
        expected_path = f"/storage/v1/object/sign/{bucket}/{key}"
        response = await self.client.post(
            f"{self.origin}{expected_path}", json={"expiresIn": lifetime}
        )
        response.raise_for_status()
        body = response.json()
        if not isinstance(body, dict):
            raise ValueError("Invalid signed URL response")
        signed_values = [
            body[field] for field in ("signedURL", "signedUrl") if field in body
        ]
        if len(signed_values) != 1 or not isinstance(signed_values[0], str):
            raise ValueError("Invalid signed URL response")
        url = urljoin(f"{self.origin}/storage/v1/", signed_values[0].lstrip("/"))
        parsed, expected = urlparse(url), urlparse(self.origin)
        if (
            parsed.scheme != "https"
            or parsed.hostname != expected.hostname
            or parsed.port != expected.port
            or parsed.path != expected_path
            or parsed.username is not None
            or parsed.password is not None
            or parsed.fragment
            or not parsed.query
        ):
            raise ValueError("Signed URL does not match the pinned Storage object")
        return url, lifetime

    async def verify_private_bucket(self) -> None:
        bucket = quote(self.settings.bucket, safe="")
        response = await self.client.get(f"{self.origin}/storage/v1/bucket/{bucket}")
        response.raise_for_status()
        body = response.json()
        try:
            file_size_limit = (
                body.get("file_size_limit") if isinstance(body, dict) else None
            )
            file_size_limit = None if file_size_limit is None else int(file_size_limit)
        except (TypeError, ValueError) as exc:
            raise RuntimeError("Benchmark bucket file-size limit is invalid") from exc
        if (
            not isinstance(body, dict)
            or body.get("id") != self.settings.bucket
            or body.get("public") is not False
            or (file_size_limit is not None and file_size_limit < 50_000_000)
        ):
            raise RuntimeError("Configured benchmark bucket is not confirmed private")

    async def close(self) -> None:
        await self.client.aclose()


def verify_fixture_metadata(
    settings: HostedSettings, authorized: AuthorizedFile
) -> None:
    if (
        authorized.object_key != settings.fixture_object_key
        or authorized.size_bytes != settings.fixture_size_bytes
    ):
        raise RuntimeError(
            "Authorized record does not match the pinned benchmark fixture"
        )


def verify_expiry_fixture(fixture, authorized: AuthorizedFile) -> None:
    if (
        authorized.object_key != fixture.object_key
        or authorized.size_bytes != 50_000_000
        or abs((authorized.expires_at - fixture.expires_at).total_seconds()) > 2
    ):
        raise RuntimeError("Authorized record does not match its pinned expiry fixture")
