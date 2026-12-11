"""Read-only check for one generated DropLink Storage object key.

Run from the backend directory with the Supabase environment variables set:
    python diagnose_storage_object.py transfers/<transfer-uuid-hex>/<item-uuid-hex>
"""

from __future__ import annotations

import os
import re
import sys

from app.storage.client import StorageError, SupabaseStorage

_OBJECT_KEY = re.compile(r"transfers/[0-9a-f]{32}/[0-9a-f]{32}")
_BUCKET = "droplink-files"


def main() -> int:
    if len(sys.argv) != 2 or not _OBJECT_KEY.fullmatch(sys.argv[1]):
        print("USAGE: diagnose_storage_object.py <generated-object-key>")
        return 2

    project_url = os.getenv("SUPABASE_URL", "").strip()
    service_role_key = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "")
    bucket = os.getenv("SUPABASE_STORAGE_BUCKET", "").strip()
    if not project_url or not service_role_key or bucket != _BUCKET:
        print("SUPABASE_CONFIGURATION_UNAVAILABLE")
        return 2

    storage: SupabaseStorage | None = None
    try:
        storage = SupabaseStorage(project_url, service_role_key, bucket)
        exists = storage.object_exists(bucket, sys.argv[1])
    except StorageError as exc:
        # StorageError's diagnostic is allowlisted, sanitized, and bounded by
        # the Storage client. Never print request data or exception tracebacks.
        print(str(exc))
        return 1
    except Exception:
        # Avoid exposing transport exceptions, which can include request URLs.
        print("STORAGE_DIAGNOSTIC_FAILED")
        return 1
    finally:
        if storage is not None:
            storage.close()

    print(f"object_exists={str(exists).lower()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
