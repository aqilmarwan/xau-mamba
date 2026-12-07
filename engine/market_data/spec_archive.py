"""SymbolSpec snapshots next to the recorded ticks (for backtests on recorded data, T3.3).

Layout: ``<ticks_dir>/<SYMBOL>/spec/spec-<ts_ns>.json`` (``SymbolSpec.model_dump_json()``).
A new file is written only when the spec differs from the newest snapshot, atomically
(temp file + rename), so a crash never leaves a partial snapshot. ``at(ts_ns)`` returns the
spec that was in force at a time: the newest snapshot at or before it.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import tempfile
from pathlib import Path
from typing import Final

from engine.contracts import SymbolSpec

log = logging.getLogger(__name__)

_NAME: Final = re.compile(r"^spec-(\d+)\.json$")


class SpecArchive:
    def __init__(self, ticks_dir: Path, symbol: str) -> None:
        self.dir = ticks_dir / symbol / "spec"
        self._last: SymbolSpec | None = None
        latest = self._snapshots()
        if latest:
            with contextlib.suppress(OSError, ValueError):
                self._last = SymbolSpec.model_validate_json(latest[-1][1].read_text())

    def _snapshots(self) -> list[tuple[int, Path]]:
        if not self.dir.is_dir():
            return []
        out = []
        for p in self.dir.iterdir():
            m = _NAME.match(p.name)
            if m:
                out.append((int(m.group(1)), p))
        return sorted(out)

    def record(self, spec: SymbolSpec, ts_ns: int) -> Path | None:
        """Write a snapshot if ``spec`` changed since the newest one. Returns the new file."""
        if spec == self._last:
            return None
        self.dir.mkdir(parents=True, exist_ok=True)
        path = self.dir / f"spec-{ts_ns}.json"
        fd, tmp = tempfile.mkstemp(dir=self.dir, prefix=".spec-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(spec.model_dump_json())
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp)
            raise
        self._last = spec
        log.info("spec snapshot written: %s", path.name)
        return path

    def at(self, ts_ns: int) -> SymbolSpec | None:
        """The spec in force at ``ts_ns``: the newest snapshot at or before it."""
        chosen = [p for t, p in self._snapshots() if t <= ts_ns]
        if not chosen:
            return None
        return SymbolSpec.model_validate_json(chosen[-1].read_text())
