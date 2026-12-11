ALTER TABLE droplink.cleanup_jobs
    ADD COLUMN cleanup_stage text NOT NULL DEFAULT 'initial',
    ADD COLUMN final_verification_at timestamptz,
    ADD COLUMN lease_token uuid;

ALTER TABLE droplink.cleanup_jobs
    ADD CONSTRAINT cleanup_jobs_stage_check
    CHECK (cleanup_stage IN ('initial', 'final'));

DO $$
DECLARE
    migration_time timestamptz := clock_timestamp();
BEGIN
    UPDATE droplink.cleanup_jobs
    SET cleanup_stage = 'initial',
        final_verification_at = migration_time + interval '2 hours 60 seconds',
        next_attempt_at = migration_time,
        lease_until = NULL,
        lease_token = NULL;
END
$$;

ALTER TABLE droplink.cleanup_jobs
    ALTER COLUMN final_verification_at SET NOT NULL,
    ALTER COLUMN final_verification_at
        SET DEFAULT (clock_timestamp() + interval '2 hours 60 seconds'),
    ADD CONSTRAINT cleanup_jobs_lease_pair_check
        CHECK ((lease_until IS NULL) = (lease_token IS NULL));
