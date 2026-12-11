from __future__ import annotations

from uuid import UUID


def generate_storage_key(transfer_id: UUID, item_id: UUID) -> str:
    return f"transfers/{transfer_id.hex}/{item_id.hex}"
