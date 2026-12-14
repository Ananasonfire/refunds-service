from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import monotonic
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from refunds_service.main import create_app
from refunds_service.seed import DEMO_ORDER_ID, DEMO_PAYMENT_ID

pytestmark = pytest.mark.postgres


def create(client, key, amount, *, order_id=DEMO_ORDER_ID, **fields):
    return client.post(
        f"/api/v1/orders/{order_id}/refunds",
        headers={"Idempotency-Key": str(key)},
        json={"amount_kopecks": amount, "reason_code": "DAMAGED_ITEM"} | fields,
    )


def audit(database):
    with database.engine.connect() as connection:
        return (
            connection.execute(
                text("""
                SELECT event_type, actor_id, refund_id, details FROM refund_audit ORDER BY id
            """)
            )
            .mappings()
            .all()
        )


def mark_provider_outcome(database, refund_id, status):
    # Stage 1 has no worker yet. Seed a terminal outcome to test admission against it.
    with database.engine.begin() as connection:
        connection.execute(
            text("SELECT id FROM payments WHERE id = :id FOR UPDATE"),
            {"id": DEMO_PAYMENT_ID},
        )
        connection.execute(
            text("""
                UPDATE refunds
                SET status = :status, next_attempt_at = NULL,
                    failure_code = :failure_code, status_changed_at = now()
                WHERE id = :refund_id
            """),
            {
                "status": status,
                "refund_id": refund_id,
                "failure_code": "PROVIDER_DECLINED" if status == "FAILED" else None,
            },
        )


def wait_for_blocked_sessions(database, count):
    deadline = monotonic() + 10
    poll = Event()
    with database.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as monitor:
        while monotonic() < deadline:
            blocked = monitor.execute(
                text("""
                    SELECT count(*) FROM pg_stat_activity
                    WHERE application_name = :name AND cardinality(pg_blocking_pids(pid)) > 0
                """),
                {"name": database.application_name},
            ).scalar_one()
            if blocked >= count:
                return
            poll.wait(0.01)
    pytest.fail(f"Expected {count} PostgreSQL sessions to wait for locks.")


def compete(database, client, first_key, second_key):
    with TestClient(create_app(database.settings), headers=client.headers) as second_client:
        with ThreadPoolExecutor(max_workers=2) as pool:
            with database.engine.begin() as barrier:
                barrier.execute(
                    text("SELECT id FROM payments WHERE id = :id FOR UPDATE"),
                    {"id": DEMO_PAYMENT_ID},
                )
                first = pool.submit(create, client, first_key, 70_000)
                wait_for_blocked_sessions(database, 1)
                second = pool.submit(create, second_client, second_key, 70_000)
                wait_for_blocked_sessions(database, 2)
            return first.result(timeout=15), second.result(timeout=15)


def test_distinct_commands_contend_for_the_same_balance(database, client):
    first, second = compete(database, client, uuid4(), uuid4())
    assert sorted([first.status_code, second.status_code]) == [202, 409]
    rejected = first if first.status_code == 409 else second
    assert rejected.json()["code"] == "INSUFFICIENT_REFUNDABLE_AMOUNT"
    assert rejected.json()["details"]["available_kopecks"] == 30_000
    assert {row["event_type"] for row in audit(database)} == {
        "COMMAND_ACCEPTED",
        "COMMAND_REJECTED",
    }
    assert create(client, uuid4(), 30_000).status_code == 202
    assert create(client, uuid4(), 1).json()["details"]["available_kopecks"] == 0


def test_same_key_contends_then_replays_one_refund(database, client):
    key = uuid4()
    first, second = compete(database, client, key, key)
    assert sorted([first.status_code, second.status_code]) == [200, 202]
    assert first.json()["refund_id"] == second.json()["refund_id"]
    conflict = create(client, key, 69_999)
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"
    rows = audit(database)
    assert len(rows) == 1
    assert rows[0]["event_type"] == "COMMAND_ACCEPTED"
    assert rows[0]["actor_id"] == "support-01"
    assert create(client, uuid4(), 30_000).status_code == 202


def test_accepted_refund_can_be_read_and_replayed_with_current_state(database, client):
    key = uuid4()
    accepted = create(client, key, 1, comment=" edge ")
    assert accepted.status_code == 202
    location = accepted.headers["Location"]
    actual = client.get(location)
    assert actual.status_code == 200
    view = actual.json()
    assert view["amount_kopecks"] == 1
    assert view["comment"] == " edge "
    assert view["status"] == "PENDING"
    refund_id = accepted.json()["refund_id"]
    assert location == f"/api/v1/refunds/{refund_id}"
    mark_provider_outcome(database, refund_id, "SUCCEEDED")
    replay = create(client, key, 1, comment=" edge ")
    assert replay.status_code == 200
    assert replay.json() == client.get(location).json()
    assert replay.json()["status"] == "SUCCEEDED"
    assert create(client, uuid4(), 100_000).json()["details"]["available_kopecks"] == 99_999
    assert create(client, uuid4(), 99_999).status_code == 202


def test_repeated_rejection_keeps_the_balance_at_original_decision(database, client):
    reserved = create(client, uuid4(), 70_000)
    key = uuid4()
    denied = create(client, key, 70_000)
    assert denied.status_code == 409
    assert denied.json()["details"]["available_kopecks"] == 30_000
    mark_provider_outcome(database, reserved.json()["refund_id"], "FAILED")
    replay = create(client, key, 70_000)
    assert replay.status_code == 409
    assert replay.json() == denied.json()
    assert len(audit(database)) == 2
    assert create(client, uuid4(), 100_000).status_code == 202


def test_unknown_order_and_invalid_request_do_not_occupy_key(client):
    key = uuid4()
    unknown_order = uuid4()
    assert create(client, key, 10, order_id=unknown_order).status_code == 404
    assert create(client, key, 0).status_code == 422
    assert create(client, key, 10).status_code == 202
    conflict = create(client, key, 10, order_id=unknown_order)
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"
    assert client.get(f"/api/v1/refunds/{uuid4()}").json()["code"] == "REFUND_NOT_FOUND"


def test_distinct_identifiers_can_share_the_same_payload(client):
    first = create(client, uuid4(), 20_000)
    second = create(client, uuid4(), 20_000)
    assert first.status_code == second.status_code == 202
    assert first.json()["refund_id"] != second.json()["refund_id"]
    assert create(client, uuid4(), 60_000).status_code == 202


def test_audit_error_rolls_back_key_refund_and_reservation(database, client):
    with database.engine.begin() as connection:
        connection.exec_driver_sql("""
            CREATE FUNCTION reject_test_audit() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE SQLSTATE '40001' USING MESSAGE = 'injected transaction abort';
            END;
            $$
        """)
        connection.exec_driver_sql("""
            CREATE TRIGGER reject_test_audit BEFORE INSERT ON refund_audit
            FOR EACH ROW EXECUTE FUNCTION reject_test_audit()
        """)
    key = uuid4()
    failed = create(client, key, 100_000)
    assert failed.status_code == 503
    with database.engine.begin() as connection:
        count = connection.execute(
            text("""
                SELECT (SELECT count(*) FROM refund_commands) + (SELECT count(*) FROM refunds)
                       + (SELECT count(*) FROM refund_audit)
            """)
        ).scalar_one()
        assert count == 0
        connection.exec_driver_sql("DROP TRIGGER reject_test_audit ON refund_audit")
    assert create(client, key, 100_000).status_code == 202
