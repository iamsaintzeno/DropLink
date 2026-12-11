from __future__ import annotations

from datetime import UTC

import pytest

from benchmarks.download_architecture.hosted_config import HostedSettings


def environment() -> dict[str, str]:
    import base64
    import json

    claims = (
        base64.urlsafe_b64encode(
            json.dumps({"role": "service_role", "ref": "devref"}).encode()
        )
        .decode()
        .rstrip("=")
    )
    transfer_hex = "11111111111141118111111111111111"
    file_hex = "22222222222242228222222222222222"
    values = {
        "DROPLINK_BENCHMARK_ENABLED": "true",
        "DROPLINK_BENCHMARK_AUTH_TOKEN": "benchmark-auth-token",
        "DROPLINK_BENCHMARK_EXPECTED_PROJECT_REF": "devref",
        "DROPLINK_BENCHMARK_SUPABASE_URL": "https://devref.supabase.co",
        "DROPLINK_BENCHMARK_SERVICE_ROLE_KEY": f"header.{claims}.signature",
        "DROPLINK_BENCHMARK_BUCKET": "droplink-benchmark",
        "DROPLINK_BENCHMARK_DATABASE_URL": "postgresql://reader.devref:pw@pooler.example:5432/postgres?sslmode=verify-full",
        "DROPLINK_BENCHMARK_DATABASE_HOST": "pooler.example",
        "DROPLINK_BENCHMARK_DATABASE_PORT": "5432",
        "DROPLINK_BENCHMARK_DATABASE_NAME": "postgres",
        "DROPLINK_BENCHMARK_DATABASE_USER": "reader.devref",
        "DROPLINK_BENCHMARK_DATABASE_ROLE": "reader",
        "DROPLINK_BENCHMARK_FIXTURE_CODE": "MAIN12",
        "DROPLINK_BENCHMARK_FIXTURE_TRANSFER_ID": (
            "11111111-1111-4111-8111-111111111111"
        ),
        "DROPLINK_BENCHMARK_FIXTURE_FILE_ID": ("22222222-2222-4222-8222-222222222222"),
        "DROPLINK_BENCHMARK_FIXTURE_OBJECT_KEY": (
            f"transfers/{transfer_hex}/{file_hex}"
        ),
        "DROPLINK_BENCHMARK_FIXTURE_SIZE_BYTES": "50000000",
        "DROPLINK_BENCHMARK_FIXTURE_SHA256": "b" * 64,
    }
    for candidate in ("A", "B"):
        prefix = f"DROPLINK_BENCHMARK_EXPIRY_{candidate}_"
        values.update(
            {
                prefix + "CODE": f"EXP12{candidate}",
                prefix + "TRANSFER_ID": (
                    "33333333-3333-4333-8333-333333333333"
                    if candidate == "A"
                    else "44444444-4444-4444-8444-444444444444"
                ),
                prefix + "FILE_ID": (
                    "55555555-5555-4555-8555-555555555555"
                    if candidate == "A"
                    else "66666666-6666-4666-8666-666666666666"
                ),
                prefix + "OBJECT_KEY": (
                    "transfers/33333333333343338333333333333333/"
                    "55555555555545558555555555555555"
                    if candidate == "A"
                    else "transfers/44444444444444448444444444444444/"
                    "66666666666646668666666666666666"
                ),
                prefix + "EXPIRES_AT": "2026-11-25T12:00:00Z",
                prefix + "SHA256": "a" * 64,
            }
        )
    return values


def test_hosted_config_requires_exact_development_identities_and_expiry_fixtures() -> (
    None
):
    config = HostedSettings.from_env(environment())
    assert config.database_host == "pooler.example"
    assert config.database_port == 5432
    assert config.database_name == "postgres"
    assert config.database_user == "reader.devref"
    assert config.expiry_a.expires_at.tzinfo == UTC
    assert config.request_cap_per_candidate == 26


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("DROPLINK_BENCHMARK_DATABASE_HOST", "other.example"),
        ("DROPLINK_BENCHMARK_DATABASE_PORT", "6543"),
        ("DROPLINK_BENCHMARK_DATABASE_NAME", "production"),
        ("DROPLINK_BENCHMARK_DATABASE_USER", "postgres.devref"),
        (
            "DROPLINK_BENCHMARK_DATABASE_URL",
            "postgresql://reader.devref:pw@pooler.example:5432/postgres?sslmode=require",
        ),
        ("DROPLINK_BENCHMARK_SUPABASE_URL", "https://prodref.supabase.co"),
    ],
)
def test_hosted_config_fails_closed_on_identity_mismatch(name: str, value: str) -> None:
    env = environment()
    env[name] = value
    with pytest.raises(ValueError):
        HostedSettings.from_env(env)


def test_hosted_config_rejects_non_fixture_paths_or_size() -> None:
    env = environment()
    env["DROPLINK_BENCHMARK_FIXTURE_OBJECT_KEY"] = "transfers/unrelated/object"
    with pytest.raises(ValueError):
        HostedSettings.from_env(env)


def test_hosted_config_rejects_service_role_key_for_another_project() -> None:
    import base64
    import json

    env = environment()
    claims = (
        base64.urlsafe_b64encode(
            json.dumps({"role": "service_role", "ref": "production-ref"}).encode()
        )
        .decode()
        .rstrip("=")
    )
    env["DROPLINK_BENCHMARK_SERVICE_ROLE_KEY"] = f"header.{claims}.signature"
    with pytest.raises(ValueError):
        HostedSettings.from_env(env)
    env = environment()
    env["DROPLINK_BENCHMARK_FIXTURE_SIZE_BYTES"] = "52428800"
    with pytest.raises(ValueError):
        HostedSettings.from_env(env)


@pytest.mark.parametrize(
    "option",
    [
        "host=other.example",
        "hostaddr=127.0.0.1",
        "port=6543",
        "user=other",
        "dbname=other",
        "password=override",
        "service=other",
        "options=-c%20role=postgres",
        "sslmode=require",
        "sslrootcert=other",
        "sslcert=other",
        "sslkey=other",
        "target_session_attrs=read-write",
        "%68ost=other.example",
        "sslmode=verify-full",
    ],
)
def test_connection_option_overrides_are_rejected_before_connect(option):
    env = environment()
    env["DROPLINK_BENCHMARK_DATABASE_URL"] += "&" + option
    with pytest.raises(ValueError, match="Database"):
        HostedSettings.from_env(env)


@pytest.mark.parametrize("role", ["", "postgres", "reader.devref"])
def test_pooler_login_and_actual_role_must_match_pinned_project(role):
    env = environment()
    env["DROPLINK_BENCHMARK_DATABASE_ROLE"] = role
    with pytest.raises(ValueError):
        HostedSettings.from_env(env)


@pytest.mark.parametrize(
    "name",
    [
        "DROPLINK_BENCHMARK_FIXTURE_SHA256",
        "DROPLINK_BENCHMARK_EXPIRY_A_SHA256",
        "DROPLINK_BENCHMARK_EXPIRY_B_SHA256",
    ],
)
@pytest.mark.parametrize("digest", ["x" * 64, "a" * 63, "a" * 65])
def test_all_checksums_require_exact_hex_digest(name, digest):
    env = environment()
    env[name] = digest
    with pytest.raises(ValueError, match="checksum"):
        HostedSettings.from_env(env)


def test_valid_uppercase_checksum_normalizes_and_credentials_are_not_in_repr():
    env = environment()
    env["DROPLINK_BENCHMARK_FIXTURE_SHA256"] = "A" * 64
    config = HostedSettings.from_env(env)
    assert config.fixture_sha256 == "a" * 64
    assert config.database_user == "reader.devref"
    assert config.database_role == "reader"
    representation = repr(config)
    for key in (
        "DROPLINK_BENCHMARK_DATABASE_URL",
        "DROPLINK_BENCHMARK_AUTH_TOKEN",
        "DROPLINK_BENCHMARK_SERVICE_ROLE_KEY",
    ):
        assert env[key] not in representation
    assert "pw@" not in representation
