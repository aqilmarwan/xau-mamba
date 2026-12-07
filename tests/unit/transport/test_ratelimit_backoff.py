from __future__ import annotations

import asyncio
import random

import pytest

from engine.transport.backoff import Backoff
from engine.transport.ratelimit import RateLimiter, SlidingWindowLimiter


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t

    async def sleep(self, s: float) -> None:
        self.t += s
        await asyncio.sleep(0)


async def test_allows_burst_then_throttles() -> None:
    clk = FakeClock()
    lim = SlidingWindowLimiter(50, clock=clk, sleep=clk.sleep)
    for _ in range(50):
        await lim.acquire()
    assert clk.t == 0.0
    await lim.acquire()
    assert clk.t == pytest.approx(1.0)  # the 51st waits until the first leaves the window


@pytest.mark.parametrize("limit", [1, 5, 50])
async def test_never_exceeds_limit_in_any_sliding_window(limit: int) -> None:
    clk = FakeClock()
    lim = SlidingWindowLimiter(limit, clock=clk, sleep=clk.sleep)
    stamps = []
    for i in range(limit * 6):
        if i % 7 == 3:
            clk.t += 0.37  # irregular idle gaps
        await lim.acquire()
        stamps.append(clk.t)
    for i, t in enumerate(stamps):
        in_window = [s for s in stamps[i:] if s < t + 1.0 - 1e-9]
        assert len(in_window) <= limit


async def test_capacity_returns_after_idle() -> None:
    clk = FakeClock()
    lim = SlidingWindowLimiter(5, clock=clk, sleep=clk.sleep)
    for _ in range(5):
        await lim.acquire()
    assert lim.in_window == 5
    clk.t += 1.0
    assert lim.in_window == 0


def test_try_acquire() -> None:
    clk = FakeClock()
    lim = SlidingWindowLimiter(2, clock=clk, sleep=clk.sleep)
    assert lim.try_acquire()
    assert lim.try_acquire()
    assert not lim.try_acquire()
    clk.t += 1.0
    assert lim.try_acquire()


def test_limiter_validation() -> None:
    with pytest.raises(ValueError, match="max_events"):
        SlidingWindowLimiter(0)
    with pytest.raises(ValueError, match="window_s"):
        SlidingWindowLimiter(1, window_s=0)


async def test_historical_requests_pass_both_limiters() -> None:
    clk = FakeClock()
    lim = RateLimiter(50, 5, clock=clk, sleep=clk.sleep)
    for _ in range(10):
        await lim.acquire(historical=True)
    assert clk.t == pytest.approx(1.0)  # 5 now, 5 more after the window slides
    assert lim.general.in_window == 5  # only the second batch is still in the window


async def test_concurrent_waiters_are_fifo() -> None:
    clk = FakeClock()
    lim = SlidingWindowLimiter(1, clock=clk, sleep=clk.sleep)
    order: list[int] = []

    async def take(i: int) -> None:
        await lim.acquire()
        order.append(i)

    await asyncio.gather(*(take(i) for i in range(5)))
    assert order == [0, 1, 2, 3, 4]
    assert clk.t == pytest.approx(4.0)


def test_backoff_grows_caps_and_resets() -> None:
    b = Backoff(0.5, 30, jitter=0.0)
    delays = [b.next_delay() for _ in range(10)]
    assert delays[:4] == [0.5, 1.0, 2.0, 4.0]
    assert max(delays) == 30
    b.reset()
    assert b.next_delay() == 0.5


def test_backoff_jitter_bounds() -> None:
    b = Backoff(1.0, 30, jitter=0.2, rng=random.Random(7))
    for n in range(200):
        b.attempt = n % 6
        base = min(30.0, 2.0 ** (n % 6))
        d = b.next_delay()
        assert base * 0.8 - 1e-9 <= d <= min(30.0, base * 1.2) + 1e-9


def test_backoff_validation() -> None:
    with pytest.raises(ValueError, match="initial_s"):
        Backoff(0, 1)
    with pytest.raises(ValueError, match="initial_s"):
        Backoff(2, 1)
    with pytest.raises(ValueError, match="jitter"):
        Backoff(1, 2, jitter=1.5)
