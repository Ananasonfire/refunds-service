import os
from dataclasses import dataclass
from random import randint


@dataclass(frozen=True)
class RetryPolicy:
    minimum: int = 1
    maximum: int = 60
    escalation_age: int = 900
    slow_interval: int = 300

    def __post_init__(self) -> None:
        if (
            not 1 <= self.minimum <= self.maximum
            or min(self.escalation_age, self.slow_interval) < 1
        ):
            raise ValueError("Invalid refund retry intervals.")

    @classmethod
    def from_env(cls) -> "RetryPolicy":
        return cls(
            int(os.getenv("REFUNDS_RETRY_MIN_SECONDS", "1")),
            int(os.getenv("REFUNDS_RETRY_MAX_SECONDS", "60")),
            int(os.getenv("REFUNDS_ESCALATION_SECONDS", "900")),
            int(os.getenv("REFUNDS_SLOW_RETRY_SECONDS", "300")),
        )

    def delay(self, attempt: int, age_seconds: int) -> int:
        until_escalation = self.escalation_age - age_seconds
        if until_escalation <= 0:
            return self.slow_interval
        exponential = self.minimum << min(max(attempt - 1, 0), self.maximum.bit_length())
        upper = min(exponential, self.maximum, until_escalation)
        return randint(max(1, upper - upper // 4), upper)
