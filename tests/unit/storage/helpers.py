"""Sample contract instances (picked from the shared contract samples)."""

from __future__ import annotations

from engine.contracts import AccountState, OrderIntent
from tests.unit.contracts.samples import ALL_SAMPLES, CID, POSITION, T0, WORKING

ACCOUNT = next(s for s in ALL_SAMPLES if isinstance(s, AccountState))
INTENT = next(s for s in ALL_SAMPLES if isinstance(s, OrderIntent))

__all__ = ["ACCOUNT", "CID", "INTENT", "POSITION", "T0", "WORKING"]
