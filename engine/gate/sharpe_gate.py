"""Sharpe gate and allocator (BRIEF §5.5). Pure and deterministic: no I/O, no clock.

Statistic (after costs): for each strategy, the last ``window_trades`` closed trades give
per-trade net returns

    r_i = pnl_net_i / (lots_i x entry_i)

i.e. net P&L per unit of notional (the constant contract size cancels in the ratio, so it
is not needed). ``rolling_sharpe = mean(r) / stdev(r)`` with the sample standard deviation
(n - 1). It is a **per-trade, non-annualised** Sharpe ratio; ``sharpe_threshold`` must be
set on the same basis. ``pnl_net`` already includes commission and swap, and the spread is
inside entry/exit, so the statistic is after costs (BRIEF §12).

Gate: a strategy is enabled only while it has at least ``min_trades`` trades in the window
**and** ``rolling_sharpe >= sharpe_threshold``. Otherwise its signals are shadow signals
(logged, not executed) when ``shadow_when_disabled``, or dropped.

Undefined Sharpe (fewer than 2 trades, or zero dispersion) means disabled (fail closed).
Trades with ``strategy_id is None`` cannot be attributed and are ignored.

Seeds (ADR-015): ``seed()`` adds backtest out-of-sample trades, flagged as seeds; ``update()``
adds real demo/live trades. Seeds must come first (``seed`` refuses once a strategy has a real
trade), so real trades push them out of the window oldest-first. ``GateStatus.seeded_trades``
counts the seeds still in the window.

Allocation: enabled strategies are ranked by Sharpe (desc, then id); with one direction
and concentration, only the top-ranked strategy owns the margin budget, so only its
signals may execute (``may_execute``).
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable
from decimal import Decimal
from enum import StrEnum

from engine.config import GateConfig
from engine.contracts import ClosedTrade, GateStatus

__all__ = ["SharpeGateImpl", "SignalRoute", "per_trade_return", "rolling_sharpe"]


class SignalRoute(StrEnum):
    EXECUTE = "execute"  # gated in and top-ranked
    SHADOW = "shadow"  # log as a shadow signal, do not execute
    DROP = "drop"  # disabled and shadow mode off


def per_trade_return(trade: ClosedTrade) -> Decimal | None:
    """Net P&L per unit of notional; None when the notional is not positive."""
    notional = trade.lots * trade.entry
    if notional <= 0:
        return None
    return trade.pnl_net / notional


def rolling_sharpe(returns: Iterable[Decimal]) -> Decimal | None:
    """Per-trade Sharpe ``mean / sample stdev``; None if undefined (n < 2 or stdev 0)."""
    rs = list(returns)
    n = len(rs)
    if n < 2:
        return None
    mean = sum(rs, Decimal(0)) / n
    var = sum(((r - mean) ** 2 for r in rs), Decimal(0)) / (n - 1)
    if var <= 0:
        return None
    return mean / var.sqrt()


class SharpeGateImpl:
    """Implements ``engine.contracts.SharpeGate``."""

    def __init__(self, config: GateConfig, strategy_ids: Iterable[str] = ()) -> None:
        self._cfg = config
        self._threshold = config.sharpe_threshold
        # per strategy: (net per-notional return, is_seed), oldest first
        self._windows: dict[str, deque[tuple[Decimal, bool]]] = {}
        for sid in strategy_ids:
            self._window(sid)

    def _window(self, strategy_id: str) -> deque[tuple[Decimal, bool]]:
        w = self._windows.get(strategy_id)
        if w is None:
            w = deque(maxlen=self._cfg.window_trades)
            self._windows[strategy_id] = w
        return w

    def _returns(self, strategy_id: str) -> list[Decimal] | None:
        w = self._windows.get(strategy_id)
        return None if w is None else [r for r, _ in w]

    def _add(self, trade: ClosedTrade, *, is_seed: bool) -> None:
        if trade.strategy_id is None:
            return
        r = per_trade_return(trade)
        if r is None:
            return
        self._window(trade.strategy_id).append((r, is_seed))

    # ------------------------------------------------------------------ protocol

    def update(self, trade: ClosedTrade) -> None:
        """Add one real closed trade (demo or live)."""
        self._add(trade, is_seed=False)

    def is_enabled(self, strategy_id: str) -> bool:
        w = self._windows.get(strategy_id)
        if w is None or len(w) < self._cfg.min_trades:
            return False
        s = rolling_sharpe(r for r, _ in w)
        return s is not None and s >= self._threshold

    def ranking(self) -> list[tuple[str, float]]:
        """Enabled strategies only, best first (ties by strategy id)."""
        ranked: list[tuple[str, Decimal]] = []
        for sid in sorted(self._windows):
            if self.is_enabled(sid):
                s = rolling_sharpe(r for r, _ in self._windows[sid])
                if s is not None:
                    ranked.append((sid, s))
        ranked.sort(key=lambda x: (-x[1], x[0]))
        return [(sid, float(s)) for sid, s in ranked]

    # ------------------------------------------------------------------ helpers

    def seed(self, trades: Iterable[ClosedTrade]) -> None:
        """Seed from backtest out-of-sample trades, oldest first (ADR-015). Call at startup,
        before ``update`` replays any real trade of the same strategy; otherwise seeds would
        sit newer than real trades and outlive them in the window, so this raises."""
        for t in trades:
            if t.strategy_id is not None and self.real_trades(t.strategy_id) > 0:
                raise ValueError(
                    f"seed() after real trades for {t.strategy_id!r}: seed before update()"
                )
            self._add(t, is_seed=True)

    def sharpe(self, strategy_id: str) -> Decimal | None:
        rs = self._returns(strategy_id)
        return None if rs is None else rolling_sharpe(rs)

    def seeded_trades(self, strategy_id: str) -> int:
        """Backtest seeds still in the rolling window."""
        w = self._windows.get(strategy_id)
        return 0 if w is None else sum(1 for _, is_seed in w if is_seed)

    def real_trades(self, strategy_id: str) -> int:
        """Real demo/live trades in the rolling window."""
        return self.n_trades(strategy_id) - self.seeded_trades(strategy_id)

    def n_trades(self, strategy_id: str) -> int:
        w = self._windows.get(strategy_id)
        return 0 if w is None else len(w)

    def top(self) -> str | None:
        r = self.ranking()
        return r[0][0] if r else None

    def may_execute(self, strategy_id: str) -> bool:
        """Enabled and top-ranked: this strategy owns the margin budget."""
        return self.is_enabled(strategy_id) and self.top() == strategy_id

    def route(self, strategy_id: str) -> SignalRoute:
        if self.may_execute(strategy_id):
            return SignalRoute.EXECUTE
        return SignalRoute.SHADOW if self._cfg.shadow_when_disabled else SignalRoute.DROP

    def status(self, strategy_id: str, ts_ns: int) -> GateStatus:
        """Payload for the ``gate`` bus topic."""
        s = self.sharpe(strategy_id)
        ranks = {sid: i + 1 for i, (sid, _) in enumerate(self.ranking())}
        return GateStatus(
            strategy_id=strategy_id,
            enabled=self.is_enabled(strategy_id),
            rolling_sharpe=None if s is None else float(s),
            n_trades=self.n_trades(strategy_id),
            threshold=float(self._threshold),
            min_trades=self._cfg.min_trades,
            rank=ranks.get(strategy_id),
            ts_ns=ts_ns,
            seeded_trades=self.seeded_trades(strategy_id),
        )
