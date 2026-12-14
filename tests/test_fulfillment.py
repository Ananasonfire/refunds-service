import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from payment_simulator.main import create_app as create_simulator
from refunds_common.demo import DECLINED, PAYABLE
from refunds_service.adapters.provider import ProviderHttpClient
from refunds_service.adapters.work_queue import PostgresWorkQueue
from refunds_service.fulfillment import RefundWorker

pytestmark = pytest.mark.postgres


def submit(client, order, amount, key=None):
    return client.post(
        f"/api/v1/orders/{order.order_id}/refunds",
        headers={"Idempotency-Key": str(key or uuid4())},
        json={"amount_kopecks": amount, "reason_code": "DAMAGED_ITEM"},
    )


def ledger(simulator_database):
    with simulator_database.engine.connect() as connection:
        return connection.execute(
            text("""
                SELECT refund_id, amount_kopecks, currency FROM provider_disbursements
            """)
        ).all()


async def run_worker(database, simulator_database):
    simulator = create_simulator(simulator_database.url)
    async with (
        simulator.router.lifespan_context(simulator),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=simulator), base_url="http://simulator"
        ) as http_client,
    ):
        worker = RefundWorker(
            PostgresWorkQueue(database.engine), ProviderHttpClient(http_client), "test-worker"
        )
        assert await worker.process_next()
        assert not await worker.process_next()


def test_refund_reaches_success_with_one_independent_payout(database, client, simulator_database):
    accepted = submit(client, PAYABLE, 70_000)
    assert accepted.status_code == 202
    assert accepted.json()["status"] == "PENDING"
    location = accepted.headers["Location"]
    refund_id = UUID(accepted.json()["refund_id"])

    asyncio.run(run_worker(database, simulator_database))

    assert client.get(location).json()["status"] == "SUCCEEDED"
    assert ledger(simulator_database) == [(refund_id, 70_000, "RUB")]
    assert submit(client, PAYABLE, 30_001).json()["details"]["available_kopecks"] == 30_000
    with database.engine.connect() as connection:
        events = connection.execute(
            text(
                "SELECT event_type, actor_id, details FROM refund_audit WHERE refund_id = :id ORDER BY id"
            ),
            {"id": refund_id},
        ).all()
    assert [(row.event_type, row.actor_id) for row in events] == [
        ("COMMAND_ACCEPTED", "support-01"),
        ("REFUND_SUCCEEDED", "test-worker"),
    ]
    assert events[-1].details["new_status"] == "SUCCEEDED"


def test_final_decline_releases_reservation_without_payout(database, client, simulator_database):
    accepted = submit(client, DECLINED, 70_000)
    assert accepted.status_code == 202
    key = uuid4()
    rejection = submit(client, DECLINED, 70_000, key)
    assert rejection.status_code == 409
    refund_id = UUID(accepted.json()["refund_id"])

    asyncio.run(run_worker(database, simulator_database))

    final = client.get(accepted.headers["Location"]).json()
    assert final["status"] == "FAILED"
    assert final["failure_code"] == "PROVIDER_DECLINED"
    assert ledger(simulator_database) == []
    with simulator_database.engine.connect() as connection:
        assert (
            connection.execute(
                text("SELECT status FROM provider_refunds WHERE refund_id = :id"), {"id": refund_id}
            ).scalar_one()
            == "DECLINED"
        )
    assert submit(client, DECLINED, 70_000, key).json() == rejection.json()
    assert submit(client, DECLINED, 100_000).status_code == 202


def test_concurrent_provider_replays_survive_a_new_app_instance(simulator_database):
    refund_id = uuid4()
    path = f"/internal/v1/refunds/{refund_id}"
    body = {
        "provider_payment_id": str(PAYABLE.provider_id),
        "amount_kopecks": 20_000,
        "currency": "RUB",
    }
    barrier = Barrier(2, timeout=10)

    def request():
        with TestClient(create_simulator(simulator_database.url)) as simulator:
            barrier.wait()
            return simulator.put(path, json=body)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(request)
        second = pool.submit(request)
        responses = [first.result(timeout=15), second.result(timeout=15)]
    assert sorted(response.status_code for response in responses) == [200, 201]

    with TestClient(create_simulator(simulator_database.url)) as restarted:
        current = restarted.get(path)
        assert current.status_code == 200
        assert current.json() == responses[0].json() == responses[1].json()
        assert restarted.put(path, json=body | {"amount_kopecks": 1}).status_code == 409
        conflict = restarted.put(path, json=body | {"provider_payment_id": str(uuid4())})
        assert conflict.status_code == 409
    assert ledger(simulator_database) == [(refund_id, 20_000, "RUB")]


def test_provider_enforces_its_own_payment_limit(simulator_database):
    body = {
        "provider_payment_id": str(PAYABLE.provider_id),
        "amount_kopecks": 70_000,
        "currency": "RUB",
    }
    first, second = uuid4(), uuid4()
    with TestClient(create_simulator(simulator_database.url)) as simulator:
        assert (
            simulator.put(f"/internal/v1/refunds/{first}", json=body).json()["status"]
            == "SUCCEEDED"
        )
        assert (
            simulator.put(f"/internal/v1/refunds/{second}", json=body).json()["status"]
            == "DECLINED"
        )
    assert ledger(simulator_database) == [(first, 70_000, "RUB")]


def test_provider_payout_and_final_status_roll_back_together(simulator_database):
    with simulator_database.engine.begin() as connection:
        connection.exec_driver_sql("""
            CREATE FUNCTION reject_test_payout() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'injected payout error';
            END;
            $$
        """)
        connection.exec_driver_sql("""
            CREATE TRIGGER reject_test_payout BEFORE INSERT ON provider_disbursements
            FOR EACH ROW EXECUTE FUNCTION reject_test_payout()
        """)

    refund_id = uuid4()
    path = f"/internal/v1/refunds/{refund_id}"
    body = {
        "provider_payment_id": str(PAYABLE.provider_id),
        "amount_kopecks": 20_000,
        "currency": "RUB",
    }
    with TestClient(
        create_simulator(simulator_database.url), raise_server_exceptions=False
    ) as simulator:
        assert simulator.put(path, json=body).status_code == 500
        assert simulator.get(path).status_code == 404
        assert ledger(simulator_database) == []
        with simulator_database.engine.begin() as connection:
            connection.exec_driver_sql("DROP TRIGGER reject_test_payout ON provider_disbursements")
        assert simulator.put(path, json=body).status_code == 201
    assert ledger(simulator_database) == [(refund_id, 20_000, "RUB")]


def test_missing_provider_payment_keeps_the_reservation(database, client, simulator_database):
    with database.engine.begin() as connection:
        connection.execute(
            text("UPDATE payments SET provider_payment_id = :unknown WHERE id = :id"),
            {"unknown": uuid4(), "id": PAYABLE.id},
        )
    accepted = submit(client, PAYABLE, 70_000)
    asyncio.run(run_worker(database, simulator_database))
    assert client.get(accepted.headers["Location"]).json()["status"] == "PENDING"
    assert submit(client, PAYABLE, 70_000).json()["details"]["available_kopecks"] == 30_000
    assert ledger(simulator_database) == []
