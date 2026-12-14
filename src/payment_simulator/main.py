import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Literal
from uuid import UUID

from fastapi import FastAPI, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from payment_simulator.store import (
    Operation,
    OperationStatus,
    PaymentNotFound,
    PaymentTerms,
    ProviderStore,
    RefundDataConflict,
)
from refunds_common.database import make_engine

REFUNDS_PATH = "/internal/v1/refunds/{refund_id}"


class RefundBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider_payment_id: UUID
    amount_kopecks: Annotated[int, Field(strict=True, ge=1, le=2**53 - 1)]
    currency: Literal["RUB"]


class RefundRepresentation(BaseModel):
    refund_id: UUID
    provider_payment_id: UUID
    amount_kopecks: int
    currency: str
    status: OperationStatus

    @classmethod
    def from_operation(cls, operation: Operation) -> "RefundRepresentation":
        terms = operation.terms
        return cls(
            refund_id=operation.refund_id,
            provider_payment_id=terms.provider_payment_id,
            amount_kopecks=terms.amount_kopecks,
            currency=terms.currency,
            status=operation.status,
        )


def create_app(database_url: str | None = None) -> FastAPI:
    engine = make_engine(database_url or os.environ["REFUNDS_PROVIDER_DATABASE_URL"])
    store = ProviderStore(engine)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            engine.dispose()

    app = FastAPI(title="Payment Simulator", lifespan=lifespan)

    @app.get("/healthz", include_in_schema=False)
    def ready() -> dict[str, str]:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        return {"status": "ok"}

    @app.put(
        REFUNDS_PATH,
        response_model=RefundRepresentation,
        responses={201: {"model": RefundRepresentation}},
    )
    def submit(
        refund_id: UUID, body: RefundBody, response: Response
    ) -> RefundRepresentation | JSONResponse:
        try:
            operation, created = store.submit(
                refund_id,
                PaymentTerms(body.provider_payment_id, body.amount_kopecks, body.currency),
            )
        except RefundDataConflict:
            return JSONResponse({"code": "REFUND_DATA_CONFLICT"}, status_code=409)
        except PaymentNotFound:
            return JSONResponse({"code": "PAYMENT_NOT_FOUND"}, status_code=404)
        response.status_code = 201 if created else 200
        return RefundRepresentation.from_operation(operation)

    @app.get(REFUNDS_PATH, response_model=RefundRepresentation)
    def read(refund_id: UUID) -> RefundRepresentation | JSONResponse:
        operation = store.read(refund_id)
        if operation is None:
            return JSONResponse({"code": "REFUND_NOT_FOUND"}, status_code=404)
        return RefundRepresentation.from_operation(operation)

    return app
