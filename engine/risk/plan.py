"""Entry sizing pipeline (BRIEF §5.1): mode sizing -> max-loss resize -> stop-out resize ->
volume rules. Pure.

Each stage yields the largest volume (in steps) it allows; the final volume is the minimum.
"Resize, then skip": a stage that cannot allow even the minimum lot fails its check with a
human-readable ``skip:`` reason, and the order is not approved.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal

from engine.config import RiskConfig, SizingMode
from engine.contracts import AccountState, Position, Signal, SymbolSpec
from engine.risk._common import (
    ZERO,
    CheckResult,
    fmt_level,
    fmt_lots,
    fmt_money,
    fmt_pct,
    steps_ceil,
    steps_floor,
)
from engine.risk.checks import (
    check_volume,
    loss_per_lot,
    margin_level_at_sl,
    max_steps_for_loss,
    max_steps_for_stop_out,
    open_positions_loss_to,
)
from engine.risk.sizing import estimate_margin, size_fixed_fractional, size_full_margin

__all__ = ["PLAN_CHECKS", "EntryPlan", "plan_entry"]

PLAN_CHECKS = ("sizing", "max_loss_per_trade", "stop_out_distance", "volume_rules")


@dataclass(frozen=True, slots=True)
class EntryPlan:
    lots: Decimal  # 0 when any plan check failed
    tranche_index: int | None
    checks: tuple[CheckResult, ...]
    notes: tuple[str, ...] = field(default=())
    margin_cap: Decimal = ZERO
    loss_at_sl: Decimal = ZERO
    margin_level_at_sl: Decimal | None = None

    @property
    def ok(self) -> bool:
        return all(c.passed for c in self.checks)


def _not_evaluated(why: str) -> EntryPlan:
    return EntryPlan(
        lots=ZERO,
        tranche_index=None,
        checks=tuple(CheckResult(n, False, f"skip: {n} not evaluated: {why}") for n in PLAN_CHECKS),
    )


def plan_entry(
    *,
    signal: Signal,
    entry: Decimal | None,
    sl_tp_ok: bool,
    account: AccountState,
    positions: Sequence[Position],
    spec: SymbolSpec,
    spread: Decimal,
    bid: Decimal | None,
    ask: Decimal | None,
    expected_margin_per_min_lot: Decimal,
    cfg: RiskConfig,
) -> EntryPlan:
    if entry is None or not sl_tp_ok:
        return _not_evaluated("no valid entry price / SL / TP")

    equity = account.equity
    step = spec.step_lots
    cs = spec.contract_size
    min_n = steps_ceil(spec.min_lots, step)
    max_n = steps_floor(spec.max_lots, step)
    slip = cfg.per_trade.slippage_buffer_points
    pll = loss_per_lot(entry=entry, sl=signal.sl, spec=spec, spread=spread, slippage_buffer=slip)
    existing_notional = sum((p.lots * cs * p.entry_price for p in positions), ZERO)

    def margin_for(lots: Decimal) -> Decimal:
        return estimate_margin(
            lots,
            spec=spec,
            price=entry,
            expected_margin_per_min_lot=expected_margin_per_min_lot,
            existing_notional=existing_notional,
        )

    # 1. sizing mode
    if cfg.sizing.mode is SizingMode.FULL_MARGIN_COMPOUND:
        sz = size_full_margin(
            equity=equity,
            margin_used=account.margin_used,
            open_positions=len(positions),
            cfg=cfg.sizing,
            spec=spec,
            price=entry,
            expected_margin_per_min_lot=expected_margin_per_min_lot,
            existing_notional=existing_notional,
        )
    else:
        sz = size_fixed_fractional(
            equity=equity,
            margin_used=account.margin_used,
            cfg=cfg.sizing,
            spec=spec,
            price=entry,
            loss_per_lot=pll,
            expected_margin_per_min_lot=expected_margin_per_min_lot,
            existing_notional=existing_notional,
        )
    sizing = CheckResult("sizing", sz.ok and sz.steps >= min_n, sz.reason)

    # 2. max loss per trade at SL
    max_loss_pct = cfg.per_trade.max_loss_per_trade_pct
    if equity <= 0:
        n_loss = 0
        loss_check = CheckResult(
            "max_loss_per_trade", False, f"skip: equity {fmt_money(equity)} <= 0"
        )
    else:
        max_loss = equity * max_loss_pct
        n_loss = max_steps_for_loss(loss_per_lot=pll, max_loss=max_loss, step=step, max_steps=max_n)
        min_loss = spec.min_lots * pll
        if n_loss < min_n:
            loss_check = CheckResult(
                "max_loss_per_trade",
                False,
                f"skip: min lot loss {fmt_pct(min_loss / equity)}% > max {fmt_pct(max_loss_pct)}%",
            )
        else:
            loss_check = CheckResult(
                "max_loss_per_trade",
                True,
                f"loss at SL <= max {fmt_pct(max_loss_pct)}% "
                f"for up to {fmt_lots(n_loss * step)} lots",
            )

    # 3. stop-out distance: margin level at the new SL must stay >= our close threshold
    threshold = cfg.margin_guard.close_worst_below_pct
    mark_bid = bid if bid is not None else entry
    mark_ask = ask if ask is not None else entry
    open_loss = open_positions_loss_to(
        positions, target=signal.sl, spec=spec, bid=mark_bid, ask=mark_ask, slippage_buffer=slip
    )
    n_so = max_steps_for_stop_out(
        equity=equity,
        open_loss=open_loss,
        loss_per_lot=pll,
        margin_used=account.margin_used,
        margin_for_lots=margin_for,
        step=step,
        max_steps=max_n,
        min_level_pct=threshold,
    )
    if n_so < min_n:
        lvl = margin_level_at_sl(
            equity_at_sl=equity - open_loss - spec.min_lots * pll,
            margin_used=account.margin_used,
            new_margin=margin_for(spec.min_lots),
        )
        lvl_s = "n/a" if lvl is None else f"{fmt_level(lvl)}%"
        so_check = CheckResult(
            "stop_out_distance",
            False,
            f"skip: margin level at SL {lvl_s} < {fmt_level(threshold)}% even for min lot",
        )
    else:
        so_check = CheckResult(
            "stop_out_distance",
            True,
            f"margin level at SL >= {fmt_level(threshold)}% for up to {fmt_lots(n_so * step)} lots",
        )

    # 4. final volume and volume rules
    n = min(sz.steps, n_loss, n_so, max_n) if sizing.passed else 0
    lots = n * step
    notes: list[str] = [sz.reason]
    if sizing.passed and n < sz.steps:
        if n == n_loss:
            limiter = "max loss per trade"
        elif n == n_so:
            limiter = "stop-out distance"
        else:
            limiter = "max volume"
        notes.append(f"resize: {fmt_lots(sz.lots)} -> {fmt_lots(lots)} lots ({limiter})")
    volume = (
        check_volume(lots, spec)
        if sizing.passed
        else CheckResult("volume_rules", False, "skip: volume_rules not evaluated: no size")
    )

    checks = (sizing, loss_check, so_check, volume)
    ok = all(c.passed for c in checks)
    final_lots = lots if ok else ZERO
    loss_at_sl = final_lots * pll
    lvl_final = (
        margin_level_at_sl(
            equity_at_sl=equity - open_loss - loss_at_sl,
            margin_used=account.margin_used,
            new_margin=margin_for(final_lots),
        )
        if ok
        else None
    )
    if ok:
        notes.append(
            f"loss at SL {fmt_money(loss_at_sl)} ({fmt_pct(loss_at_sl / equity)}% of equity), "
            f"margin level at SL {'n/a' if lvl_final is None else fmt_level(lvl_final) + '%'}"
        )
    return EntryPlan(
        lots=final_lots,
        tranche_index=sz.tranche_index,
        checks=checks,
        notes=tuple(notes),
        margin_cap=sz.margin_cap,
        loss_at_sl=loss_at_sl,
        margin_level_at_sl=lvl_final,
    )
