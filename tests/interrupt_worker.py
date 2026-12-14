"""Run one worker until a fault checkpoint, then terminate its process."""

import asyncio
import os

import httpx

from payment_simulator.main import create_app
from refunds_common.database import make_engine
from refunds_service.adapters.provider import ProviderHttpClient
from refunds_service.adapters.work_queue import PostgresWorkQueue
from refunds_service.fulfillment import RefundWorker


async def main():
    checkpoint = os.environ["TEST_REFUND_CHECKPOINT"]
    simulator = create_app(os.environ["TEST_SIMULATOR_URL"])
    transport = httpx.ASGITransport(app=simulator)

    async def request(message):
        if checkpoint == "before_send":
            os._exit(73)
        response = await transport.handle_async_request(message)
        if checkpoint == "lost_response":
            await response.aclose()
            raise httpx.ReadError("Response lost after provider commit", request=message)
        return response

    class InterruptedQueue(PostgresWorkQueue):
        def finish(self, *args):
            os._exit(73)

        def defer(self, *args):
            os._exit(73)

    async with httpx.AsyncClient(
        base_url="http://provider", transport=httpx.MockTransport(request)
    ) as client:
        queue = InterruptedQueue(make_engine(os.environ["TEST_REFUND_URL"]))
        await RefundWorker(queue, ProviderHttpClient(client), "interrupted").process_next()


if __name__ == "__main__":
    asyncio.run(main())
