"""Synthetic tick generator and Parquet tick I/O."""

from __future__ import annotations

from decimal import Decimal as D
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from backtest.data import TickArrays, read_ticks_parquet, write_ticks_parquet
from backtest.synthetic import (
    SYNTHETIC_REGIMES,
    Regime,
    SyntheticConfig,
    _regime_path,
    generate_ticks,
    in_session,
    seconds_to_session_edge,
)
from tests.unit.backtest.conftest import BREAK, T0, S


def cfg(**kw: object) -> SyntheticConfig:
    base: dict[str, object] = {"start_ns": T0, "days": 2, "seed": 4, "schedule": BREAK}
    base.update(kw)
    return SyntheticConfig(**base)  # type: ignore[arg-type]


@pytest.fixture(scope="module")
def two_days() -> TickArrays:
    return generate_ticks(cfg())


def test_deterministic_per_seed(two_days: TickArrays) -> None:
    again = generate_ticks(cfg())
    assert again.fingerprint() == two_days.fingerprint()
    assert generate_ticks(cfg(seed=5)).fingerprint() != two_days.fingerprint()


def test_valid_quotes_and_receive_times(two_days: TickArrays) -> None:
    assert np.all(two_days.ask_pts > two_days.bid_pts)  # spread >= 1 step
    lag = two_days.recv_ts_ns - two_days.ts_ns
    assert lag.min() >= 95_000_000
    assert lag.max() <= 105_000_000
    assert np.all(np.diff(two_days.ts_ns) >= 0)


def test_no_ticks_in_daily_break(two_days: TickArrays) -> None:
    secs = two_days.ts_ns // S
    assert in_session(secs, BREAK).all()
    tod = secs % 86_400
    assert not np.any((tod >= 21 * 3600) & (tod < 22 * 3600))


def test_spread_widens_near_daily_break(two_days: TickArrays) -> None:
    spread = (two_days.ask_pts - two_days.bid_pts).astype(float)
    d = seconds_to_session_edge(two_days.ts_ns // S, BREAK)
    near = spread[d < 120].mean()
    far = spread[d > 3600].mean()
    assert near > 3 * far


def test_news_widens_spread_and_jumps() -> None:
    news = T0 + 10 * 3600 * S
    t = generate_ticks(cfg(days=1, news_ns=(news,), news_jump_sd=10.0))
    spread = (t.ask_pts - t.bid_pts).astype(float)
    win = (t.ts_ns >= news - 60 * S) & (t.ts_ns <= news + 300 * S)
    quiet = (t.ts_ns >= news - 7200 * S) & (t.ts_ns < news - 3600 * S)
    assert spread[win].mean() > 3 * spread[quiet].mean()


def test_regime_switching_visits_every_regime() -> None:
    rng = np.random.default_rng(0)
    path = _regime_path(rng, 10_000, cfg(regime_mean_minutes=20), first=0)
    assert set(path.tolist()) == {0, 1, 2, 3}
    switches = int(np.count_nonzero(np.diff(path)))
    assert 300 < switches < 700  # ~ 10_000 / 20


def test_regime_tick_rates_differ() -> None:
    slow, fast = Regime("slow", 0, 0.05, 0.5), Regime("fast", 0, 0.05, 8.0)
    n_slow = len(generate_ticks(cfg(days=1, regimes=(slow,), schedule=())))
    n_fast = len(generate_ticks(cfg(days=1, regimes=(fast,), schedule=())))
    assert n_fast > 10 * n_slow


def test_price_continuous_across_day_chunks() -> None:
    t = generate_ticks(cfg(days=2, schedule=()))
    j = int(np.searchsorted(t.ts_ns, T0 + 86_400 * S))
    jump = abs(int(t.bid_pts[j]) - int(t.bid_pts[j - 1]))
    assert jump < 500  # < 5.00 USD across the chunk boundary


class TestParquet:
    def test_round_trip(self, tmp_path: Path) -> None:
        slow = tuple(Regime(r.name, 0.0, 0.05, 0.05) for r in SYNTHETIC_REGIMES)
        two_days = generate_ticks(cfg(regimes=slow))  # ~4k ticks over 2 UTC dates
        files = write_ticks_parquet(two_days, tmp_path, "SYNTH")
        assert [f.parent.name for f in files] == ["date=2026-01-05", "date=2026-01-06"]
        back = read_ticks_parquet(tmp_path, "SYNTH", digits=2)
        assert back.fingerprint() == two_days.fingerprint()
        first = next(back.iter_ticks())
        assert first.bid == D(int(two_days.bid_pts[0])).scaleb(-2)

    def test_reads_float_columns_onto_grid(self, tmp_path: Path) -> None:
        d = tmp_path / "SYNTH" / "date=2026-01-05"
        d.mkdir(parents=True)
        pq.write_table(
            pa.table(
                {
                    "ts_ns": [T0 + 2, T0 + 1],
                    "recv_ts_ns": [T0 + 3, T0 + 2],
                    "bid": [2000.1, 2000.07],
                    "ask": [2000.3, 2000.29],
                }
            ),
            d / "x.parquet",
        )
        t = read_ticks_parquet(tmp_path, "SYNTH", digits=2)
        assert t.ts_ns.tolist() == [T0 + 1, T0 + 2]  # sorted
        assert t.bid_pts.tolist() == [200007, 200010]

    def test_off_grid_decimal_string_rejected(self, tmp_path: Path) -> None:
        d = tmp_path / "SYNTH" / "date=2026-01-05"
        d.mkdir(parents=True)
        pq.write_table(
            pa.table({"ts_ns": [T0], "recv_ts_ns": [T0], "bid": ["2000.001"], "ask": ["2000.2"]}),
            d / "x.parquet",
        )
        with pytest.raises(ValueError, match="grid"):
            read_ticks_parquet(tmp_path, "SYNTH", digits=2)

    def test_missing_data(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError):
            read_ticks_parquet(tmp_path, "NOPE", digits=2)
