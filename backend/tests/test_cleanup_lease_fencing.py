from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest

from app.repositories import (
    CleanupObject,
    CodeClaimConflict,
    claim_cleanup_job,
    finalize_cleanup_job,
    record_cleanup_failure,
    renew_cleanup_lease,
    schedule_final_cleanup,
)


class Result:
    def __init__(self, row=None, rows=None) -> None:
        self.row = row
        self.rows = rows or []

    def fetchone(self):
        return self.row

    def fetchall(self):
        return self.rows


class Transaction:
    def __init__(self, connection) -> None:
        self.connection = connection
        self.snapshot = None

    def __enter__(self):
        self.snapshot = deepcopy(
            (
                self.connection.job,
                self.connection.objects,
                self.connection.claim_state,
                self.connection.finalized_code,
            )
        )
        return self

    def __exit__(self, exc_type, exc, traceback):
        if exc_type is not None:
            (
                self.connection.job,
                self.connection.objects,
                self.connection.claim_state,
                self.connection.finalized_code,
            ) = self.snapshot
        return False


class LeaseConnection:
    """Small deterministic model of the repository SQL lease predicates."""

    def __init__(self) -> None:
        self.now = datetime(2026, 11, 21, 12, 0, tzinfo=timezone.utc)
        self.object = CleanupObject("droplink-files", "transfers/item")
        self.job = {
            "id": uuid4(),
            "lease_token": None,
            "lease_until": None,
            "code": "ABC123",
            "cleanup_stage": "initial",
            "final_verification_at": self.now - timedelta(seconds=1),
            "next_attempt_at": self.now - timedelta(seconds=1),
            "attempt_count": 0,
            "last_error_code": None,
        }
        self.objects = [self.object]
        self.claim_state = "cleanup"
        self.finalized_code = None
        self.expire_lease_before_delete = False

    def transaction(self):
        return Transaction(self)

    def execute(self, query, params=()):
        sql = " ".join(query.split())
        if sql.startswith("WITH candidate AS"):
            requested_id, _, lease_seconds, token = params
            job = self.job
            if job is None:
                return Result()
            if requested_id is not None and requested_id != job["id"]:
                return Result()
            if job["next_attempt_at"] > self.now:
                return Result()
            if job["lease_until"] is not None and job["lease_until"] > self.now:
                return Result()
            if (
                job["cleanup_stage"] != "initial"
                and job["final_verification_at"] > self.now
            ):
                return Result()
            job["lease_until"] = self.now + timedelta(seconds=lease_seconds)
            job["lease_token"] = token
            return Result(
                {
                    "id": job["id"],
                    "lease_token": token,
                    "code": job["code"],
                    "cleanup_stage": job["cleanup_stage"],
                    "final_verification_at": job["final_verification_at"],
                }
            )

        if sql.startswith("SELECT bucket_id, object_key FROM droplink.cleanup_objects"):
            return Result(
                rows=[
                    {"bucket_id": item.bucket, "object_key": item.key}
                    for item in self.objects
                ]
            )

        if sql.startswith(
            "UPDATE droplink.cleanup_jobs SET lease_until = clock_timestamp()"
        ):
            lease_seconds, job_id, token = params
            if self._owns_live_lease(job_id, token):
                self.job["lease_until"] = self.now + timedelta(seconds=lease_seconds)
                return Result({"id": job_id})
            return Result()

        if sql.startswith("UPDATE droplink.cleanup_jobs SET attempt_count"):
            error_code, job_id, token = params
            if self._owns_live_lease(job_id, token):
                self.job["attempt_count"] += 1
                self.job["next_attempt_at"] = self.now + timedelta(seconds=5)
                self.job["lease_until"] = None
                self.job["lease_token"] = None
                self.job["last_error_code"] = error_code
                return Result({"id": job_id})
            return Result()

        if sql.startswith("UPDATE droplink.cleanup_jobs SET cleanup_stage"):
            job_id, token = params
            if (
                self._owns_live_lease(job_id, token)
                and self.job["cleanup_stage"] == "initial"
            ):
                self.job["cleanup_stage"] = "final"
                self.job["lease_until"] = None
                self.job["lease_token"] = None
                return Result({"id": job_id})
            return Result()

        if sql.startswith("SELECT id, code FROM droplink.cleanup_jobs"):
            job_id, token = params
            if (
                self._owns_live_lease(job_id, token)
                and self.job["cleanup_stage"] == "final"
                and self.job["final_verification_at"] <= self.now
            ):
                return Result({"id": job_id, "code": self.job["code"]})
            return Result()

        if sql.startswith("UPDATE droplink.public_code_claims"):
            (code,) = params
            if self.finalized_code != code:
                raise AssertionError(
                    "Production finalization deletes the job before cooling its code"
                )
            if code == self.finalized_code and self.claim_state == "cleanup":
                self.claim_state = "cooldown"
                return Result({"code": code})
            return Result()

        if sql.startswith("DELETE FROM droplink.cleanup_jobs"):
            job_id, token = params
            if self.expire_lease_before_delete and self.job is not None:
                self.now = self.job["lease_until"]
            if self._owns_live_lease(job_id, token):
                self.finalized_code = self.job["code"]
                self.objects.clear()
                self.job = None
                return Result({"id": job_id})
            return Result()

        raise AssertionError(f"Unexpected repository query: {sql}")

    def _owns_live_lease(self, job_id: UUID, token: UUID) -> bool:
        return (
            self.job is not None
            and self.job["id"] == job_id
            and self.job["lease_token"] == token
            and self.job["lease_until"] is not None
            and self.job["lease_until"] > self.now
        )


def test_stale_cleanup_worker_is_fenced_through_reclaim_and_completion() -> None:
    connection = LeaseConnection()
    job_id = connection.job["id"]

    worker_a = claim_cleanup_job(connection, lease_seconds=10, job_id=job_id)
    assert worker_a is not None
    token_a = worker_a.lease_token

    connection.now += timedelta(seconds=10)
    assert not renew_cleanup_lease(connection, job_id, token_a, lease_seconds=10)

    worker_b = claim_cleanup_job(connection, lease_seconds=10, job_id=job_id)
    assert worker_b is not None
    token_b = worker_b.lease_token
    assert token_b != token_a
    state_after_b_claim = deepcopy(connection.job)

    assert not renew_cleanup_lease(connection, job_id, token_a, lease_seconds=30)
    assert not record_cleanup_failure(connection, job_id, token_a, "STALE_FAILURE")
    assert not schedule_final_cleanup(connection, job_id, token_a)
    assert not finalize_cleanup_job(connection, job_id, token_a, worker_b.objects)
    assert connection.job == state_after_b_claim

    assert renew_cleanup_lease(connection, job_id, token_b, lease_seconds=20)
    assert record_cleanup_failure(connection, job_id, token_b, "STORAGE_UNAVAILABLE")
    assert connection.job["lease_until"] is None
    assert connection.job["lease_token"] is None
    assert connection.job["attempt_count"] == 1
    assert connection.job["last_error_code"] == "STORAGE_UNAVAILABLE"
    assert connection.objects == [connection.object]
    assert connection.claim_state == "cleanup"

    connection.now = connection.job["next_attempt_at"]
    retry = claim_cleanup_job(connection, lease_seconds=10, job_id=job_id)
    assert retry is not None
    assert retry.lease_token not in {token_a, token_b}
    assert retry.objects == (connection.object,)
    assert retry.code == "ABC123"
    assert schedule_final_cleanup(connection, job_id, retry.lease_token)
    assert connection.job["cleanup_stage"] == "final"
    assert connection.job["lease_until"] is None
    assert connection.job["lease_token"] is None

    final_worker = claim_cleanup_job(connection, lease_seconds=10, job_id=job_id)
    assert final_worker is not None
    assert final_worker.stage == "final"
    assert finalize_cleanup_job(
        connection, job_id, final_worker.lease_token, final_worker.objects
    )
    assert connection.job is None
    assert connection.objects == []
    assert connection.claim_state == "cooldown"


def test_finalization_waits_for_final_verification_deadline() -> None:
    connection = LeaseConnection()
    connection.job["cleanup_stage"] = "final"
    connection.job["final_verification_at"] = connection.now + timedelta(seconds=1)
    connection.job["lease_token"] = uuid4()
    connection.job["lease_until"] = connection.now + timedelta(seconds=30)

    job = connection.job
    assert not finalize_cleanup_job(
        connection,
        job["id"],
        job["lease_token"],
        (connection.object,),
    )
    assert connection.job == job
    assert connection.objects == [connection.object]


def test_finalization_rolls_back_job_delete_if_code_transition_fails() -> None:
    connection = LeaseConnection()
    connection.job["cleanup_stage"] = "final"
    connection.job["lease_token"] = uuid4()
    connection.job["lease_until"] = connection.now + timedelta(seconds=30)
    connection.claim_state = "active"
    state_before_finalize = deepcopy(
        (connection.job, connection.objects, connection.claim_state)
    )

    with pytest.raises(CodeClaimConflict, match="no matching code claim"):
        finalize_cleanup_job(
            connection,
            connection.job["id"],
            connection.job["lease_token"],
            (connection.object,),
        )

    assert (connection.job, connection.objects, connection.claim_state) == (
        state_before_finalize
    )


def test_lease_expiring_before_conditional_delete_keeps_job_and_code_claim() -> None:
    connection = LeaseConnection()
    connection.job["cleanup_stage"] = "final"
    connection.job["lease_token"] = uuid4()
    connection.job["lease_until"] = connection.now + timedelta(seconds=1)
    connection.expire_lease_before_delete = True
    token = connection.job["lease_token"]
    state_before_finalize = deepcopy(
        (connection.job, connection.objects, connection.claim_state)
    )

    assert not finalize_cleanup_job(
        connection,
        connection.job["id"],
        token,
        (connection.object,),
    )

    assert (connection.job, connection.objects, connection.claim_state) == (
        state_before_finalize
    )


def test_replaced_lease_token_cannot_delete_final_cleanup_job() -> None:
    connection = LeaseConnection()
    connection.job["cleanup_stage"] = "final"
    stale_token = uuid4()
    current_token = uuid4()
    connection.job["lease_token"] = current_token
    connection.job["lease_until"] = connection.now + timedelta(seconds=30)
    state_before_finalize = deepcopy(
        (connection.job, connection.objects, connection.claim_state)
    )

    assert not finalize_cleanup_job(
        connection,
        connection.job["id"],
        stale_token,
        (connection.object,),
    )

    assert (connection.job, connection.objects, connection.claim_state) == (
        state_before_finalize
    )
