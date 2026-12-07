"""momentum_v1: short-horizon momentum with a slower trend filter (owner: quant-research).

Pure (BRIEF §5.5, CONTRACTS §5): state in, signal out. No I/O, no clock, no randomness.
Parameters come from ``config/default.yaml`` -> ``strategies.momentum_v1.params``; every
field is required (no code defaults), so the YAML is the single source of truth.

Logic, evaluated on each CLOSED ``signal_tf`` bar (mid prices):
1. Volatility: ATR = mean true range over ``vol_lookback`` bars; sigma = sample stdev of
   bar-to-bar close changes over the same window.
2. Momentum: z = (close - close[mom_lookback bars ago]) / (sigma x sqrt(mom_lookback)).
3. Trend filter: the EMA(``trend_ema``) of ``trend_tf`` closes must be rising for a BUY and
   falling for a SELL.
4. Cost filter: skip when the current spread > ``max_spread_atr`` x ATR (the move the trade
   targets would be eaten by the spread).
5. Entry: |z| >= ``entry_z`` in the trend direction.
   - |z| >= ``market_z`` (a strong burst; waiting for a pullback would likely miss it):
     MARKET at the current ask/bid.
   - otherwise LIMIT, ``limit_offset_atr`` x ATR inside the mid and never above the bid for a
     buy (never below the ask for a sell), so it rests passively. It expires after ``ttl_ms``.
6. Protection, always attached: SL = max(``sl_atr`` x ATR, ``min_sl_spreads`` x spread) and
   TP = SL x ``tp_atr`` / ``sl_atr`` (constant reward-to-risk), both from the entry price.
7. ``cooldown_bars`` signal bars between signals. History resets after a data gap longer than
   ``max_gap_s`` (daily break, weekend), so ATR and momentum never straddle a closed market.

The strategy also watches ticks (``on_tick`` stores the latest quote, returns None), so MARKET
reference prices and the spread filter use the latest real bid/ask rather than the bar mid.
"""

from __future__ import annotations

import itertools
import math
from collections import deque
from decimal import Decimal
from statistics import stdev
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from engine.contracts import Bar, OrderType, Side, Signal, Tick
from engine.market_data.bars import timeframe_ns
from engine.strategies.base import BaseStrategy, build_signal, price_step, round_price

STRATEGY_ID = "momentum_v1"
NS_PER_S = 1_000_000_000


class MomentumV1Params(BaseModel):
    """``strategies.momentum_v1.params``. All fields required."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    signal_tf: str
    trend_tf: str
    mom_lookback: int = Field(ge=1)
    vol_lookback: int = Field(ge=5)
    trend_ema: int = Field(ge=2)
    entry_z: float = Field(gt=0)
    market_z: float = Field(gt=0)
    limit_offset_atr: Decimal = Field(ge=0)
    sl_atr: Decimal = Field(gt=0)
    tp_atr: Decimal = Field(gt=0)
    min_sl_spreads: Decimal = Field(ge=0)
    max_spread_atr: Decimal = Field(gt=0)
    ttl_ms: int = Field(gt=0)
    cooldown_bars: int = Field(ge=0)
    max_gap_s: int = Field(gt=0)

    @model_validator(mode="after")
    def _check(self) -> MomentumV1Params:
        timeframe_ns(self.signal_tf)
        timeframe_ns(self.trend_tf)
        if self.market_z < self.entry_z:
            raise ValueError("market_z must be >= entry_z")
        return self


class _Ema:
    def __init__(self, n: int) -> None:
        self.n = n
        self.alpha = 2.0 / (n + 1)
        self.value: float | None = None
        self.prev: float | None = None
        self.count = 0

    def reset(self) -> None:
        self.value = self.prev = None
        self.count = 0

    def update(self, x: float) -> None:
        self.prev = self.value
        self.value = x if self.value is None else self.value + self.alpha * (x - self.value)
        self.count += 1

    @property
    def direction(self) -> int:
        """+1 rising, -1 falling, 0 flat or not warmed up (needs ``n`` observations)."""
        if self.count < self.n or self.value is None or self.prev is None:
            return 0
        return (self.value > self.prev) - (self.value < self.prev)


class MomentumV1(BaseStrategy):
    def __init__(self, params: MomentumV1Params, digits: int) -> None:
        super().__init__(STRATEGY_ID)
        self.p = params
        # Startup check (main.py): every timeframe here must be in cfg.engine.timeframes.
        self.required_timeframes: tuple[str, ...] = tuple(
            dict.fromkeys((params.signal_tf, params.trend_tf))
        )
        self.digits = digits
        self._step = price_step(digits)
        self._sig_ns = timeframe_ns(params.signal_tf)
        self._trend_ns = timeframe_ns(params.trend_tf)
        keep = max(params.mom_lookback, params.vol_lookback) + 1
        self._closes: deque[Decimal] = deque(maxlen=keep)
        self._tr: deque[Decimal] = deque(maxlen=params.vol_lookback)
        self._last_sig_bar_ns: int | None = None
        self._last_trend_bar_ns: int | None = None
        self._ema = _Ema(params.trend_ema)
        self._bars_since_signal = params.cooldown_bars
        self._tick: Tick | None = None

    @classmethod
    def from_config(cls, params: dict[str, Any], digits: int) -> MomentumV1:
        return cls(MomentumV1Params.model_validate(params), digits)

    # ------------------------------------------------------------------ inputs

    def on_tick(self, tick: Tick) -> Signal | None:
        self._tick = tick
        return None

    def _gap(self, last_open_ns: int | None, bar: Bar, tf_ns: int) -> bool:
        return last_open_ns is not None and (
            bar.open_ts_ns - (last_open_ns + tf_ns) > self.p.max_gap_s * NS_PER_S
        )

    def _on_closed_bar(self, bar: Bar) -> Signal | None:
        if bar.tf == self.p.trend_tf and bar.tf != self.p.signal_tf:
            if self._gap(self._last_trend_bar_ns, bar, self._trend_ns):
                self._ema.reset()
            self._last_trend_bar_ns = bar.open_ts_ns
            self._ema.update(float(bar.c))
            return None
        if bar.tf != self.p.signal_tf:
            return None
        if bar.tf == self.p.trend_tf:  # same timeframe for both roles
            if self._gap(self._last_sig_bar_ns, bar, self._sig_ns):
                self._ema.reset()
            self._ema.update(float(bar.c))
        if self._gap(self._last_sig_bar_ns, bar, self._sig_ns):
            self._closes.clear()
            self._tr.clear()
        self._last_sig_bar_ns = bar.open_ts_ns
        prev_c = self._closes[-1] if self._closes else None
        tr = bar.h - bar.l if prev_c is None else max(bar.h, prev_c) - min(bar.l, prev_c)
        self._tr.append(tr)
        self._closes.append(bar.c)
        self._bars_since_signal += 1
        sig = self._decide(bar)
        if sig is not None:
            self._bars_since_signal = 0
        return sig

    # ------------------------------------------------------------------ decision

    def _decide(self, bar: Bar) -> Signal | None:
        p = self.p
        if len(self._tr) < p.vol_lookback or len(self._closes) <= p.mom_lookback:
            return None
        if self._bars_since_signal <= p.cooldown_bars:
            return None
        closes = list(self._closes)
        window = closes[-(p.vol_lookback + 1) :] if len(closes) > p.vol_lookback else closes
        diffs = [float(b - a) for a, b in itertools.pairwise(window)]
        if len(diffs) < 2:
            return None
        sigma = stdev(diffs)
        if sigma <= 0:
            return None
        z = float(closes[-1] - closes[-1 - p.mom_lookback]) / (sigma * math.sqrt(p.mom_lookback))
        trend = self._ema.direction
        if z >= p.entry_z and trend > 0:
            side = Side.BUY
        elif z <= -p.entry_z and trend < 0:
            side = Side.SELL
        else:
            return None

        atr = sum(self._tr, Decimal(0)) / len(self._tr)
        if atr <= 0:
            return None
        tick = self._tick
        bid = tick.bid if tick is not None else bar.c - bar.spread_avg / 2
        ask = tick.ask if tick is not None else bar.c + bar.spread_avg / 2
        spread = ask - bid
        if spread > p.max_spread_atr * atr:
            return None

        sl_dist = max(p.sl_atr * atr, p.min_sl_spreads * spread, self._step)
        tp_dist = sl_dist * p.tp_atr / p.sl_atr
        if abs(z) >= p.market_z:
            order_type = OrderType.MARKET
            ref = ask if side is Side.BUY else bid
        else:
            order_type = OrderType.LIMIT
            mid = (bid + ask) / 2
            offset = p.limit_offset_atr * atr
            if side is Side.BUY:
                ref = min(round_price(mid - offset, self.digits), bid)
            else:
                ref = max(round_price(mid + offset, self.digits), ask)
        return build_signal(
            strategy_id=self.strategy_id,
            ts_ns=bar.open_ts_ns + self._sig_ns,
            side=side,
            order_type=order_type,
            reference_price=ref,
            sl_distance=sl_dist,
            tp_distance=tp_dist,
            digits=self.digits,
            ttl_ms=p.ttl_ms,
            confidence=min(1.0, abs(z) / (2 * p.market_z)),
            reason=(
                f"momentum z={z:+.2f} ({p.mom_lookback}x{p.signal_tf}), ATR {atr:.3f}, "
                f"trend {'up' if trend > 0 else 'down'} (EMA{p.trend_ema} {p.trend_tf}), "
                f"spread {spread}"
            ),
        )
