import asyncio
import os
import subprocess
import sys
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import text

from payment_simulator.main import create_app as create_simulator
from refunds_common.demo import PAYABLE
from refunds_service.adapters.provider import ProviderHttpClient
from refunds_service.adapters.work_queue import PostgresWorkQueue
from refunds_service.fulfillment import RefundWorker
from refunds_service.main import create_app

pytestmark = pytest.mark.postgres


def submit(client):
    response = client.post(
        f"/api/v1/orders/{PAYABLE.order_id}/refunds",
        headers={"Idempotency-Key": str(uuid4())},
        json={"amount_kopecks": 70_000, "reason_code": "DAMAGED_ITEM"},
    )
    assert response.status_code == 202
    return response.headers["Location"]


def test_provider_mismatch_is_visible_and_keeps_the_reservation(database, client):
    location = submit(client)

    def mismatched(request):
        return httpx.Response(
            201,
            json={
                "refund_id": request.url.path.rsplit("/", 1)[-1],
                "provider_payment_id": str(PAYABLE.provider_id),
                "amount_kopecks": 90_000,
                "currency": "RUB",
                "status": "SUCCEEDED",
            },
        )

    async def work():
        async with httpx.AsyncClient(
            base_url="http://provider", transport=httpx.MockTransport(mismatched)
        ) as transport:
            await RefundWorker(
                PostgresWorkQueue(database.engine), ProviderHttpClient(transport), "test-worker"
            ).process_next()

    asyncio.run(work())
    assert client.get(location).json()["status"] == "PENDING"
    metrics = client.get("/metrics")
    assert metrics.status_code == 200
    assert "refunds_pending 1" in metrics.text
    assert 'refunds_worker_events_total{event="provider_mismatch"} 1' in metrics.text
    assert location.rsplit("/", 1)[-1] not in metrics.text


def expire_lease(database, refund_id):
    with database.engine.begin() as connection:
        connection.execute(
            text("UPDATE refunds SET lease_until = clock_timestamp() WHERE id = :id"),
            {"id": refund_id},
        )


def assert_one_payout(simulator_database, refund_id):
    with simulator_database.engine.connect() as connection:
        assert connection.execute(
            text("SELECT refund_id, amount_kopecks FROM provider_disbursements")
        ).all() == [(refund_id, 70_000)]


@pytest.mark.parametrize("checkpoint", ["before_send", "lost_response", "before_finish"])
def test_fresh_worker_recovers_after_process_exit(database, client, simulator_database, checkpoint):
    location = submit(client)
    refund_id = UUID(location.rsplit("/", 1)[-1])
    interrupted = subprocess.run(
        [sys.executable, str(Path(__file__).with_name("interrupt_worker.py"))],
        env=os.environ
        | {
            "TEST_REFUND_CHECKPOINT": checkpoint,
            "TEST_REFUND_URL": database.settings.database_url,
            "TEST_SIMULATOR_URL": simulator_database.url,
        },
        timeout=20,
        check=False,
    )
    assert interrupted.returncode == 73
    assert client.get(location).json()["status"] == "PENDING"
    if checkpoint != "before_send":
        assert_one_payout(simulator_database, refund_id)

    expire_lease(database, refund_id)
    calls = []

    async def work():
        simulator = create_simulator(simulator_database.url)
        upstream = httpx.ASGITransport(app=simulator)

        async def record(request):
            calls.append(request.method)
            return await upstream.handle_async_request(request)

        async with (
            simulator.router.lifespan_context(simulator),
            httpx.AsyncClient(
                base_url="http://provider", transport=httpx.MockTransport(record)
            ) as transport,
        ):
            assert await RefundWorker(
                PostgresWorkQueue(database.engine), ProviderHttpClient(transport), "replacement"
            ).process_next()

    asyncio.run(work())
    assert calls == (["GET", "PUT"] if checkpoint == "before_send" else ["GET"])
    assert client.get(location).json()["status"] == "SUCCEEDED"
    assert_one_payout(simulator_database, refund_id)
    assert 'refunds_worker_events_total{event="lease_recovered"} 1' in client.get("/metrics").text


def test_not_found_with_old_put_in_flight(database, client, simulator_database):
    location = submit(client)
    refund_id = UUID(location.rsplit("/", 1)[-1])
    provider_calls = []

    async def work():
        reached, release = asyncio.Event(), asyncio.Event()
        simulator = create_simulator(simulator_database.url)
        upstream = httpx.ASGITransport(app=simulator)

        async def send(request):
            response = await upstream.handle_async_request(request)
            provider_calls.append((request.method, response.status_code))
            return response

        async def hold(request):
            reached.set()
            await release.wait()
            return await send(request)

        async with (
            simulator.router.lifespan_context(simulator),
            httpx.AsyncClient(
                base_url="http://provider", transport=httpx.MockTransport(hold)
            ) as first,
            httpx.AsyncClient(
                base_url="http://provider", transport=httpx.MockTransport(send)
            ) as second,
        ):
            queue = PostgresWorkQueue(database.engine)
            async with asyncio.TaskGroup() as group:
                group.create_task(
                    RefundWorker(queue, ProviderHttpClient(first), "old").process_next()
                )
                await asyncio.wait_for(reached.wait(), timeout=2)
                expire_lease(database, refund_id)
                await RefundWorker(queue, ProviderHttpClient(second), "new").process_next()
                release.set()

    asyncio.run(work())
    assert provider_calls == [("GET", 404), ("PUT", 201), ("PUT", 200)]
    assert_one_payout(simulator_database, refund_id)
    with database.engine.connect() as connection:
        assert (
            connection.execute(
                text("SELECT actor_id FROM refund_audit WHERE event_type = 'REFUND_SUCCEEDED'")
            ).scalar_one()
            == "new"
        )


def test_long_processing_escalates_without_releasing_reservation(database, client):
    location = submit(client)
    refund_id = UUID(location.rsplit("/", 1)[-1])
    with database.engine.begin() as connection:
        connection.execute(
            text("UPDATE refunds SET created_at = now() - interval '16 minutes' WHERE id = :id"),
            {"id": refund_id},
        )

    def processing(request):
        return httpx.Response(
            201,
            json={
                "refund_id": str(refund_id),
                "provider_payment_id": str(PAYABLE.provider_id),
                "amount_kopecks": 70_000,
                "currency": "RUB",
                "status": "PROCESSING",
            },
        )

    async def work():
        async with httpx.AsyncClient(
            base_url="http://provider", transport=httpx.MockTransport(processing)
        ) as transport:
            worker = RefundWorker(
                PostgresWorkQueue(database.engine), ProviderHttpClient(transport), "waiting"
            )
            assert await worker.process_next()
            assert not await worker.process_next()

    asyncio.run(work())
    assert "refunds_escalated 1" in client.get("/metrics").text
    assert client.get(location).json()["status"] == "PENDING"
    with database.engine.connect() as connection:
        delay = connection.execute(
            text("SELECT EXTRACT(EPOCH FROM next_attempt_at - now()) FROM refunds WHERE id=:id"),
            {"id": refund_id},
        ).scalar_one()
    assert 290 < delay <= 300


def test_replay_after_commit_when_api_response_is_lost(database, client):
    headers = {"Authorization": client.headers["Authorization"], "Idempotency-Key": str(uuid4())}
    path = f"/api/v1/orders/{PAYABLE.order_id}/refunds"
    body = {"amount_kopecks": 70_000, "reason_code": "DAMAGED_ITEM"}

    async def lose_response():
        app = create_app(database.settings)
        upstream = httpx.ASGITransport(app=app)

        async def disconnect(request):
            response = await upstream.handle_async_request(request)
            assert response.status_code == 202
            await response.aclose()
            raise httpx.ReadError("Client disconnected after commit", request=request)

        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                base_url="http://refunds", transport=httpx.MockTransport(disconnect)
            ) as transport,
        ):
            with pytest.raises(httpx.ReadError):
                await transport.post(path, headers=headers, json=body)

    asyncio.run(lose_response())
    replay = client.post(path, headers=headers, json=body)
    assert replay.status_code == 200 and replay.json()["status"] == "PENDING"
    assert (
        client.post(path, headers={"Idempotency-Key": str(uuid4())}, json=body).json()["details"][
            "available_kopecks"
        ]
        == 30_000
    )
