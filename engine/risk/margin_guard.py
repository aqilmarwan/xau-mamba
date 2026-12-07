"""Margin-level guard (BRIEF §5.3): act before the broker's 50% Smart Stop Out.

* level < ``block_entries_below_pct`` (100%): no new entries, warn.
* level < ``close_worst_below_pct`` (70%): close the worst position (one per evaluation;
  if the level is still below 70% on the next evaluation the next worst is closed).

``margin_level_pct is None`` means no margin is in use (no positions): nothing to guard.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum

from engine.config import MarginGuardConfig
from engine.contracts import AccountState, Position
from engine.risk._common import CheckResult, fmt_level, fmt_money

__all__ = [
    "MarginGuardResult",
    "MarginZone",
    "check_margin_level",
    "margin_guard",
    "worst_position",
]


class MarginZone(StrEnum):
    OK = "ok"
    WARN = "warn"  # entries blocked
    CLOSE = "close"  # entries blocked and the worst position is closed


@dataclass(frozen=True, slots=True)
class MarginGuardResult:
    zone: MarginZone
    close_position_id: int | None
    message: str


def worst_position(positions: Sequence[Position]) -> Position | None:
    """Lowest unrealised P&L; ties broken by larger volume, then lower position id."""
    if not positions:
        return None
    return min(positions, key=lambda p: (p.unrealized_pnl, -p.lots, p.position_id))


def margin_guard(
    account: AccountState, positions: Sequence[Position], cfg: MarginGuardConfig
) -> MarginGuardResult:
    level = account.margin_level_pct
    if level is None:
        return MarginGuardResult(MarginZone.OK, None, "margin level n/a (no margin in use)")
    if level < cfg.close_worst_below_pct:
        worst = worst_position(positions)
        if worst is None:
            return MarginGuardResult(
                MarginZone.CLOSE,
                None,
                f"margin level {fmt_level(level)}% < {fmt_level(cfg.close_worst_below_pct)}% "
                "but no positions reported: close all",
            )
        return MarginGuardResult(
            MarginZone.CLOSE,
            worst.position_id,
            f"margin level {fmt_level(level)}% < {fmt_level(cfg.close_worst_below_pct)}%: "
            f"closing worst position {worst.position_id} (pnl {fmt_money(worst.unrealized_pnl)})",
        )
    if level < cfg.block_entries_below_pct:
        return MarginGuardResult(
            MarginZone.WARN,
            None,
            f"margin level {fmt_level(level)}% < {fmt_level(cfg.block_entries_below_pct)}%: "
            "entries blocked",
        )
    return MarginGuardResult(MarginZone.OK, None, f"margin level {fmt_level(level)}%")


def check_margin_level(account: AccountState, cfg: MarginGuardConfig) -> CheckResult:
    level = account.margin_level_pct
    if level is not None and level < cfg.block_entries_below_pct:
        return CheckResult(
            "margin_level",
            False,
            f"block: margin level {fmt_level(level)}% < {fmt_level(cfg.block_entries_below_pct)}%",
        )
    shown = "n/a" if level is None else f"{fmt_level(level)}%"
    return CheckResult("margin_level", True, f"margin level {shown}")
