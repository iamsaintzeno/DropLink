CREATE SCHEMA IF NOT EXISTS droplink;

CREATE TABLE droplink.transfers (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    status text NOT NULL CHECK (status IN ('uploading', 'active', 'failed')),
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz,
    total_bytes bigint NOT NULL CHECK (total_bytes BETWEEN 0 AND 52428800),
    file_count integer NOT NULL CHECK (file_count BETWEEN 1 AND 10),
    creator_token_hash bytea,
    CHECK ((status = 'active') = (expires_at IS NOT NULL))
);

CREATE INDEX transfers_active_expiry_idx
    ON droplink.transfers (expires_at, id)
    WHERE status = 'active';

CREATE TABLE droplink.transfer_items (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    transfer_id uuid NOT NULL REFERENCES droplink.transfers(id) ON DELETE CASCADE,
    original_filename text NOT NULL CHECK (length(original_filename) BETWEEN 1 AND 1024),
    storage_key text NOT NULL UNIQUE CHECK (length(storage_key) BETWEEN 1 AND 1024),
    content_type text NOT NULL DEFAULT 'application/octet-stream'
        CHECK (length(content_type) BETWEEN 1 AND 255),
    size_bytes bigint NOT NULL CHECK (size_bytes BETWEEN 0 AND 52428800),
    download_count bigint NOT NULL DEFAULT 0 CHECK (download_count >= 0),
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX transfer_items_transfer_id_idx
    ON droplink.transfer_items (transfer_id, id);

CREATE FUNCTION droplink.check_transfer_item_totals()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    target_transfer_id uuid;
    expected_file_count integer;
    expected_total_bytes bigint;
    actual_file_count bigint;
    actual_total_bytes bigint;
BEGIN
    IF TG_TABLE_NAME = 'transfer_items'
       AND TG_OP = 'UPDATE'
       AND NEW.transfer_id <> OLD.transfer_id THEN
        RAISE EXCEPTION 'A transfer item cannot be moved to another transfer';
    END IF;

    IF TG_TABLE_NAME = 'transfers' THEN
        IF TG_OP = 'DELETE' THEN
            target_transfer_id := OLD.id;
        ELSE
            target_transfer_id := NEW.id;
        END IF;
    ELSE
        IF TG_OP = 'DELETE' THEN
            target_transfer_id := OLD.transfer_id;
        ELSE
            target_transfer_id := NEW.transfer_id;
        END IF;
    END IF;

    SELECT file_count, total_bytes
    INTO expected_file_count, expected_total_bytes
    FROM droplink.transfers
    WHERE id = target_transfer_id;

    IF NOT FOUND THEN
        RETURN NULL;
    END IF;

    SELECT count(*), COALESCE(sum(size_bytes), 0)
    INTO actual_file_count, actual_total_bytes
    FROM droplink.transfer_items
    WHERE transfer_id = target_transfer_id;

    IF actual_file_count <> expected_file_count
       OR actual_total_bytes <> expected_total_bytes THEN
        RAISE EXCEPTION 'Transfer item totals do not match transfer metadata';
    END IF;
    RETURN NULL;
END
$$;

CREATE CONSTRAINT TRIGGER transfers_item_totals_check
AFTER INSERT OR UPDATE ON droplink.transfers
DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW EXECUTE FUNCTION droplink.check_transfer_item_totals();

CREATE CONSTRAINT TRIGGER transfer_items_totals_check
AFTER INSERT OR UPDATE OR DELETE ON droplink.transfer_items
DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW EXECUTE FUNCTION droplink.check_transfer_item_totals();

CREATE TABLE droplink.public_code_claims (
    code text PRIMARY KEY
        CHECK (length(code) = 6 AND code ~ '^[A-Z0-9]{6}$'),
    claim_state text NOT NULL
        CHECK (claim_state IN ('active', 'cleanup', 'cooldown')),
    transfer_id uuid REFERENCES droplink.transfers(id) ON DELETE SET NULL,
    cooldown_until timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK (
        (claim_state = 'active' AND transfer_id IS NOT NULL AND cooldown_until IS NULL)
        OR
        (claim_state = 'cleanup' AND transfer_id IS NULL AND cooldown_until IS NULL)
        OR
        (claim_state = 'cooldown' AND transfer_id IS NULL AND cooldown_until IS NOT NULL)
    )
);

CREATE UNIQUE INDEX public_code_claims_transfer_id_idx
    ON droplink.public_code_claims (transfer_id)
    WHERE transfer_id IS NOT NULL;

CREATE INDEX public_code_claims_cooldown_idx
    ON droplink.public_code_claims (cooldown_until)
    WHERE claim_state = 'cooldown';

CREATE TABLE droplink.cleanup_jobs (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    code text UNIQUE REFERENCES droplink.public_code_claims(code) ON DELETE RESTRICT,
    created_at timestamptz NOT NULL DEFAULT now(),
    next_attempt_at timestamptz NOT NULL DEFAULT now(),
    attempt_count integer NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    lease_until timestamptz,
    last_error_code text CHECK (last_error_code IS NULL OR length(last_error_code) <= 64)
);

CREATE INDEX cleanup_jobs_due_idx
    ON droplink.cleanup_jobs (next_attempt_at, created_at);

CREATE INDEX cleanup_jobs_lease_idx
    ON droplink.cleanup_jobs (lease_until)
    WHERE lease_until IS NOT NULL;

CREATE TABLE droplink.cleanup_objects (
    job_id uuid NOT NULL REFERENCES droplink.cleanup_jobs(id) ON DELETE CASCADE,
    bucket_id text NOT NULL CHECK (length(bucket_id) BETWEEN 1 AND 255),
    object_key text NOT NULL CHECK (length(object_key) BETWEEN 1 AND 1024),
    PRIMARY KEY (job_id, bucket_id, object_key)
);

CREATE TABLE droplink.managed_storage_buckets (
    bucket_id text PRIMARY KEY
);

WITH inserted_bucket AS (
    INSERT INTO storage.buckets (id, name, public, file_size_limit)
    VALUES ('droplink-files', 'droplink-files', false, 52428800)
    ON CONFLICT (id) DO NOTHING
    RETURNING id
)
INSERT INTO droplink.managed_storage_buckets (bucket_id)
SELECT id FROM inserted_bucket;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM storage.buckets
        WHERE id = 'droplink-files'
          AND public = false
          AND file_size_limit = 52428800
    ) THEN
        RAISE EXCEPTION
            'Existing droplink-files bucket must be private with a 50 MiB object limit';
    END IF;
END
$$;
