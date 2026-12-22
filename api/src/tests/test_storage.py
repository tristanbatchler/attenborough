import pytest
from fastapi import HTTPException
from psycopg import AsyncConnection

from attenborough import storage
from attenborough.db.enums import RouterGroup
from attenborough.storage import StorageGuard, require_space
from attenborough.telemetry import record_hit

# Smaller than any database, and larger than any test one.
TINY = 1
HUGE = 2**60
# From TEST-NET-1 (RFC 5737), never a real visitor.
TEST_IP = "192.0.2.77"


@pytest.mark.anyio
async def test_the_guard_compares_the_database_with_its_limit(db_conn: AsyncConnection):
    assert await StorageGuard(HUGE).has_space(db_conn)
    assert not await StorageGuard(TINY).has_space(db_conn)


@pytest.mark.anyio
async def test_a_full_database_records_nothing(
    db_conn: AsyncConnection, monkeypatch: pytest.MonkeyPatch
):
    """If the hit were recorded, it would stay in the database: record_hit commits."""
    monkeypatch.setattr(storage.storage_guard, "max_bytes", TINY)
    monkeypatch.setattr(storage.storage_guard, "checked_at", None)
    with pytest.raises(HTTPException):
        await require_space(db_conn)

    await record_hit(
        ip_address=TEST_IP,
        method="GET",
        path="/",
        query=None,
        router_group=RouterGroup.HONEYPOT,
        headers={},
        body=None,
        status_code=200,
        banned=False,
        rule_id=None,
    )
    async with db_conn.cursor() as cursor:
        _ = await cursor.execute(
            "SELECT 1 FROM telemetry_hits WHERE ip_address = %s", (TEST_IP,)
        )
        assert await cursor.fetchone() is None
    monkeypatch.setattr(storage.storage_guard, "under_limit", True)
