import os

from sqlalchemy import Engine, text

from refunds_common.database import make_engine
from refunds_common.demo import DEMO_PAYMENTS


def seed_provider_payments(engine: Engine) -> None:
    with engine.begin() as connection:
        for fixture in DEMO_PAYMENTS:
            connection.execute(
                text("""
                    INSERT INTO provider_payments (id, amount_kopecks, currency, decline_refunds)
                    VALUES (:id, :amount, 'RUB', :decline)
                    ON CONFLICT (id) DO NOTHING
                """),
                {
                    "id": fixture.provider_id,
                    "amount": fixture.amount_kopecks,
                    "decline": fixture.decline_refunds,
                },
            )
            payment = connection.execute(
                text("""
                    SELECT amount_kopecks, currency, decline_refunds
                    FROM provider_payments WHERE id = :id
                """),
                {"id": fixture.provider_id},
            ).one()
            if payment != (fixture.amount_kopecks, "RUB", fixture.decline_refunds):
                raise RuntimeError("The demo provider payment already exists with different data.")


def main() -> None:
    engine = make_engine(os.environ["REFUNDS_PROVIDER_DATABASE_URL"])
    try:
        seed_provider_payments(engine)
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
