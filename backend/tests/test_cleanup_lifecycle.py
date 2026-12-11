from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from uuid import uuid4

import app.cleanup.service as cleanup_module
from app.cleanup.service import CleanupService
from app.config import Settings
from app.repositories import CleanupJob, CleanupObject
from app.storage.client import StorageError


class FakeDatabase:
    @contextmanager
    def connection(self):
        yield object()


class FakeStorage:
    def __init__(self, existing: set[tuple[str, str]]) -> None:
        self.existing = existing
        self.deleted: list[tuple[str, str]] = []
        self.fail_for: set[tuple[str, str]] = set()

    def delete_object_confirmed(self, bucket: str, key: str) -> None:
        locator = (bucket, key)
        if locator in self.fail_for:
            raise StorageError("OBJECT_DELETION_UNCONFIRMED")
        self.deleted.append(locator)
        self.existing.discard(locator)


def _service(storage: FakeStorage) -> CleanupService:
    settings = Settings(
        database_url="postgresql://unused",
        supabase_url="https://unused.supabase.co",
        service_role_key="unused",
        storage_bucket="droplink-files",
    )
    return CleanupService(FakeDatabase(), storage, settings)  # type: ignore[arg-type]


def _job(stage: str = "initial") -> CleanupJob:
    return CleanupJob(
        id=uuid4(),
        lease_token=uuid4(),
        code="ABC123",
        objects=(CleanupObject("droplink-files", "transfers/item"),),
        stage=stage,
        final_verification_at=datetime(2026, 11, 21, 13, 0, tzinfo=timezone.utc),
    )


def test_initial_cleanup_retains_locators_and_schedules_final_pass(monkeypatch) -> None:
    item = CleanupObject("droplink-files", "transfers/item")
    job = _job()
    storage = FakeStorage({(item.bucket, item.key)})
    scheduled: list[object] = []
    finalized: list[object] = []
    monkeypatch.setattr(cleanup_module, "renew_cleanup_lease", lambda *a, **k: True)
    monkeypatch.setattr(
        cleanup_module,
        "schedule_final_cleanup",
        lambda _connection, job_id, token: scheduled.append((job_id, token)) or True,
    )
    monkeypatch.setattr(
        cleanup_module,
        "finalize_cleanup_job",
        lambda *args: finalized.append(args) or True,
    )

    assert not _service(storage)._process_claimed_job(job)
    assert storage.deleted == [(item.bucket, item.key)]
    assert job.objects == (item,)
    assert scheduled == [(job.id, job.lease_token)]
    assert finalized == []


def test_final_pass_deletes_object_recreated_after_initial_pass(monkeypatch) -> None:
    item = CleanupObject("droplink-files", "transfers/item")
    job = _job()
    storage = FakeStorage({(item.bucket, item.key)})
    monkeypatch.setattr(cleanup_module, "renew_cleanup_lease", lambda *a, **k: True)
    monkeypatch.setattr(cleanup_module, "schedule_final_cleanup", lambda *a: True)
    finalized: list[tuple[object, ...]] = []
    monkeypatch.setattr(
        cleanup_module,
        "finalize_cleanup_job",
        lambda *args: finalized.append(args) or True,
    )
    service = _service(storage)

    assert not service._process_claimed_job(job)
    storage.existing.add((item.bucket, item.key))
    final_job = replace(job, stage="final")

    assert service._process_claimed_job(final_job)
    assert storage.deleted == [(item.bucket, item.key), (item.bucket, item.key)]
    assert (item.bucket, item.key) not in storage.existing
    assert len(finalized) == 1
    assert finalized[0][1:] == (
        final_job.id,
        final_job.lease_token,
        final_job.objects,
    )


def test_failed_final_delete_preserves_job_locators_for_retry(monkeypatch) -> None:
    item = CleanupObject("droplink-files", "transfers/item")
    job = _job(stage="final")
    storage = FakeStorage({(item.bucket, item.key)})
    storage.fail_for.add((item.bucket, item.key))
    failures: list[tuple[object, ...]] = []
    finalized: list[tuple[object, ...]] = []
    monkeypatch.setattr(cleanup_module, "renew_cleanup_lease", lambda *a, **k: True)
    monkeypatch.setattr(
        cleanup_module,
        "record_cleanup_failure",
        lambda *args: failures.append(args) or True,
    )
    monkeypatch.setattr(
        cleanup_module,
        "finalize_cleanup_job",
        lambda *args: finalized.append(args) or True,
    )

    assert not _service(storage)._process_claimed_job(job)
    assert job.objects == (item,)
    assert len(failures) == 1
    assert failures[0][1:] == (
        job.id,
        job.lease_token,
        "OBJECT_DELETION_UNCONFIRMED",
    )
    assert finalized == []


def test_expired_worker_lease_prevents_storage_work_and_finalization(
    monkeypatch,
) -> None:
    item = CleanupObject("droplink-files", "transfers/item")
    job = _job(stage="final")
    storage = FakeStorage({(item.bucket, item.key)})
    monkeypatch.setattr(cleanup_module, "renew_cleanup_lease", lambda *a, **k: False)
    finalized: list[tuple[object, ...]] = []
    monkeypatch.setattr(
        cleanup_module,
        "finalize_cleanup_job",
        lambda *args: finalized.append(args) or True,
    )

    assert not _service(storage)._process_claimed_job(job)
    assert storage.deleted == []
    assert finalized == []


def test_empty_initial_job_waits_for_finalization(monkeypatch) -> None:
    job = replace(_job(), objects=())
    storage = FakeStorage(set())
    scheduled: list[object] = []
    finalized: list[tuple[object, ...]] = []
    monkeypatch.setattr(
        cleanup_module,
        "schedule_final_cleanup",
        lambda _, job_id, token: scheduled.append((job_id, token)) or True,
    )
    monkeypatch.setattr(
        cleanup_module,
        "finalize_cleanup_job",
        lambda *args: finalized.append(args) or True,
    )

    service = _service(storage)
    assert not service._process_claimed_job(job)
    assert scheduled == [(job.id, job.lease_token)]
    assert finalized == []
    assert service._process_claimed_job(replace(job, stage="final"))
    assert len(finalized) == 1
