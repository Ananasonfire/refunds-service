from uuid import UUID, uuid4

from sqlalchemy import Connection, Engine, text

from refunds_service.adapters.postgres import translate_store_errors
from refunds_service.domain import RefundStatus
from refunds_service.fulfillment import ClaimedRefund, PaymentRequest


class PostgresWorkQueue:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    def claim(self, lease_seconds: int) -> ClaimedRefund | None:
        token = uuid4()
        with translate_store_errors(), self.engine.begin() as connection:
            row = connection.execute(
                text("""
                    WITH candidate AS (
                        SELECT id, dispatch_started_at IS NOT NULL AS may_have_dispatched,
                               lease_token IS NOT NULL AS recovered_lease
                        FROM refunds
                        WHERE status = 'PENDING' AND next_attempt_at <= statement_timestamp()
                          AND (lease_until IS NULL OR lease_until <= statement_timestamp())
                        ORDER BY next_attempt_at, id
                        LIMIT 1
                        FOR UPDATE SKIP LOCKED
                    ), claimed AS (
                        UPDATE refunds r
                        SET lease_token = :token,
                            lease_until = clock_timestamp() + make_interval(secs => :seconds),
                            dispatch_started_at = COALESCE(r.dispatch_started_at, clock_timestamp()),
                            attempt_count = r.attempt_count + 1
                        FROM candidate
                        WHERE r.id = candidate.id
                        RETURNING r.id, r.payment_id, r.amount_kopecks, candidate.may_have_dispatched,
                                  candidate.recovered_lease, r.attempt_count,
                                  FLOOR(EXTRACT(EPOCH FROM clock_timestamp() - r.created_at)) AS age
                    )
                    SELECT c.*, p.provider_payment_id, p.currency
                    FROM claimed c JOIN payments p ON p.id = c.payment_id
                """),
                {"token": token, "seconds": lease_seconds},
            ).one_or_none()
            if row is None:
                return None
            if row.recovered_lease:
                increment_event(connection, "lease_recovered")
            return ClaimedRefund(
                PaymentRequest(row.id, row.provider_payment_id, row.amount_kopecks, row.currency),
                row.payment_id,
                token,
                row.may_have_dispatched,
                row.attempt_count,
                int(row.age),
            )

    def finish(self, claim: ClaimedRefund, status: RefundStatus, worker_id: str) -> bool:
        if status not in (RefundStatus.SUCCEEDED, RefundStatus.FAILED):
            raise ValueError("A terminal refund status is required.")
        refund_id = claim.request.refund_id
        with translate_store_errors(), self.engine.begin() as connection:
            # Use the same payment-first order as the command admission transaction.
            connection.execute(
                text("SELECT id FROM payments WHERE id = :id FOR UPDATE"),
                {"id": claim.payment_id},
            ).one()
            lock_refund(connection, refund_id)
            audit_id = connection.execute(
                text("""
                    WITH finished AS (
                        UPDATE refunds r
                        SET status = :status, status_changed_at = clock_timestamp(),
                            failure_code = :failure_code, next_attempt_at = NULL,
                            lease_token = NULL, lease_until = NULL,
                            provider_phase = 'COMPLETED', last_error_code = NULL
                        FROM refund_commands c
                        WHERE r.id = :id AND c.refund_id = r.id AND r.status = 'PENDING'
                          AND r.lease_token = :token AND r.lease_until > clock_timestamp()
                        RETURNING r.id, r.status, r.failure_code, r.amount_kopecks, c.idempotency_key
                    )
                    INSERT INTO refund_audit (
                        idempotency_key, refund_id, event_type, actor_type, actor_id, details
                    )
                    SELECT f.idempotency_key, f.id, :event, 'WORKER', :worker_id,
                           jsonb_build_object(
                               'old_status', 'PENDING', 'new_status', f.status,
                               'failure_code', f.failure_code, 'amount_kopecks', f.amount_kopecks
                           )
                    FROM finished f
                    RETURNING refund_audit.id
                """),
                {
                    "id": refund_id,
                    "token": claim.lease_token,
                    "status": status.value,
                    "event": f"REFUND_{status.value}",
                    "worker_id": worker_id,
                    "failure_code": "PROVIDER_DECLINED" if status == RefundStatus.FAILED else None,
                },
            ).scalar_one_or_none()
            return audit_id is not None

    def defer(self, claim: ClaimedRefund, code: str, delay_seconds: int) -> bool:
        refund_id = claim.request.refund_id
        with translate_store_errors(), self.engine.begin() as connection:
            lock_refund(connection, refund_id)
            updated = connection.execute(
                text("""
                    UPDATE refunds
                    SET next_attempt_at = clock_timestamp() + make_interval(secs => :delay),
                        lease_token = NULL, lease_until = NULL, provider_phase = :phase,
                        last_error_code = :error
                    WHERE id = :id AND status = 'PENDING' AND lease_token = :token
                      AND lease_until > clock_timestamp()
                    RETURNING id
                """),
                {
                    "id": refund_id,
                    "token": claim.lease_token,
                    "delay": delay_seconds,
                    "phase": "PROCESSING" if code == "PROVIDER_PROCESSING" else "RECONCILING",
                    "error": None if code == "PROVIDER_PROCESSING" else code,
                },
            ).scalar_one_or_none()
            if updated is not None and code != "PROVIDER_PROCESSING":
                event = (
                    "provider_mismatch"
                    if code in ("PROVIDER_RESPONSE_MISMATCH", "PROVIDER_DATA_CONFLICT")
                    else "provider_error"
                )
                increment_event(connection, event)
            return updated is not None


def increment_event(connection: Connection, event: str) -> None:
    connection.execute(
        text("""
            INSERT INTO refund_worker_events (event, total) VALUES (:event, 1)
            ON CONFLICT (event) DO UPDATE SET total = refund_worker_events.total + 1
        """),
        {"event": event},
    )


def lock_refund(connection: Connection, refund_id: UUID) -> None:
    # Check the lease clock in a separate statement after any row-lock wait.
    connection.execute(
        text("SELECT id FROM refunds WHERE id = :id FOR UPDATE"), {"id": refund_id}
    ).one()
