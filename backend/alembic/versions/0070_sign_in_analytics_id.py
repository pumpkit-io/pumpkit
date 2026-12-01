"""Keep the browser's analytics ID on an X sign-in attempt."""

import sqlalchemy as sa

from alembic import op

revision = "0070"
down_revision = "0069"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("pending_x_sign_ins") as batch:
        batch.add_column(sa.Column("analytics_id", sa.String(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("pending_x_sign_ins") as batch:
        batch.drop_column("analytics_id")
