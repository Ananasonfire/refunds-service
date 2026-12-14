from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID

from sqlalchemy import Connection, Engine, text


class OperationStatus(StrEnum):
    PROCESSING = "PROCESSING"
    SUCCEEDED = "SUCCEEDED"
    DECLINED = "DECLINED"


class PaymentNotFound(Exception):
    pass


class RefundDataConflict(Exception):
    pass


@dataclass(frozen=True)
class PaymentTerms:
    provider_payment_id: UUID
    amount_kopecks: int
    currency: str


@dataclass(frozen=True)
class Operation:
    refund_id: UUID
    terms: PaymentTerms
    status: OperationStatus


class ProviderStore:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    def submit(self, refund_id: UUID, terms: PaymentTerms) -> tuple[Operation, bool]:
        with self.engine.begin() as connection:
            claimed = connection.execute(
                text("""
                    INSERT INTO provider_refunds (
                        refund_id, provider_payment_id, amount_kopecks, currency, status
                    ) VALUES (:refund_id, :payment_id, :amount, :currency, 'PROCESSING')
                    ON CONFLICT (refund_id) DO NOTHING
                    RETURNING refund_id
                """),
                {
                    "refund_id": refund_id,
                    "payment_id": terms.provider_payment_id,
                    "amount": terms.amount_kopecks,
                    "currency": terms.currency,
                },
            ).scalar_one_or_none()
            if claimed is None:
                # Read after the competing insert has committed, using a fresh snapshot.
                existing = read_operation(connection, refund_id)
                if existing is None:
                    raise RuntimeError("The provider lost an existing refund.")
                if existing.terms != terms:
                    raise RefundDataConflict
                return existing, False

            payment = connection.execute(
                text("""
                    SELECT amount_kopecks, decline_refunds
                    FROM provider_payments
                    WHERE id = :payment_id AND currency = :currency
                    FOR UPDATE
                """),
                {"payment_id": terms.provider_payment_id, "currency": terms.currency},
            ).one_or_none()
            if payment is None:
                # Roll back the provisional identity if its payment is unknown.
                raise PaymentNotFound

            used = connection.execute(
                text("""
                    SELECT COALESCE(SUM(amount_kopecks), 0)
                    FROM provider_refunds
                    WHERE provider_payment_id = :payment_id
                      AND refund_id <> :refund_id
                      AND status IN ('PROCESSING', 'SUCCEEDED')
                """),
                {"payment_id": terms.provider_payment_id, "refund_id": refund_id},
            ).scalar_one()
            decline = (
                payment.decline_refunds or terms.amount_kopecks > payment.amount_kopecks - used
            )
            status = OperationStatus.DECLINED if decline else OperationStatus.SUCCEEDED
            connection.execute(
                text("""
                    UPDATE provider_refunds
                    SET status = :status, finished_at = statement_timestamp()
                    WHERE refund_id = :refund_id
                """),
                {"status": status.value, "refund_id": refund_id},
            )
            if status == OperationStatus.SUCCEEDED:
                connection.execute(
                    text("""
                        INSERT INTO provider_disbursements (refund_id, amount_kopecks, currency)
                        SELECT refund_id, amount_kopecks, currency
                        FROM provider_refunds WHERE refund_id = :refund_id
                    """),
                    {"refund_id": refund_id},
                )
            return Operation(refund_id, terms, status), True

    def read(self, refund_id: UUID) -> Operation | None:
        with self.engine.connect() as connection:
            return read_operation(connection, refund_id)


def read_operation(connection: Connection, refund_id: UUID) -> Operation | None:
    row = connection.execute(
        text("""
            SELECT provider_payment_id, amount_kopecks, currency, status
            FROM provider_refunds WHERE refund_id = :refund_id
        """),
        {"refund_id": refund_id},
    ).one_or_none()
    if row is None:
        return None
    return Operation(
        refund_id,
        PaymentTerms(row.provider_payment_id, row.amount_kopecks, row.currency),
        OperationStatus(row.status),
    )
