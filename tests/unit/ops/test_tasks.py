from __future__ import annotations

import asyncio
import gc
import logging
from collections.abc import Callable

import pytest

from engine.ops.tasks import TaskSet


async def until(pred: Callable[[], bool], timeout_s: float = 10.0) -> None:
    async with asyncio.timeout(timeout_s):
        while not pred():  # noqa: ASYNC110 - polls test predicates
            await asyncio.sleep(0.005)


async def test_spawned_tasks_are_kept_until_done_and_failures_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    ts = TaskSet("t")
    done = asyncio.Event()

    async def work() -> None:
        await asyncio.sleep(0.01)
        done.set()

    async def boom() -> None:
        raise RuntimeError("protect failed")

    ts.spawn(work(), name="work")  # no reference kept by the caller
    gc.collect()
    assert len(ts) == 1
    await asyncio.wait_for(done.wait(), 10)
    await until(lambda: len(ts) == 0)
    with caplog.at_level(logging.ERROR):
        ts.spawn(boom(), name="boom")
        await until(lambda: ts.failures == 1 and len(ts) == 0)  # done-callbacks have run
    assert "protect failed" in caplog.text


async def test_cancel_all() -> None:
    ts = TaskSet("t")
    ts.spawn(asyncio.sleep(10))
    ts.spawn(asyncio.sleep(10))
    await ts.cancel_all()
    assert len(ts) == 0
    assert ts.failures == 0
