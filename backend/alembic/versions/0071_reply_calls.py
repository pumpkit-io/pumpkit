"""Count reply calls as Generations without storing their context or text."""

from typing import Sequence, Union

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0071"
down_revision: Union[str, None] = "0070"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "reply_calls",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("user_id", sa.String(), nullable=False),
        sa.Column("called_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("succeeded", sa.Boolean(), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column(
            "model_calls", sa.JSON().with_variant(postgresql.JSONB(), "postgresql"), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_reply_calls_user_id_users"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_reply_calls")),
    )
    op.create_index(op.f("ix_reply_calls_reply_calls_user_id"), "reply_calls", ["user_id"])
    with op.batch_alter_table("top_up_charges") as batch:
        batch.add_column(sa.Column("reply_call_id", sa.String(), nullable=True))
        batch.create_foreign_key(
            batch.f("fk_top_up_charges_reply_call_id_reply_calls"),
            "reply_calls",
            ["reply_call_id"],
            ["id"],
            ondelete="CASCADE",
        )
        batch.create_index(
            batch.f("ix_top_up_charges_top_up_charges_reply_call_id"), ["reply_call_id"]
        )


def downgrade() -> None:
    with op.batch_alter_table("top_up_charges") as batch:
        batch.drop_index(batch.f("ix_top_up_charges_top_up_charges_reply_call_id"))
        batch.drop_constraint(
            batch.f("fk_top_up_charges_reply_call_id_reply_calls"), type_="foreignkey"
        )
        batch.drop_column("reply_call_id")
    op.drop_index(op.f("ix_reply_calls_reply_calls_user_id"), table_name="reply_calls")
    op.drop_table("reply_calls")
