CREATE OR REPLACE FUNCTION droplink.check_transfer_item_totals()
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
    IF TG_TABLE_NAME = 'transfer_items' THEN
        IF TG_OP = 'UPDATE' THEN
            IF NEW.transfer_id <> OLD.transfer_id THEN
                RAISE EXCEPTION 'A transfer item cannot be moved to another transfer';
            END IF;
        END IF;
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
