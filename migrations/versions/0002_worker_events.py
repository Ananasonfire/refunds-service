import sqlalchemy as sa
from alembic import op

revision = "0002_worker_events"
down_revision = "0001_refund_admission"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "refund_worker_events",
        sa.Column("event", sa.String(32), primary_key=True),
        sa.Column("total", sa.BigInteger(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("refund_worker_events")
