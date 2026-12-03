"""Reserve shared writing room while synchronous reply calls run."""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

revision: str = "0072"
down_revision: Union[str, None] = "0071"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("reply_calls") as batch:
        batch.alter_column("succeeded", existing_type=sa.Boolean(), nullable=True)


def downgrade() -> None:
    calls = sa.table(
        "reply_calls", sa.column("succeeded", sa.Boolean()), sa.column("error", sa.Text())
    )
    op.execute(
        calls.update()
        .where(calls.c.succeeded.is_(None))
        .values(succeeded=False, error="Writing interrupted.")
    )
    with op.batch_alter_table("reply_calls") as batch:
        batch.alter_column("succeeded", existing_type=sa.Boolean(), nullable=False)
