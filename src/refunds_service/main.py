from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import PlainTextResponse
from sqlalchemy import text

from refunds_service.adapters.http import configure_http
from refunds_service.adapters.postgres import PostgresRefundStore, make_engine
from refunds_service.application import RefundService
from refunds_service.config import Settings
from refunds_service.observability import configure_logging, metrics_text
from refunds_service.retry import RetryPolicy


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    engine = make_engine(settings.database_url)
    escalation_age = RetryPolicy.from_env().escalation_age

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        configure_logging()
        try:
            yield
        finally:
            engine.dispose()

    app = FastAPI(title="Refunds Service", version="0.1.0", lifespan=lifespan)
    configure_http(app, RefundService(PostgresRefundStore(engine)), settings.operator_tokens)

    @app.get("/metrics", include_in_schema=False)
    def metrics() -> PlainTextResponse:
        return PlainTextResponse(
            metrics_text(engine, escalation_age), media_type="text/plain; version=0.0.4"
        )

    @app.get("/healthz", include_in_schema=False)
    def ready() -> dict[str, str]:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1 FROM alembic_version")).one()
        return {"status": "ok"}

    return app
