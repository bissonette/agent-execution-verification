"""Internal representation before a provider receipt is linked to a dispatch."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime


@dataclass(frozen=True, slots=True)
class Observation:
    event_id: str
    at: datetime
    effect_id: str | None
    params: Mapping[str, object] = field(repr=False)
    # Compare different deliveries before discarding unversioned content.
    identity: tuple[object, ...] = field(default=(), repr=False)
    delivery_action: str | None = None
