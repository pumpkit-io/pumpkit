import sqlalchemy as sa

from alembic import command
from tests.migrations import migrate


async def test_reply_reservations_migrate_without_changing_the_call_records(db_engine):
    await migrate(db_engine, lambda config: command.stamp(config, "head"))
    await migrate(db_engine, lambda config: command.downgrade(config, "0071"))
    async with db_engine.connect() as connection:
        columns = await connection.run_sync(
            lambda sync: sa.inspect(sync).get_columns("reply_calls")
        )
    assert next(column for column in columns if column["name"] == "succeeded")["nullable"] is False
    await migrate(db_engine, lambda config: command.upgrade(config, "head"))
    async with db_engine.connect() as connection:
        columns = await connection.run_sync(
            lambda sync: sa.inspect(sync).get_columns("reply_calls")
        )
    assert next(column for column in columns if column["name"] == "succeeded")["nullable"] is True
