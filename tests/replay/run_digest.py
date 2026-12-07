"""Print the replay digest for a fixed synthetic scenario (owner: qa-verifier).

Used by the cross-process determinism test: ``python -m tests.replay.run_digest stub 7``
under different ``PYTHONHASHSEED`` values must print the same digest.
"""

from __future__ import annotations

import asyncio
import sys

from engine.config import load_risk
from engine.contracts import RiskEngine
from tests.fakes.risk_adapter import make_risk_engine
from tests.fakes.ticks import synthetic_ticks
from tests.replay.components import FixedLotRisk, TickMomentum
from tests.replay.harness import ReplayResult, run_replay

N_TICKS = 1_500


def scenario(risk_kind: str, seed: int) -> ReplayResult:
    risk: RiskEngine = FixedLotRisk() if risk_kind == "stub" else make_risk_engine(load_risk())
    ticks = synthetic_ticks(seed=seed, n=N_TICKS, spread_jitter_points=10)
    return asyncio.run(run_replay(ticks, TickMomentum(), risk, seed=seed))


if __name__ == "__main__":
    print(scenario(sys.argv[1], int(sys.argv[2])).digest)
