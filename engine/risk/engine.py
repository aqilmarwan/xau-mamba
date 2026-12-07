"""``DefaultRiskEngine``: the one implementation of ``engine.contracts.RiskEngine`` (BRIEF §5).

Pure and deterministic: no I/O, no clock reads (``now_ns`` is always passed in). The object
holds only state derived from its own inputs:

* kill latch (``killed``): set by a kill trigger or ``kill()``; never cleared. Restart with
  ``killed=True`` when the persistent flag is set; a manual reset means building a new
  engine with ``killed=False`` after a human has cleared the flag.
* daily-loss lock: set when the daily limit is hit, released at the next trading day start
  (``filters.next_trading_day_start_ns``).
* cooldown end, from the consecutive-loss streak seen by ``check_limits``. The trades
  since the latest win are remembered across calls, so a streak carries over the
  trading-day boundary although the protocol passes only ``closed_trades_today``.
* timestamps of approved entries, for the orders-per-minute throttle (every approval counts
  as one new order).
* the latest ``SymbolSpec`` (constructor, ``update_spec`` and every ``evaluate``), so that
  ``check_limits`` can apply schedule-based rules.
* the time of the last *completed* ``check_limits`` call: ``evaluate`` fails closed when
  limits have not been checked within ``stale_after_seconds`` (a wiring fail-safe). A call
  that raises part-way does not count.
* the set of currently active conditions, so events are edge-triggered.

Semantics of ``check_limits`` output:
* events are **edge-triggered**: emitted once when a condition becomes active.
* actions are **level-triggered**: emitted on every call while the condition holds, so a
  close that failed is retried. Consumers must make them idempotent (a close already in
  flight is a no-op). At most one action of each kind per call (``CLOSE_POSITION`` once per
  position id), ordered KILL, CANCEL_ALL, CLOSE_ALL, CLOSE_POSITION..., BLOCK_ENTRIES.
* when the kill latch is set, the only action is KILL (it cancels and closes everything).
"""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal

from engine.config import NewsCalendar, RiskConfig
from engine.contracts import (
    AccountState,
    ClosedTrade,
    MarketState,
    Position,
    RiskAction,
    RiskActionKind,
    RiskDecision,
    RiskEvent,
    RiskEventKind,
    Severity,
    Signal,
    SymbolSpec,
    WorkingOrder,
)
from engine.risk import checks, filters, limits
from engine.risk._common import NS_PER_S, CheckResult
from engine.risk.margin_guard import MarginZone, check_margin_level, margin_guard
from engine.risk.plan import plan_entry
from engine.risk.sizing import add_on_allowed

__all__ = ["CHECK_NAMES", "DefaultRiskEngine"]

CHECK_NAMES: tuple[str, ...] = (
    "kill_switch",
    "limits_fresh",
    "daily_loss_limit",
    "trailing_drawdown",
    "hard_loss",
    "cooldown",
    "margin_level",
    "positions_protected",
    "account_fresh",
    "connected",
    "stale_data",
    "spread",
    "daily_break",
    "weekend_close",
    "news_blackout",
    "sl_tp_valid",
    "same_direction",
    "no_working_entry",
    "max_positions",
    "add_on_rule",
    "order_throttle",
    "sizing",
    "max_loss_per_trade",
    "stop_out_distance",
    "volume_rules",
)
"""Every key of ``RiskDecision.checks``, in evaluation order."""


class DefaultRiskEngine:
    def __init__(
        self,
        config: RiskConfig,
        news: NewsCalendar,
        spec: SymbolSpec | None = None,
        *,
        killed: bool = False,
        kill_reason: str | None = None,
        recent_closed_trades: Sequence[ClosedTrade] = (),
    ) -> None:
        """``recent_closed_trades``: closed trades from before this process started (e.g.
        from storage), so a loss streak survives a restart. Passing every trade since the
        latest win is enough; extra older trades are harmless."""
        self._cfg = config
        self._news: tuple[tuple[int, str], ...] = tuple(
            sorted((filters.news_event_ns(e), e.name) for e in news.events)
        )
        self._spec = spec
        self._killed = killed
        self._kill_reason: str | None = (
            (kill_reason or "restored from the persistent kill flag") if killed else None
        )
        self._day_lock_until_ns: int | None = None
        self._cooldown_until_ns: int | None = None
        self._last_limits_ns: int | None = None
        self._order_ts: list[int] = []
        self._active: set[str] = set()
        # R-6: bounded; >= consecutive_losses so a capped run still reaches the limit.
        self._streak_cap = max(config.limits.consecutive_losses, 100)
        self._streak_trades = limits.merge_streak_history(
            (), recent_closed_trades, self._streak_cap
        )
        self._limits_max_age_ns = int(config.filters.stale_after_seconds * NS_PER_S)

    # ------------------------------------------------------------------ state accessors

    @property
    def killed(self) -> bool:
        return self._killed

    @property
    def kill_reason(self) -> str | None:
        return self._kill_reason

    @property
    def day_lock_until_ns(self) -> int | None:
        return self._day_lock_until_ns

    @property
    def cooldown_until_ns(self) -> int | None:
        return self._cooldown_until_ns

    @property
    def spec(self) -> SymbolSpec | None:
        return self._spec

    def update_spec(self, spec: SymbolSpec) -> None:
        """Replace the symbol spec (e.g. a schedule re-derived after a DST change)."""
        self._spec = spec

    def kill(self, reason: str) -> None:
        """Latch the kill switch from an external trigger (dashboard, CLI, flag file)."""
        if not self._killed:
            self._killed = True
            self._kill_reason = reason

    # ------------------------------------------------------------------ evaluate

    def evaluate(
        self,
        signal: Signal,
        account: AccountState,
        positions: Sequence[Position],
        spec: SymbolSpec,
        market: MarketState,
        expected_margin_per_min_lot: Decimal,
        now_ns: int,
        *,
        working_orders: Sequence[WorkingOrder] = (),
    ) -> RiskDecision:
        """Pre-trade decision for one signal. Every check in ``CHECK_NAMES`` is recorded.

        ``working_orders``: the broker's pending orders (additive keyword, proposed to the
        lead); a working entry order blocks a new entry.
        """
        self._spec = spec
        cfg = self._cfg
        f = cfg.filters
        tick = market.last_tick
        results: list[CheckResult] = [
            limits.check_kill(self._killed, self._kill_reason),
            self._check_limits_fresh(now_ns),
            limits.check_daily_loss(
                account, cfg.limits.daily_loss_pct, self._day_lock_until_ns, now_ns
            ),
            limits.check_trailing_drawdown(account, cfg.limits.trailing_dd_kill_pct),
            limits.check_hard_loss(account, cfg.limits.hard_loss_kill_pct),
            limits.check_cooldown(self._cooldown_until_ns, now_ns),
            check_margin_level(account, cfg.margin_guard),
            checks.check_positions_protected(positions),
            filters.check_account_fresh(account, now_ns, f.stale_after_seconds, spec.schedule),
            filters.check_connected(market),
            filters.check_stale(market, now_ns, f.stale_after_seconds),
            filters.check_spread(market, f.max_spread),
            filters.check_daily_break(
                spec.schedule, now_ns, f.daily_break_buffer_minutes, spec.holidays
            ),
            filters.check_weekend(
                spec.schedule, now_ns, f.friday_flatten_minutes_before_close, spec.holidays
            ),
            filters.check_news(self._news, now_ns, f.news_buffer_minutes),
        ]
        entry = checks.entry_price(signal, tick)
        sltp = checks.check_sl_tp(signal, entry)
        ok_add, add_reason = add_on_allowed(
            positions,
            require_all_in_profit=cfg.sizing.add_requires_all_in_profit,
            require_sl_at_breakeven=cfg.sizing.add_requires_sl_at_breakeven,
        )
        results += [
            sltp,
            checks.check_same_direction(signal.side, positions, working_orders),
            checks.check_no_working_entries(working_orders, positions),
            checks.check_max_positions(positions, cfg.sizing.max_positions),
            CheckResult("add_on_rule", ok_add, add_reason),
            checks.check_throttle(self._order_ts, now_ns, cfg.limits.max_orders_per_minute),
        ]
        plan = plan_entry(
            signal=signal,
            entry=entry,
            sl_tp_ok=sltp.passed,
            account=account,
            positions=positions,
            spec=spec,
            spread=filters.current_spread(market),
            bid=tick.bid if tick is not None else None,
            ask=tick.ask if tick is not None else None,
            expected_margin_per_min_lot=expected_margin_per_min_lot,
            cfg=cfg,
        )
        results += list(plan.checks)

        names = [r.name for r in results]
        if tuple(names) != CHECK_NAMES:  # pragma: no cover - guards against drift
            raise AssertionError(f"check list drifted: {names}")

        approved = all(r.passed for r in results) and plan.lots > 0
        if approved:
            self._record_order(now_ns)
            reasons = ["approved", *plan.notes]
        else:
            reasons = [r.reason for r in results if not r.passed]
        return RiskDecision(
            approved=approved,
            lots=plan.lots if approved else Decimal(0),
            tranche_index=plan.tranche_index,
            sl=signal.sl,
            tp=signal.tp,
            reasons=reasons,
            checks={r.name: r.passed for r in results},
        )

    def _check_limits_fresh(self, now_ns: int) -> CheckResult:
        last = self._last_limits_ns
        if last is None:
            return CheckResult("limits_fresh", False, "block: check_limits has not run yet")
        age = now_ns - last
        if age > self._limits_max_age_ns:
            return CheckResult(
                "limits_fresh",
                False,
                f"block: check_limits last ran {age / NS_PER_S:.1f} s ago",
            )
        return CheckResult("limits_fresh", True, "limits checked recently")

    def _record_order(self, now_ns: int) -> None:
        lo = now_ns - checks.THROTTLE_WINDOW_NS
        self._order_ts = [t for t in self._order_ts if t > lo]
        self._order_ts.append(now_ns)

    # ------------------------------------------------------------------ check_limits

    def check_limits(
        self,
        account: AccountState,
        closed_trades_today: Sequence[ClosedTrade],
        positions: Sequence[Position],
        market: MarketState,
        now_ns: int,
        *,
        working_orders: Sequence[WorkingOrder] = (),
    ) -> tuple[list[RiskEvent], list[RiskAction]]:
        """Continuous limit monitoring. Call on every account/positions/tick update and
        before every ``evaluate``. See the module docstring for event/action semantics."""
        cfg = self._cfg
        lim = cfg.limits
        f = cfg.filters
        # Until a spec is known, the schedule is treated as empty: "market never open"
        # blocks entries (fail closed) and the day lock falls back to 00:00 UTC.
        schedule = self._spec.schedule if self._spec is not None else []
        holidays = self._spec.holidays if self._spec is not None else []
        out = _Collector(now_ns)

        # 1. kill triggers (latched)
        hard = limits.hard_loss(account, lim.hard_loss_kill_pct)
        trail = limits.trailing_drawdown(account, lim.trailing_dd_kill_pct)
        if not self._killed:
            if hard.breached:
                out.event(RiskEventKind.HARD_LOSS_KILL, Severity.CRITICAL, hard.message)
            if trail.breached:
                out.event(RiskEventKind.TRAILING_DD_KILL, Severity.CRITICAL, trail.message)
            if hard.breached or trail.breached:
                reason = "; ".join(b.message for b in (hard, trail) if b.breached)
                self.kill(reason)
                out.event(RiskEventKind.KILL_SWITCH, Severity.CRITICAL, f"kill switch: {reason}")
        if self._killed:
            out.action(RiskActionKind.KILL, f"kill switch active: {self._kill_reason}")
            self._active = {"killed"}
            self._last_limits_ns = now_ns  # only a completed call counts as fresh
            return out.result()

        active: set[str] = set()
        block: list[str] = []

        # 2. daily loss limit -> close everything, lock until the next trading day
        if self._day_lock_until_ns is not None and now_ns >= self._day_lock_until_ns:
            self._day_lock_until_ns = None
        daily = limits.daily_loss(account, lim.daily_loss_pct)
        # R-2: a snapshot from before the current trading day still carries the previous
        # day's day_start_equity; it must not latch a new lock for the whole new day.
        pre_boundary = account.ts_ns < filters.trading_day_start_ns(schedule, now_ns)
        if pre_boundary:
            block.append("account state predates the current trading day")
        if daily.breached and self._day_lock_until_ns is None and not pre_boundary:
            self._day_lock_until_ns = filters.next_trading_day_start_ns(schedule, now_ns)
            out.event(
                RiskEventKind.DAILY_LIMIT,
                Severity.CRITICAL,
                f"daily loss limit: {daily.message}; closing all, no entries until "
                f"{filters.fmt_ts(self._day_lock_until_ns)}",
            )
        if self._day_lock_until_ns is not None:
            why = "daily loss limit (locked until next trading day)"
            self._flatten(out, positions, working_orders, why)
            block.append(why)

        # 3. consecutive-loss cooldown
        self._streak_trades = limits.merge_streak_history(
            self._streak_trades, closed_trades_today, self._streak_cap
        )
        cu = limits.cooldown_until_ns(
            self._streak_trades, lim.consecutive_losses, lim.cooldown_minutes
        )
        if cu is not None and (self._cooldown_until_ns is None or cu > self._cooldown_until_ns):
            self._cooldown_until_ns = cu
        if self._cooldown_until_ns is not None and now_ns < self._cooldown_until_ns:
            key = f"cooldown:{self._cooldown_until_ns}"
            active.add(key)
            streak = limits.loss_streak(self._streak_trades)
            self._edge(
                out,
                key,
                RiskEventKind.COOLDOWN,
                Severity.WARN,
                f"{streak} consecutive losses: cooldown {lim.cooldown_minutes} min until "
                f"{filters.fmt_ts(self._cooldown_until_ns)}",
            )
            block.append("consecutive-loss cooldown")

        # 4. margin guard
        mg = margin_guard(account, positions, cfg.margin_guard)
        if mg.zone is not MarginZone.OK:
            active.add("margin_warn")
            self._edge(out, "margin_warn", RiskEventKind.MARGIN_WARN, Severity.WARN, mg.message)
            block.append("margin level below entry threshold")
        if mg.zone is MarginZone.CLOSE:
            key = f"margin_close:{mg.close_position_id}"
            active.add(key)
            self._edge(out, key, RiskEventKind.MARGIN_CLOSE, Severity.CRITICAL, mg.message)
            if mg.close_position_id is None:
                out.action(RiskActionKind.CLOSE_ALL, mg.message)
            else:
                out.close_position(mg.close_position_id, mg.message)

        # 5. unprotected positions -> close each one, block entries
        for p in checks.unprotected_positions(positions):
            key = f"unprotected:{p.position_id}"
            active.add(key)
            msg = f"position {p.position_id} unprotected (SL {p.sl}, TP {p.tp}): closing at market"
            self._edge(out, key, RiskEventKind.UNPROTECTED_POSITION, Severity.CRITICAL, msg)
            out.close_position(p.position_id, msg)
            block.append(f"unprotected position {p.position_id}")

        # 6. market-condition filters
        if not market.connected:
            active.add("disconnected")
            self._edge(
                out,
                "disconnected",
                RiskEventKind.DISCONNECTED,
                Severity.WARN,
                "disconnected or reconciliation not complete: no new orders",
            )
            block.append("disconnected")
        stale = filters.check_stale(market, now_ns, f.stale_after_seconds)
        if not stale.passed:
            active.add("stale")
            self._edge(out, "stale", RiskEventKind.STALE_DATA, Severity.WARN, stale.reason)
            block.append("stale data")
        spread = filters.check_spread(market, f.max_spread)
        if not spread.passed:
            active.add("spread")
            self._edge(out, "spread", RiskEventKind.SPREAD_BLOCK, Severity.INFO, spread.reason)
            block.append("spread")
        brk = filters.check_daily_break(schedule, now_ns, f.daily_break_buffer_minutes, holidays)
        if not brk.passed:
            active.add("session")
            msg = brk.reason if self._spec is not None else "block: symbol spec not known yet"
            self._edge(out, "session", RiskEventKind.SESSION_BLOCK, Severity.INFO, msg)
            block.append("session / daily break")
        if f.flatten_before_daily_break:
            gap = filters.in_break_flatten_window(schedule, now_ns, f.daily_break_buffer_minutes)
            if gap is not None:
                self._flatten(
                    out, positions, working_orders, f"flatten before break {gap.describe()}"
                )
        wk = filters.in_weekend_flatten_window(
            schedule, now_ns, f.friday_flatten_minutes_before_close
        )
        if wk is not None:
            key = f"weekend:{wk.start_s}"
            active.add(key)
            msg = (
                f"weekly close {wk.describe()} in <= {f.friday_flatten_minutes_before_close} min: "
                "closing all positions"
            )
            self._edge(out, key, RiskEventKind.SESSION_BLOCK, Severity.WARN, msg)
            self._flatten(out, positions, working_orders, msg)
            block.append("pre-weekend flatten window")
        hol = filters.in_holiday_flatten_window(
            holidays, now_ns, f.friday_flatten_minutes_before_close
        )
        if hol is not None:  # ADR-016: a holiday close is handled like the weekly close
            key = f"holiday:{hol.start_ns}"
            active.add(key)
            msg = (
                f"holiday close {filters.describe_window(hol)} in <= "
                f"{f.friday_flatten_minutes_before_close} min: closing all positions"
            )
            self._edge(out, key, RiskEventKind.SESSION_BLOCK, Severity.WARN, msg)
            self._flatten(out, positions, working_orders, msg)
            block.append("pre-holiday flatten window")
        news = filters.in_news_window(self._news, now_ns, f.news_buffer_minutes)
        if news:
            key = "news:" + "|".join(news)
            active.add(key)
            msg = f"news blackout ({', '.join(news)}) +/- {f.news_buffer_minutes} min"
            self._edge(out, key, RiskEventKind.NEWS_BLOCK, Severity.INFO, msg)
            if f.flatten_before_news:
                self._flatten(out, positions, working_orders, msg)
            block.append("news blackout")

        if block:
            out.action(RiskActionKind.BLOCK_ENTRIES, "; ".join(block))
        self._active = active
        self._last_limits_ns = now_ns  # only a completed call counts as fresh
        return out.result()

    # ------------------------------------------------------------------ helpers

    def _edge(
        self, out: _Collector, key: str, kind: RiskEventKind, sev: Severity, msg: str
    ) -> None:
        if key not in self._active:
            out.event(kind, sev, msg)

    @staticmethod
    def _flatten(
        out: _Collector,
        positions: Sequence[Position],
        working_orders: Sequence[WorkingOrder],
        reason: str,
    ) -> None:
        if checks.working_entry_orders(working_orders, positions):
            out.action(RiskActionKind.CANCEL_ALL, reason)
        if positions:
            out.action(RiskActionKind.CLOSE_ALL, reason)


_ACTION_ORDER = {
    RiskActionKind.KILL: 0,
    RiskActionKind.CANCEL_ALL: 1,
    RiskActionKind.CLOSE_ALL: 2,
    RiskActionKind.CLOSE_POSITION: 3,
    RiskActionKind.BLOCK_ENTRIES: 4,
}


class _Collector:
    """Accumulates events and de-duplicated actions for one ``check_limits`` call."""

    def __init__(self, now_ns: int) -> None:
        self._now = now_ns
        self._events: list[RiskEvent] = []
        self._actions: dict[tuple[RiskActionKind, int | None], RiskAction] = {}

    def event(self, kind: RiskEventKind, severity: Severity, message: str) -> None:
        self._events.append(
            RiskEvent(kind=kind, severity=severity, ts_ns=self._now, message=message)
        )

    def action(self, kind: RiskActionKind, reason: str) -> None:
        self._actions.setdefault(
            (kind, None), RiskAction(kind=kind, position_id=None, reason=reason)
        )

    def close_position(self, position_id: int, reason: str) -> None:
        key = (RiskActionKind.CLOSE_POSITION, position_id)
        self._actions.setdefault(
            key,
            RiskAction(kind=RiskActionKind.CLOSE_POSITION, position_id=position_id, reason=reason),
        )

    def result(self) -> tuple[list[RiskEvent], list[RiskAction]]:
        actions = sorted(
            self._actions.values(),
            key=lambda a: (_ACTION_ORDER[a.kind], -1 if a.position_id is None else a.position_id),
        )
        return list(self._events), actions
