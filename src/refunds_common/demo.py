from dataclasses import dataclass
from uuid import UUID


@dataclass(frozen=True)
class DemoPayment:
    id: UUID
    order_id: UUID
    provider_id: UUID
    amount_kopecks: int = 100_000
    decline_refunds: bool = False


PAYABLE = DemoPayment(
    id=UUID("557b6da2-a2df-4d7f-9f4b-1d2ae32158db"),
    order_id=UUID("6611f310-8f25-4334-a158-7fffc1b6c3e1"),
    provider_id=UUID("1ce7b621-9c4b-4943-8ba5-fc9825f28de0"),
)
DECLINED = DemoPayment(
    id=UUID("b1bacb50-075c-4846-9fe5-fc493a410f7a"),
    order_id=UUID("15d9130e-a614-4be3-9eb3-70f92aa6cb35"),
    provider_id=UUID("0ca987a4-4a46-4096-85e0-64aaf3e67e56"),
    decline_refunds=True,
)
DEMO_PAYMENTS = (PAYABLE, DECLINED)
