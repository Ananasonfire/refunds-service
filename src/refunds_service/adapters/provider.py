import asyncio
from typing import Annotated
from uuid import UUID

import httpx
from pydantic import BaseModel, Field, ValidationError

from refunds_service.domain import MAX_AMOUNT_KOPECKS
from refunds_service.fulfillment import (
    PaymentRequest,
    ProviderOutcome,
    ProviderProblem,
    ProviderStatus,
)


class OutcomeBody(BaseModel):
    refund_id: UUID
    provider_payment_id: UUID
    amount_kopecks: Annotated[int, Field(strict=True, ge=1, le=MAX_AMOUNT_KOPECKS)]
    currency: Annotated[str, Field(strict=True, min_length=3, max_length=3)]
    status: ProviderStatus


class ProviderHttpClient:
    def __init__(self, client: httpx.AsyncClient, deadline_seconds: float = 5) -> None:
        self.client = client
        self.deadline_seconds = deadline_seconds

    async def submit(self, payment: PaymentRequest) -> ProviderOutcome:
        response = await self._request(
            "PUT",
            payment.refund_id,
            {
                "provider_payment_id": str(payment.provider_payment_id),
                "amount_kopecks": payment.amount_kopecks,
                "currency": payment.currency,
            },
        )
        return self._outcome(response)

    async def lookup(self, refund_id: UUID) -> ProviderOutcome | None:
        response = await self._request("GET", refund_id)
        if response.status_code == 404:
            try:
                body = response.json()
            except ValueError:
                raise ProviderProblem("PROVIDER_INVALID_RESPONSE") from None
            if isinstance(body, dict) and body.get("code") == "REFUND_NOT_FOUND":
                return None
        return self._outcome(response)

    async def _request(
        self, method: str, refund_id: UUID, body: dict[str, object] | None = None
    ) -> httpx.Response:
        try:
            async with asyncio.timeout(self.deadline_seconds):
                return await self.client.request(
                    method, f"/internal/v1/refunds/{refund_id}", json=body
                )
        except (TimeoutError, httpx.TimeoutException):
            raise ProviderProblem("PROVIDER_TIMEOUT") from None
        except httpx.RequestError:
            raise ProviderProblem("PROVIDER_CONNECTION_ERROR") from None

    @staticmethod
    def _outcome(response: httpx.Response) -> ProviderOutcome:
        if response.status_code == 409:
            raise ProviderProblem("PROVIDER_DATA_CONFLICT")
        if response.status_code not in (200, 201):
            raise ProviderProblem(f"PROVIDER_HTTP_{response.status_code}")
        try:
            body = OutcomeBody.model_validate_json(response.content)
        except ValidationError:
            raise ProviderProblem("PROVIDER_INVALID_RESPONSE") from None
        return ProviderOutcome(
            PaymentRequest(
                body.refund_id, body.provider_payment_id, body.amount_kopecks, body.currency
            ),
            body.status,
        )
