from __future__ import annotations

import asyncio
import gc
import logging

import pytest

from engine.ops.tasks import TaskSet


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
    await asyncio.wait_for(done.wait(), 2)
    with caplog.at_level(logging.ERROR):
        t = ts.spawn(boom(), name="boom")
        await asyncio.gather(t, return_exceptions=True)
        await asyncio.sleep(0)
    assert ts.failures == 1
    assert "protect failed" in caplog.text
    assert len(ts) == 0


async def test_cancel_all() -> None:
    ts = TaskSet("t")
    ts.spawn(asyncio.sleep(10))
    ts.spawn(asyncio.sleep(10))
    await ts.cancel_all()
    assert len(ts) == 0
    assert ts.failures == 0
