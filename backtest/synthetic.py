"""Synthetic bid/ask tick generator (owner: quant-research).

SYNTHETIC DATA. Nothing here describes the real XAUUSD market or IC Markets' feed. It exists
so the backtester can be built and tested before recorded ticks exist. Results on synthetic
data say nothing about whether a strategy makes money.

Model:
- **Regime switching.** A Markov chain over regimes, stepped once per minute. Each regime has a
  drift and volatility (USD per oz per second / per sqrt-second), a tick arrival rate (Poisson,
  per second) and a spread multiplier.
- **Mid price.** Arithmetic Brownian motion between ticks:
  ``dmid = drift·dt + vol·mult·sqrt(dt)·z``. ``dt`` is capped at ``max_gap_dt_s`` across closed
  periods, so weekends and daily breaks produce realistic-size gaps rather than huge ones.
- **Sessions.** Ticks only occur inside ``schedule`` (weekly intervals, seconds from Sunday
  00:00 UTC). An empty schedule means 24/7.
- **Spread widening.** The spread ramps up linearly to ``edge_spread_mult`` x normal within
  ``edge_minutes`` of every session open and close (the daily break), and is multiplied by
  ``news_spread_mult`` (with volatility x ``news_vol_mult`` and a price jump) around each news
  time. Spreads have lognormal noise and are at least one price step.
- **Receive time.** ``recv_ts_ns = ts_ns + recv_latency_ms + U(0, recv_jitter_ms)``.

Deterministic: same config (including ``seed``) gives identical arrays.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np
import numpy.typing as npt

from backtest.data import TickArrays
from engine.contracts import SessionInterval

WEEK_S = 7 * 86_400
SUNDAY_EPOCH_OFFSET_S = 3 * 86_400  # 1970-01-04 00:00 UTC was a Sunday
NS = 1_000_000_000

F64 = npt.NDArray[np.float64]
I64 = npt.NDArray[np.int64]
B = npt.NDArray[np.bool_]


@dataclass(frozen=True, slots=True)
class Regime:
    name: str
    drift_per_s: float  # USD per oz per second
    vol_per_sqrt_s: float  # USD per oz per sqrt(second)
    tick_rate_hz: float  # mean ticks per second
    spread_mult: float = 1.0


SYNTHETIC_REGIMES: tuple[Regime, ...] = (
    Regime("quiet", 0.0, 0.04, 2.0, 1.0),
    Regime("trend_up", 0.003, 0.05, 3.0, 1.0),
    Regime("trend_down", -0.003, 0.05, 3.0, 1.0),
    Regime("volatile", 0.0, 0.12, 5.0, 1.8),
)
"""Synthetic regimes. Magnitudes are only loosely gold-like (daily sd of order 10-30 USD)."""


@dataclass(frozen=True, slots=True)
class SyntheticConfig:
    start_ns: int
    days: int
    seed: int = 0
    digits: int = 2
    start_price: float = 2000.0
    base_spread: float = 0.15
    spread_noise_sigma: float = 0.25
    regimes: tuple[Regime, ...] = SYNTHETIC_REGIMES
    regime_mean_minutes: float = 30.0
    schedule: tuple[SessionInterval, ...] = ()
    edge_minutes: float = 10.0
    edge_spread_mult: float = 8.0
    edge_vol_mult: float = 2.0
    news_ns: tuple[int, ...] = ()
    news_pre_s: int = 60
    news_post_s: int = 300
    news_spread_mult: float = 5.0
    news_vol_mult: float = 4.0
    news_rate_mult: float = 2.0
    news_jump_sd: float = 3.0
    max_gap_dt_s: float = 3_600.0
    recv_latency_ms: float = 95.0
    recv_jitter_ms: float = 10.0

    def __post_init__(self) -> None:
        if self.days <= 0:
            raise ValueError("days must be positive")
        if not self.regimes:
            raise ValueError("need at least one regime")
        if self.regime_mean_minutes < 1:
            raise ValueError("regime_mean_minutes must be >= 1")
        if self.base_spread <= 0 or self.start_price <= 0:
            raise ValueError("base_spread and start_price must be positive")


def week_seconds(ts_s: I64) -> I64:
    """Seconds since the most recent Sunday 00:00 UTC."""
    return np.asarray((ts_s - SUNDAY_EPOCH_OFFSET_S) % WEEK_S, dtype=np.int64)


def in_session(ts_s: I64, schedule: Sequence[SessionInterval]) -> B:
    if not schedule:
        return np.ones(len(ts_s), dtype=np.bool_)
    ws = week_seconds(ts_s)
    mask = np.zeros(len(ts_s), dtype=np.bool_)
    for iv in schedule:
        if iv.start_s <= iv.end_s:
            mask |= (ws >= iv.start_s) & (ws < iv.end_s)
        else:  # wraps past the end of the week
            mask |= (ws >= iv.start_s) | (ws < iv.end_s)
    return mask


def seconds_to_session_edge(ts_s: I64, schedule: Sequence[SessionInterval]) -> F64:
    """Circular distance (s) to the nearest session open or close; +inf for a 24/7 schedule."""
    out = np.full(len(ts_s), np.inf)
    if not schedule:
        return out
    ws = week_seconds(ts_s).astype(np.float64)
    for iv in schedule:
        for edge in (iv.start_s, iv.end_s):
            d = np.abs(ws - edge)
            d = np.minimum(d, WEEK_S - d)
            out = np.minimum(out, d)
    return out


def daily_break_schedule(break_start_s: int, break_len_s: int) -> tuple[SessionInterval, ...]:
    """SYNTHETIC weekly schedule: trading from Sunday at the end of the break until Friday at
    the start of the break, with a daily break of ``break_len_s`` starting at
    ``break_start_s`` seconds after 00:00 UTC each weekday. Not the broker's schedule."""
    if not (0 <= break_start_s < 86_400 and 0 < break_len_s < 86_400):
        raise ValueError("bad break definition")
    intervals = []
    for day in range(5):  # sessions open Sun..Thu evening, close Mon..Fri
        start = day * 86_400 + break_start_s + break_len_s
        end = (day + 1) * 86_400 + break_start_s
        intervals.append(SessionInterval(start_s=start % WEEK_S, end_s=end % WEEK_S))
    return tuple(intervals)


def _regime_path(rng: np.random.Generator, n_minutes: int, cfg: SyntheticConfig, first: int) -> I64:
    k = len(cfg.regimes)
    p_switch = 1.0 / cfg.regime_mean_minutes
    switches = rng.random(n_minutes) < p_switch
    draws = rng.integers(0, max(k - 1, 1), size=n_minutes)
    path = np.empty(n_minutes, dtype=np.int64)
    cur = first
    for i in range(n_minutes):
        if switches[i] and k > 1:
            nxt = int(draws[i])
            cur = nxt if nxt < cur else nxt + 1  # uniform over the other regimes
        path[i] = cur
    return path


def generate_ticks(cfg: SyntheticConfig) -> TickArrays:
    """Generate ``cfg.days`` calendar days of synthetic ticks starting at ``cfg.start_ns``.

    Generated one day at a time (bounded memory); price, regime and time carry over."""
    rng = np.random.default_rng(cfg.seed)
    state = _State(mid=cfg.start_price, regime=0, last_ts=None)
    parts: list[TickArrays] = []
    day0 = cfg.start_ns // NS
    for d in range(cfg.days):
        part = _generate_day(rng, cfg, day0 + d * 86_400, state)
        if part is not None:
            parts.append(part)
    if not parts:
        raise ValueError("no ticks generated (closed schedule or zero rates)")
    return TickArrays.concat(parts)


@dataclass(slots=True)
class _State:
    mid: float
    regime: int
    last_ts: int | None


def _generate_day(
    rng: np.random.Generator, cfg: SyntheticConfig, start_s: int, st: _State
) -> TickArrays | None:
    scale = 10**cfg.digits
    drift = np.array([r.drift_per_s for r in cfg.regimes])
    vol = np.array([r.vol_per_sqrt_s for r in cfg.regimes])
    rate = np.array([r.tick_rate_hz for r in cfg.regimes])
    smult = np.array([r.spread_mult for r in cfg.regimes])

    n_sec = 86_400
    secs = np.arange(start_s, start_s + n_sec, dtype=np.int64)
    open_mask = in_session(secs, cfg.schedule)
    regimes_min = _regime_path(rng, n_sec // 60, cfg, first=st.regime)
    st.regime = int(regimes_min[-1])
    reg_sec = regimes_min[(secs - start_s) // 60]

    in_news = np.zeros(n_sec, dtype=np.bool_)
    news_here = [t for t in cfg.news_ns if start_s * NS - cfg.news_post_s * NS <= t]
    news_here = [t for t in news_here if t < (start_s + n_sec + cfg.news_pre_s) * NS]
    for t_ns in news_here:
        t = t_ns // NS
        lo = int(np.searchsorted(secs, t - cfg.news_pre_s, "left"))
        hi = int(np.searchsorted(secs, t + cfg.news_post_s, "right"))
        in_news[lo:hi] = True

    lam = rate[reg_sec] * np.where(in_news, cfg.news_rate_mult, 1.0)
    counts = np.where(open_mask, rng.poisson(lam), 0).astype(np.int64)
    total = int(counts.sum())
    if total == 0:
        return None

    sec_t = np.repeat(secs, counts)
    ts = np.sort(sec_t * NS + rng.integers(0, NS, size=total))
    reg_t = np.repeat(reg_sec, counts)
    news_t = np.repeat(in_news, counts)
    edge_d = seconds_to_session_edge(ts // NS, cfg.schedule)
    if cfg.edge_minutes > 0:
        edge_w = np.clip(1.0 - edge_d / (cfg.edge_minutes * 60.0), 0.0, 1.0)
    else:
        edge_w = np.zeros(total)

    dt = np.empty(total)
    first_dt = (ts[0] - st.last_ts) / NS if st.last_ts is not None else 1.0
    dt[0] = first_dt
    dt[1:] = np.diff(ts) / NS
    dt = np.clip(dt, 1e-6, cfg.max_gap_dt_s)
    vol_mult = (1.0 + (cfg.edge_vol_mult - 1.0) * edge_w) * np.where(news_t, cfg.news_vol_mult, 1.0)
    incr = drift[reg_t] * dt + vol[reg_t] * vol_mult * np.sqrt(dt) * rng.standard_normal(total)
    for t_ns in news_here:
        j = int(np.searchsorted(ts, t_ns, "left"))
        # The jump lands on the first tick at/after the news time (once, across chunks).
        first_after = j > 0 or st.last_ts is None or st.last_ts < t_ns
        if j < total and first_after:
            incr[j] += cfg.news_jump_sd * rng.standard_normal()
    mid = np.maximum(st.mid + np.cumsum(incr), 1.0)
    st.mid = float(mid[-1])
    st.last_ts = int(ts[-1])

    spread = (
        cfg.base_spread
        * smult[reg_t]
        * (1.0 + (cfg.edge_spread_mult - 1.0) * edge_w)
        * np.where(news_t, cfg.news_spread_mult, 1.0)
        * rng.lognormal(0.0, cfg.spread_noise_sigma, size=total)
    )
    spread_pts = np.maximum(1, np.rint(spread * scale)).astype(np.int64)
    bid_pts = np.maximum(np.floor(mid * scale - spread_pts / 2.0).astype(np.int64), 1)
    ask_pts = bid_pts + spread_pts

    jitter_ns = int(cfg.recv_jitter_ms * 1e6)
    recv = ts + int(cfg.recv_latency_ms * 1e6) + rng.integers(0, jitter_ns + 1, size=total)
    return TickArrays(ts.astype(np.int64), recv.astype(np.int64), bid_pts, ask_pts, cfg.digits)
