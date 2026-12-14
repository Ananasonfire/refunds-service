from collections.abc import Iterator
from contextlib import contextmanager
from uuid import UUID

from sqlalchemy import Connection, Engine, RowMapping, text
from sqlalchemy.exc import DBAPIError, OperationalError, TimeoutError

from refunds_common.database import make_engine as make_engine
from refunds_service.application import (
    AcceptedRefund,
    InsufficientAmount,
    Payment,
    RefundView,
    StoredCommand,
    StoreUnavailable,
)
from refunds_service.domain import ReasonCode, RefundStatus, RefundTerms


@contextmanager
def translate_store_errors() -> Iterator[None]:
    try:
        yield
    except (OperationalError, TimeoutError) as exc:
        raise StoreUnavailable from exc
    except DBAPIError as exc:
        if exc.connection_invalidated:
            raise StoreUnavailable from exc
        raise


class PostgresRefundStore:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    @contextmanager
    def admission(self) -> Iterator["PostgresAdmission"]:
        with translate_store_errors(), self.engine.begin() as connection:
            yield PostgresAdmission(connection)

    def read_refund(self, refund_id: UUID) -> RefundView | None:
        with translate_store_errors(), self.engine.connect() as connection:
            return read_refund(connection, refund_id)


class PostgresAdmission:
    def __init__(self, connection: Connection) -> None:
        self.connection = connection

    def claim_command(self, key: UUID, terms: RefundTerms, operator_id: str) -> bool:
        claimed = self.connection.execute(
            text("""
                INSERT INTO refund_commands (
                    idempotency_key, order_id, amount_kopecks, reason_code, comment,
                    operator_id, decision
                ) VALUES (
                    :key, :order_id, :amount, :reason_code, :comment, :operator_id, 'DECIDING'
                )
                ON CONFLICT (idempotency_key) DO NOTHING
                RETURNING idempotency_key
            """),
            {
                "key": key,
                "order_id": terms.order_id,
                "amount": terms.amount_kopecks,
                "reason_code": terms.reason_code.value,
                "comment": terms.comment,
                "operator_id": operator_id,
            },
        ).scalar_one_or_none()
        return claimed is not None

    def read_command(self, key: UUID) -> StoredCommand:
        # A separate statement sees the committed row after a conflicting insert.
        row = (
            self.connection.execute(
                text("""
                SELECT order_id, amount_kopecks, reason_code, comment, decision, refund_id,
                       available_kopecks_at_decision
                FROM refund_commands
                WHERE idempotency_key = :key
            """),
                {"key": key},
            )
            .mappings()
            .one()
        )
        return StoredCommand(
            terms=RefundTerms(
                row["order_id"],
                row["amount_kopecks"],
                ReasonCode(row["reason_code"]),
                row["comment"],
            ),
            decision=command_decision(row),
        )

    def lock_payment(self, order_id: UUID) -> Payment | None:
        row = (
            self.connection.execute(
                text("""
                SELECT id, amount_kopecks
                FROM payments
                WHERE order_id = :order_id
                FOR UPDATE
            """),
                {"order_id": order_id},
            )
            .mappings()
            .one_or_none()
        )
        return Payment(row["id"], row["amount_kopecks"]) if row else None

    def occupied_kopecks(self, payment_id: UUID) -> int:
        # Start a fresh snapshot after acquiring the parent row lock.
        return int(
            self.connection.execute(
                text("""
                SELECT COALESCE(SUM(amount_kopecks), 0)
                FROM refunds
                WHERE payment_id = :payment_id AND status IN ('PENDING', 'SUCCEEDED')
            """),
                {"payment_id": payment_id},
            ).scalar_one()
        )

    def accept_command(
        self, key: UUID, payment_id: UUID, terms: RefundTerms, refund_id: UUID
    ) -> None:
        self.connection.execute(
            text("""
                INSERT INTO refunds (
                    id, payment_id, amount_kopecks, status, next_attempt_at, provider_phase
                ) VALUES (
                    :refund_id, :payment_id, :amount, 'PENDING',
                    statement_timestamp(), 'AWAITING_DISPATCH'
                )
            """),
            {"refund_id": refund_id, "payment_id": payment_id, "amount": terms.amount_kopecks},
        )
        self._record_decision(key, "ACCEPTED", "COMMAND_ACCEPTED", refund_id=refund_id)

    def decline_command(self, key: UUID, available: int) -> None:
        self._record_decision(key, "INSUFFICIENT_AMOUNT", "COMMAND_REJECTED", available=available)

    def _record_decision(
        self,
        key: UUID,
        decision: str,
        event: str,
        *,
        refund_id: UUID | None = None,
        available: int | None = None,
    ) -> None:
        self.connection.execute(
            text("""
                WITH decided AS (
                    UPDATE refund_commands
                    SET decision = :decision, refund_id = :refund_id,
                        available_kopecks_at_decision = :available
                    WHERE idempotency_key = :key
                    RETURNING idempotency_key, refund_id, operator_id, order_id, amount_kopecks,
                              reason_code, available_kopecks_at_decision
                )
                INSERT INTO refund_audit (
                    idempotency_key, refund_id, event_type, actor_type, actor_id, details
                )
                SELECT idempotency_key, refund_id, :event, 'OPERATOR', operator_id,
                       jsonb_build_object(
                           'order_id', order_id, 'amount_kopecks', amount_kopecks,
                           'reason_code', reason_code,
                           'available_kopecks_at_decision', available_kopecks_at_decision
                       )
                FROM decided
            """),
            {
                "key": key,
                "decision": decision,
                "event": event,
                "refund_id": refund_id,
                "available": available,
            },
        )

    def read_refund(self, refund_id: UUID) -> RefundView | None:
        return read_refund(self.connection, refund_id)


def command_decision(row: RowMapping) -> AcceptedRefund | InsufficientAmount:
    if row["decision"] == "ACCEPTED":
        return AcceptedRefund(row["refund_id"])
    if row["decision"] == "INSUFFICIENT_AMOUNT":
        return InsufficientAmount(row["available_kopecks_at_decision"])
    raise RuntimeError("A command without a final admission decision was committed.")


def read_refund(connection: Connection, refund_id: UUID) -> RefundView | None:
    row = (
        connection.execute(
            text("""
            SELECT r.id AS refund_id, p.order_id, r.amount_kopecks, p.currency,
                   c.reason_code, c.comment, r.status, r.failure_code,
                   r.created_at, r.status_changed_at
            FROM refunds r
            JOIN payments p ON p.id = r.payment_id
            JOIN refund_commands c ON c.refund_id = r.id
            WHERE r.id = :refund_id
        """),
            {"refund_id": refund_id},
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        return None
    return RefundView(
        refund_id=row["refund_id"],
        order_id=row["order_id"],
        amount_kopecks=row["amount_kopecks"],
        currency=row["currency"],
        reason_code=ReasonCode(row["reason_code"]),
        comment=row["comment"],
        status=RefundStatus(row["status"]),
        failure_code=row["failure_code"],
        created_at=row["created_at"],
        status_changed_at=row["status_changed_at"],
    )
