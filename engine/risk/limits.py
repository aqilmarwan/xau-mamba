"""Loss limits (BRIEF §5.2). Pure functions; the latching (kill, day lock) lives in
``engine.risk.engine.DefaultRiskEngine``.

All limits use *equity* (balance plus unrealised P&L), so a limit crossed in the middle of a
trade triggers immediately, not only when the trade closes. Thresholds are inclusive: a
loss of exactly the limit triggers.

| Rule              | Breach when                                   | Action               |
|-------------------|-----------------------------------------------|----------------------|
| daily loss        | (day_start_equity - equity) / day_start >= 25% | close all, day lock |
| consecutive losses| last N closed trades today all have pnl_net<=0| cooldown 30 min      |
| trailing drawdown | (peak - equity) / peak >= 40%                 | KILL                 |
| hard loss         | (start_capital - equity) / start >= 50%       | KILL                 |

A non-positive reference (day start, peak, start capital) counts as a breach: fail closed.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from engine.contracts import AccountState, ClosedTrade
from engine.risk._common import NS_PER_MIN, CheckResult, fmt_money, fmt_pct, fmt_ts

__all__ = [
    "LimitBreach",
    "check_cooldown",
    "check_daily_loss",
    "check_hard_loss",
    "check_kill",
    "check_trailing_drawdown",
    "cooldown_until_ns",
    "daily_loss",
    "hard_loss",
    "loss_streak",
    "merge_streak_history",
    "trailing_drawdown",
]


@dataclass(frozen=True, slots=True)
class LimitBreach:
    """Result of one drawdown rule. ``message`` is formatted only when read (hot path)."""

    breached: bool
    loss_fraction: Decimal | None  # None when the reference is not positive
    label: str
    reference_label: str
    reference: Decimal
    equity: Decimal
    limit: Decimal

    @property
    def message(self) -> str:
        if self.loss_fraction is None:
            return (
                f"{self.label}: {self.reference_label} {fmt_money(self.reference)} <= 0 "
                "(fail closed)"
            )
        rel = ">=" if self.breached else "<"
        return (
            f"{self.label} {fmt_pct(self.loss_fraction)}% {rel} limit {fmt_pct(self.limit)}% "
            f"(equity {fmt_money(self.equity)}, {self.reference_label} "
            f"{fmt_money(self.reference)})"
        )


def _drawdown(
    label: str, reference_label: str, reference: Decimal, equity: Decimal, limit: Decimal
) -> LimitBreach:
    if reference <= 0:
        return LimitBreach(True, None, label, reference_label, reference, equity, limit)
    frac = (reference - equity) / reference
    return LimitBreach(frac >= limit, frac, label, reference_label, reference, equity, limit)


def daily_loss(account: AccountState, limit_pct: Decimal) -> LimitBreach:
    return _drawdown(
        "daily loss", "day start equity", account.day_start_equity, account.equity, limit_pct
    )


def trailing_drawdown(account: AccountState, limit_pct: Decimal) -> LimitBreach:
    # A peak below current equity is stale; the higher value is the conservative peak.
    peak = max(account.peak_equity, account.equity)
    return _drawdown("trailing drawdown", "peak", peak, account.equity, limit_pct)


def hard_loss(account: AccountState, limit_pct: Decimal) -> LimitBreach:
    return _drawdown("hard loss", "start capital", account.start_capital, account.equity, limit_pct)


def loss_streak(trades: Sequence[ClosedTrade]) -> int:
    """Number of trailing consecutive non-winning trades (``pnl_net <= 0``), in close order."""
    ordered = sorted(trades, key=lambda t: (t.closed_ts_ns, t.position_id))
    n = 0
    for t in reversed(ordered):
        if t.pnl_net <= 0:
            n += 1
        else:
            break
    return n


def merge_streak_history(
    history: Sequence[ClosedTrade], new: Sequence[ClosedTrade], max_len: int = 1000
) -> tuple[ClosedTrade, ...]:
    """Merge closed trades into a bounded history that preserves the trailing loss streak
    across trading days (BRIEF §5.2 has no daily reset).

    Trades are de-duplicated by ``(position_id, closed_ts_ns)`` and kept in close order.
    Only the latest win and the trades after it are retained: nothing before the latest
    win can affect the streak, and keeping the win itself makes a late-arriving older
    trade sort before it and drop out.

    The result is capped at the newest ``max_len`` trades (review R-6). Callers must pass
    ``max_len >= consecutive_losses``, so a capped run of losses still reaches the limit.
    """
    if max_len < 1:
        raise ValueError(f"max_len must be >= 1, got {max_len}")
    merged: dict[tuple[int, int], ClosedTrade] = {
        (t.position_id, t.closed_ts_ns): t for t in (*history, *new)
    }
    ordered = sorted(merged.values(), key=lambda t: (t.closed_ts_ns, t.position_id))
    last_win = max((i for i, t in enumerate(ordered) if t.pnl_net > 0), default=0)
    return tuple(ordered[last_win:][-max_len:])


def cooldown_until_ns(
    trades: Sequence[ClosedTrade], consecutive_losses: int, cooldown_minutes: int
) -> int | None:
    """End of the cooldown started by the latest loss, if the trailing streak is >= N.

    Every further loss while the streak stays >= N restarts the cooldown (conservative).
    """
    if not trades or loss_streak(trades) < consecutive_losses:
        return None
    last = max(trades, key=lambda t: (t.closed_ts_ns, t.position_id))
    return last.closed_ts_ns + cooldown_minutes * NS_PER_MIN


# --------------------------------------------------------------------------- checks


def check_kill(killed: bool, reason: str | None) -> CheckResult:
    if killed:
        return CheckResult("kill_switch", False, f"block: kill switch active ({reason})")
    return CheckResult("kill_switch", True, "kill switch clear")


def check_daily_loss(
    account: AccountState, limit_pct: Decimal, lock_until_ns: int | None, now_ns: int
) -> CheckResult:
    if lock_until_ns is not None and now_ns < lock_until_ns:
        return CheckResult(
            "daily_loss_limit",
            False,
            f"block: daily loss limit hit, no entries until {fmt_ts(lock_until_ns)}",
        )
    b = daily_loss(account, limit_pct)
    return CheckResult(
        "daily_loss_limit", not b.breached, ("block: " if b.breached else "") + b.message
    )


def check_trailing_drawdown(account: AccountState, limit_pct: Decimal) -> CheckResult:
    b = trailing_drawdown(account, limit_pct)
    return CheckResult(
        "trailing_drawdown", not b.breached, ("block: " if b.breached else "") + b.message
    )


def check_hard_loss(account: AccountState, limit_pct: Decimal) -> CheckResult:
    b = hard_loss(account, limit_pct)
    return CheckResult("hard_loss", not b.breached, ("block: " if b.breached else "") + b.message)


def check_cooldown(cooldown_until: int | None, now_ns: int) -> CheckResult:
    if cooldown_until is not None and now_ns < cooldown_until:
        left_s = (cooldown_until - now_ns) // 1_000_000_000
        return CheckResult("cooldown", False, f"block: consecutive-loss cooldown, {left_s} s left")
    return CheckResult("cooldown", True, "no cooldown")
