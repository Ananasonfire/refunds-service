import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0001_refund_admission"
down_revision = None
branch_labels = None
depends_on = None

MAX_KOPECKS = 2**53 - 1


def upgrade() -> None:
    op.create_table(
        "payments",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("order_id", sa.Uuid(), nullable=False, unique=True),
        sa.Column("provider_payment_id", sa.Uuid(), nullable=False, unique=True),
        sa.Column("amount_kopecks", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.statement_timestamp(),
        ),
        sa.CheckConstraint(f"amount_kopecks BETWEEN 1 AND {MAX_KOPECKS}", name="payments_amount"),
        sa.CheckConstraint("currency = 'RUB'", name="payments_currency"),
    )
    op.create_table(
        "refunds",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("payment_id", sa.Uuid(), sa.ForeignKey("payments.id"), nullable=False),
        sa.Column("amount_kopecks", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("failure_code", sa.String(64)),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.statement_timestamp(),
        ),
        sa.Column(
            "status_changed_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.statement_timestamp(),
        ),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True)),
        sa.Column("lease_token", sa.Uuid()),
        sa.Column("lease_until", sa.DateTime(timezone=True)),
        sa.Column("dispatch_started_at", sa.DateTime(timezone=True)),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("provider_phase", sa.String(32)),
        sa.Column("last_error_code", sa.String(64)),
        sa.CheckConstraint(f"amount_kopecks BETWEEN 1 AND {MAX_KOPECKS}", name="refunds_amount"),
        sa.CheckConstraint("status IN ('PENDING', 'SUCCEEDED', 'FAILED')", name="refunds_status"),
        sa.CheckConstraint(
            "(status = 'FAILED') = (failure_code IS NOT NULL)", name="refunds_failure"
        ),
        sa.CheckConstraint(
            "(lease_token IS NULL) = (lease_until IS NULL)", name="refunds_lease_pair"
        ),
        sa.CheckConstraint(
            "(status = 'PENDING' AND next_attempt_at IS NOT NULL) OR "
            "(status <> 'PENDING' AND next_attempt_at IS NULL AND lease_token IS NULL)",
            name="refunds_schedule",
        ),
        sa.CheckConstraint("attempt_count >= 0", name="refunds_attempt_count"),
    )
    op.create_index("ix_refunds_payment_status", "refunds", ["payment_id", "status"])
    op.create_index(
        "ix_refunds_pending_schedule",
        "refunds",
        ["next_attempt_at", "id"],
        postgresql_where=sa.text("status = 'PENDING'"),
    )
    op.create_table(
        "refund_commands",
        sa.Column("idempotency_key", sa.Uuid(), primary_key=True),
        sa.Column("order_id", sa.Uuid(), nullable=False),
        sa.Column("amount_kopecks", sa.BigInteger(), nullable=False),
        sa.Column("reason_code", sa.String(32), nullable=False),
        sa.Column("comment", sa.String(500)),
        sa.Column("operator_id", sa.String(128), nullable=False),
        sa.Column("decision", sa.String(24), nullable=False),
        sa.Column("refund_id", sa.Uuid(), sa.ForeignKey("refunds.id"), unique=True),
        sa.Column("available_kopecks_at_decision", sa.BigInteger()),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.statement_timestamp(),
        ),
        sa.CheckConstraint(f"amount_kopecks BETWEEN 1 AND {MAX_KOPECKS}", name="commands_amount"),
        sa.CheckConstraint(
            "reason_code IN ('DAMAGED_ITEM', 'MISSING_ITEM', 'OTHER')", name="commands_reason"
        ),
        sa.CheckConstraint(
            "(decision = 'DECIDING' AND refund_id IS NULL AND available_kopecks_at_decision IS NULL) "
            "OR (decision = 'ACCEPTED' AND refund_id IS NOT NULL AND "
            "available_kopecks_at_decision IS NULL) "
            "OR (decision = 'INSUFFICIENT_AMOUNT' AND refund_id IS NULL AND "
            "available_kopecks_at_decision IS NOT NULL AND available_kopecks_at_decision >= 0 "
            "AND available_kopecks_at_decision < amount_kopecks)",
            name="commands_decision",
        ),
    )
    op.create_table(
        "refund_audit",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "idempotency_key",
            sa.Uuid(),
            sa.ForeignKey("refund_commands.idempotency_key"),
            nullable=False,
        ),
        sa.Column("refund_id", sa.Uuid(), sa.ForeignKey("refunds.id")),
        sa.Column("event_type", sa.String(32), nullable=False),
        sa.Column("actor_type", sa.String(16), nullable=False),
        sa.Column("actor_id", sa.String(128), nullable=False),
        sa.Column(
            "recorded_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.statement_timestamp(),
        ),
        sa.Column("details", postgresql.JSONB(), nullable=False),
        sa.CheckConstraint("actor_type IN ('OPERATOR', 'WORKER')", name="audit_actor_type"),
    )
    op.create_index("ix_refund_audit_key", "refund_audit", ["idempotency_key"])
    op.create_index("ix_refund_audit_timeline", "refund_audit", ["refund_id", "recorded_at", "id"])


def downgrade() -> None:
    op.drop_table("refund_audit")
    op.drop_table("refund_commands")
    op.drop_table("refunds")
    op.drop_table("payments")
