from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from urllib.parse import quote

import httpx
import pytest

from benchmarks.download_architecture.hosted_adapters import (
    AUTHORIZATION_SQL,
    AuthorizedFile,
    PostgresAuthorizer,
    SignedDownloadStorage,
    verify_expiry_fixture,
    verify_fixture_metadata,
)
from benchmarks.download_architecture.hosted_config import ExpiryFixture, HostedSettings


def settings() -> HostedSettings:
    expiry = ExpiryFixture(
        "EXP123",
        "transfer-exp",
        "file-exp",
        "transfers/transferexp/fileexp",
        datetime(2026, 11, 25, 12, 0, tzinfo=UTC),
        "a" * 64,
    )
    return HostedSettings(
        enabled=True,
        auth_token="test-token",
        project_ref="devref",
        supabase_url="https://devref.supabase.co",
        service_role_key="service-test-key",
        bucket="droplink-benchmark",
        database_url="postgresql://user.devref:password@pooler.example:5432/postgres?sslmode=verify-full",
        database_host="pooler.example",
        database_port=5432,
        database_name="postgres",
        database_user="user.devref",
        database_role="user",
        fixture_code="MAIN12",
        fixture_transfer_id="transfer-main",
        fixture_file_id="file-main",
        fixture_object_key="transfers/transfer-main/file-main",
        fixture_size_bytes=50_000_000,
        fixture_sha256="b" * 64,
        expiry_a=expiry,
        expiry_b=expiry,
    )


def effective_parameters():
    return {
        "host": "pooler.example",
        "port": "5432",
        "dbname": "postgres",
        "user": "user.devref",
        "sslmode": "verify-full",
        "options": "-c default_transaction_read_only=on -c statement_timeout=10000",
    }


def fake_connection_info(params=None):
    params = effective_parameters() if params is None else params
    return SimpleNamespace(
        server_version=160000,
        host=params.get("host", ""),
        port=int(params.get("port", "5432")),
        dbname=params.get("dbname", ""),
        user=params.get("user", ""),
        # Match psycopg: default-valued fields need not appear in this mapping.
        get_parameters=lambda: {
            k: v for k, v in params.items() if not (k == "port" and v == "5432")
        },
    )


@pytest.fixture(autouse=True)
def no_ambient_libpq(monkeypatch):
    import os

    for name in list(os.environ):
        if name.startswith("PG"):
            monkeypatch.delenv(name)


def test_authorization_query_uses_one_captured_database_timestamp_and_verified_schema():
    assert "WITH auth_now AS MATERIALIZED" in AUTHORIZATION_SQL
    assert "t.expires_at > auth_now.now_at" in AUTHORIZATION_SQL
    assert "t.expires_at - auth_now.now_at" in AUTHORIZATION_SQL
    for verified_column in (
        "c.code",
        "c.claim_state",
        "c.transfer_id",
        "t.status",
        "t.expires_at",
        "i.id",
        "i.transfer_id",
        "i.storage_key",
        "i.original_filename",
        "i.content_type",
        "i.size_bytes",
    ):
        assert verified_column in AUTHORIZATION_SQL


def test_read_only_authorizer_returns_only_confirmed_metadata(monkeypatch) -> None:
    captured = {}

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, sql, params=None):
            captured.setdefault("sql", []).append(sql)
            captured["params"] = params

        def fetchone(self):
            return (
                "file-main",
                "transfers/transfer-main/file-main",
                "fixture.bin",
                "application/octet-stream",
                50_000_000,
                datetime(2026, 11, 25, 12, 0, tzinfo=UTC),
                100.0,
            )

    class Connection:
        pgconn = SimpleNamespace(ssl_in_use=True)
        info = fake_connection_info()

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def cursor(self):
            return Cursor()

    monkeypatch.setattr(
        "benchmarks.download_architecture.hosted_adapters.psycopg.connect",
        lambda *a, **k: Connection(),
    )
    result = PostgresAuthorizer(settings()).authorize("MAIN12", "file-main")
    assert result == AuthorizedFile(
        "file-main",
        "transfers/transfer-main/file-main",
        "fixture.bin",
        "application/octet-stream",
        50_000_000,
        100.0,
        datetime(2026, 11, 25, 12, 0, tzinfo=UTC),
    )
    assert captured["params"] == ("MAIN12", "file-main")
    assert any("SET TRANSACTION READ ONLY" in sql for sql in captured["sql"])
    assert any("WITH auth_now AS MATERIALIZED" in sql for sql in captured["sql"])


def test_fixture_checks_pin_exact_key_size_and_expiry() -> None:
    config = settings()
    main = AuthorizedFile(
        "file-main",
        config.fixture_object_key,
        "x",
        "application/octet-stream",
        50_000_000,
        100.0,
        datetime.now(UTC),
    )
    verify_fixture_metadata(config, main)
    expiry = config.expiry_a
    checked = AuthorizedFile(
        expiry.file_id,
        expiry.object_key,
        "x",
        "application/octet-stream",
        50_000_000,
        100.0,
        expiry.expires_at,
    )
    verify_expiry_fixture(expiry, checked)
    with pytest.raises(RuntimeError):
        verify_expiry_fixture(
            expiry, AuthorizedFile(**{**checked.__dict__, "object_key": "other"})
        )


def test_storage_adapter_signs_exact_private_object_path_without_delete_api() -> None:
    config = settings()
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["url"] = str(request.url)
        captured["json"] = __import__("json").loads(request.content)
        captured["headers"] = request.headers
        return httpx.Response(
            200,
            json={
                "signedURL": (
                    f"/object/sign/{config.bucket}/"
                    f"{quote(config.fixture_object_key, safe='/')}?token=opaque"
                )
            },
        )

    async def scenario() -> None:
        client = httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            headers={
                "apikey": config.service_role_key,
                "Authorization": f"Bearer {config.service_role_key}",
            },
        )
        storage = SignedDownloadStorage(config, client)
        url, ttl = await storage.create_signed_download_url(
            config.fixture_object_key, 400
        )
        assert url.startswith("https://devref.supabase.co/storage/v1/object/sign/")
        assert ttl == 300
        assert not hasattr(storage, "delete_object")
        await client.aclose()

    import asyncio

    asyncio.run(scenario())
    assert captured["method"] == "POST"
    assert captured["url"].endswith(
        "/storage/v1/object/sign/droplink-benchmark/transfers/transfer-main/file-main"
    )
    assert captured["json"] == {"expiresIn": 300}
    assert "service-test-key" in captured["headers"]["authorization"]


def test_signing_rejects_unexpected_origin_or_object_path() -> None:
    config = settings()

    async def run(body):
        client = httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _request: httpx.Response(200, json=body)
            )
        )
        storage = SignedDownloadStorage(config, client)
        try:
            return await storage.create_signed_download_url(
                config.fixture_object_key, 60
            )
        finally:
            await client.aclose()

    import asyncio

    for signed in (
        "https://evil.example/storage/v1/object/sign/droplink-benchmark/transfers/transfer-main/file-main?token=x",
        "/object/sign/droplink-benchmark/transfers/other/file?token=x",
    ):
        with pytest.raises(ValueError):
            asyncio.run(run({"signedURL": signed}))


def safe_identity_row():
    return [
        "postgres",
        "user",
        5432,
        "user",
        *([False] * 5),
        True,
        False,
        False,
        True,
        True,
        True,
        False,
    ]


@pytest.mark.parametrize(
    "index,value",
    [
        (None, None),
        (0, "wrong"),
        (1, "other"),
        (2, 6543),
        (3, "other"),
        *[(i, True) for i in (4, 5, 6, 7, 8, 10, 11, 15)],
        *[(i, False) for i in (9, 12, 13, 14)],
    ],
)
def test_database_identity_and_restricted_privileges(monkeypatch, index, value):
    row = safe_identity_row()
    if index is not None:
        row[index] = value

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, sql):
            assert "session_user" in sql
            assert "pg_auth_members" in sql
            assert "REFERENCES,TRIGGER" in sql
            assert "has_sequence_privilege" in sql

        def fetchone(self):
            return row

    class Connection:
        pgconn = SimpleNamespace(ssl_in_use=True)
        info = fake_connection_info()

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def cursor(self):
            return Cursor()

    def connect(**kwargs):
        assert kwargs["user"] == "user.devref"
        assert kwargs["sslmode"] == "verify-full"
        assert "default_transaction_read_only=on" in kwargs["options"]
        return Connection()

    monkeypatch.setattr(
        "benchmarks.download_architecture.hosted_adapters.psycopg.connect", connect
    )
    if index is None:
        PostgresAuthorizer(settings()).verify_identity()
    else:
        with pytest.raises(RuntimeError, match="identity"):
            PostgresAuthorizer(settings()).verify_identity()


@pytest.mark.parametrize(
    "key,value",
    [
        ("host", "wrong"),
        ("port", "6543"),
        ("dbname", "wrong"),
        ("user", "other.devref"),
        ("sslmode", "require"),
        ("hostaddr", "127.0.0.1"),
        ("service", "alternate"),
        ("options", ""),
    ],
)
def test_effective_connection_mismatch_prevents_query(monkeypatch, key, value):
    params = effective_parameters()
    params[key] = value

    class Connection:
        pgconn = SimpleNamespace(ssl_in_use=True)
        info = fake_connection_info(params)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def cursor(self):
            pytest.fail("Mismatch must fail before SQL")

    monkeypatch.setattr(
        "benchmarks.download_architecture.hosted_adapters.psycopg.connect",
        lambda **_kwargs: Connection(),
    )
    with pytest.raises(RuntimeError, match="Effective"):
        PostgresAuthorizer(settings()).authorize("MAIN12", "file-main")


def test_ambient_libpq_options_fail_before_connect(monkeypatch):
    monkeypatch.setenv("PGSERVICE", "unexpected-service")
    monkeypatch.setattr(
        "benchmarks.download_architecture.hosted_adapters.psycopg.connect",
        lambda **_kwargs: pytest.fail("Must not connect"),
    )
    with pytest.raises(RuntimeError, match="Ambient"):
        PostgresAuthorizer(settings()).verify_identity()


def test_storage_startup_requires_private_bucket_metadata() -> None:
    config = settings()

    async def check(body):
        client = httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _request: httpx.Response(200, json=body)
            ),
            headers={
                "apikey": config.service_role_key,
                "Authorization": "Bearer service-test-key",
            },
        )
        adapter = SignedDownloadStorage(config, client)
        try:
            await adapter.verify_private_bucket()
        finally:
            await client.aclose()

    import asyncio

    asyncio.run(
        check(
            {
                "id": "droplink-benchmark",
                "public": False,
                "file_size_limit": 50_000_000,
            }
        )
    )
    with pytest.raises(RuntimeError):
        asyncio.run(
            check(
                {
                    "id": "droplink-benchmark",
                    "public": True,
                    "file_size_limit": 50_000_000,
                }
            )
        )


def test_non_tls_connection_is_rejected_before_sql(monkeypatch):
    class Connection:
        pgconn = SimpleNamespace(ssl_in_use=False)
        info = fake_connection_info()

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def cursor(self):
            pytest.fail("TLS check must precede SQL")

    monkeypatch.setattr(
        "benchmarks.download_architecture.hosted_adapters.psycopg.connect",
        lambda **_kwargs: Connection(),
    )
    with pytest.raises(RuntimeError, match="Effective"):
        PostgresAuthorizer(settings()).verify_identity()


@pytest.mark.parametrize(
    "version,maintain",
    [(160000, False), (170000, False), (180000, False), (170000, True), (180000, True)],
)
def test_maintain_check_is_version_compatible(monkeypatch, version, maintain):
    calls = []

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, sql):
            calls.append(sql)

        def fetchone(self):
            return (maintain,) if "'MAINTAIN'" in calls[-1] else safe_identity_row()

    class Connection:
        pgconn = SimpleNamespace(ssl_in_use=True)
        info = fake_connection_info()

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def cursor(self):
            return Cursor()

    Connection.info.server_version = version
    monkeypatch.setattr(
        "benchmarks.download_architecture.hosted_adapters.psycopg.connect",
        lambda **_kw: Connection(),
    )
    if maintain:
        with pytest.raises(RuntimeError, match="MAINTAIN"):
            PostgresAuthorizer(settings()).verify_identity()
    else:
        PostgresAuthorizer(settings()).verify_identity()
    assert sum("'MAINTAIN'" in sql for sql in calls) == int(version >= 170000)
