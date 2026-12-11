DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM droplink.transfers)
       OR EXISTS (SELECT 1 FROM droplink.cleanup_jobs)
       OR EXISTS (SELECT 1 FROM droplink.public_code_claims) THEN
        RAISE EXCEPTION
            'Cannot roll back Phase 3 while DropLink transfer or cleanup data exists';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM droplink.managed_storage_buckets managed
        JOIN storage.objects objects ON objects.bucket_id = managed.bucket_id
    ) THEN
        RAISE EXCEPTION
            'Cannot roll back Phase 3 while the migration-managed Storage bucket contains objects';
    END IF;

    DELETE FROM storage.buckets bucket
    USING droplink.managed_storage_buckets managed
    WHERE bucket.id = managed.bucket_id;
END
$$;

-- Drop only objects created by this migration. The schema may have existed
-- before Phase 3 and can contain unrelated objects, so never drop it CASCADE.
DROP TABLE droplink.managed_storage_buckets;
DROP TABLE droplink.cleanup_objects;
DROP TABLE droplink.cleanup_jobs;
DROP TABLE droplink.public_code_claims;
DROP TABLE droplink.transfer_items;
DROP TABLE droplink.transfers;
DROP FUNCTION droplink.check_transfer_item_totals();
