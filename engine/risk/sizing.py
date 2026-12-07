"""Position sizing (BRIEF §5.1). Pure functions, Decimal throughout.

Mode A ``full_margin_compound``:
    margin_budget  = equity x margin_usage                 (recomputed before every entry)
    tranche_margin = margin_budget x tranches[i]           (i = number of open positions)
    allocation     = min(tranche_margin, margin_budget - margin_used)
    volume         = largest multiple of step whose estimated margin <= allocation
An add (i >= 1) is allowed only if every open position is in profit and its SL is at
breakeven or better (``add_on_allowed``).

Mode B ``fixed_fractional``:
    volume = largest multiple of step with
        loss_at_sl(volume)      <= equity x risk_per_trade_pct
        notional(volume)        <= equity x max_effective_leverage
        estimated margin        <= margin_budget - margin_used   (conservative: same cap as A)

Margin estimate (conservative): the larger of
  * the BRIEF formula, linear in the broker's ExpectedMargin for one minimum lot, and
  * a dynamic-leverage estimate from ``SymbolSpec.leverage_tiers``: the *whole* notional
    at the lowest leverage of every tier up to the one the total symbol notional falls in,
    scaled up (never down) so that it matches the broker figure at the minimum lot.
The linear formula alone under-estimates margin once a larger notional moves into a lower
leverage tier; taking the max keeps "total margin never exceeds the budget" true.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal

from engine.config import SizingConfig
from engine.contracts import LeverageTier, Position, Side, SymbolSpec
from engine.risk._common import (
    ONE,
    ZERO,
    fmt_lots,
    fmt_money,
    fmt_pct,
    max_steps_where,
    steps_ceil,
    steps_floor,
)

__all__ = [
    "SizingResult",
    "add_on_allowed",
    "estimate_margin",
    "floor_to_step",
    "in_profit",
    "margin_budget",
    "size_fixed_fractional",
    "size_full_margin",
    "sl_at_breakeven_or_better",
    "tier_leverage",
]


@dataclass(frozen=True, slots=True)
class SizingResult:
    """Output of a sizing mode, before the per-trade loss and stop-out resizes.

    ``steps`` is the volume in units of ``spec.step_lots`` (``lots == steps * step``).
    ``ok`` is False when the mode cannot produce at least the minimum lot; ``reason`` then
    explains why. ``margin_cap`` is the margin the order may use (for property tests).
    """

    ok: bool
    steps: int
    lots: Decimal
    tranche_index: int | None
    margin_cap: Decimal
    reason: str


def floor_to_step(lots: Decimal, step: Decimal) -> Decimal:
    """Round a volume down to a multiple of ``step`` (never up)."""
    return steps_floor(lots, step) * step


def margin_budget(equity: Decimal, margin_usage: Decimal) -> Decimal:
    """``equity x margin_usage``; zero when equity is not positive."""
    if equity <= 0:
        return ZERO
    return equity * margin_usage


def in_profit(position: Position) -> bool:
    """Strictly positive unrealised P&L (a flat position is not 'in profit')."""
    return position.unrealized_pnl > 0


def sl_at_breakeven_or_better(position: Position) -> bool:
    """BUY: SL >= entry. SELL: SL <= entry. A missing SL is never at breakeven."""
    if position.sl is None:
        return False
    if position.side is Side.BUY:
        return position.sl >= position.entry_price
    return position.sl <= position.entry_price


def add_on_allowed(
    positions: Sequence[Position],
    *,
    require_all_in_profit: bool,
    require_sl_at_breakeven: bool,
) -> tuple[bool, str]:
    """BRIEF §5.1 add-on rule. The first entry (no open positions) is always allowed here."""
    if not positions:
        return True, "first entry: add-on rule not applicable"
    problems: list[str] = []
    for p in sorted(positions, key=lambda q: q.position_id):
        if require_all_in_profit and not in_profit(p):
            problems.append(
                f"position {p.position_id} not in profit (pnl {fmt_money(p.unrealized_pnl)})"
            )
        if require_sl_at_breakeven and not sl_at_breakeven_or_better(p):
            sl = "none" if p.sl is None else str(p.sl)
            problems.append(
                f"position {p.position_id} SL {sl} not at breakeven (entry {p.entry_price})"
            )
    if problems:
        return False, "block: add-on not allowed: " + "; ".join(problems)
    return True, f"add-on allowed: all {len(positions)} open positions in profit with SL >= BE"


def tier_leverage(tiers: Sequence[LeverageTier], notional: Decimal) -> int:
    """Conservative leverage for a total symbol notional: the lowest leverage among every
    tier up to and including the one that contains ``notional`` (the last tier applies
    above the final ``notional_upto``). Monotone non-increasing in ``notional``."""
    if not tiers:
        raise ValueError("no leverage tiers")
    ordered = sorted(tiers, key=lambda t: t.notional_upto)
    lev = ordered[0].leverage
    for t in ordered:
        lev = min(lev, t.leverage)
        if notional <= t.notional_upto:
            return lev
    return lev


def estimate_margin(
    lots: Decimal,
    *,
    spec: SymbolSpec,
    price: Decimal,
    expected_margin_per_min_lot: Decimal,
    existing_notional: Decimal = ZERO,
) -> Decimal:
    """Conservative margin for a new order of ``lots`` (see the module docstring)."""
    if lots <= 0:
        return ZERO
    linear = lots / spec.min_lots * expected_margin_per_min_lot
    if not spec.leverage_tiers:
        return linear
    cs = spec.contract_size
    min_notional = spec.min_lots * cs * price
    new_notional = lots * cs * price
    tier_min = min_notional / tier_leverage(spec.leverage_tiers, min_notional)
    scale = max(ONE, expected_margin_per_min_lot / tier_min)
    tiered = new_notional / tier_leverage(spec.leverage_tiers, existing_notional + new_notional)
    return max(linear, tiered * scale)


def _volume_bounds(spec: SymbolSpec) -> tuple[int, int]:
    return steps_ceil(spec.min_lots, spec.step_lots), steps_floor(spec.max_lots, spec.step_lots)


def _fail(reason: str, tranche_index: int | None, cap: Decimal = ZERO) -> SizingResult:
    return SizingResult(
        ok=False, steps=0, lots=ZERO, tranche_index=tranche_index, margin_cap=cap, reason=reason
    )


def size_full_margin(
    *,
    equity: Decimal,
    margin_used: Decimal,
    open_positions: int,
    cfg: SizingConfig,
    spec: SymbolSpec,
    price: Decimal,
    expected_margin_per_min_lot: Decimal,
    existing_notional: Decimal = ZERO,
) -> SizingResult:
    """Mode A. ``tranche_index`` is 0-based (0 = first entry)."""
    idx = open_positions
    n_tr = len(cfg.tranches)
    if equity <= 0:
        return _fail(f"skip: equity {fmt_money(equity)} <= 0", None)
    if expected_margin_per_min_lot <= 0:
        return _fail(
            f"skip: invalid expected margin per min lot {expected_margin_per_min_lot}", None
        )
    if idx >= n_tr:
        return _fail(f"skip: all {n_tr} tranches in use ({open_positions} open positions)", None)
    budget = margin_budget(equity, cfg.margin_usage)
    tranche_margin = budget * cfg.tranches[idx]
    remaining = budget - margin_used
    cap = min(tranche_margin, remaining)
    label = f"tranche {idx + 1}/{n_tr} ({fmt_pct(cfg.tranches[idx])}%)"
    if cap <= 0:
        return _fail(
            f"skip: margin budget exhausted (used {fmt_money(margin_used)} of {fmt_money(budget)})",
            idx,
        )
    min_n, max_n = _volume_bounds(spec)
    step = spec.step_lots

    def fits(n: int) -> bool:
        m = estimate_margin(
            n * step,
            spec=spec,
            price=price,
            expected_margin_per_min_lot=expected_margin_per_min_lot,
            existing_notional=existing_notional,
        )
        return m <= cap

    # The linear term alone bounds the answer from above; +1 absorbs quotient rounding.
    hi = min(max_n, steps_floor(cap / expected_margin_per_min_lot * spec.min_lots, step) + 1)
    n = max_steps_where(fits, hi)
    if n < min_n:
        need = estimate_margin(
            spec.min_lots,
            spec=spec,
            price=price,
            expected_margin_per_min_lot=expected_margin_per_min_lot,
            existing_notional=existing_notional,
        )
        return _fail(
            f"skip: margin for min lot {fmt_money(need)} > {label} margin {fmt_money(cap)} "
            f"(equity {fmt_money(equity)}, budget {fmt_money(budget)})",
            idx,
            cap,
        )
    lots = n * step
    capped = " (capped at max volume)" if n == max_n and fits(max_n) else ""
    return SizingResult(
        ok=True,
        steps=n,
        lots=lots,
        tranche_index=idx,
        margin_cap=cap,
        reason=(
            f"size: {label} margin {fmt_money(cap)} of budget {fmt_money(budget)} "
            f"-> {fmt_lots(lots)} lots{capped}"
        ),
    )


def size_fixed_fractional(
    *,
    equity: Decimal,
    margin_used: Decimal,
    cfg: SizingConfig,
    spec: SymbolSpec,
    price: Decimal,
    loss_at_sl: Callable[[Decimal], Decimal],
    expected_margin_per_min_lot: Decimal,
    existing_notional: Decimal = ZERO,
) -> SizingResult:
    """Mode B. ``loss_at_sl(lots)`` is the full loss at SL for a volume (see checks)."""
    if equity <= 0:
        return _fail(f"skip: equity {fmt_money(equity)} <= 0", None)
    if expected_margin_per_min_lot <= 0:
        return _fail(
            f"skip: invalid expected margin per min lot {expected_margin_per_min_lot}", None
        )
    if loss_at_sl(spec.min_lots) <= 0:
        return _fail(f"skip: invalid loss at SL {loss_at_sl(spec.min_lots)} for min lot", None)
    ff = cfg.fixed_fractional
    risk_amount = equity * ff.risk_per_trade_pct
    max_notional = equity * ff.max_effective_leverage
    budget = margin_budget(equity, cfg.margin_usage)
    cap = budget - margin_used
    min_n, max_n = _volume_bounds(spec)
    step = spec.step_lots
    cs = spec.contract_size

    n_risk = max_steps_where(lambda n: loss_at_sl(n * step) <= risk_amount, max_n)
    n_lev = max_steps_where(lambda n: n * step * cs * price <= max_notional, max_n)

    def fits(n: int) -> bool:
        m = estimate_margin(
            n * step,
            spec=spec,
            price=price,
            expected_margin_per_min_lot=expected_margin_per_min_lot,
            existing_notional=existing_notional,
        )
        return m <= cap

    n_margin = max_steps_where(fits, max_n) if cap > 0 else 0
    n = min(n_risk, n_lev, n_margin)
    if n < min_n:
        min_loss = loss_at_sl(spec.min_lots)
        if n_risk < min_n:
            why = (
                f"min lot risk {fmt_pct(min_loss / equity)}% > risk_per_trade "
                f"{fmt_pct(ff.risk_per_trade_pct)}%"
            )
        elif n_lev < min_n:
            why = f"min lot exceeds max effective leverage {ff.max_effective_leverage}"
        else:
            why = f"margin for min lot exceeds remaining budget {fmt_money(cap)}"
        return _fail(f"skip: {why}", None, cap)
    lots = n * step
    return SizingResult(
        ok=True,
        steps=n,
        lots=lots,
        tranche_index=None,
        margin_cap=cap,
        reason=(
            f"size: fixed fractional risk {fmt_money(risk_amount)} "
            f"({fmt_pct(ff.risk_per_trade_pct)}%) -> {fmt_lots(lots)} lots"
        ),
    )
