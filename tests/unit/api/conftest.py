from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from engine.api import create_app
from engine.bus import Bus
from engine.config import AppConfig, load_config
from engine.storage import Database


@pytest.fixture
def cfg(tmp_path: Path) -> AppConfig:
    base = load_config()
    storage = base.engine.storage.model_copy(update={"runs_dir": tmp_path / "runs"})
    return base.model_copy(update={"engine": base.engine.model_copy(update={"storage": storage})})


@pytest.fixture
def bus() -> Bus:
    return Bus()


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Database]:
    d = asyncio.run(Database.open(tmp_path / "api.sqlite"))
    yield d
    asyncio.run(d.close())


@pytest.fixture
def client(cfg: AppConfig, bus: Bus, db: Database) -> Iterator[TestClient]:
    """TestClient with lifespan running (tracker, hub and recorder tasks on the portal loop)."""
    with TestClient(create_app(cfg, bus, db)) as c:
        yield c


def publish(client: TestClient, bus: Bus, topic, payload) -> None:  # type: ignore[no-untyped-def]
    """Publish from inside the app's event loop (the bus is not thread-safe)."""
    assert client.portal is not None
    client.portal.call(lambda: bus.publish(topic, payload))


def wait_for(client: TestClient, predicate, timeout: float = 3.0):  # type: ignore[no-untyped-def]
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.01)
    raise AssertionError("condition not met in time")
