from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID

MAX_AMOUNT_KOPECKS = 2**53 - 1
MAX_COMMENT_LENGTH = 500


class ReasonCode(StrEnum):
    DAMAGED_ITEM = "DAMAGED_ITEM"
    MISSING_ITEM = "MISSING_ITEM"
    OTHER = "OTHER"


class RefundStatus(StrEnum):
    PENDING = "PENDING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"


@dataclass(frozen=True)
class RefundTerms:
    order_id: UUID
    amount_kopecks: int
    reason_code: ReasonCode
    comment: str | None = None

    def __post_init__(self) -> None:
        if (
            type(self.amount_kopecks) is not int
            or not 1 <= self.amount_kopecks <= MAX_AMOUNT_KOPECKS
        ):
            raise ValueError("Refund amount must be a positive integer in kopecks.")
        validate_comment(self.comment)


def validate_comment(comment: str | None) -> str | None:
    if comment is not None:
        if len(comment) > MAX_COMMENT_LENGTH:
            raise ValueError("Refund comment exceeds the maximum length.")
        if "\x00" in comment:
            raise ValueError("Refund comment must contain text.")
        try:
            comment.encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError("Refund comment must be valid Unicode.") from None
    return comment


def available_kopecks(payment_amount: int, occupied_kopecks: int) -> int:
    if not 0 <= occupied_kopecks <= payment_amount:
        raise ValueError("Committed refunds and active reservations exceed the payment balance.")
    return payment_amount - occupied_kopecks
