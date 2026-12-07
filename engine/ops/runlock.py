"""Single-engine run lock (``fcntl.flock`` on ``state/engine.lock``).

The engine holds it for its whole lifetime: a second engine cannot start, and the kill-switch
CLI ``reset`` refuses while an engine is running. The OS releases the lock when the process
dies, so a crash never leaves a stale lock behind.
"""

from __future__ import annotations

import fcntl
import os
from pathlib import Path
from types import TracebackType
from typing import Final

DEFAULT_LOCK_PATH: Final = Path("state/engine.lock")


class EngineRunning(RuntimeError):
    """Another process holds the run lock."""


class RunLock:
    def __init__(self, path: Path = DEFAULT_LOCK_PATH) -> None:
        self.path = path
        self._fd: int | None = None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            raise EngineRunning(f"an engine is running (lock {self.path})") from None
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode())
        self._fd = fd

    def release(self) -> None:
        if self._fd is not None:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
            os.close(self._fd)
            self._fd = None

    @property
    def held(self) -> bool:
        return self._fd is not None

    def __enter__(self) -> RunLock:
        self.acquire()
        return self

    def __exit__(
        self, et: type[BaseException] | None, e: BaseException | None, tb: TracebackType | None
    ) -> None:
        self.release()


def engine_running(path: Path = DEFAULT_LOCK_PATH) -> bool:
    """True if another process holds the run lock (probe without keeping it)."""
    probe = RunLock(path)
    try:
        probe.acquire()
    except EngineRunning:
        return True
    probe.release()
    return False
