DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM droplink.cleanup_jobs) THEN
        RAISE EXCEPTION
            'Cannot roll back delayed cleanup verification while cleanup jobs exist';
    END IF;
END
$$;

ALTER TABLE droplink.cleanup_jobs
    DROP CONSTRAINT cleanup_jobs_stage_check,
    DROP CONSTRAINT cleanup_jobs_lease_pair_check,
    DROP COLUMN lease_token,
    DROP COLUMN final_verification_at,
    DROP COLUMN cleanup_stage;
