from __future__ import annotations

import hashlib
import os
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import timedelta
from threading import Barrier, Event, Thread
from urllib.parse import urlparse
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest

from app.cleanup.service import CleanupService
from app.config import Settings
from app.database import Database
from app.migration_runner import run as run_migrations
from app.repositories import (
    MAX_FILE_BYTES,
    CodeCollision,
    FileMetadata,
    activate_transfer,
    activate_transfer_with_public_code,
    claim_cleanup_job,
    claim_public_code,
    create_pending_transfer,
    enqueue_expired_transfers,
    enqueue_orphan_object_cleanup,
    finalize_cleanup_job,
    mark_transfer_unavailable,
    record_cleanup_failure,
    renew_cleanup_lease,
    schedule_final_cleanup,
)
from app.storage.client import SignedUrl, SupabaseStorage
from app.transfers import TransferNotFound, issue_signed_upload_urls

_REQUIRED = (
    "DROPLINK_TEST_PROJECT_NAME",
    "DROPLINK_TEST_PROJECT_REF",
    "DROPLINK_TEST_DATABASE_URL",
    "DROPLINK_TEST_SUPABASE_URL",
    "DROPLINK_TEST_SERVICE_ROLE_KEY",
    "DROPLINK_TEST_STORAGE_BUCKET",
)


@dataclass(frozen=True)
class DevProject:
    project_ref: str
    database_url: str = field(repr=False)
    supabase_url: str
    service_role_key: str = field(repr=False)
    bucket: str


@pytest.fixture(scope="module")
def dev_project() -> DevProject:
    if os.getenv("DROPLINK_RUN_SUPABASE_INTEGRATION") != "1":
        pytest.skip(
            "Set DROPLINK_RUN_SUPABASE_INTEGRATION=1 with the isolated droplink-dev "
            "configuration to run hosted integration tests"
        )

    missing = [name for name in _REQUIRED if not os.getenv(name)]
    if missing:
        pytest.fail("Missing integration settings: " + ", ".join(missing))
    if os.environ["DROPLINK_TEST_PROJECT_NAME"] != "droplink-dev":
        pytest.fail("Integration tests are restricted to the droplink-dev project")
    if os.environ["DROPLINK_TEST_STORAGE_BUCKET"] != "droplink-files":
        pytest.fail("Integration tests require the droplink-files bucket")

    project_ref = os.environ["DROPLINK_TEST_PROJECT_REF"]
    supabase_url = os.environ["DROPLINK_TEST_SUPABASE_URL"].rstrip("/")
    parsed_url = urlparse(supabase_url)
    if (
        parsed_url.scheme != "https"
        or parsed_url.hostname != f"{project_ref}.supabase.co"
    ):
        pytest.fail(
            "DROPLINK_TEST_SUPABASE_URL does not match the configured project ref"
        )

    database_url = os.environ["DROPLINK_TEST_DATABASE_URL"]
    parsed_database = urlparse(database_url)
    database_identity = (
        (parsed_database.hostname or "") + " " + (parsed_database.username or "")
    )
    if project_ref not in database_identity:
        pytest.fail(
            "DROPLINK_TEST_DATABASE_URL does not match the configured project ref"
        )

    return DevProject(
        project_ref=project_ref,
        database_url=database_url,
        supabase_url=supabase_url,
        service_role_key=os.environ["DROPLINK_TEST_SERVICE_ROLE_KEY"],
        bucket=os.environ["DROPLINK_TEST_STORAGE_BUCKET"],
    )


def _cleanup_upload_issuance_test_records(
    database: Database,
    transfer_id: UUID | None,
    cleanup_job_ids: list[UUID],
) -> None:
    if transfer_id is None and not cleanup_job_ids:
        return

    with database.connection() as connection, connection.transaction():
        cleanup_codes: set[str] = set()
        for job_id in cleanup_job_ids:
            row = connection.execute(
                "SELECT code FROM droplink.cleanup_jobs WHERE id = %s",
                (job_id,),
            ).fetchone()
            if row is not None and row[0] is not None:
                cleanup_codes.add(row[0])
            connection.execute(
                "DELETE FROM droplink.cleanup_objects WHERE job_id = %s",
                (job_id,),
            )
            connection.execute(
                "DELETE FROM droplink.cleanup_jobs WHERE id = %s",
                (job_id,),
            )

        if transfer_id is not None:
            connection.execute(
                "DELETE FROM droplink.public_code_claims WHERE transfer_id = %s",
                (transfer_id,),
            )
        for code in cleanup_codes:
            connection.execute(
                "DELETE FROM droplink.public_code_claims WHERE code = %s",
                (code,),
            )
        if transfer_id is not None:
            connection.execute(
                "DELETE FROM droplink.transfers WHERE id = %s",
                (transfer_id,),
            )


def test_dev_migration_applies_and_bucket_is_private(
    dev_project: DevProject, monkeypatch
) -> None:
    monkeypatch.setenv("MIGRATIONS_DATABASE_URL", dev_project.database_url)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    run_migrations("up")

    with psycopg.connect(dev_project.database_url, connect_timeout=10) as connection:
        row = connection.execute(
            """
            SELECT public, file_size_limit
            FROM storage.buckets
            WHERE id = %s
            """,
            (dev_project.bucket,),
        ).fetchone()
        assert row == (False, 50 * 1024 * 1024)
        history = connection.execute(
            """
            SELECT version
            FROM public.droplink_migration_history
            WHERE version = '0001'
            """
        ).fetchone()
        assert history == ("0001",)


def test_empty_dev_project_migration_rollback_is_reversible(
    dev_project: DevProject, monkeypatch
) -> None:
    if os.getenv("DROPLINK_TEST_ALLOW_EMPTY_ROLLBACK") != "1":
        pytest.skip(
            "Set DROPLINK_TEST_ALLOW_EMPTY_ROLLBACK=1 to explicitly test rollback "
            "against an empty droplink-dev schema"
        )
    monkeypatch.setenv("MIGRATIONS_DATABASE_URL", dev_project.database_url)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    run_migrations("up")
    with psycopg.connect(dev_project.database_url, connect_timeout=10) as connection:
        transfer_count = connection.execute(
            "SELECT count(*) FROM droplink.transfers"
        ).fetchone()[0]
        cleanup_count = connection.execute(
            "SELECT count(*) FROM droplink.cleanup_jobs"
        ).fetchone()[0]
        claim_count = connection.execute(
            "SELECT count(*) FROM droplink.public_code_claims"
        ).fetchone()[0]
        object_count = connection.execute(
            """
            SELECT count(*)
            FROM storage.objects
            WHERE bucket_id = %s
            """,
            (dev_project.bucket,),
        ).fetchone()[0]
    if transfer_count or cleanup_count or claim_count or object_count:
        pytest.skip(
            "Rollback refused because the development schema or bucket is nonempty"
        )

    run_migrations("down")
    run_migrations("up")

    with psycopg.connect(dev_project.database_url, connect_timeout=10) as connection:
        assert connection.execute(
            """
            SELECT public, file_size_limit
            FROM storage.buckets
            WHERE id = %s
            """,
            (dev_project.bucket,),
        ).fetchone() == (False, 50 * 1024 * 1024)


def test_cleanup_reservation_and_cooldown_are_transactional(
    dev_project: DevProject, monkeypatch
) -> None:
    monkeypatch.setenv("MIGRATIONS_DATABASE_URL", dev_project.database_url)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    run_migrations("up")

    class RollbackTestData(Exception):
        pass

    with psycopg.connect(dev_project.database_url, connect_timeout=10) as connection:
        try:
            with connection.transaction():
                transfer = create_pending_transfer(
                    connection,
                    [
                        FileMetadata("first.txt", 5),
                        FileMetadata("second.txt", 6),
                    ],
                    creator_token_hash=b"x" * 32,
                )
                connection.execute(
                    """
                    UPDATE droplink.transfers
                    SET created_at = clock_timestamp() - interval '1 hour'
                    WHERE id = %s
                    """,
                    (transfer.id,),
                )
                connection.execute("SET CONSTRAINTS ALL IMMEDIATE")
                connection.execute("SET LOCAL search_path TO droplink, public")
                connection.execute(
                    "SET CONSTRAINTS transfers_item_totals_check, "
                    "transfer_items_totals_check DEFERRED"
                )
                activation_started = connection.execute(
                    "SELECT clock_timestamp()"
                ).fetchone()[0]
                code = activate_transfer_with_public_code(
                    connection,
                    transfer.id,
                    ["ABC123"],
                    transfer_ttl_minutes=120,
                )
                assert claim_public_code(connection, transfer.id, ["XYZ789"]) == code
                active_expiry = connection.execute(
                    "SELECT expires_at FROM droplink.transfers WHERE id = %s",
                    (transfer.id,),
                ).fetchone()[0]
                activation_finished = connection.execute(
                    "SELECT clock_timestamp()"
                ).fetchone()[0]
                assert activation_started + timedelta(minutes=120) <= active_expiry
                assert active_expiry <= activation_finished + timedelta(minutes=120)

                cleanup_job_id = mark_transfer_unavailable(
                    connection,
                    transfer.id,
                    bucket=dev_project.bucket,
                )
                assert cleanup_job_id is not None
                job = claim_cleanup_job(
                    connection,
                    lease_seconds=120,
                    job_id=cleanup_job_id,
                )
                assert job is not None
                assert len(job.objects) == 2
                assert all(item.bucket == dev_project.bucket for item in job.objects)

                assert record_cleanup_failure(
                    connection,
                    job.id,
                    job.lease_token,
                    "storage_unavailable",
                )

                metadata = connection.execute(
                    """
                    SELECT
                        (SELECT count(*) FROM droplink.transfers WHERE id = %s),
                        (SELECT count(*) FROM droplink.transfer_items
                         WHERE transfer_id = %s),
                        (SELECT count(*) FROM droplink.cleanup_objects
                         WHERE job_id = %s),
                        (SELECT claim_state FROM droplink.public_code_claims
                         WHERE code = %s)
                    """,
                    (transfer.id, transfer.id, job.id, code),
                ).fetchone()
                assert metadata == (0, 0, 2, "cleanup")

                second_transfer = create_pending_transfer(
                    connection, [FileMetadata("third.txt", 1)]
                )
                activate_transfer(
                    connection, second_transfer.id, transfer_ttl_minutes=120
                )
                with pytest.raises(CodeCollision):
                    claim_public_code(
                        connection,
                        second_transfer.id,
                        [code],
                        attempts=1,
                    )

                connection.execute(
                    """
                    UPDATE droplink.cleanup_jobs
                    SET next_attempt_at = now()
                    WHERE id = %s
                    """,
                    (job.id,),
                )
                retry = claim_cleanup_job(
                    connection,
                    lease_seconds=120,
                    job_id=job.id,
                )
                assert retry is not None
                assert retry.stage == "initial"
                assert len(retry.objects) == 2
                assert schedule_final_cleanup(connection, retry.id, retry.lease_token)
                scheduled = connection.execute(
                    """
                    SELECT cleanup_stage, final_verification_at, next_attempt_at
                    FROM droplink.cleanup_jobs WHERE id = %s
                    """,
                    (retry.id,),
                ).fetchone()
                assert scheduled[0] == "final"
                assert scheduled[1] == active_expiry + timedelta(seconds=60)
                assert scheduled[2] <= scheduled[1]
                assert (
                    connection.execute(
                        "SELECT claim_state FROM droplink.public_code_claims "
                        "WHERE code = %s",
                        (code,),
                    ).fetchone()[0]
                    == "cleanup"
                )
                connection.execute(
                    """
                    UPDATE droplink.cleanup_jobs
                    SET final_verification_at = clock_timestamp() - interval '1 second',
                        next_attempt_at = clock_timestamp()
                    WHERE id = %s
                    """,
                    (retry.id,),
                )
                final_job = claim_cleanup_job(
                    connection, lease_seconds=120, job_id=retry.id
                )
                assert final_job is not None
                assert final_job.stage == "final"
                connection.execute(
                    """
                    UPDATE droplink.cleanup_jobs
                    SET lease_until = clock_timestamp() - interval '1 second'
                    WHERE id = %s
                    """,
                    (final_job.id,),
                )
                assert not finalize_cleanup_job(
                    connection,
                    final_job.id,
                    final_job.lease_token,
                    final_job.objects,
                )
                assert (
                    connection.execute(
                        "SELECT count(*) FROM droplink.cleanup_objects "
                        "WHERE job_id = %s",
                        (final_job.id,),
                    ).fetchone()[0]
                    == 2
                )
                final_job = claim_cleanup_job(
                    connection, lease_seconds=120, job_id=retry.id
                )
                assert final_job is not None
                assert finalize_cleanup_job(
                    connection,
                    final_job.id,
                    final_job.lease_token,
                    final_job.objects,
                )
                cooldown = connection.execute(
                    """
                    SELECT claim_state, cooldown_until
                    FROM droplink.public_code_claims
                    WHERE code = %s
                    """,
                    (code,),
                ).fetchone()
                assert cooldown[0] == "cooldown"
                assert connection.execute(
                    "SELECT %s - now() BETWEEN interval '59 minutes 59 seconds' "
                    "AND interval '60 minutes 1 second'",
                    (cooldown[1],),
                ).fetchone()[0]

                with pytest.raises(CodeCollision):
                    claim_public_code(
                        connection,
                        second_transfer.id,
                        [code],
                        attempts=1,
                    )
                connection.execute(
                    """
                    UPDATE droplink.public_code_claims
                    SET cooldown_until = now() - interval '1 second'
                    WHERE code = %s
                    """,
                    (code,),
                )
                assert (
                    claim_public_code(
                        connection,
                        second_transfer.id,
                        [code],
                        attempts=1,
                    )
                    == code
                )

                empty_job_id = connection.execute(
                    "INSERT INTO droplink.cleanup_jobs DEFAULT VALUES RETURNING id"
                ).fetchone()[0]
                empty_job = claim_cleanup_job(
                    connection,
                    lease_seconds=120,
                    job_id=empty_job_id,
                )
                assert empty_job is not None
                assert empty_job.objects == ()
                assert schedule_final_cleanup(
                    connection, empty_job_id, empty_job.lease_token
                )
                connection.execute(
                    """
                    UPDATE droplink.cleanup_jobs
                    SET final_verification_at = clock_timestamp() - interval '1 second',
                        next_attempt_at = clock_timestamp()
                    WHERE id = %s
                    """,
                    (empty_job_id,),
                )
                final_empty_job = claim_cleanup_job(
                    connection, lease_seconds=120, job_id=empty_job_id
                )
                assert final_empty_job is not None
                assert finalize_cleanup_job(
                    connection, empty_job_id, final_empty_job.lease_token, ()
                )
                assert (
                    connection.execute(
                        "SELECT 1 FROM droplink.cleanup_jobs WHERE id = %s",
                        (empty_job_id,),
                    ).fetchone()
                    is None
                )

                uploading_cancel = create_pending_transfer(
                    connection, [FileMetadata("cancel-uploading.txt", 1)]
                )
                cancellation_started = connection.execute(
                    "SELECT clock_timestamp()"
                ).fetchone()[0]
                cancelled_job_id = mark_transfer_unavailable(
                    connection,
                    uploading_cancel.id,
                    bucket=dev_project.bucket,
                )
                cancellation_finished = connection.execute(
                    "SELECT clock_timestamp()"
                ).fetchone()[0]
                assert cancelled_job_id is not None
                cancellation_job = connection.execute(
                    """
                    SELECT cleanup_stage, final_verification_at, next_attempt_at
                    FROM droplink.cleanup_jobs WHERE id = %s
                    """,
                    (cancelled_job_id,),
                ).fetchone()
                terminal_window = timedelta(hours=2, seconds=60)
                assert cancellation_job[0] == "initial"
                assert (
                    cancellation_started + terminal_window
                    <= cancellation_job[1]
                    <= cancellation_finished + terminal_window
                )
                assert cancellation_job[2] <= cancellation_finished
                assert (
                    connection.execute(
                        "SELECT 1 FROM droplink.transfers WHERE id = %s",
                        (uploading_cancel.id,),
                    ).fetchone()
                    is None
                )

                expiring = create_pending_transfer(
                    connection, [FileMetadata("expires.txt", 0)]
                )
                expiry_code = uuid4().hex[:6].upper()
                activate_transfer_with_public_code(
                    connection,
                    expiring.id,
                    [expiry_code],
                    transfer_ttl_minutes=120,
                )
                connection.execute(
                    """
                    UPDATE droplink.transfers
                    SET expires_at = now() - interval '1 second'
                    WHERE id = %s
                    """,
                    (expiring.id,),
                )
                assert (
                    enqueue_expired_transfers(
                        connection,
                        bucket=dev_project.bucket,
                        limit=5,
                    )
                    == 1
                )
                assert (
                    connection.execute(
                        "SELECT 1 FROM droplink.transfers WHERE id = %s",
                        (expiring.id,),
                    ).fetchone()
                    is None
                )
                expired_job_id = connection.execute(
                    """
                    SELECT id
                    FROM droplink.cleanup_jobs
                    WHERE code = %s
                    """,
                    (expiry_code,),
                ).fetchone()[0]
                expired_job = claim_cleanup_job(
                    connection,
                    lease_seconds=120,
                    job_id=expired_job_id,
                )
                assert expired_job is not None
                assert expired_job.stage == "initial"
                assert schedule_final_cleanup(
                    connection, expired_job.id, expired_job.lease_token
                )
                connection.execute(
                    """
                    UPDATE droplink.cleanup_jobs
                    SET final_verification_at = clock_timestamp() - interval '1 second',
                        next_attempt_at = clock_timestamp()
                    WHERE id = %s
                    """,
                    (expired_job.id,),
                )
                expired_final = claim_cleanup_job(
                    connection, lease_seconds=120, job_id=expired_job.id
                )
                assert expired_final is not None
                assert finalize_cleanup_job(
                    connection,
                    expired_final.id,
                    expired_final.lease_token,
                    expired_final.objects,
                )

                orphan_job_id = enqueue_orphan_object_cleanup(
                    connection,
                    bucket=dev_project.bucket,
                    object_key="integration-tests/orphan/object",
                )
                orphan_job = claim_cleanup_job(
                    connection,
                    lease_seconds=120,
                    job_id=orphan_job_id,
                )
                assert orphan_job is not None
                assert orphan_job.code is None
                assert len(orphan_job.objects) == 1
                assert schedule_final_cleanup(
                    connection, orphan_job.id, orphan_job.lease_token
                )
                connection.execute(
                    """
                    UPDATE droplink.cleanup_jobs
                    SET final_verification_at = clock_timestamp() - interval '1 second',
                        next_attempt_at = clock_timestamp()
                    WHERE id = %s
                    """,
                    (orphan_job.id,),
                )
                orphan_final = claim_cleanup_job(
                    connection, lease_seconds=120, job_id=orphan_job.id
                )
                assert orphan_final is not None
                assert finalize_cleanup_job(
                    connection,
                    orphan_final.id,
                    orphan_final.lease_token,
                    orphan_final.objects,
                )
                raise RollbackTestData()
        except RollbackTestData:
            pass


def test_cleanup_lease_token_fences_stale_worker_after_reclaim(
    dev_project: DevProject, monkeypatch
) -> None:
    monkeypatch.setenv("MIGRATIONS_DATABASE_URL", dev_project.database_url)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    run_migrations("up")
    database = Database(dev_project.database_url)
    job_id = None
    transfer_id = None
    code = None
    try:
        with database.connection() as connection:
            transfer = create_pending_transfer(
                connection, [FileMetadata("lease-fencing.txt", 1)]
            )
            transfer_id = transfer.id
            code = activate_transfer_with_public_code(
                connection,
                transfer.id,
                lambda: uuid4().hex[:6].upper(),
                transfer_ttl_minutes=120,
            )
            job_id = mark_transfer_unavailable(
                connection, transfer.id, bucket=dev_project.bucket
            )
            assert job_id is not None
            connection.execute(
                """
                UPDATE droplink.cleanup_jobs
                SET next_attempt_at = clock_timestamp() - interval '1 second',
                    final_verification_at = clock_timestamp() - interval '1 second'
                WHERE id = %s
                """,
                (job_id,),
            )

        with database.connection() as connection:
            worker_a = claim_cleanup_job(connection, lease_seconds=30, job_id=job_id)
            assert worker_a is not None
            connection.execute(
                """
                UPDATE droplink.cleanup_jobs
                SET lease_until = clock_timestamp() - interval '1 second'
                WHERE id = %s
                """,
                (job_id,),
            )
            worker_b = claim_cleanup_job(connection, lease_seconds=30, job_id=job_id)
            assert worker_b is not None
            assert worker_b.lease_token != worker_a.lease_token
            state_after_reclaim = connection.execute(
                """
                SELECT cleanup_stage, attempt_count, lease_until, lease_token
                FROM droplink.cleanup_jobs WHERE id = %s
                """,
                (job_id,),
            ).fetchone()

            assert not renew_cleanup_lease(
                connection, job_id, worker_a.lease_token, lease_seconds=60
            )
            assert not record_cleanup_failure(
                connection, job_id, worker_a.lease_token, "STALE_FAILURE"
            )
            assert not schedule_final_cleanup(connection, job_id, worker_a.lease_token)
            assert (
                connection.execute(
                    """
                SELECT cleanup_stage, attempt_count, lease_until, lease_token
                FROM droplink.cleanup_jobs WHERE id = %s
                """,
                    (job_id,),
                ).fetchone()
                == state_after_reclaim
            )

            assert renew_cleanup_lease(
                connection, job_id, worker_b.lease_token, lease_seconds=30
            )
            assert record_cleanup_failure(
                connection, job_id, worker_b.lease_token, "STORAGE_UNAVAILABLE"
            )
            retry_state = connection.execute(
                """
                SELECT attempt_count, lease_until, lease_token,
                       (SELECT count(*) FROM droplink.cleanup_objects
                        WHERE job_id = %s)
                FROM droplink.cleanup_jobs WHERE id = %s
                """,
                (job_id, job_id),
            ).fetchone()
            assert retry_state == (1, None, None, 1)

            connection.execute(
                """
                UPDATE droplink.cleanup_jobs
                SET next_attempt_at = clock_timestamp() - interval '1 second'
                WHERE id = %s
                """,
                (job_id,),
            )
            retry = claim_cleanup_job(connection, lease_seconds=30, job_id=job_id)
            assert retry is not None
            assert retry.lease_token not in {worker_a.lease_token, worker_b.lease_token}
            assert retry.objects == worker_b.objects
            assert schedule_final_cleanup(connection, job_id, retry.lease_token)
            released = connection.execute(
                """
                SELECT lease_until, lease_token, cleanup_stage
                FROM droplink.cleanup_jobs WHERE id = %s
                """,
                (job_id,),
            ).fetchone()
            assert released == (None, None, "final")

            connection.execute(
                """
                UPDATE droplink.cleanup_jobs
                SET final_verification_at = clock_timestamp() - interval '1 second'
                WHERE id = %s
                """,
                (job_id,),
            )
            final_claim = claim_cleanup_job(connection, lease_seconds=30, job_id=job_id)
            assert final_claim is not None
            assert final_claim.stage == "final"
            assert final_claim.lease_token not in {
                worker_a.lease_token,
                worker_b.lease_token,
                retry.lease_token,
            }

            state_before_stale_finalization = connection.execute(
                """
                SELECT id, code, created_at, next_attempt_at, attempt_count,
                       lease_until, last_error_code, cleanup_stage,
                       final_verification_at, lease_token
                FROM droplink.cleanup_jobs
                WHERE id = %s
                """,
                (job_id,),
            ).fetchone()
            objects_before_stale_finalization = connection.execute(
                """
                SELECT bucket_id, object_key
                FROM droplink.cleanup_objects
                WHERE job_id = %s
                ORDER BY bucket_id, object_key
                """,
                (job_id,),
            ).fetchall()
            claim_before_stale_finalization = connection.execute(
                """
                SELECT code, claim_state, transfer_id, cooldown_until, created_at
                FROM droplink.public_code_claims
                WHERE code = %s
                """,
                (code,),
            ).fetchone()

            assert state_before_stale_finalization[1] == code
            assert state_before_stale_finalization[7] == "final"
            assert state_before_stale_finalization[5] is not None
            assert (
                state_before_stale_finalization[5]
                > connection.execute("SELECT clock_timestamp()").fetchone()[0]
            )
            assert state_before_stale_finalization[9] == final_claim.lease_token
            assert claim_before_stale_finalization is not None
            assert claim_before_stale_finalization[:4] == (
                code,
                "cleanup",
                None,
                None,
            )

            assert not finalize_cleanup_job(
                connection, job_id, worker_a.lease_token, final_claim.objects
            )

            state_after_stale_finalization = connection.execute(
                """
                SELECT id, code, created_at, next_attempt_at, attempt_count,
                       lease_until, last_error_code, cleanup_stage,
                       final_verification_at, lease_token
                FROM droplink.cleanup_jobs
                WHERE id = %s
                """,
                (job_id,),
            ).fetchone()
            objects_after_stale_finalization = connection.execute(
                """
                SELECT bucket_id, object_key
                FROM droplink.cleanup_objects
                WHERE job_id = %s
                ORDER BY bucket_id, object_key
                """,
                (job_id,),
            ).fetchall()
            claim_after_stale_finalization = connection.execute(
                """
                SELECT code, claim_state, transfer_id, cooldown_until, created_at
                FROM droplink.public_code_claims
                WHERE code = %s
                """,
                (code,),
            ).fetchone()

            assert state_after_stale_finalization == state_before_stale_finalization
            assert objects_after_stale_finalization == objects_before_stale_finalization
            assert claim_after_stale_finalization == claim_before_stale_finalization

            assert finalize_cleanup_job(
                connection,
                job_id,
                final_claim.lease_token,
                final_claim.objects,
            )
            assert (
                connection.execute(
                    "SELECT 1 FROM droplink.cleanup_jobs WHERE id = %s",
                    (job_id,),
                ).fetchone()
                is None
            )

            assert (
                connection.execute(
                    """
                SELECT 1 FROM droplink.cleanup_objects
                WHERE job_id = %s
                """,
                    (job_id,),
                ).fetchone()
                is None
            )

            final_claim = connection.execute(
                """
                SELECT claim_state, cooldown_until
                FROM droplink.public_code_claims
                WHERE code = %s
                """,
                (code,),
            ).fetchone()

            assert final_claim[0] == "cooldown"
            assert final_claim[1] is not None
    finally:
        if job_id is not None or transfer_id is not None or code is not None:
            with database.connection() as connection:
                if code is not None:
                    connection.execute(
                        """
                        UPDATE droplink.public_code_claims
                        SET claim_state = 'cleanup', transfer_id = NULL,
                            cooldown_until = NULL
                        WHERE code = %s AND claim_state = 'active'
                        """,
                        (code,),
                    )
                if transfer_id is not None:
                    connection.execute(
                        "DELETE FROM droplink.transfers WHERE id = %s",
                        (transfer_id,),
                    )
                if job_id is not None:
                    connection.execute(
                        "DELETE FROM droplink.cleanup_jobs WHERE id = %s",
                        (job_id,),
                    )
                if code is not None:
                    connection.execute(
                        "DELETE FROM droplink.public_code_claims WHERE code = %s",
                        (code,),
                    )


def test_concurrent_code_claims_have_one_winner(
    dev_project: DevProject, monkeypatch
) -> None:
    monkeypatch.setenv("MIGRATIONS_DATABASE_URL", dev_project.database_url)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    run_migrations("up")
    database = Database(dev_project.database_url)
    storage = SupabaseStorage(
        dev_project.supabase_url,
        dev_project.service_role_key,
        dev_project.bucket,
    )
    settings = Settings(
        database_url=dev_project.database_url,
        supabase_url=dev_project.supabase_url,
        service_role_key=dev_project.service_role_key,
        storage_bucket=dev_project.bucket,
    )
    cleanup = CleanupService(database, storage, settings)
    transfers = []
    try:
        for _ in range(2):
            with database.connection() as connection:
                transfer = create_pending_transfer(
                    connection, [FileMetadata(f"{uuid4().hex}.txt", 0)]
                )
                activate_transfer(connection, transfer.id, transfer_ttl_minutes=120)
            transfers.append(transfer)

        while True:
            code = uuid4().hex[:6].upper()
            with database.connection() as connection:
                if (
                    connection.execute(
                        """
                    SELECT 1 FROM droplink.public_code_claims WHERE code = %s
                    """,
                        (code,),
                    ).fetchone()
                    is None
                ):
                    break

        barrier = Barrier(2)

        def claim(transfer_id):
            barrier.wait(timeout=10)
            try:
                with database.connection() as connection:
                    return claim_public_code(
                        connection, transfer_id, [code], attempts=1
                    )
            except CodeCollision:
                return None

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(claim, [item.id for item in transfers]))
        assert results.count(code) == 1
        assert results.count(None) == 1
    finally:
        for transfer in transfers:
            with database.connection() as connection:
                connection.execute(
                    """
                    UPDATE droplink.transfers
                    SET expires_at = clock_timestamp() - interval '61 seconds'
                    WHERE id = %s
                    """,
                    (transfer.id,),
                )
            cleanup.request_transfer_cleanup(transfer.id)
        cleanup.run_once()
        storage.close()


def test_upload_issuance_serializes_with_uploading_cancellation(
    dev_project: DevProject, monkeypatch
) -> None:
    monkeypatch.setenv("MIGRATIONS_DATABASE_URL", dev_project.database_url)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    run_migrations("up")
    database = Database(dev_project.database_url)
    transfer_id = None
    signing_started = Event()
    release_signing = Event()
    cancellation_started = Event()
    cancellation_finished = Event()
    issued: list[tuple[tuple[str, SignedUrl], ...]] = []
    cleanup_job_ids: list[UUID] = []
    failures: list[BaseException] = []

    class BlockingStorage:
        def create_signed_upload_url(self, object_key: str) -> SignedUrl:
            signing_started.set()
            if not release_signing.wait(timeout=10):
                raise TimeoutError("Test did not release URL issuance")
            return SignedUrl("https://storage.invalid/signed", 7200)

    issuer = None
    canceller = None
    try:
        with database.connection() as connection:
            transfer = create_pending_transfer(
                connection, [FileMetadata("cancel-race.txt", 1)]
            )
            transfer_id = transfer.id

        def issue() -> None:
            try:
                with database.connection() as connection:
                    issued.append(
                        issue_signed_upload_urls(
                            connection, BlockingStorage(), transfer.id
                        )
                    )
            except BaseException as exc:
                failures.append(exc)

        def cancel() -> None:
            try:
                cancellation_started.set()
                with database.connection() as connection:
                    job_id = mark_transfer_unavailable(
                        connection, transfer.id, bucket=dev_project.bucket
                    )
                    if job_id is not None:
                        cleanup_job_ids.append(job_id)
            except BaseException as exc:
                failures.append(exc)
            finally:
                cancellation_finished.set()

        issuer = Thread(target=issue)
        canceller = Thread(target=cancel)
        issuer.start()
        assert signing_started.wait(timeout=10)
        canceller.start()
        assert cancellation_started.wait(timeout=10)
        assert not cancellation_finished.wait(timeout=0.1)
        release_signing.set()
        issuer.join(timeout=10)
        canceller.join(timeout=10)

        assert not issuer.is_alive()
        assert not canceller.is_alive()
        assert failures == []
        assert len(issued) == 1 and len(issued[0]) == 1
        assert len(cleanup_job_ids) == 1
        with database.connection() as connection:
            assert (
                connection.execute(
                    "SELECT 1 FROM droplink.transfers WHERE id = %s",
                    (transfer.id,),
                ).fetchone()
                is None
            )
    finally:
        release_signing.set()
        if issuer is not None:
            issuer.join()
        if canceller is not None:
            canceller.join()
        _cleanup_upload_issuance_test_records(database, transfer_id, cleanup_job_ids)


def test_upload_issuance_is_rejected_after_cancellation(
    dev_project: DevProject, monkeypatch
) -> None:
    monkeypatch.setenv("MIGRATIONS_DATABASE_URL", dev_project.database_url)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    run_migrations("up")
    database = Database(dev_project.database_url)
    transfer_id = None
    cleanup_job_ids: list[UUID] = []

    class NoStorageCall:
        def create_signed_upload_url(self, object_key: str) -> SignedUrl:
            raise AssertionError("Storage must not be called after cancellation")

    try:
        with database.connection() as connection:
            transfer = create_pending_transfer(
                connection, [FileMetadata("cancelled.txt", 1)]
            )
            transfer_id = transfer.id
            job_id = mark_transfer_unavailable(
                connection, transfer.id, bucket=dev_project.bucket
            )
            if job_id is not None:
                cleanup_job_ids.append(job_id)

        with database.connection() as connection, pytest.raises(TransferNotFound):
            issue_signed_upload_urls(connection, NoStorageCall(), transfer.id)
    finally:
        _cleanup_upload_issuance_test_records(database, transfer_id, cleanup_job_ids)


def test_deleted_object_is_not_retrievable_through_issued_signed_url(
    dev_project: DevProject, monkeypatch, record_property
) -> None:
    monkeypatch.setenv("MIGRATIONS_DATABASE_URL", dev_project.database_url)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    run_migrations("up")

    database = Database(dev_project.database_url)
    settings = Settings(
        database_url=dev_project.database_url,
        supabase_url=dev_project.supabase_url,
        service_role_key=dev_project.service_role_key,
        storage_bucket=dev_project.bucket,
    )
    storage = SupabaseStorage(
        dev_project.supabase_url,
        dev_project.service_role_key,
        dev_project.bucket,
    )
    cleanup = CleanupService(database, storage, settings)
    transfer_id = None
    object_key = None
    payload = b"DropLink signed URL revocation integration test"
    try:
        with database.connection() as connection:
            transfer = create_pending_transfer(
                connection,
                [FileMetadata("revocation-check.txt", len(payload), "text/plain")],
            )
            transfer_id = transfer.id
            object_key = transfer.storage_keys[0]

        with database.connection() as connection:
            signed_uploads = issue_signed_upload_urls(connection, storage, transfer_id)
        assert len(signed_uploads) == 1
        assert signed_uploads[0][0] == object_key
        upload_url = signed_uploads[0][1]
        try:
            upload = httpx.put(
                upload_url.url,
                content=payload,
                headers={"Content-Type": "text/plain"},
                timeout=30,
            )
        except httpx.HTTPError as exc:
            pytest.fail(
                f"Signed upload request failed ({type(exc).__name__})", pytrace=False
            )
        assert upload.is_success, "Signed upload did not succeed"

        with database.connection() as connection:
            code = uuid4().hex[:6].upper()
            activate_transfer_with_public_code(
                connection, transfer_id, [code], transfer_ttl_minutes=120
            )

        download_url = storage.create_signed_download_url(object_key, 120)
        try:
            before_delete = httpx.get(download_url.url, timeout=30)
        except httpx.HTTPError as exc:
            pytest.fail(
                f"Signed download warm-up failed ({type(exc).__name__})", pytrace=False
            )
        if before_delete.status_code != 200 or before_delete.content != payload:
            pytest.fail("Signed download warm-up did not return the uploaded object")
        observations: list[dict[str, int | str | None]] = []

        def cache_diagnostic(
            phase: str, status: int, headers: httpx.Headers
        ) -> dict[str, int | str | None]:
            raw_cache_status = headers.get("cf-cache-status", "").upper()
            allowed_cache_statuses = {
                "BYPASS",
                "DYNAMIC",
                "EXPIRED",
                "HIT",
                "MISS",
                "NONE",
                "REVALIDATED",
                "STALE",
                "UPDATING",
            }
            raw_age = headers.get("age", "")
            return {
                "phase": phase,
                "status": status,
                "cf-cache-status": (
                    raw_cache_status
                    if raw_cache_status in allowed_cache_statuses
                    else None
                ),
                "age": (
                    raw_age
                    if raw_age.isascii() and raw_age.isdigit() and len(raw_age) <= 12
                    else None
                ),
            }

        observations.append(
            cache_diagnostic(
                "before-delete-warm-cache",
                before_delete.status_code,
                before_delete.headers,
            )
        )

        with database.connection() as connection:
            connection.execute(
                """
                UPDATE droplink.transfers
                SET expires_at = clock_timestamp() - interval '66 seconds'
                WHERE id = %s
                """,
                (transfer_id,),
            )
        outcome = cleanup.request_transfer_cleanup(transfer_id)
        assert not outcome.complete
        assert outcome.job_id is not None

        # The initial delete leaves the same key available while the upload URL
        # remains valid. Final cleanup must remove a recreated object.
        try:
            recreated = httpx.put(
                upload_url.url,
                content=payload,
                headers={"Content-Type": "text/plain"},
                timeout=30,
            )
        except httpx.HTTPError as exc:
            pytest.fail(
                f"Signed upload replay failed ({type(exc).__name__})", pytrace=False
            )
        assert recreated.is_success, (
            "Outstanding upload URL did not recreate the object"
        )
        assert storage.object_exists(dev_project.bucket, object_key)
        final_outcome = cleanup.process_job(outcome.job_id)
        assert final_outcome.job_id == outcome.job_id

        with database.connection() as connection:
            metadata = connection.execute(
                """
                SELECT
                    (SELECT count(*) FROM droplink.transfers WHERE id = %s),
                    (SELECT count(*) FROM droplink.transfer_items
                     WHERE transfer_id = %s),
                    (SELECT count(*) FROM droplink.cleanup_jobs WHERE id = %s),
                    (SELECT count(*) FROM droplink.cleanup_objects WHERE job_id = %s),
                    (SELECT claim_state FROM droplink.public_code_claims
                     WHERE code = %s),
                    (SELECT cooldown_until FROM droplink.public_code_claims
                     WHERE code = %s),
                    clock_timestamp()
                """,
                (
                    transfer_id,
                    transfer_id,
                    outcome.job_id,
                    outcome.job_id,
                    code,
                    code,
                ),
            ).fetchone()
        final_state_verified = (
            metadata[:5] == (0, 0, 0, 0, "cooldown")
            and metadata[5] is not None
            and timedelta(minutes=59)
            <= metadata[5] - metadata[6]
            <= timedelta(minutes=60)
        )
        if final_outcome.complete:
            assert final_state_verified, "Target cleanup final state is incomplete"
        else:
            assert final_state_verified, (
                "Target job was not claimed, and the database does not confirm "
                "that another worker finalized it"
            )
        assert not storage.object_exists(dev_project.bucket, object_key)

        deleted_at = time.monotonic()
        propagation_deadline = deleted_at + 65

        def probe_signed_url(phase: str) -> dict[str, int | str | None]:
            try:
                with httpx.stream(
                    "GET", download_url.url, timeout=10, follow_redirects=False
                ) as response:
                    diagnostic = cache_diagnostic(
                        phase, response.status_code, response.headers
                    )
                    diagnostic["elapsed_seconds"] = round(time.monotonic() - deleted_at)
                    return diagnostic
            except httpx.HTTPError as exc:
                return {
                    "phase": phase,
                    "elapsed_seconds": round(time.monotonic() - deleted_at),
                    "network_error": type(exc).__name__,
                }

        # Independently confirm the exact Storage key is absent after cleanup.
        if storage.object_exists(dev_project.bucket, object_key):
            pytest.fail("Cleanup completed but Storage still lists the uploaded object")
        observations.append(probe_signed_url("after-delete-warm-cache"))
        while time.monotonic() < propagation_deadline:
            remaining = propagation_deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(5, remaining))
            if time.monotonic() < propagation_deadline:
                observations.append(probe_signed_url("cdn-propagation"))

        final_observation = probe_signed_url("after-propagation-window")
        observations.append(final_observation)
        record_property("signed_url_cache_observations", observations)
        final_status = final_observation.get("status")
        if isinstance(final_status, int) and 200 <= final_status < 300:
            pytest.fail(
                "Previously issued signed URL still returned successful HTTP "
                f"{final_status} after the 65-second CDN propagation window; "
                f"sanitized observations={observations!r}"
            )
        if not isinstance(final_status, int) or not 400 <= final_status < 500:
            pytest.fail(
                "Expected a Storage 4xx after the 65-second CDN propagation "
                f"window, got no response or a non-4xx status; sanitized "
                f"observations={observations!r}"
            )
    finally:
        if transfer_id is not None:
            cleanup.request_transfer_cleanup(transfer_id)
            with database.connection() as connection:
                pending = connection.execute(
                    """
                    SELECT count(*)
                    FROM droplink.cleanup_objects
                    WHERE bucket_id = %s AND object_key = %s
                    """,
                    (dev_project.bucket, object_key),
                ).fetchone()[0]
                if pending:
                    connection.execute(
                        """
                        UPDATE droplink.cleanup_jobs
                        SET next_attempt_at = now(), lease_until = NULL,
                            lease_token = NULL
                        WHERE id IN (
                            SELECT job_id FROM droplink.cleanup_objects
                            WHERE bucket_id = %s AND object_key = %s
                        )
                        """,
                        (dev_project.bucket, object_key),
                    )
            if pending:
                storage.delete_object_confirmed(dev_project.bucket, object_key)
                cleanup.run_once()
        elif object_key is not None:
            storage.delete_object_confirmed(dev_project.bucket, object_key)
        storage.close()


def test_candidate_a_direct_storage(dev_project: DevProject) -> None:
    """Verify one maximum-size round trip and a small link-lifecycle fixture."""
    if os.getenv("DROPLINK_TEST_DIRECT_A_REF") != dev_project.project_ref:
        pytest.skip("Requires separate confirmation of the disposable project ref")
    origin = f"https://{dev_project.project_ref}.supabase.co"
    if (
        dev_project.project_ref == "sxzqmusarfalwfmpddgg"
        or dev_project.supabase_url != origin
    ):
        pytest.fail("Unexpected Candidate A target")

    storage = SupabaseStorage(
        origin,
        dev_project.service_role_key,
        dev_project.bucket,
        client=httpx.Client(timeout=httpx.Timeout(15.0, connect=5.0), trust_env=False),
    )
    prefix = f"phase3/{uuid4().hex}/"
    small, large = prefix + "small.bin", prefix + "max.bin"
    small_size = 4096
    attempted_keys: list[str] = []

    def check(status: int, allowed: tuple[int, ...], stage: str) -> None:
        if status not in allowed:
            pytest.fail(f"{stage}: unexpected HTTP {status}", pytrace=False)

    def denied(url: str, stage: str) -> None:
        with httpx.stream("GET", url, timeout=30, trust_env=False) as response:
            check(response.status_code, (400, 401, 403, 404), stage)

    def upload_fixture(key: str, size: int) -> bytes:
        if storage.object_exists(dev_project.bucket, key):
            pytest.fail("Unexpected existing fixture", pytrace=False)
        payload = os.urandom(size)
        upload = storage.create_signed_upload_url(key)
        # A timeout can leave an object even without a successful response.
        attempted_keys.append(key)
        result = httpx.put(
            upload.url,
            content=payload,
            headers={"Content-Type": "application/octet-stream"},
            timeout=600,
            trust_env=False,
        )
        check(result.status_code, (200, 201), "upload")
        return hashlib.sha256(payload).digest()

    def download(url: str, size: int, expected_digest: bytes) -> None:
        with httpx.stream(
            "GET",
            url,
            headers={"Accept-Encoding": "identity"},
            timeout=45,
            trust_env=False,
        ) as response:
            check(response.status_code, (200,), "download")
            digest, received = hashlib.sha256(), 0
            for chunk in response.iter_raw(chunk_size=65_536):
                received += len(chunk)
                if received > size:
                    pytest.fail("Oversized body", pytrace=False)
                digest.update(chunk)
            if received != size or digest.digest() != expected_digest:
                pytest.fail("Payload size or SHA-256 mismatch", pytrace=False)

    try:
        small_digest = upload_fixture(small, small_size)
        denied(
            f"{origin}/storage/v1/object/public/{dev_project.bucket}/{small}",
            "public access",
        )
        warm = storage.create_signed_download_url(small, 45)
        cold = storage.create_signed_download_url(small, 47)
        if (warm.expires_in_seconds, cold.expires_in_seconds) != (15, 17):
            pytest.fail("Incorrect short lifetimes")
        if warm.url == cold.url:
            pytest.fail("Expected distinct warm and unused signed URLs")
        probe_at = time.monotonic() + 22
        download(warm.url, small_size, small_digest)
        time.sleep(max(0, probe_at - time.monotonic()))
        denied(warm.url, "expired warm")
        denied(cold.url, "expired unused")
        if not storage.object_exists(dev_project.bucket, small):
            pytest.fail("Missing object invalidates expiry evidence", pytrace=False)

        large_digest = upload_fixture(large, MAX_FILE_BYTES)
        maximum = storage.create_signed_download_url(large, 7200)
        if maximum.expires_in_seconds != 300:
            pytest.fail("Incorrect maximum lifetime")
        denied(
            str(
                httpx.URL(maximum.url).copy_with(
                    path=urlparse(maximum.url).path.replace("/max.bin", "/small.bin")
                )
            ),
            "path",
        )
        download(maximum.url, MAX_FILE_BYTES, large_digest)
    except Exception as exc:
        pytest.fail(f"Direct check failed ({type(exc).__name__})", pytrace=False)
    finally:
        failed = False
        for key in attempted_keys:
            try:
                storage.delete_object_confirmed(dev_project.bucket, key)
            except Exception:
                failed = True
        storage.close()
        if failed:
            pytest.fail("Inspect phase3 prefix for unresolved cleanup", pytrace=False)
