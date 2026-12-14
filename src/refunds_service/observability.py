import json
import logging

from sqlalchemy import Engine, text


class EventFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        event = {"level": record.levelname, "event": record.getMessage(), "logger": record.name}
        for key in (
            "request_id",
            "refund_id",
            "refund_status",
            "provider_code",
            "attempt",
            "retry_seconds",
            "http_status",
            "expected",
            "received",
        ):
            if key in record.__dict__:
                event[key] = record.__dict__[key]
        return json.dumps(event, ensure_ascii=False)


def configure_logging() -> None:
    logger = logging.getLogger("refunds_service")
    if any(isinstance(handler.formatter, EventFormatter) for handler in logger.handlers):
        return
    handler = logging.StreamHandler()
    handler.setFormatter(EventFormatter())
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False


def metrics_text(engine: Engine, escalation_age: int) -> str:
    with engine.connect() as connection:
        pending = connection.execute(
            text("""
                SELECT count(*) AS pending,
                       COALESCE(MAX(EXTRACT(EPOCH FROM statement_timestamp() - created_at)), 0)
                           AS oldest,
                       count(*) FILTER (WHERE created_at <=
                           statement_timestamp() - make_interval(secs => :threshold)) AS escalated
                FROM refunds WHERE status = 'PENDING'
            """),
            {"threshold": escalation_age},
        ).one()
        events: dict[str, int] = dict(
            connection.execute(text("SELECT event, total FROM refund_worker_events")).tuples().all()
        )
    lines = [
        "# TYPE refunds_pending gauge",
        f"refunds_pending {pending.pending}",
        "# TYPE refunds_oldest_pending_seconds gauge",
        f"refunds_oldest_pending_seconds {max(0, pending.oldest)}",
        "# TYPE refunds_escalated gauge",
        f"refunds_escalated {pending.escalated}",
        "# TYPE refunds_worker_events_total counter",
    ]
    for event in ("lease_recovered", "provider_error", "provider_mismatch"):
        lines.append(f'refunds_worker_events_total{{event="{event}"}} {events.get(event, 0)}')
    return "\n".join(lines) + "\n"
