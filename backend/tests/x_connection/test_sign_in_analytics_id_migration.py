"""Migration 0070 adds the analytics ID to X sign-in attempts, and its downgrade drops it."""

from datetime import datetime, timedelta, timezone

import sqlalchemy as sa

from alembic import command
from tests.migrations import insert, migrate


async def _columns(db_engine) -> set[str]:
    async with db_engine.connect() as connection:
        return await connection.run_sync(
            lambda sync: {
                column["name"] for column in sa.inspect(sync).get_columns("pending_x_sign_ins")
            }
        )


async def test_upgrade_adds_the_analytics_id_and_downgrade_keeps_the_attempt(db_engine):
    await migrate(db_engine, lambda config: command.stamp(config, "head"))
    await migrate(db_engine, lambda config: command.downgrade(config, "0069"))
    assert "analytics_id" not in await _columns(db_engine)
    now = datetime(2026, 11, 28, 12, tzinfo=timezone.utc)

    await migrate(db_engine, lambda config: command.upgrade(config, "0070"))

    def attempt(connection: sa.Connection) -> None:
        insert(
            connection,
            "pending_x_sign_ins",
            state_hash="state-hash",
            browser_secret_hash="browser-secret-hash",
            code_verifier_encrypted="encrypted-verifier",
            analytics_id="019ac1f2-3b4c-7d5e-8f60-123456789abc",
            created_at=now,
            expires_at=now + timedelta(minutes=10),
        )

    async with db_engine.begin() as connection:
        await connection.run_sync(attempt)

    await migrate(db_engine, lambda config: command.downgrade(config, "0069"))

    assert "analytics_id" not in await _columns(db_engine)
    async with db_engine.connect() as connection:
        kept = await connection.execute(sa.text("SELECT state_hash FROM pending_x_sign_ins"))
        assert kept.scalars().all() == ["state-hash"]
    await migrate(db_engine, lambda config: command.upgrade(config, "head"))
