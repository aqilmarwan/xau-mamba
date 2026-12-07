"""Kill switch (BRIEF §5.2, ADR-013): cancel all, close all at market, stop trading, persist.

Order of operations on ``trigger`` (target: flat in < 2 s, measured as ``kill_to_flat``):
1. write the persistent flag file FIRST (a crash mid-kill still leaves the engine killed);
2. block the order manager and stop the strategy loop; publish ``KillState``;
3. loop until the broker reports nothing open: fresh ``reconcile()`` -> cancel every working
   order and close every position at market (concurrently) -> repeat. It keeps going in the
   background past ``flat_timeout_s`` (with a CRITICAL alert) until the account is flat.

Triggers: ``RiskAction(KILL)`` (risk rules and the dashboard button, via the bus or the order
manager), the CLI (writes the flag file) and the flag file itself (``watch``). Concurrent
triggers share one kill. Reset is **CLI only** and refused while an engine holds the run lock:

    uv run python -m engine.ops.kill_switch status
    uv run python -m engine.ops.kill_switch kill --reason "manual"
    uv run python -m engine.ops.kill_switch reset --i-confirm-reset
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from engine.bus import Bus
from engine.contracts import (
    BrokerGateway,
    KillState,
    LatencySample,
    Position,
    RiskAction,
    RiskActionKind,
    RiskEvent,
    RiskEventKind,
    Severity,
    Topic,
    WorkingOrder,
)
from engine.ops.alerts import Notifier
from engine.ops.runlock import DEFAULT_LOCK_PATH, engine_running
from engine.ops.tasks import TaskSet
from engine.orders.manager import OrderManager
from engine.transport.errors import BrokerError

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class KillResult:
    reason: str
    source: str
    flat: bool
    duration_ms: float
    already_killed: bool = False


def read_flag(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text() or "{}")
        return data if isinstance(data, dict) else {"reason": "flag file present"}
    except (OSError, ValueError):
        return {"reason": "flag file present (unreadable)"}


def write_flag(path: Path, reason: str, source: str, ts_ns: int) -> None:
    """Atomic, fsynced write: the kill must survive a crash right after this returns."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".killed-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump({"reason": reason, "source": source, "ts_ns": ts_ns}, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


class KillSwitch:
    def __init__(
        self,
        flag_file: Path,
        gateway: BrokerGateway,
        order_manager: OrderManager,
        bus: Bus,
        *,
        notifier: Notifier | None = None,
        stop_strategy: Callable[[], None] | None = None,
        request_reconcile: Callable[[str], None] | None = None,
        on_connection_error: Callable[[BaseException], None] | None = None,
        clock_ns: Callable[[], int] = time.time_ns,
        flat_timeout_s: float = 10.0,
        poll_s: float = 0.05,
        recheck_s: float = 1.0,
    ) -> None:
        self.flag_file = flag_file
        self._gw = gateway
        self._om = order_manager
        self._bus = bus
        self._notifier = notifier
        self._stop_strategy = stop_strategy
        self._request_reconcile = request_reconcile or (lambda _r: None)
        self._conn_error = on_connection_error or (lambda _e: None)
        self._clock = clock_ns
        self._flat_timeout_s = flat_timeout_s
        self._poll_s = poll_s
        self._inflight: asyncio.Task[KillResult] | None = None
        self._background: asyncio.Task[None] | None = None
        self._recheck_task: asyncio.Task[None] | None = None
        self._last_recheck = float("-inf")
        self._recheck_s = recheck_s
        self._tasks = TaskSet("kill")
        self.last_result: KillResult | None = None
        flag = read_flag(flag_file)
        self.killed = flag is not None
        self.reason: str | None = str(flag.get("reason")) if flag else None
        order_manager.on_kill = self.trigger
        if self.killed:
            order_manager.killed = True
            order_manager.kill_reason = self.reason

    def publish_state(self) -> None:
        self._bus.publish(
            Topic.KILL, KillState(killed=self.killed, reason=self.reason, ts_ns=self._clock())
        )

    # ------------------------------------------------------------------ trigger
    async def trigger(self, reason: str, source: str = "manual") -> KillResult:
        """Latched and concurrency-safe. The FIRST call runs the kill (flag, block, flatten);
        concurrent callers await that same run and every later call returns the same
        ``KillResult``: one flag, one notification, one result. Later calls also re-check the
        account (throttled, ``recheck_s``): exposure that appeared after the kill (a late fill,
        a position opened outside the engine) is flattened again (review X-3)."""
        if self._inflight is None:
            # block new orders synchronously, before anything else can be awaited
            self._om.killed = True
            self._om.kill_reason = self.reason or reason
            self._inflight = asyncio.create_task(self._kill(reason, source))
        elif self._inflight.done():
            self.recheck()
        return await asyncio.shield(self._inflight)

    def recheck(self) -> None:
        """While killed: verify the account is still flat; flatten again if not. Single-flight
        and throttled to one broker check per ``recheck_s``."""
        if not self.killed or (self._inflight is not None and not self._inflight.done()):
            return
        busy = [t for t in (self._background, self._recheck_task) if t is not None and not t.done()]
        now = time.monotonic()
        if busy or now - self._last_recheck < self._recheck_s:
            return
        self._last_recheck = now
        self._recheck_task = self._tasks.spawn(self._reflatten(), name="kill-recheck")

    async def _reflatten(self) -> None:
        try:
            positions, working = await self._gw.reconcile()
        except BrokerError as e:
            self._conn_error(e)
            return
        if not positions and not working:
            return
        self._event(
            Severity.CRITICAL,
            f"kill switch: {len(positions)} position(s) / {len(working)} order(s) appeared "
            "after the kill; flattening again",
        )
        if not await self._flatten(time.perf_counter()):
            self._background = self._tasks.spawn(self._keep_flattening(), name="kill-flatten")

    async def enforce_on_startup(self) -> KillResult | None:
        """If the flag file exists at startup, keep the engine killed and make sure it is flat."""
        if not self.killed:
            return None
        self.publish_state()
        return await self.trigger(self.reason or "flag file present at startup", "startup")

    async def _kill(self, reason: str, source: str) -> KillResult:
        t0 = time.perf_counter()
        already = self.killed
        if not already:
            write_flag(self.flag_file, reason, source, self._clock())
            self.killed, self.reason = True, reason
        self._om.killed = True
        self._om.kill_reason = self.reason
        if self._stop_strategy is not None:
            try:
                self._stop_strategy()
            except Exception:
                log.exception("stop_strategy failed (orders are blocked anyway)")
        self.publish_state()
        log.critical("KILL SWITCH (%s): %s", source, reason)
        flat = await self._flatten(t0)
        ms = (time.perf_counter() - t0) * 1000
        result = KillResult(reason, source, flat, ms, already_killed=already)
        self.last_result = result
        if flat:
            self._bus.publish(
                Topic.LATENCY, LatencySample(stage="kill_to_flat", ms=ms, ts_ns=self._clock())
            )
            self._event(Severity.CRITICAL, f"kill switch ({source}): {reason}; flat in {ms:.0f} ms")
        else:
            self._event(Severity.CRITICAL, f"KILL INCOMPLETE after {ms:.0f} ms: still flattening")
            self._background = self._tasks.spawn(self._keep_flattening(), name="kill-flatten")
        self._request_reconcile("kill switch")
        return result

    async def _flatten(self, t0: float) -> bool:
        while True:
            snapshot: tuple[list[Position], list[WorkingOrder]] | None
            try:
                snapshot = await self._gw.reconcile()
            except BrokerError as e:
                self._conn_error(e)
                snapshot = None
            self._om.cancel_in_flight_entries("kill switch")
            if snapshot is not None:
                positions, working = snapshot
                in_flight = self._om.in_flight_entries()
                if not positions and not working and not in_flight:
                    return True
                if in_flight:  # a late fill would leave a position: resolve them first
                    self._request_reconcile("kill switch: unacknowledged entries")
                await asyncio.gather(
                    *(self._om.cancel_order(w.broker_order_id, "kill switch") for w in working),
                    *(self._om.close_position(p.position_id, "kill switch") for p in positions),
                )
            if time.perf_counter() - t0 >= self._flat_timeout_s:
                return False
            await asyncio.sleep(self._poll_s)

    async def _keep_flattening(self) -> None:
        while True:
            if await self._flatten(time.perf_counter()):
                log.critical("kill switch: account is flat (late)")
                self._event(Severity.CRITICAL, "kill switch: account finally flat")
                return

    def _event(self, severity: Severity, message: str) -> None:
        self._bus.publish(
            Topic.RISK_EVENT,
            RiskEvent(
                kind=RiskEventKind.KILL_SWITCH,
                severity=severity,
                ts_ns=self._clock(),
                message=message,
            ),
        )
        if self._notifier is not None:
            self._notifier.notify(message, critical=True)

    # ------------------------------------------------------------------ watch
    async def watch(self, poll_s: float = 0.25) -> None:
        """Fire on a flag file created externally (CLI) and on RiskAction(KILL) on the bus."""
        with self._bus.subscribe(Topic.RISK_ACTION) as sub:
            bus_task = asyncio.create_task(self._bus_listener(sub))
            try:
                while True:
                    if not self.killed:
                        flag = read_flag(self.flag_file)
                        if flag is not None:
                            await self.trigger(str(flag.get("reason", "flag file")), "flag_file")
                    else:
                        self.recheck()  # keep the account flat while killed (throttled)
                    await asyncio.sleep(poll_s)
            finally:
                bus_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await bus_task

    async def _bus_listener(self, sub: Any) -> None:
        async for _topic, payload in sub:
            if isinstance(payload, RiskAction) and payload.kind is RiskActionKind.KILL:
                await self.trigger(payload.reason, "bus")


# ---------------------------------------------------------------------- CLI


def _flag_path(arg: str | None) -> Path:
    if arg:
        return Path(arg)
    from engine.config import REPO_ROOT, load_risk

    p = load_risk().kill_switch.flag_file
    return p if p.is_absolute() else REPO_ROOT / p


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m engine.ops.kill_switch",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--flag-file", help="override config kill_switch.flag_file")
    ap.add_argument("--lock-file", default=None, help="engine run lock (default state/engine.lock)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    k = sub.add_parser("kill")
    k.add_argument("--reason", required=True)
    r = sub.add_parser("reset")
    r.add_argument("--i-confirm-reset", action="store_true")
    args = ap.parse_args(argv)
    flag = _flag_path(args.flag_file)
    if args.lock_file:
        lock = Path(args.lock_file)
    elif args.flag_file:
        lock = flag.parent / DEFAULT_LOCK_PATH.name
    else:
        from engine.config import REPO_ROOT

        lock = REPO_ROOT / DEFAULT_LOCK_PATH
    if args.cmd == "status":
        info = read_flag(flag)
        print(json.dumps({"killed": info is not None, "flag": info, "flag_file": str(flag)}))
        return 0
    if args.cmd == "kill":
        if read_flag(flag) is not None:
            print("already killed")
            return 0
        write_flag(flag, f"manual (CLI): {args.reason}", "cli", time.time_ns())
        print(f"kill flag written to {flag}; a running engine flattens within a second")
        return 0
    if not args.i_confirm_reset:
        print("refusing: pass --i-confirm-reset (a human must decide to resume trading)")
        return 2
    if engine_running(lock):
        print("refusing: an engine is running. Stop it first, then reset.")
        return 3
    if flag.exists():
        flag.unlink()
        print(f"kill flag removed ({flag}); the next engine start may trade")
    else:
        print("not killed; nothing to reset")
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    sys.exit(main())
