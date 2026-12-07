"""Client-side rate limiting (BRIEF §3: 50 req/s, 5 req/s historical, per connection).

Why a sliding window and not a classic token bucket: a bucket that starts full (capacity N,
refill N/s) admits up to ~2N requests inside one sliding second (the burst plus the refill),
which can breach a server-side "N per second" limit. The sliding-window log below admits a
request only if fewer than N were admitted in the last ``window_s``, so **no 1-second window
ever contains more than N requests**, while still allowing an immediate burst of N.

Waiters are served FIFO. Clock and sleep are injectable for deterministic tests.
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import Awaitable, Callable

Clock = Callable[[], float]
Sleep = Callable[[float], Awaitable[None]]

_EPS = 1e-9  # float tolerance when an admission time leaves the window
_MIN_WAIT_S = 1e-4  # never spin on sub-resolution waits


class SlidingWindowLimiter:
    def __init__(
        self,
        max_events: int,
        window_s: float = 1.0,
        *,
        clock: Clock = time.monotonic,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        if max_events < 1:
            raise ValueError("max_events must be >= 1")
        if window_s <= 0:
            raise ValueError("window_s must be positive")
        self.max_events = max_events
        self.window_s = window_s
        self._clock = clock
        self._sleep = sleep
        self._stamps: deque[float] = deque()
        self._lock = asyncio.Lock()  # FIFO fairness among waiters
        self.waited_s = 0.0  # cumulative time spent throttled (metrics)

    def _expire(self, now: float) -> None:
        horizon = now - self.window_s + _EPS
        while self._stamps and self._stamps[0] <= horizon:
            self._stamps.popleft()

    @property
    def in_window(self) -> int:
        self._expire(self._clock())
        return len(self._stamps)

    def try_acquire(self) -> bool:
        """Admit without waiting, or return False. Never jumps queued waiters."""
        if self._lock.locked():
            return False
        now = self._clock()
        self._expire(now)
        if len(self._stamps) < self.max_events:
            self._stamps.append(now)
            return True
        return False

    async def acquire(self) -> None:
        async with self._lock:
            while True:
                now = self._clock()
                self._expire(now)
                if len(self._stamps) < self.max_events:
                    self._stamps.append(now)
                    return
                wait = max(_MIN_WAIT_S, self._stamps[0] + self.window_s - now)
                self.waited_s += wait
                await self._sleep(wait)


class RateLimiter:
    """General limiter for every request; historical requests also pass the historical one."""

    def __init__(
        self,
        general_per_s: int,
        historical_per_s: int,
        *,
        clock: Clock = time.monotonic,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self.general = SlidingWindowLimiter(general_per_s, clock=clock, sleep=sleep)
        self.historical = SlidingWindowLimiter(historical_per_s, clock=clock, sleep=sleep)

    async def acquire(self, *, historical: bool = False) -> None:
        if historical:
            await self.historical.acquire()
        await self.general.acquire()
