import logging
from dataclasses import asdict, dataclass
from enum import StrEnum
from typing import Protocol
from uuid import UUID

from refunds_service.domain import RefundStatus
from refunds_service.retry import RetryPolicy

log = logging.getLogger(__name__)


class ProviderStatus(StrEnum):
    PROCESSING = "PROCESSING"
    SUCCEEDED = "SUCCEEDED"
    DECLINED = "DECLINED"


@dataclass(frozen=True)
class PaymentRequest:
    refund_id: UUID
    provider_payment_id: UUID
    amount_kopecks: int
    currency: str


@dataclass(frozen=True)
class ProviderOutcome:
    request: PaymentRequest
    status: ProviderStatus


class ProviderProblem(Exception):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class ClaimedRefund:
    request: PaymentRequest
    payment_id: UUID
    lease_token: UUID
    may_have_dispatched: bool
    attempt: int = 1
    age_seconds: int = 0


class Provider(Protocol):
    async def submit(self, payment: PaymentRequest) -> ProviderOutcome: ...

    async def lookup(self, refund_id: UUID) -> ProviderOutcome | None: ...


class RefundQueue(Protocol):
    def claim(self, lease_seconds: int) -> ClaimedRefund | None: ...

    def finish(self, claim: ClaimedRefund, status: RefundStatus, worker_id: str) -> bool: ...

    def defer(self, claim: ClaimedRefund, code: str, delay_seconds: int) -> bool: ...


class RefundWorker:
    def __init__(
        self,
        queue: RefundQueue,
        provider: Provider,
        worker_id: str,
        *,
        lease_seconds: int = 30,
        retry_policy: RetryPolicy | None = None,
    ) -> None:
        if lease_seconds < 1:
            raise ValueError("Refund lease must last at least one second.")
        self.queue = queue
        self.provider = provider
        self.worker_id = worker_id
        self.lease_seconds = lease_seconds
        self.retry_policy = retry_policy or RetryPolicy()

    async def process_next(self) -> bool:
        claim = self.queue.claim(self.lease_seconds)
        if claim is None:
            return False
        try:
            outcome = (
                await self.provider.lookup(claim.request.refund_id)
                if claim.may_have_dispatched
                else None
            )
            if outcome is None:
                outcome = await self.provider.submit(claim.request)
            if outcome.request != claim.request:
                log.warning(
                    "provider_response_mismatch",
                    extra={
                        "refund_id": str(claim.request.refund_id),
                        "expected": {
                            key: str(value) for key, value in asdict(claim.request).items()
                        },
                        "received": {
                            key: str(value) for key, value in asdict(outcome.request).items()
                        },
                    },
                )
                raise ProviderProblem("PROVIDER_RESPONSE_MISMATCH")
        except ProviderProblem as problem:
            self.defer(claim, problem.code)
            return True

        if outcome.status == ProviderStatus.PROCESSING:
            self.defer(claim, "PROVIDER_PROCESSING")
        else:
            status = (
                RefundStatus.SUCCEEDED
                if outcome.status == ProviderStatus.SUCCEEDED
                else RefundStatus.FAILED
            )
            if self.queue.finish(claim, status, self.worker_id):
                log.info(
                    "refund_finished",
                    extra={"refund_id": str(claim.request.refund_id), "refund_status": status},
                )
            else:
                log.warning("refund_lease_lost", extra={"refund_id": str(claim.request.refund_id)})
        return True

    def defer(self, claim: ClaimedRefund, code: str) -> None:
        delay = self.retry_policy.delay(claim.attempt, claim.age_seconds)
        if self.queue.defer(claim, code, delay):
            escalated = claim.age_seconds >= self.retry_policy.escalation_age
            log.log(
                logging.INFO
                if code == "PROVIDER_PROCESSING" and not escalated
                else logging.WARNING,
                "refund_escalated" if escalated else "refund_retry_scheduled",
                extra={
                    "refund_id": str(claim.request.refund_id),
                    "provider_code": code,
                    "retry_seconds": delay,
                    "attempt": claim.attempt,
                },
            )
