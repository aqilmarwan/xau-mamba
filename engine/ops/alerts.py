"""macOS notifications (BRIEF §8 alerts) that never block the event loop.

``Notifier.notify()`` only enqueues (bounded; drops when full, counted); a worker task runs
``osascript`` as a subprocess with a timeout. Identical messages within ``dedupe_s`` are
suppressed so a level-triggered condition cannot spam. Disabled automatically off macOS.

``AlertRouter`` turns bus traffic into alerts: kill switch, risk events (warn/critical:
daily limit, margin, stale data, mismatches, unprotected positions), connection changes and
rejected orders.
"""

from __future__ import annotations

import asyncio
import logging
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Final

from engine.bus import Bus
from engine.contracts import (
    ConnectionState,
    ConnectionStatus,
    ExecutionReport,
    KillState,
    OrderState,
    RiskEvent,
    Severity,
    Topic,
)

log = logging.getLogger(__name__)

_OSASCRIPT_TIMEOUT_S: Final = 5.0


def _applescript_str(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ") + '"'


def notification_script(title: str, message: str, *, sound: bool) -> str:
    script = (
        f"display notification {_applescript_str(message[:240])} "
        f"with title {_applescript_str(title)}"
    )
    if sound:
        script += ' sound name "Basso"'
    return script


@dataclass(frozen=True, slots=True)
class Alert:
    title: str
    message: str
    critical: bool


Runner = Callable[[Alert], Awaitable[None]]


async def osascript_runner(alert: Alert) -> None:
    proc = await asyncio.create_subprocess_exec(
        "osascript",
        "-e",
        notification_script(alert.title, alert.message, sound=alert.critical),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        async with asyncio.timeout(_OSASCRIPT_TIMEOUT_S):
            await proc.wait()
    except TimeoutError:
        proc.kill()
        raise


class Notifier:
    def __init__(
        self,
        *,
        enabled: bool | None = None,
        title: str = "xau-exec",
        maxsize: int = 100,
        dedupe_s: float = 30.0,
        runner: Runner = osascript_runner,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.enabled = sys.platform == "darwin" if enabled is None else enabled
        self.title = title
        self._queue: asyncio.Queue[Alert] = asyncio.Queue(maxsize=maxsize)
        self._dedupe_s = dedupe_s
        self._runner = runner
        self._clock = clock
        self._last: dict[str, float] = {}
        self.dropped = 0
        self.sent = 0
        self.failed = 0

    def notify(self, message: str, *, critical: bool = False, title: str | None = None) -> bool:
        """Enqueue a notification. Never blocks; returns False if suppressed or dropped."""
        log.log(logging.CRITICAL if critical else logging.WARNING, "ALERT: %s", message)
        if not self.enabled:
            return False
        now = self._clock()
        last = self._last.get(message)
        if last is not None and now - last < self._dedupe_s:
            return False
        self._last[message] = now
        try:
            self._queue.put_nowait(Alert(title or self.title, message, critical))
        except asyncio.QueueFull:
            self.dropped += 1
            return False
        return True

    async def run(self) -> None:
        while True:
            alert = await self._queue.get()
            try:
                await self._runner(alert)
                self.sent += 1
            except Exception as e:  # a broken notifier must never take the engine down
                self.failed += 1
                log.warning("notification failed: %r", e)


class AlertRouter:
    """Bus -> notifications for the BRIEF §8 alert list."""

    def __init__(self, bus: Bus, notifier: Notifier) -> None:
        self._bus = bus
        self._n = notifier
        self._last_conn: ConnectionState | None = None

    async def run(self) -> None:
        with self._bus.subscribe(
            Topic.KILL, Topic.RISK_EVENT, Topic.CONNECTION, Topic.ORDER_REPORT
        ) as sub:
            async for topic, payload in sub:
                self.handle(topic, payload)

    def handle(self, topic: Topic, payload: object) -> None:
        if isinstance(payload, KillState) and payload.killed:
            self._n.notify(f"KILL SWITCH: {payload.reason}", critical=True)
        elif isinstance(payload, RiskEvent) and payload.severity is not Severity.INFO:
            self._n.notify(
                f"{payload.kind}: {payload.message}", critical=payload.severity is Severity.CRITICAL
            )
        elif isinstance(payload, ConnectionStatus):
            if payload.state is not self._last_conn:
                prev, self._last_conn = self._last_conn, payload.state
                if payload.state is not ConnectionState.CONNECTED:
                    self._n.notify(f"broker link {payload.state} ({payload.link})")
                elif prev is not None:
                    self._n.notify(f"broker link restored ({payload.link})")
        elif isinstance(payload, ExecutionReport) and payload.state is OrderState.REJECTED:
            self._n.notify(f"order rejected: {payload.error}")
