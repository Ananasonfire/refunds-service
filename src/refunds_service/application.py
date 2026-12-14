from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID, uuid4

from refunds_service.domain import ReasonCode, RefundStatus, RefundTerms, available_kopecks


class OrderNotFound(Exception):
    pass


class RefundNotFound(Exception):
    pass


class IdempotencyConflict(Exception):
    pass


class StoreUnavailable(Exception):
    pass


@dataclass(frozen=True)
class Payment:
    id: UUID
    amount_kopecks: int


@dataclass(frozen=True)
class RefundView:
    refund_id: UUID
    order_id: UUID
    amount_kopecks: int
    currency: str
    reason_code: ReasonCode
    comment: str | None
    status: RefundStatus
    failure_code: str | None
    created_at: datetime
    status_changed_at: datetime


@dataclass(frozen=True)
class AcceptedRefund:
    refund_id: UUID


@dataclass(frozen=True)
class InsufficientAmount:
    available_kopecks: int


@dataclass(frozen=True)
class StoredCommand:
    terms: RefundTerms
    decision: AcceptedRefund | InsufficientAmount


class AdmissionTransaction(Protocol):
    def claim_command(self, key: UUID, terms: RefundTerms, operator_id: str) -> bool: ...

    def read_command(self, key: UUID) -> StoredCommand: ...

    def lock_payment(self, order_id: UUID) -> Payment | None: ...

    def occupied_kopecks(self, payment_id: UUID) -> int: ...

    def accept_command(
        self, key: UUID, payment_id: UUID, terms: RefundTerms, refund_id: UUID
    ) -> None: ...

    def decline_command(self, key: UUID, available: int) -> None: ...

    def read_refund(self, refund_id: UUID) -> RefundView | None: ...


class RefundStore(Protocol):
    def admission(self) -> AbstractContextManager[AdmissionTransaction]: ...

    def read_refund(self, refund_id: UUID) -> RefundView | None: ...


class RefundService:
    def __init__(self, store: RefundStore, new_refund_id: Callable[[], UUID] = uuid4) -> None:
        self.store = store
        self.new_refund_id = new_refund_id

    def create(
        self, *, key: UUID, terms: RefundTerms, operator_id: str
    ) -> AcceptedRefund | InsufficientAmount | RefundView:
        with self.store.admission() as transaction:
            if not transaction.claim_command(key, terms, operator_id):
                command = transaction.read_command(key)
                if command.terms != terms:
                    raise IdempotencyConflict
                if isinstance(command.decision, InsufficientAmount):
                    return command.decision
                refund = transaction.read_refund(command.decision.refund_id)
                if refund is None:
                    raise RuntimeError("The accepted command lost its refund.")
                return refund

            payment = transaction.lock_payment(terms.order_id)
            if payment is None:
                # Leaving the transaction with an exception also releases the new key.
                raise OrderNotFound

            available = available_kopecks(
                payment.amount_kopecks, transaction.occupied_kopecks(payment.id)
            )
            if terms.amount_kopecks > available:
                transaction.decline_command(key, available)
                return InsufficientAmount(available)

            refund_id = self.new_refund_id()
            transaction.accept_command(key, payment.id, terms, refund_id)
            return AcceptedRefund(refund_id)

    def read(self, refund_id: UUID) -> RefundView:
        refund = self.store.read_refund(refund_id)
        if refund is None:
            raise RefundNotFound
        return refund
