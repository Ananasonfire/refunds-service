import asyncio
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

from refunds_service.fulfillment import (
    ClaimedRefund,
    PaymentRequest,
    Provider,
    ProviderProblem,
    RefundQueue,
    RefundWorker,
)


def test_first_unavailable_response_retries_after_one_second():
    queue = Mock(spec=RefundQueue)
    claim = ClaimedRefund(PaymentRequest(uuid4(), uuid4(), 200, "RUB"), uuid4(), uuid4(), False)
    queue.claim.return_value = claim
    provider = AsyncMock(spec=Provider)
    provider.submit.side_effect = ProviderProblem("PROVIDER_TIMEOUT")
    asyncio.run(RefundWorker(queue, provider, "test").process_next())
    queue.defer.assert_called_once_with(claim, "PROVIDER_TIMEOUT", 1)
