from __future__ import annotations

import os
from dataclasses import dataclass, field
from urllib.parse import urlparse

_REQUIRED_PROVIDER_SETTINGS = (
    "DATABASE_URL",
    "SUPABASE_URL",
    "SUPABASE_SERVICE_ROLE_KEY",
    "SUPABASE_STORAGE_BUCKET",
)
_MAX_TRANSFER_TTL_MINUTES = 2_147_483_647


@dataclass(frozen=True)
class Settings:
    database_url: str = field(repr=False)
    supabase_url: str
    service_role_key: str = field(repr=False)
    storage_bucket: str
    transfer_ttl_minutes: int = 120
    cleanup_poll_seconds: int = 30
    cleanup_batch_size: int = 5
    cleanup_lease_seconds: int = 120

    @classmethod
    def from_env(cls) -> Settings | None:
        transfer_ttl_minutes = _positive_int("TRANSFER_TTL_MINUTES", 120)
        if os.getenv("CLEANUP_WORKER_ENABLED", "true").lower() in {"0", "false", "no"}:
            return None

        values = {
            name: os.getenv(name, "").strip() for name in _REQUIRED_PROVIDER_SETTINGS
        }
        if not any(values.values()):
            return None
        missing = [name for name, value in values.items() if not value]
        if missing:
            raise RuntimeError(
                "Incomplete Phase 3 backend configuration; set: " + ", ".join(missing)
            )

        database_url = values["DATABASE_URL"]
        parsed_db = urlparse(database_url)
        if parsed_db.scheme not in {"postgres", "postgresql"}:
            raise RuntimeError("DATABASE_URL must be a PostgreSQL connection URI")
        if "your-project-ref" in database_url or "your-password" in database_url:
            raise RuntimeError("DATABASE_URL still contains an example placeholder")

        supabase_url = values["SUPABASE_URL"].rstrip("/")
        if urlparse(supabase_url).scheme != "https":
            raise RuntimeError("SUPABASE_URL must use HTTPS")
        if "your-project-ref" in supabase_url:
            raise RuntimeError("SUPABASE_URL still contains an example placeholder")
        if values["SUPABASE_SERVICE_ROLE_KEY"] == "your-service-role-key-here":
            raise RuntimeError(
                "SUPABASE_SERVICE_ROLE_KEY still contains an example placeholder"
            )
        if values["SUPABASE_STORAGE_BUCKET"] != "droplink-files":
            raise RuntimeError("SUPABASE_STORAGE_BUCKET must be droplink-files")

        return cls(
            database_url=database_url,
            supabase_url=supabase_url,
            service_role_key=values["SUPABASE_SERVICE_ROLE_KEY"],
            storage_bucket=values["SUPABASE_STORAGE_BUCKET"],
            transfer_ttl_minutes=transfer_ttl_minutes,
            cleanup_poll_seconds=_bounded_int("CLEANUP_POLL_SECONDS", 30, 5, 3600),
            cleanup_batch_size=_bounded_int("CLEANUP_BATCH_SIZE", 5, 1, 50),
            cleanup_lease_seconds=_bounded_int("CLEANUP_LEASE_SECONDS", 120, 10, 3600),
        )


def _bounded_int(name: str, default: int, minimum: int, maximum: int) -> int:
    raw = os.getenv(name, str(default))
    try:
        value = int(raw)
    except ValueError as exc:
        raise RuntimeError(f"{name} must be an integer") from exc
    if not minimum <= value <= maximum:
        raise RuntimeError(f"{name} must be between {minimum} and {maximum}")
    return value


def _positive_int(name: str, default: int) -> int:
    raw = os.getenv(name, str(default)).strip()
    try:
        value = int(raw)
    except ValueError as exc:
        raise RuntimeError(f"{name} must be a positive integer") from exc
    if not 1 <= value <= _MAX_TRANSFER_TTL_MINUTES:
        raise RuntimeError(f"{name} must be between 1 and {_MAX_TRANSFER_TTL_MINUTES}")
    return value
