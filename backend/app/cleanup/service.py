from __future__ import annotations

import asyncio
import logging
from asyncio import Event
from dataclasses import dataclass
from uuid import UUID

import httpx
import psycopg

from app.config import Settings
from app.database import Database
from app.repositories import (
    CleanupJob,
    claim_cleanup_job,
    delete_expired_code_reservations,
    enqueue_expired_transfers,
    finalize_cleanup_job,
    mark_transfer_unavailable,
    record_cleanup_failure,
    renew_cleanup_lease,
    schedule_final_cleanup,
)
from app.storage.client import StorageError, SupabaseStorage

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CleanupOutcome:
    job_id: UUID | None
    complete: bool


class CleanupService:
    def __init__(
        self,
        database: Database,
        storage: SupabaseStorage,
        settings: Settings,
    ) -> None:
        self._database = database
        self._storage = storage
        self._settings = settings

    def request_transfer_cleanup(self, transfer_id: UUID) -> CleanupOutcome:
        with self._database.connection() as connection:
            job_id = mark_transfer_unavailable(
                connection,
                transfer_id,
                bucket=self._settings.storage_bucket,
            )
        if job_id is None:
            return CleanupOutcome(None, False)
        return self.process_job(job_id)

    def run_once(self) -> int:
        with self._database.connection() as connection:
            enqueue_expired_transfers(
                connection,
                bucket=self._settings.storage_bucket,
                limit=self._settings.cleanup_batch_size,
            )
            delete_expired_code_reservations(
                connection, limit=self._settings.cleanup_batch_size
            )

        processed = 0
        for _ in range(self._settings.cleanup_batch_size):
            with self._database.connection() as connection:
                job = claim_cleanup_job(
                    connection,
                    lease_seconds=self._settings.cleanup_lease_seconds,
                )
            if job is None:
                break
            self._process_claimed_job(job)
            processed += 1
        return processed

    def process_job(self, job_id: UUID) -> CleanupOutcome:
        with self._database.connection() as connection:
            job = claim_cleanup_job(
                connection,
                lease_seconds=self._settings.cleanup_lease_seconds,
                job_id=job_id,
            )
        if job is None:
            return CleanupOutcome(job_id, False)
        complete = self._process_claimed_job(job)
        return CleanupOutcome(job_id, complete)

    def _process_claimed_job(self, job: CleanupJob) -> bool:
        for item in job.objects:
            with self._database.connection() as connection:
                renewed = renew_cleanup_lease(
                    connection,
                    job.id,
                    job.lease_token,
                    lease_seconds=self._settings.cleanup_lease_seconds,
                )
            if not renewed:
                return False
            try:
                self._storage.delete_object_confirmed(item.bucket, item.key)
            except (StorageError, httpx.HTTPError) as exc:
                error_code = (
                    exc.safe_code
                    if isinstance(exc, StorageError)
                    else "STORAGE_UNAVAILABLE"
                )
                with self._database.connection() as connection:
                    record_cleanup_failure(
                        connection, job.id, job.lease_token, error_code
                    )
                if isinstance(exc, StorageError):
                    # Safe only when supplied by the client's sanitizer.
                    diagnostic = str(exc)
                else:
                    diagnostic = type(exc).__name__
                logger.warning(
                    "Storage cleanup deferred for job %s (%s): %s",
                    job.id,
                    error_code,
                    diagnostic,
                )
                return False

        if job.stage == "initial":
            with self._database.connection() as connection:
                schedule_final_cleanup(connection, job.id, job.lease_token)
            return False

        with self._database.connection() as connection:
            return finalize_cleanup_job(
                connection, job.id, job.lease_token, job.objects
            )


class CleanupWorker:
    def __init__(self, service: CleanupService, settings: Settings) -> None:
        self._service = service
        self._settings = settings

    async def run(self, stop_event: Event) -> None:
        while not stop_event.is_set():
            try:
                await asyncio.to_thread(self._service.run_once)
            except (psycopg.Error, httpx.HTTPError) as exc:
                logger.error("Cleanup worker iteration failed (%s)", type(exc).__name__)
            try:
                await asyncio.wait_for(
                    stop_event.wait(), timeout=self._settings.cleanup_poll_seconds
                )
            except TimeoutError:
                pass
