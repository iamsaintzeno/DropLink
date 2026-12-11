from __future__ import annotations

from uuid import UUID

import psycopg

from app.repositories import TransferNotFound, _field
from app.storage.client import SignedUrl, SupabaseStorage


class TransferNotUploadable(RuntimeError):
    pass


def issue_signed_upload_urls(
    connection: psycopg.Connection,
    storage: SupabaseStorage,
    transfer_id: UUID,
) -> tuple[tuple[str, SignedUrl], ...]:
    """Issue URLs under the transfer lock, so terminal transitions serialize.

    Supabase URL creation uses the Storage client's bounded HTTP timeout. If a
    later file's signing request fails, this function raises and returns no
    partial result. URLs from earlier requests, and possibly from the request
    that timed out, cannot be revoked; callers must treat them as potentially
    valid and use the normal cleanup lifecycle if the transfer is failed or
    cancelled.
    """
    with connection.transaction():
        transfer = connection.execute(
            """
            SELECT status
            FROM droplink.transfers
            WHERE id = %s
            FOR UPDATE
            """,
            (transfer_id,),
        ).fetchone()
        if transfer is None:
            raise TransferNotFound()
        if _field(transfer, "status", 0) != "uploading":
            raise TransferNotUploadable(
                "Signed upload URLs can only be issued for uploading transfers"
            )

        rows = connection.execute(
            """
            SELECT storage_key
            FROM droplink.transfer_items
            WHERE transfer_id = %s
            ORDER BY id
            """,
            (transfer_id,),
        ).fetchall()
        if not rows:
            raise TransferNotFound()
        return tuple(
            (
                _field(row, "storage_key", 0),
                storage.create_signed_upload_url(_field(row, "storage_key", 0)),
            )
            for row in rows
        )
