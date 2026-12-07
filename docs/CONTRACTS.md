# CONTRACTS: shared interfaces (owner: lead)

> **Status: FROZEN 2026-12-07 (ADR-010).** Implemented in `engine/contracts/`.
> After the freeze, changes follow the process in `CLAUDE.md`.
> **The code in `engine/contracts/` is canonical.** This file mirrors it; if they ever disagree, tell the lead.
> Import everything from `engine.contracts`. Never redefine these types locally.

## 0. Units and conventions
- Money, prices, lots: `Decimal` (`Dec`). **Python floats are rejected** at validation; pass `str`, `int` or `Decimal`. In JSON, Decimals travel as **strings** (e.g. `"2650.12"`).
- Timestamps: `int` UTC epoch **nanoseconds** (`ts_ns`, `>= 0`).
- Enums are `StrEnum`s; JSON carries their value:
  - `Side`: `BUY | SELL` (helpers `.sign`, `.opposite`)
  - `OrderType`: `LIMIT | MARKET | STOP`
  - `ExecutionRoute`: `openapi | fix`. Only `openapi` is allowed for orders (ADR-009)
- Every model is **frozen** (immutable; use `model_copy(update=...)`) and **forbids unknown fields**.
- Conversion to and from broker wire formats (Open API scaled integers, FIX tag values) happens only in `engine/transport/`.
- IDs: `client_order_id: UUID` (ours, sent as FIX `ClOrdID` tag 11), `broker_order_id: int`, `position_id: int` (theirs).

## 1. Market data (`engine/contracts/market.py`)
```python
class Tick:        ts_ns: TsNs; recv_ts_ns: TsNs; bid: Dec; ask: Dec   # bid, ask > 0; ask >= bid
                   # properties: spread, mid
class Bar:         tf: str; open_ts_ns: TsNs; o: Dec; h: Dec; l: Dec; c: Dec
                   n_ticks: int; spread_avg: Dec; closed: bool
class LeverageTier:    notional_upto: Dec; leverage: int
class SessionInterval: start_s: int; end_s: int      # weekly open interval, seconds from Sun 00:00 UTC
class ClosedWindow:    name: str; start_ns: TsNs; end_ns: TsNs   # holiday/early close, absolute UTC (ADR-016)
class SymbolSpec:  symbol_id: int; name: str; digits: int; pip_position: int
                   contract_size: Dec                  # oz per 1.00 lot
                   min_lots: Dec; step_lots: Dec; max_lots: Dec
                   commission_per_lot_side: Dec        # USD per 1.00 lot per side
                   min_commission_per_side: Dec | None = None   # additive (ADR-014)
                   # cost per side = max(commission_per_lot_side x lots, min_commission_per_side)
                   leverage_tiers: list[LeverageTier]
                   schedule: list[SessionInterval]
                   fix_symbol_id: int | None = None   # additive: FIX QUOTE symbol id (tag 55), via 35=x
                   holidays: list[ClosedWindow] = []  # additive (ADR-016): treated like the weekly close
class MarketState: last_tick: Tick | None; spread: Dec; stale: bool; connected: bool
```

## 2. Account, positions, working orders (`engine/contracts/account.py`)
```python
class AccountState:
    ts_ns; balance; equity; margin_used; free_margin: Dec
    margin_level_pct: Dec | None          # None when no positions
    start_capital; day_start_equity; peak_equity: Dec
class Position:
    position_id: int; side: Side; lots: Dec; entry_price: Dec
    sl: Dec | None; tp: Dec | None        # None = broker reports it UNPROTECTED (possible under FIX)
    unrealized_pnl: Dec; opened_ts_ns: TsNs
    strategy_id: str | None               # None if unknown (found by reconciliation)
    label: str | None = None              # additive (ADR-014): broker label = OrderIntent.label
class WorkingOrder:                       # a pending order as the broker reports it
    broker_order_id: int; client_order_id: UUID | None; position_id: int | None
    side: Side; order_type: OrderType; lots: Dec; price: Dec | None
    sl: Dec | None; tp: Dec | None; state: OrderState; ts_ns: TsNs
class ClosedTrade:
    position_id: int; strategy_id: str | None; side: Side; lots: Dec; entry: Dec; exit: Dec
    pnl_gross: Dec; costs: Dec            # commission + swap; spread is inside entry/exit
    pnl_net: Dec; opened_ts_ns: TsNs; closed_ts_ns: TsNs
class Deal:                               # one broker execution (ADR-017)
    deal_id: int; order_id: int; position_id: int; label: str | None
    side: Side; lots: Dec; price: Dec; ts_ns: TsNs; commission: Dec
    closes_position: bool; gross_pnl: Dec | None = None; swap: Dec | None = None
class PositionsSnapshot:                  # payload of the `positions` topic
    ts_ns: TsNs; positions: list[Position]; working_orders: list[WorkingOrder]
```

## 3. Signals, risk decisions, orders (`engine/contracts/orders.py`)
```python
class Signal:
    strategy_id: str; ts_ns: TsNs; side: Side; order_type: OrderType
    limit_price: Dec | None               # required (>0) for LIMIT/STOP, must be None for MARKET
    sl: Dec; tp: Dec                      # absolute prices, ALWAYS required
    ttl_ms: int (>0); confidence: float [0,1]; reason: str
class RiskDecision:
    approved: bool; lots: Dec; tranche_index: int | None
    sl: Dec; tp: Dec; reasons: list[str]
    checks: dict[str, bool]               # every check's name -> passed
    # invariant: approved => lots > 0 and every check passed
class OrderIntent:
    client_order_id: UUID; signal: Signal; side: Side; order_type: OrderType
    lots: Dec (>0); limit_price: Dec | None; sl: Dec; tp: Dec; ttl_ms: int (>0); label: str
class OrderState(StrEnum):
    PENDING_RISK, SENT, ACCEPTED, PARTIALLY_FILLED, FILLED, CLOSED, REJECTED, CANCELLED, EXPIRED
    # .terminal is True for CLOSED, REJECTED, CANCELLED, EXPIRED
class ExecutionReport:
    client_order_id: UUID; broker_order_id: int | None; position_id: int | None
    state: OrderState; filled_lots: Dec; fill_price: Dec | None
    ts_ns: TsNs; send_ts_ns: TsNs | None; ack_latency_ms: float | None; error: str | None
    route: ExecutionRoute = "openapi"     # additive
    exec_id: str | None = None            # additive: de-duplication key
```
- `exec_id`: a unique key per execution event, used to drop duplicates (findings §6). Open API: fills use `oa:deal:{dealId}`; other events use `oa:{executionType}:{orderId}:{order.utcLastUpdateTimestamp}` (falling back to the position's timestamp when there is no order).
- **Fill semantics (ADR-014):** `filled_lots` is **cumulative** for the order (Open API `executedVolume`), and `fill_price` is the **volume-weighted average** price of all fills so far. "SL/TP cover the filled volume" means they cover `filled_lots`.
- **Broker-originated closes (ADR-014)** (SL/TP trigger, Smart Stop Out, `close_position`) have no intent of ours:
  - a **full** close is reported as `CLOSED` with the **opening** intent's `client_order_id` (or `uuid5(NAMESPACE_OID, f"position:{position_id}")` when unknown);
  - a **partial** close is reported as `FILLED` with `client_order_id = uuid5(NAMESPACE_OID, f"order:{closing_order_id}")` and `filled_lots` = lots closed;
  - a broker stop-out also sets `error = "SMART_STOP_OUT"`.
- `ProtoOAOrderErrorEvent` carries no `clientOrderId`: the transport correlates it by the request's `clientMsgId`, so the order manager keeps a `clientMsgId -> client_order_id` map. (For reference only, since FIX is not used for orders: cTrader FIX sends no ExecID (17), so a FIX transport would use `"{OrderID}:{ExecType}:{OrdStatus}:{CumQty}:{TransactTime}"`.)
- `OrderIntent.ttl_ms`: the transport sets the broker-side expiry where the API supports it (Open API `expirationTimestamp`), and the order manager **also** cancels locally at the TTL as a backstop.

## 4. Risk events and actions (`engine/contracts/risk.py`)
```python
class RiskEventKind(StrEnum):
    DAILY_LIMIT, COOLDOWN, TRAILING_DD_KILL, HARD_LOSS_KILL, MARGIN_WARN, MARGIN_CLOSE,
    SPREAD_BLOCK, SESSION_BLOCK, NEWS_BLOCK, STALE_DATA, DISCONNECTED, RECONCILE_MISMATCH,
    KILL_SWITCH, ORDER_REJECTED,
    UNPROTECTED_POSITION                  # additive (ADR-006): a position without SL and/or TP
    GATE_NOT_SEEDED                       # additive (ADR-015): no backtest seed; signals are shadow
class Severity(StrEnum): info, warn, critical
class RiskEvent:  kind: RiskEventKind; severity: Severity; ts_ns: TsNs; message: str
class RiskActionKind(StrEnum): CLOSE_POSITION, CLOSE_ALL, CANCEL_ALL, BLOCK_ENTRIES,
                               KILL      # run the kill switch
class RiskAction: kind: RiskActionKind; position_id: int | None; reason: str
                  # invariant: position_id is set for CLOSE_POSITION and only for it
```

## 5. Interfaces (`engine/contracts/protocols.py`, all `runtime_checkable`)
```python
class BrokerGateway(Protocol):            # ONE implementation (ADR-009): Open API for data and
                                          # orders; FIX QUOTE for prices only if measured better
    async def connect(self) -> None
    async def close(self) -> None
    async def symbol_spec(self, name: str) -> SymbolSpec
    def subscribe_ticks(self, symbol_id: int) -> AsyncIterator[Tick]
    async def account_state(self) -> AccountState
    async def expected_margin(self, symbol_id: int, lots: Decimal) -> Decimal
    async def place(self, intent: OrderIntent) -> None           # results arrive via events()
    async def cancel(self, broker_order_id: int) -> None
    async def close_position(self, position_id: int, lots: Decimal | None = None) -> None
    async def amend_sltp(self, position_id: int, sl: Decimal, tp: Decimal) -> None
    async def reconcile(self) -> tuple[list[Position], list[WorkingOrder]]
    async def deals_since(self, ts_ns: int) -> list[Deal]   # ADR-017: chronological, for
                                          # resolving unknown outcomes after an outage
    def events(self) -> AsyncIterator[ExecutionReport | AccountState]
    # Errors (ADR-014): gateway methods raise the types in engine/transport/errors.py
    # (BrokerError base): NotConnected (raised before anything is sent), ConnectionLost and
    # RequestTimeout (OUTCOME UNKNOWN: never retry, reconcile first), OpenApiError(code),
    # TradingNotPermitted (refused locally, nothing sent), FatalSessionError (stop). Fakes
    # must raise the same types.

class Strategy(Protocol):                 # pure: no I/O
    strategy_id: str
    def warmup(self, bars: Sequence[Bar]) -> None
    def on_tick(self, tick: Tick) -> Signal | None
    def on_bar(self, bar: Bar) -> Signal | None

class RiskEngine(Protocol):               # pure: no I/O, no clock reads
    def evaluate(self, signal, account, positions, spec, market,
                 expected_margin_per_min_lot: Decimal, now_ns: int,
                 *, working_orders: Sequence[WorkingOrder] = ()) -> RiskDecision
    def check_limits(self, account, closed_trades_today: Sequence[ClosedTrade],
                     positions, market, now_ns: int,
                     *, working_orders: Sequence[WorkingOrder] = ()
                     ) -> tuple[list[RiskEvent], list[RiskAction]]
    # Wiring rules (ADR-011):
    # - call check_limits on every account/positions/tick update AND before evaluate;
    #   evaluate fails closed ("limits_fresh") if limits are older than stale_after_seconds
    # - every approval counts toward the orders-per-minute throttle
    # - MarketState.connected means connected AND reconciled
    # - events are edge-triggered; actions are level-triggered (repeated while the
    #   condition holds), so action executors must be idempotent
    # - a working entry order blocks adds; CANCEL_ALL fires on a daily lock or flatten

class SharpeGate(Protocol):
    def update(self, trade: ClosedTrade) -> None
    def is_enabled(self, strategy_id: str) -> bool
    def ranking(self) -> list[tuple[str, float]]
```

## 6. Event bus (`engine/bus.py`, topics in `engine/contracts/topics.py`)
| Topic | Payload |
|---|---|
| `tick` | `Tick` |
| `bar` | `Bar` |
| `signal` | `Signal` |
| `risk.decision` | `RiskDecision` |
| `order.intent` | `OrderIntent` |
| `order.report` | `ExecutionReport` |
| `account` | `AccountState` |
| `positions` | `PositionsSnapshot` |
| `risk.event` | `RiskEvent` |
| `risk.action` | `RiskAction` |
| `latency` | `LatencySample {stage: str, ms: float, ts_ns}` |
| `connection` | `ConnectionStatus {state: connected\|reconnecting\|down, ts_ns, link: openapi\|fix_trade\|fix_quote}` |
| `gate` | `GateStatus {strategy_id, enabled, rolling_sharpe: float\|None, n_trades, threshold, min_trades, rank: int\|None, ts_ns, seeded_trades: int = 0}` (seeded_trades additive, ADR-015) |
| `kill` | `KillState {killed: bool, reason: str\|None, ts_ns}` (additive) |
| `trade.closed` | `ClosedTrade`: published once when a position is fully closed (additive, ADR-012; lossless) |

Semantics:
- `bus.publish(topic, payload)` is synchronous and never blocks. A payload of the wrong type raises `TypeError`.
- `sub = bus.subscribe(*topics, maxsize=1024)`; consume with `async for topic, payload in sub`, or `await sub.get()`; end with `sub.close()` or `with bus.subscribe(...) as sub:`.
- **Lossy topics** (`tick`, `bar`, `latency`): a subscription to only these topics is bounded by `maxsize` and drops the oldest item when full (`sub.dropped` counts drops).
- **Every other topic is lossless** (unbounded queue). A subscription mixing lossy and lossless topics is lossless.
- `bus.close()` ends every subscription; publishing afterwards raises `BusClosed`.

## 7. API (owner of implementation: dashboard)
REST:
- `GET /state`: account, positions, open orders, market, gate, kill flag
- `GET /limits`: read-only view of the risk thresholds from the locked `risk.yaml` that the UI draws (additive, ADR-012)
- `GET /trades?from&to`
- `GET /equity?from&to`
- `GET /risk-events?limit`
- `GET /latency/summary`
- `GET /backtests`
- `GET /backtests/{run_id}`
- `GET /backtests/{run_id}/comparison`: backtest vs demo/live on identical definitions (gate-basis Sharpe, fill rate, adverse slippage, latency); live side empty with a note when there is no data (additive, T2.7)
- `POST /kill` (body `{confirm: "KILL"}`)
- **No reset endpoint.**

WebSocket `/ws`: `{"type": <bus topic>, "ts_ns": int, "data": <model JSON>}`. Ticks throttled to `api.ws_tick_hz` (~4 Hz). Decimals arrive as strings.

## 8. Storage (owner of implementation: dashboard)
SQLite (WAL) tables: `orders`, `executions`, `positions`, `closed_trades`, `equity_snapshots`, `risk_events`, `latency_samples`, `kill_state`, `schema_version`. Decimals are stored as TEXT.
Parquet: `data/ticks/XAUUSD/date=YYYY-MM-DD/*.parquet` (`ts_ns, recv_ts_ns, bid, ask`).

## 9. Backtest output (owner: quant-research)
`research/runs/<run_id>/`: `meta.json` (config, data range, seed, git sha), `metrics.json`, `equity.parquet`, `trades.parquet`.

## 10. Config (`engine/config.py`, owner: lead)
- `load_config(config_dir=None, *, i_approve_live=False) -> AppConfig` with `.engine` (`config/default.yaml`), `.risk` (`config/risk.yaml`, locked, read-only) and `.news` (`config/news_calendar.yaml`). All config models are frozen.
- `load_risk()` loads `risk.yaml` alone. Risk values are exact Decimals.
- Engine settings can be overridden by env vars with the `XAU_` prefix and `__` nesting (e.g. `XAU_EXECUTION__ROUTE=openapi`). Risk settings cannot.
- `env: live` raises `LiveNotApproved` unless `i_approve_live=True` (CLI `--i-approve-live` plus a human).
- `execution.route`: `openapi` (default). `fix` fails validation (ADR-009).
- Secrets are **not** part of config: transports load `CTRADER_*` / `FIX_*` from `.env.demo` at runtime and never log them.
