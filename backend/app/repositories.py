from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID, uuid4

import psycopg

from app.storage.keys import generate_storage_key

MAX_FILES_PER_TRANSFER = 10
MAX_FILE_BYTES = 50 * 1024 * 1024
MAX_TRANSFER_BYTES = 50 * 1024 * 1024
MAX_TRANSFER_TTL_MINUTES = 2_147_483_647
UPLOAD_URL_LIFETIME = timedelta(hours=2)
FINAL_CLEANUP_MARGIN = timedelta(seconds=60)


class CodeCollision(RuntimeError):
    pass


class CodeClaimConflict(RuntimeError):
    pass


class TransferNotFound(RuntimeError):
    pass


@dataclass(frozen=True)
class FileMetadata:
    name: str
    size_bytes: int
    content_type: str = "application/octet-stream"


@dataclass(frozen=True)
class PendingTransfer:
    id: UUID
    storage_keys: tuple[str, ...]


@dataclass(frozen=True)
class CleanupObject:
    bucket: str
    key: str


@dataclass(frozen=True)
class CleanupJob:
    id: UUID
    lease_token: UUID
    code: str | None
    objects: tuple[CleanupObject, ...]
    stage: str
    final_verification_at: datetime


def final_verification_deadline(
    status: str,
    expires_at: datetime | None,
    terminal_at: datetime,
) -> datetime:
    if status == "active":
        if expires_at is None:
            raise ValueError("Active transfers must have an expiry timestamp")
        return expires_at + FINAL_CLEANUP_MARGIN
    if status in {"uploading", "failed"}:
        return terminal_at + UPLOAD_URL_LIFETIME + FINAL_CLEANUP_MARGIN
    raise ValueError("Cleanup deadline requires a terminal transfer state")


def create_pending_transfer(
    connection: psycopg.Connection,
    files: list[FileMetadata],
    *,
    creator_token_hash: bytes | None = None,
) -> PendingTransfer:
    _validate_files(files)
    transfer_id = uuid4()
    keys: list[str] = []
    with connection.transaction():
        connection.execute(
            """
            INSERT INTO droplink.transfers
                (id, status, total_bytes, file_count, creator_token_hash)
            VALUES (%s, 'uploading', %s, %s, %s)
            """,
            (
                transfer_id,
                sum(file.size_bytes for file in files),
                len(files),
                creator_token_hash,
            ),
        )
        for file in files:
            item_id = uuid4()
            key = generate_storage_key(transfer_id, item_id)
            connection.execute(
                """
                INSERT INTO droplink.transfer_items
                    (id, transfer_id, original_filename, storage_key, content_type,
                     size_bytes)
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (
                    item_id,
                    transfer_id,
                    file.name,
                    key,
                    file.content_type,
                    file.size_bytes,
                ),
            )
            keys.append(key)
    return PendingTransfer(transfer_id, tuple(keys))


def activate_transfer(
    connection: psycopg.Connection,
    transfer_id: UUID,
    *,
    transfer_ttl_minutes: int,
) -> None:
    """Activate a transfer after the caller has verified its uploaded objects."""
    if (
        not isinstance(transfer_ttl_minutes, int)
        or isinstance(transfer_ttl_minutes, bool)
        or not 1 <= transfer_ttl_minutes <= MAX_TRANSFER_TTL_MINUTES
    ):
        raise ValueError(
            "Transfer TTL must be a positive integer within PostgreSQL's interval range"
        )
    with connection.transaction():
        row = connection.execute(
            """
            UPDATE droplink.transfers
            SET status = 'active',
                expires_at = clock_timestamp() + make_interval(mins => %s)
            WHERE id = %s AND status = 'uploading'
            RETURNING id
            """,
            (transfer_ttl_minutes, transfer_id),
        ).fetchone()
        if row is None:
            exists = connection.execute(
                "SELECT 1 FROM droplink.transfers WHERE id = %s",
                (transfer_id,),
            ).fetchone()
            if exists is None:
                raise TransferNotFound()
            raise CodeClaimConflict("Transfer is not in the uploading state")


def activate_transfer_with_public_code(
    connection: psycopg.Connection,
    transfer_id: UUID,
    code_candidates: Iterable[str] | Callable[[], str],
    *,
    transfer_ttl_minutes: int,
    attempts: int = 20,
) -> str:
    """Activate and claim a public code as one atomic repository operation."""
    with connection.transaction():
        activate_transfer(
            connection,
            transfer_id,
            transfer_ttl_minutes=transfer_ttl_minutes,
        )
        return claim_public_code(
            connection,
            transfer_id,
            code_candidates,
            attempts=attempts,
        )


def enqueue_orphan_object_cleanup(
    connection: psycopg.Connection, *, bucket: str, object_key: str
) -> UUID:
    if not bucket or len(bucket) > 255 or not object_key or len(object_key) > 1024:
        raise ValueError("Invalid orphan Storage object locator")
    job_id = uuid4()
    with connection.transaction():
        connection.execute(
            "INSERT INTO droplink.cleanup_jobs (id) VALUES (%s)",
            (job_id,),
        )
        connection.execute(
            """
            INSERT INTO droplink.cleanup_objects (job_id, bucket_id, object_key)
            VALUES (%s, %s, %s)
            """,
            (job_id, bucket, object_key),
        )
    return job_id


def claim_public_code(
    connection: psycopg.Connection,
    transfer_id: UUID,
    code_candidates: Iterable[str] | Callable[[], str],
    *,
    attempts: int = 20,
) -> str:
    candidates = (
        (code_candidates() for _ in range(attempts))
        if callable(code_candidates)
        else iter(code_candidates)
    )
    for candidate in candidates:
        code = candidate
        if (
            len(code) != 6
            or not code.isascii()
            or not code.isalnum()
            or code != code.upper()
        ):
            raise ValueError(
                "Code candidate must be six uppercase alphanumeric characters"
            )
        with connection.transaction():
            row = connection.execute(
                """
                SELECT status, expires_at > clock_timestamp() AS is_unexpired
                FROM droplink.transfers
                WHERE id = %s
                FOR UPDATE
                """,
                (transfer_id,),
            ).fetchone()
            if row is None:
                raise TransferNotFound()
            status = _field(row, "status", 0)
            is_unexpired = _field(row, "is_unexpired", 1)
            if status != "active" or not is_unexpired:
                raise CodeClaimConflict("Only active transfers can claim a public code")
            existing = connection.execute(
                """
                SELECT code
                FROM droplink.public_code_claims
                WHERE transfer_id = %s AND claim_state = 'active'
                """,
                (transfer_id,),
            ).fetchone()
            if existing is not None:
                return _field(existing, "code", 0)
            connection.execute(
                """
                DELETE FROM droplink.public_code_claims
                WHERE code = %s
                  AND claim_state = 'cooldown'
                  AND cooldown_until <= now()
                """,
                (code,),
            )
            claimed = connection.execute(
                """
                INSERT INTO droplink.public_code_claims
                    (code, claim_state, transfer_id)
                VALUES (%s, 'active', %s)
                ON CONFLICT (code) DO NOTHING
                RETURNING code
                """,
                (code, transfer_id),
            ).fetchone()
            if claimed is not None:
                return code
    raise CodeCollision("Could not claim an available public code")


def mark_transfer_unavailable(
    connection: psycopg.Connection,
    transfer_id: UUID,
    *,
    bucket: str,
) -> UUID | None:
    with connection.transaction():
        transfer = connection.execute(
            """
            SELECT id, status, expires_at
            FROM droplink.transfers
            WHERE id = %s
            FOR UPDATE
            """,
            (transfer_id,),
        ).fetchone()
        if transfer is None:
            return None
        status = _field(transfer, "status", 1)
        expires_at = _field(transfer, "expires_at", 2)
        terminal_at = connection.execute("SELECT clock_timestamp()").fetchone()[0]
        final_verification_at = final_verification_deadline(
            status, expires_at, terminal_at
        )
        claim = connection.execute(
            """
            SELECT code
            FROM droplink.public_code_claims
            WHERE transfer_id = %s AND claim_state = 'active'
            FOR UPDATE
            """,
            (transfer_id,),
        ).fetchone()
        code = _field(claim, "code", 0) if claim else None
        job_id = uuid4()
        connection.execute(
            """
            INSERT INTO droplink.cleanup_jobs
                (id, code, cleanup_stage, final_verification_at, next_attempt_at)
            VALUES (%s, %s, 'initial', %s, clock_timestamp())
            """,
            (job_id, code, final_verification_at),
        )
        connection.execute(
            """
            INSERT INTO droplink.cleanup_objects (job_id, bucket_id, object_key)
            SELECT %s, %s, storage_key
            FROM droplink.transfer_items
            WHERE transfer_id = %s
            """,
            (job_id, bucket, transfer_id),
        )
        if code is not None:
            connection.execute(
                """
                UPDATE droplink.public_code_claims
                SET claim_state = 'cleanup', transfer_id = NULL
                WHERE code = %s AND claim_state = 'active'
                """,
                (code,),
            )
        connection.execute(
            "DELETE FROM droplink.transfers WHERE id = %s",
            (transfer_id,),
        )
        return job_id


def enqueue_expired_transfers(
    connection: psycopg.Connection, *, bucket: str, limit: int
) -> int:
    queued = 0
    with connection.transaction():
        expired = connection.execute(
            """
            SELECT id, expires_at
            FROM droplink.transfers
            WHERE status = 'active' AND expires_at <= clock_timestamp()
            ORDER BY expires_at, id
            LIMIT %s
            FOR UPDATE SKIP LOCKED
            """,
            (limit,),
        ).fetchall()
        for row in expired:
            transfer_id = _field(row, "id", 0)
            expires_at = _field(row, "expires_at", 1)
            _queue_locked_transfer(
                connection,
                transfer_id,
                bucket,
                final_verification_at=expires_at + FINAL_CLEANUP_MARGIN,
            )
            queued += 1
    return queued


def claim_cleanup_job(
    connection: psycopg.Connection, *, lease_seconds: int, job_id: UUID | None = None
) -> CleanupJob | None:
    lease_token = uuid4()
    with connection.transaction():
        row = connection.execute(
            """
            WITH candidate AS (
                SELECT id
                FROM droplink.cleanup_jobs
                WHERE next_attempt_at <= clock_timestamp()
                  AND (lease_until IS NULL OR lease_until <= clock_timestamp())
                  AND (
                      cleanup_stage = 'initial'
                      OR final_verification_at <= clock_timestamp()
                  )
                  AND (%s::uuid IS NULL OR id = %s)
                ORDER BY next_attempt_at, created_at
                LIMIT 1
                FOR UPDATE SKIP LOCKED
            )
            UPDATE droplink.cleanup_jobs AS job
            SET lease_until = clock_timestamp() + make_interval(secs => %s),
                lease_token = %s
            FROM candidate
            WHERE job.id = candidate.id
            RETURNING job.id, job.lease_token, job.code, job.cleanup_stage,
                      job.final_verification_at
            """,
            (job_id, job_id, lease_seconds, lease_token),
        ).fetchone()
        if row is None:
            return None
        claimed_id = _field(row, "id", 0)
        claimed_token = _field(row, "lease_token", 1)
        if claimed_token is None:
            raise RuntimeError("Claimed cleanup job is missing its lease token")
        code = _field(row, "code", 2)
        stage = _field(row, "cleanup_stage", 3)
        final_verification_at = _field(row, "final_verification_at", 4)
        objects = connection.execute(
            """
            SELECT bucket_id, object_key
            FROM droplink.cleanup_objects
            WHERE job_id = %s
            ORDER BY bucket_id, object_key
            """,
            (claimed_id,),
        ).fetchall()
        return CleanupJob(
            id=claimed_id,
            lease_token=claimed_token,
            code=code,
            objects=tuple(
                CleanupObject(_field(obj, "bucket_id", 0), _field(obj, "object_key", 1))
                for obj in objects
            ),
            stage=stage,
            final_verification_at=final_verification_at,
        )


def renew_cleanup_lease(
    connection: psycopg.Connection,
    job_id: UUID,
    lease_token: UUID,
    *,
    lease_seconds: int,
) -> bool:
    with connection.transaction():
        row = connection.execute(
            """
            UPDATE droplink.cleanup_jobs
            SET lease_until = clock_timestamp() + make_interval(secs => %s)
            WHERE id = %s
              AND lease_token = %s
              AND lease_until > clock_timestamp()
            RETURNING id
            """,
            (lease_seconds, job_id, lease_token),
        ).fetchone()
        return row is not None


def schedule_final_cleanup(
    connection: psycopg.Connection,
    job_id: UUID,
    lease_token: UUID,
) -> bool:
    with connection.transaction():
        row = connection.execute(
            """
            UPDATE droplink.cleanup_jobs
            SET cleanup_stage = 'final',
                lease_until = NULL,
                lease_token = NULL
            WHERE id = %s
              AND lease_token = %s
              AND cleanup_stage = 'initial'
              AND lease_until > clock_timestamp()
            RETURNING id
            """,
            (job_id, lease_token),
        ).fetchone()
        return row is not None


def finalize_cleanup_job(
    connection: psycopg.Connection,
    job_id: UUID,
    lease_token: UUID,
    verified_objects: tuple[CleanupObject, ...],
) -> bool:
    with connection.transaction():
        job = connection.execute(
            """
            SELECT id, code
            FROM droplink.cleanup_jobs
            WHERE id = %s
              AND lease_token = %s
              AND cleanup_stage = 'final'
              AND final_verification_at <= clock_timestamp()
              AND lease_until > clock_timestamp()
            FOR UPDATE
            """,
            (job_id, lease_token),
        ).fetchone()
        if job is None:
            return False
        rows = connection.execute(
            """
            SELECT bucket_id, object_key
            FROM droplink.cleanup_objects
            WHERE job_id = %s
            ORDER BY bucket_id, object_key
            FOR UPDATE
            """,
            (job_id,),
        ).fetchall()
        persisted_objects = {
            (_field(row, "bucket_id", 0), _field(row, "object_key", 1)) for row in rows
        }
        if persisted_objects != {(item.bucket, item.key) for item in verified_objects}:
            return False
        return _finish_empty_job(
            connection,
            job_id,
            _field(job, "code", 1),
            lease_token,
        )


def record_cleanup_failure(
    connection: psycopg.Connection,
    job_id: UUID,
    lease_token: UUID,
    error_code: str,
) -> bool:
    safe_code = "".join(ch for ch in error_code.upper() if ch.isalnum() or ch == "_")[
        :64
    ]
    with connection.transaction():
        row = connection.execute(
            """
            UPDATE droplink.cleanup_jobs
            SET attempt_count = attempt_count + 1,
                next_attempt_at = clock_timestamp() + make_interval(
                    secs => LEAST(3600, 5 * power(2, LEAST(attempt_count, 10))::integer)
                ),
                lease_until = NULL,
                lease_token = NULL,
                last_error_code = %s
            WHERE id = %s
              AND lease_token = %s
              AND lease_until > clock_timestamp()
            RETURNING id
            """,
            (safe_code or "CLEANUP_FAILED", job_id, lease_token),
        ).fetchone()
        return row is not None


def delete_expired_code_reservations(
    connection: psycopg.Connection, *, limit: int
) -> int:
    with connection.transaction():
        rows = connection.execute(
            """
            WITH expired AS (
                SELECT code
                FROM droplink.public_code_claims
                WHERE claim_state = 'cooldown' AND cooldown_until <= now()
                ORDER BY cooldown_until, code
                LIMIT %s
                FOR UPDATE SKIP LOCKED
            )
            DELETE FROM droplink.public_code_claims claim
            USING expired
            WHERE claim.code = expired.code
            RETURNING claim.code
            """,
            (limit,),
        ).fetchall()
        return len(rows)


def _queue_locked_transfer(
    connection: psycopg.Connection,
    transfer_id: UUID,
    bucket: str,
    *,
    final_verification_at: datetime,
) -> UUID:
    claim = connection.execute(
        """
        SELECT code
        FROM droplink.public_code_claims
        WHERE transfer_id = %s AND claim_state = 'active'
        FOR UPDATE
        """,
        (transfer_id,),
    ).fetchone()
    code = _field(claim, "code", 0) if claim else None
    job_id = uuid4()
    connection.execute(
        """
        INSERT INTO droplink.cleanup_jobs
            (id, code, cleanup_stage, final_verification_at, next_attempt_at)
        VALUES (%s, %s, 'initial', %s, clock_timestamp())
        """,
        (job_id, code, final_verification_at),
    )
    connection.execute(
        """
        INSERT INTO droplink.cleanup_objects (job_id, bucket_id, object_key)
        SELECT %s, %s, storage_key
        FROM droplink.transfer_items
        WHERE transfer_id = %s
        """,
        (job_id, bucket, transfer_id),
    )
    if code is not None:
        connection.execute(
            """
            UPDATE droplink.public_code_claims
            SET claim_state = 'cleanup', transfer_id = NULL
            WHERE code = %s AND claim_state = 'active'
            """,
            (code,),
        )
    connection.execute("DELETE FROM droplink.transfers WHERE id = %s", (transfer_id,))
    return job_id


def _finish_empty_job(
    connection: psycopg.Connection,
    job_id: UUID,
    code: str | None,
    lease_token: UUID,
) -> bool:
    deleted = connection.execute(
        """
        DELETE FROM droplink.cleanup_jobs
        WHERE id = %s
          AND lease_token = %s
          AND lease_until > clock_timestamp()
        RETURNING id
        """,
        (job_id, lease_token),
    ).fetchone()
    if deleted is None:
        return False
    if code is not None:
        claim = connection.execute(
            """
            UPDATE droplink.public_code_claims
            SET claim_state = 'cooldown',
                cooldown_until = now() + interval '60 minutes'
            WHERE code = %s AND claim_state = 'cleanup'
            RETURNING code
            """,
            (code,),
        ).fetchone()
        if claim is None:
            raise CodeClaimConflict("Cleanup job has no matching code claim")
    return True


def _validate_files(files: list[FileMetadata]) -> None:
    if not files:
        raise ValueError("At least one file is required")
    if len(files) > MAX_FILES_PER_TRANSFER:
        raise ValueError("Too many files")
    total = 0
    for file in files:
        if not file.name or len(file.name) > 1024:
            raise ValueError("Invalid filename")
        if not 0 <= file.size_bytes <= MAX_FILE_BYTES:
            raise ValueError("Invalid file size")
        if not file.content_type or len(file.content_type) > 255:
            raise ValueError("Invalid content type")
        total += file.size_bytes
    if total > MAX_TRANSFER_BYTES:
        raise ValueError("Transfer exceeds total size limit")


def _field(row, name: str, index: int):
    if isinstance(row, dict):
        return row[name]
    return row[index]
