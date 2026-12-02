import sqlalchemy as sa

from alembic import command
from tests.migrations import migrate


async def test_reply_accounting_migration_adds_and_reverses_the_call_and_charge_schema(db_engine):
    await migrate(db_engine, lambda config: command.stamp(config, "head"))
    await migrate(db_engine, lambda config: command.downgrade(config, "0070"))
    async with db_engine.connect() as connection:
        tables, columns = await connection.run_sync(
            lambda sync: (
                sa.inspect(sync).get_table_names(),
                [column["name"] for column in sa.inspect(sync).get_columns("top_up_charges")],
            )
        )
    assert "reply_calls" not in tables
    assert "reply_call_id" not in columns

    await migrate(db_engine, lambda config: command.upgrade(config, "head"))
    async with db_engine.connect() as connection:
        columns, foreign_keys = await connection.run_sync(
            lambda sync: (
                {column["name"] for column in sa.inspect(sync).get_columns("reply_calls")},
                sa.inspect(sync).get_foreign_keys("top_up_charges"),
            )
        )
    assert columns == {"id", "user_id", "called_at", "succeeded", "error", "model_calls"}
    assert any(
        key["constrained_columns"] == ["reply_call_id"]
        and key["referred_table"] == "reply_calls"
        and key["options"]["ondelete"] == "CASCADE"
        for key in foreign_keys
    )
