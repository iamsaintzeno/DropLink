from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.cleanup.service import CleanupService, CleanupWorker
from app.config import Settings
from app.database import Database
from app.storage.client import SupabaseStorage

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = Settings.from_env()
    if settings is None:
        logger.warning(
            "Cleanup worker is disabled; backend provider configuration is absent"
        )
        yield
        return

    database = Database(settings.database_url)
    storage = SupabaseStorage(
        settings.supabase_url,
        settings.service_role_key,
        settings.storage_bucket,
    )
    service = CleanupService(database, storage, settings)
    app.state.cleanup_service = service
    stop_event = asyncio.Event()
    worker = CleanupWorker(service, settings)
    task = asyncio.create_task(worker.run(stop_event))
    try:
        yield
    finally:
        stop_event.set()
        await task
        storage.close()


app = FastAPI(title="DropLink API", lifespan=lifespan)


@app.get("/healthz", tags=["health"])
def healthz() -> dict[str, str]:
    return {"status": "ok"}
