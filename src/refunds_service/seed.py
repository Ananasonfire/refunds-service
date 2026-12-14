from sqlalchemy import Engine, text

from refunds_common.database import make_engine
from refunds_common.demo import DEMO_PAYMENTS, PAYABLE, DemoPayment
from refunds_service.config import database_url_from_env

DEMO_ORDER_ID = PAYABLE.order_id
DEMO_PROVIDER_PAYMENT_ID = PAYABLE.provider_id
DEMO_PAYMENT_ID = PAYABLE.id
DEMO_AMOUNT_KOPECKS = PAYABLE.amount_kopecks


def seed_demo_payment(engine: Engine, fixture: DemoPayment = PAYABLE) -> None:
    with engine.begin() as connection:
        connection.execute(
            text("""
                INSERT INTO payments (id, order_id, provider_payment_id, amount_kopecks, currency)
                VALUES (:id, :order_id, :provider_payment_id, :amount, 'RUB')
                ON CONFLICT (order_id) DO NOTHING
            """),
            {
                "id": fixture.id,
                "order_id": fixture.order_id,
                "provider_payment_id": fixture.provider_id,
                "amount": fixture.amount_kopecks,
            },
        )
        payment = connection.execute(
            text("""
                SELECT id, provider_payment_id, amount_kopecks, currency
                FROM payments WHERE order_id = :order_id
            """),
            {"order_id": fixture.order_id},
        ).one()
        if payment != (fixture.id, fixture.provider_id, fixture.amount_kopecks, "RUB"):
            raise RuntimeError("The demo order already exists with different payment data.")


def main() -> None:
    engine = make_engine(database_url_from_env())
    try:
        for fixture in DEMO_PAYMENTS:
            seed_demo_payment(engine, fixture)
            print(f"Demo order {fixture.order_id}: {fixture.amount_kopecks} kopecks")
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
