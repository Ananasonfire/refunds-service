from uuid import uuid4

import pytest

from refunds_service.domain import MAX_AMOUNT_KOPECKS, ReasonCode, RefundTerms, available_kopecks


@pytest.mark.parametrize(
    "paid,occupied,expected", [(100_000, 70_000, 30_000), (1, 1, 0), (1, 0, 1)]
)
def test_available_balance(paid, occupied, expected):
    assert available_kopecks(paid, occupied) == expected


def test_overbooked_payment_is_rejected():
    with pytest.raises(ValueError):
        available_kopecks(100_000, 100_001)


@pytest.mark.parametrize("amount", [1, MAX_AMOUNT_KOPECKS])
def test_valid_integer_amount(amount):
    assert RefundTerms(uuid4(), amount, ReasonCode.OTHER).amount_kopecks == amount


@pytest.mark.parametrize("amount", [True, 1.0, "1", 0, -1, MAX_AMOUNT_KOPECKS + 1])
def test_invalid_amount(amount):
    with pytest.raises(ValueError):
        RefundTerms(uuid4(), amount, ReasonCode.OTHER)
