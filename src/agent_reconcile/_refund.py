"""Provider-independent projection of one refund object at export time."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal


@dataclass(frozen=True, slots=True)
class Receipt:
    refund_id: str
    at: datetime
    payment_id: str
    amount_minor: int
    currency: str
    state: Literal["committed", "failed", "pending"]
    resolution_us: int = 1_000_000
