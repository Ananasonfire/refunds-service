import sqlalchemy as sa
from alembic import op

revision = "0001_provider_ledger"
down_revision = None
branch_labels = None
depends_on = None

MAX_KOPECKS = 2**53 - 1


def upgrade() -> None:
    op.create_table(
        "provider_payments",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("amount_kopecks", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("decline_refunds", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.CheckConstraint(f"amount_kopecks BETWEEN 1 AND {MAX_KOPECKS}", name="provider_paid"),
        sa.CheckConstraint("currency = 'RUB'", name="provider_payment_currency"),
    )
    op.create_table(
        "provider_refunds",
        sa.Column("refund_id", sa.Uuid(), primary_key=True),
        sa.Column(
            "provider_payment_id",
            sa.Uuid(),
            sa.ForeignKey("provider_payments.id", deferrable=True, initially="DEFERRED"),
            nullable=False,
        ),
        sa.Column("amount_kopecks", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.statement_timestamp(),
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint(f"amount_kopecks BETWEEN 1 AND {MAX_KOPECKS}", name="provider_amount"),
        sa.CheckConstraint("currency = 'RUB'", name="provider_refund_currency"),
        sa.CheckConstraint(
            "status IN ('PROCESSING', 'SUCCEEDED', 'DECLINED')", name="provider_refund_status"
        ),
        sa.CheckConstraint(
            "(status = 'PROCESSING') = (finished_at IS NULL)", name="provider_refund_finished"
        ),
    )
    op.create_index(
        "ix_provider_refunds_payment_status", "provider_refunds", ["provider_payment_id", "status"]
    )
    op.create_table(
        "provider_disbursements",
        sa.Column(
            "refund_id", sa.Uuid(), sa.ForeignKey("provider_refunds.refund_id"), primary_key=True
        ),
        sa.Column("amount_kopecks", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column(
            "recorded_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.statement_timestamp(),
        ),
        sa.CheckConstraint(f"amount_kopecks BETWEEN 1 AND {MAX_KOPECKS}", name="ledger_amount"),
        sa.CheckConstraint("currency = 'RUB'", name="ledger_currency"),
    )


def downgrade() -> None:
    op.drop_table("provider_disbursements")
    op.drop_table("provider_refunds")
    op.drop_table("provider_payments")
