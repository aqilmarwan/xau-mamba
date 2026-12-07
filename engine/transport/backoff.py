"""Exponential reconnect backoff with jitter (config ``reconnect``)."""

from __future__ import annotations

import random
from dataclasses import dataclass, field


@dataclass
class Backoff:
    """``delay(n) = min(max_s, initial_s * 2**n) * (1 + U(-jitter, +jitter))``, capped at max_s.

    Jitter de-synchronises reconnect storms; the cap keeps the worst-case wait bounded.
    """

    initial_s: float
    max_s: float
    jitter: float = 0.2
    rng: random.Random = field(default_factory=random.Random)
    attempt: int = 0

    def __post_init__(self) -> None:
        if self.initial_s <= 0 or self.max_s < self.initial_s:
            raise ValueError("require 0 < initial_s <= max_s")
        if not 0 <= self.jitter <= 1:
            raise ValueError("jitter must be within [0, 1]")

    def next_delay(self) -> float:
        base = min(self.max_s, self.initial_s * float(2 ** min(self.attempt, 32)))
        self.attempt += 1
        factor = 1 + self.rng.uniform(-self.jitter, self.jitter)
        return min(self.max_s, max(0.0, base * factor))

    def reset(self) -> None:
        self.attempt = 0
