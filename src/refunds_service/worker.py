import argparse
import asyncio
import logging
import os
from uuid import uuid4

import httpx

from refunds_common.database import make_engine
from refunds_service.adapters.provider import ProviderHttpClient
from refunds_service.adapters.work_queue import PostgresWorkQueue
from refunds_service.application import StoreUnavailable
from refunds_service.config import database_url_from_env
from refunds_service.fulfillment import RefundWorker
from refunds_service.observability import configure_logging
from refunds_service.retry import RetryPolicy

log = logging.getLogger(__name__)


async def run_worker(once: bool) -> None:
    provider_url = os.environ["REFUNDS_PROVIDER_URL"]
    engine = make_engine(database_url_from_env())
    try:
        async with httpx.AsyncClient(base_url=provider_url, timeout=5, trust_env=False) as client:
            worker = RefundWorker(
                PostgresWorkQueue(engine),
                ProviderHttpClient(client),
                f"worker-{uuid4()}",
                retry_policy=RetryPolicy.from_env(),
                lease_seconds=int(os.getenv("REFUNDS_LEASE_SECONDS", "30")),
            )
            if once:
                await worker.process_next()
                return
            while True:
                try:
                    if await worker.process_next():
                        continue
                except StoreUnavailable:
                    log.warning("Refund store is temporarily unavailable.")
                await asyncio.sleep(0.5)
    finally:
        engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description="Process accepted refunds.")
    parser.add_argument("--once", action="store_true", help="Process at most one ready refund.")
    args = parser.parse_args()
    configure_logging()
    try:
        asyncio.run(run_worker(args.once))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
