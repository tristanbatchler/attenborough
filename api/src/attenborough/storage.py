"""The database's size limit (DB_MAX_SIZE_MB). Visitors decide how much is recorded, and the database
shares its disk with the host's other services: past the limit nothing more is recorded, rather than
filling the disk. The decoy keeps answering, and the exhibit keeps showing what is there.
"""

import logging
import time
from http import HTTPStatus

from fastapi import HTTPException
from psycopg import AsyncConnection

from attenborough import settings
from attenborough.db import queries
from attenborough.dependencies import DBConn

logger = logging.getLogger(__name__)

# How long a measurement is trusted: measuring reads every file's size.
_CHECK_SECONDS = 10
_BYTES_PER_MB = 1024 * 1024


class StorageGuard:
    """Whether the database is under `max_bytes`, measured at most every _CHECK_SECONDS."""

    def __init__(self, max_bytes: int) -> None:
        self.max_bytes: int = max_bytes
        self.checked_at: float | None = None
        self.under_limit: bool = True

    async def has_space(self, conn: AsyncConnection) -> bool:
        now = time.monotonic()
        if self.checked_at is None or now - self.checked_at >= _CHECK_SECONDS:
            self.checked_at = now
            size = await queries.get_database_size(conn) or 0
            self.under_limit = size < self.max_bytes
            if not self.under_limit:
                logger.error(
                    "The database is %d MB, over DB_MAX_SIZE_MB: recording nothing",
                    size // _BYTES_PER_MB,
                )
        return self.under_limit


storage_guard = StorageGuard(settings.DB_MAX_SIZE_MB * _BYTES_PER_MB)


async def require_space(db_conn: DBConn) -> None:
    """A dependency of the endpoints that record something: a 503 once the database is full. The
    decoy then answers as it does whenever the API can't: a login fails, a leaked file is a 404."""
    if not await storage_guard.has_space(db_conn):
        raise HTTPException(HTTPStatus.SERVICE_UNAVAILABLE)
