import logging
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime
from secrets import compare_digest
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import Depends, FastAPI, Header, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, field_validator

from refunds_service.application import (
    AcceptedRefund,
    IdempotencyConflict,
    InsufficientAmount,
    OrderNotFound,
    RefundNotFound,
    RefundService,
    StoreUnavailable,
)
from refunds_service.domain import (
    MAX_AMOUNT_KOPECKS,
    MAX_COMMENT_LENGTH,
    ReasonCode,
    RefundStatus,
    RefundTerms,
    validate_comment,
)

REFUNDS_PATH = "/api/v1/refunds"
log = logging.getLogger(__name__)
CREATE_REFUND_PATH = "/api/v1/orders/{order_id}/refunds"
MISSING_CREDENTIALS = (401, "UNAUTHENTICATED", "Supply a configured operator token.")
APPLICATION_ERRORS = {
    OrderNotFound: (404, "ORDER_NOT_FOUND", "The order does not exist."),
    RefundNotFound: (404, "REFUND_NOT_FOUND", "The refund does not exist."),
    IdempotencyConflict: (409, "IDEMPOTENCY_CONFLICT", "The key identifies a different command."),
    StoreUnavailable: (
        503,
        "TEMPORARILY_UNAVAILABLE",
        "The refund store is temporarily unavailable.",
    ),
}


class CreateRefundBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    amount_kopecks: Annotated[int, Field(strict=True, ge=1, le=MAX_AMOUNT_KOPECKS)]
    reason_code: ReasonCode
    comment: Annotated[str, Field(strict=True, max_length=MAX_COMMENT_LENGTH)] | None = None

    @field_validator("comment")
    @classmethod
    def valid_comment(cls, value: str | None) -> str | None:
        return validate_comment(value)


class RefundReceipt(BaseModel):
    refund_id: UUID
    status: Literal[RefundStatus.PENDING] = RefundStatus.PENDING


class RefundResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    refund_id: UUID
    order_id: UUID
    amount_kopecks: int
    currency: str
    reason_code: ReasonCode
    comment: str | None
    status: RefundStatus
    failure_code: str | None
    created_at: datetime
    status_changed_at: datetime


class ErrorResponse(BaseModel):
    code: str
    message: str
    details: dict[str, object]


class Unauthenticated(Exception):
    pass


def error_response(
    status: int,
    code: str,
    message: str,
    *,
    details: dict[str, object] | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    payload = ErrorResponse(code=code, message=message, details=details or {})
    return JSONResponse(payload.model_dump(), status_code=status, headers=headers)


def configure_http(
    app: FastAPI, service: RefundService, operator_tokens: Mapping[str, str]
) -> None:
    bearer = HTTPBearer(auto_error=False)

    @app.middleware("http")
    async def correlate(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        request.state.request_id = str(uuid4())
        response = await call_next(request)
        response.headers["X-Request-ID"] = request.state.request_id
        if request.url.path.startswith("/api/v1/"):
            log.info(
                "refund_api_response",
                extra={
                    "request_id": request.state.request_id,
                    "refund_id": getattr(request.state, "refund_id", None),
                    "http_status": response.status_code,
                },
            )
        return response

    def operator_for(
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    ) -> str:
        if credentials is not None:
            candidate = credentials.credentials.encode("utf-8")
            for operator, token in operator_tokens.items():
                if compare_digest(candidate, token.encode("ascii")):
                    return operator
        raise Unauthenticated

    @app.exception_handler(Unauthenticated)
    async def authentication_error(_: Request, __: Unauthenticated) -> JSONResponse:
        return error_response(*MISSING_CREDENTIALS, headers={"WWW-Authenticate": "Bearer"})

    async def application_error(_: Request, exc: Exception) -> JSONResponse:
        return error_response(*APPLICATION_ERRORS[type(exc)])

    for application_exception in APPLICATION_ERRORS:
        app.add_exception_handler(application_exception, application_error)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        # FastAPI can reject malformed JSON before it runs the route dependencies.
        try:
            operator_for(await bearer(request))
        except Unauthenticated as error:
            return await authentication_error(request, error)
        return error_response(
            422,
            "VALIDATION_ERROR",
            "Check the request fields.",
            details={
                "fields": [
                    {"location": list(error["loc"]), "type": error["type"]}
                    for error in exc.errors()
                ]
            },
        )

    @app.post(
        CREATE_REFUND_PATH,
        status_code=202,
        response_model=RefundReceipt,
        responses={
            200: {"model": RefundResponse},
            401: {"model": ErrorResponse},
            404: {"model": ErrorResponse},
            409: {"model": ErrorResponse},
            422: {"model": ErrorResponse},
            503: {"model": ErrorResponse},
        },
    )
    def create_refund(
        order_id: UUID,
        body: CreateRefundBody,
        request: Request,
        response: Response,
        operator_id: Annotated[str, Depends(operator_for)],
        idempotency_key: Annotated[UUID, Header(alias="Idempotency-Key")],
    ) -> RefundReceipt | JSONResponse:
        result = service.create(
            key=idempotency_key,
            terms=RefundTerms(order_id, body.amount_kopecks, body.reason_code, body.comment),
            operator_id=operator_id,
        )
        if isinstance(result, AcceptedRefund):
            request.state.refund_id = str(result.refund_id)
            response.headers["Location"] = f"{REFUNDS_PATH}/{result.refund_id}"
            return RefundReceipt(refund_id=result.refund_id)
        if isinstance(result, InsufficientAmount):
            return error_response(
                409,
                "INSUFFICIENT_REFUNDABLE_AMOUNT",
                "The refundable balance is too low.",
                details={"available_kopecks": result.available_kopecks},
            )
        request.state.refund_id = str(result.refund_id)
        return JSONResponse(RefundResponse.model_validate(result).model_dump(mode="json"))

    @app.get(
        REFUNDS_PATH + "/{refund_id}",
        responses={
            401: {"model": ErrorResponse},
            404: {"model": ErrorResponse},
            422: {"model": ErrorResponse},
            503: {"model": ErrorResponse},
        },
    )
    def get_refund(
        refund_id: UUID,
        request: Request,
        operator_id: Annotated[str, Depends(operator_for)],
    ) -> RefundResponse:
        request.state.refund_id = str(refund_id)
        return RefundResponse.model_validate(service.read(refund_id))
