"""Replay determinism (owner: qa-verifier, T1.20). BRIEF §11: same recorded ticks -> the
same decisions and orders on every run; also across processes and from Parquet."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from engine.storage.parquet_store import read_ticks, write_ticks
from tests.fakes.ticks import synthetic_ticks
from tests.replay.components import FixedLotRisk, TickMomentum
from tests.replay.harness import run_replay
from tests.replay.run_digest import N_TICKS, scenario

REPO_ROOT = Path(__file__).resolve().parents[2]
RISK_KINDS = ["stub", "real"]


@pytest.mark.parametrize("risk_kind", RISK_KINDS)
def test_same_ticks_give_identical_decisions_and_orders(risk_kind: str) -> None:
    a = scenario(risk_kind, seed=7)
    b = scenario(risk_kind, seed=7)
    assert a.canonical_json() == b.canonical_json()
    assert a.digest == b.digest
    # Non-trivial: the scenario actually signals, decides, orders, fills and closes.
    assert a.kinds("signal")
    assert a.kinds("decision")
    assert a.kinds("intent"), "no order was placed: the determinism check would be vacuous"
    assert any(r["state"] == "FILLED" for r in a.kinds("report"))
    assert a.kinds("closed_trades")[0], "no trade closed"


@pytest.mark.parametrize("risk_kind", RISK_KINDS)
def test_every_order_is_protected_and_nothing_is_resent(risk_kind: str) -> None:
    r = scenario(risk_kind, seed=7)
    for intent in r.kinds("intent"):
        assert intent["sl"]
        assert intent["tp"]
    assert r.violations == []
    assert r.stop_outs == 0


def test_different_ticks_give_a_different_digest() -> None:
    assert scenario("stub", seed=7).digest != scenario("stub", seed=8).digest


@pytest.mark.parametrize("risk_kind", RISK_KINDS)
def test_digest_is_stable_across_processes_and_hash_seeds(risk_kind: str) -> None:
    """Catches set/dict-order or id()-based nondeterminism in strategy or risk code."""
    digests = set()
    for hash_seed in ("0", "12345"):
        env = {**os.environ, "PYTHONHASHSEED": hash_seed}
        out = subprocess.run(
            [sys.executable, "-m", "tests.replay.run_digest", risk_kind, "7"],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=True,
            timeout=120,
        )
        digests.add(out.stdout.strip())
    digests.add(scenario(risk_kind, seed=7).digest)
    assert len(digests) == 1, digests


async def test_parquet_recorded_ticks_replay_like_in_memory(tmp_path: Path) -> None:
    """Recorded ticks (CONTRACTS §8 Parquet, decimal128) give the same replay."""
    ticks = synthetic_ticks(seed=11, n=N_TICKS, spread_jitter_points=10)
    write_ticks(tmp_path, "XAUUSD", ticks)
    loaded = read_ticks(tmp_path, "XAUUSD")
    assert loaded == ticks
    mem = await run_replay(ticks, TickMomentum(), FixedLotRisk(), seed=11)
    disk = await run_replay(loaded, TickMomentum(), FixedLotRisk(), seed=11)
    assert mem.kinds("intent")
    assert mem.digest == disk.digest


async def test_client_order_ids_follow_the_seed_not_the_clock() -> None:
    ticks = synthetic_ticks(seed=3, n=600)
    a = await run_replay(ticks, TickMomentum(), FixedLotRisk(), seed=3)
    b = await run_replay(ticks, TickMomentum(), FixedLotRisk(), seed=4)
    ids_a = [i["client_order_id"] for i in a.kinds("intent")]
    ids_b = [i["client_order_id"] for i in b.kinds("intent")]
    assert ids_a
    assert ids_a != ids_b  # ids derive from the seed
    assert [d for d in a.kinds("decision")] == [d for d in b.kinds("decision")]
