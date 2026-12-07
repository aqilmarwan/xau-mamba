# CONTRACTS: shared interfaces (owner: lead)

> **Status: DRAFT.** The lead finalises this file in Wave 0, mirrors it in `engine/contracts/` (pydantic v2 models and `typing.Protocol`s), then sets the status to **FROZEN** and records the date in DECISIONS.md.
> After the freeze, changes follow the process in `CLAUDE.md`. Everything here is a starting point for the lead to refine.

## 0. Units and conventions
- Money, prices, lots: `Decimal`. Timestamps: `int` UTC epoch **nanoseconds** (`ts_ns`).
- `Side = Literal["BUY", "SELL"]`. `OrderType = Literal["LIMIT", "MARKET", "STOP"]`.
- Conversion to and from Open API scaled integers happens only in `engine/transport/`.
- IDs: `client_order_id: UUID` (ours), `broker_order_id: int`, `position_id: int` (theirs).

## 1. Market data
```python
class Tick(BaseModel):        ts_ns: int; recv_ts_ns: int; bid: Decimal; ask: Decimal
class Bar(BaseModel):         tf: str; open_ts_ns: int; o: Decimal; h: Decimal; l: Decimal; c: Decimal
                              n_ticks: int; spread_avg: Decimal; closed: bool
class SymbolSpec(BaseModel):  symbol_id: int; name: str; digits: int; pip_position: int
                              contract_size: Decimal            # oz per 1.00 lot
                              min_lots: Decimal; step_lots: Decimal; max_lots: Decimal
                              commission_per_lot_side: Decimal  # USD
                              leverage_tiers: list[tuple[Decimal, int]]   # (notional_upto, leverage)
                              schedule: list[tuple[int, int]]   # weekly open intervals, seconds from Sun 00:00 UTC
class MarketState(BaseModel): last_tick: Tick | None; spread: Decimal; stale: bool; connected: bool
```

## 2. Account and positions
```python
class AccountState(BaseModel):
    ts_ns: int; balance: Decimal; equity: Decimal; margin_used: Decimal; free_margin: Decimal
    margin_level_pct: Decimal | None          # None when no positions
    start_capital: Decimal; day_start_equity: Decimal; peak_equity: Decimal
class Position(BaseModel):
    position_id: int; side: Side; lots: Decimal; entry_price: Decimal
    sl: Decimal; tp: Decimal; unrealized_pnl: Decimal; opened_ts_ns: int; strategy_id: str
```

## 3. Signals, risk, orders
```python
class Signal(BaseModel):
    strategy_id: str; ts_ns: int; side: Side; order_type: OrderType
    limit_price: Decimal | None; sl: Decimal; tp: Decimal; ttl_ms: int
    confidence: float; reason: str
class RiskDecision(BaseModel):
    approved: bool; lots: Decimal; tranche_index: int | None
    sl: Decimal; tp: Decimal; reasons: list[str]
    checks: dict[str, bool]                     # every check's name → passed
class OrderIntent(BaseModel):
    client_order_id: UUID; signal: Signal; side: Side; order_type: OrderType
    lots: Decimal; limit_price: Decimal | None; sl: Decimal; tp: Decimal; ttl_ms: int; label: str
class OrderState(StrEnum):
    PENDING_RISK, SENT, ACCEPTED, PARTIALLY_FILLED, FILLED, CLOSED, REJECTED, CANCELLED, EXPIRED
class ExecutionReport(BaseModel):
    client_order_id: UUID; broker_order_id: int | None; position_id: int | None
    state: OrderState; filled_lots: Decimal; fill_price: Decimal | None
    ts_ns: int; send_ts_ns: int | None; ack_latency_ms: float | None; error: str | None
```

## 4. Risk events and actions
```python
class RiskEventKind(StrEnum):
    DAILY_LIMIT, COOLDOWN, TRAILING_DD_KILL, HARD_LOSS_KILL, MARGIN_WARN, MARGIN_CLOSE,
    SPREAD_BLOCK, SESSION_BLOCK, NEWS_BLOCK, STALE_DATA, DISCONNECTED, RECONCILE_MISMATCH,
    KILL_SWITCH, ORDER_REJECTED
class RiskEvent(BaseModel):  kind: RiskEventKind; severity: Literal["info","warn","critical"]; ts_ns: int; message: str
class RiskAction(BaseModel): kind: Literal["CLOSE_POSITION","CLOSE_ALL","CANCEL_ALL","BLOCK_ENTRIES"]; position_id: int | None; reason: str
```

## 5. Interfaces (Protocols)
```python
class BrokerGateway(Protocol):
    async def connect(self) -> None: ...
    async def symbol_spec(self, name: str) -> SymbolSpec: ...
    async def subscribe_ticks(self, symbol_id: int) -> AsyncIterator[Tick]: ...
    async def account_state(self) -> AccountState: ...
    async def expected_margin(self, symbol_id: int, lots: Decimal) -> Decimal: ...
    async def place(self, intent: OrderIntent) -> None: ...           # results arrive as ExecutionReport events
    async def cancel(self, broker_order_id: int) -> None: ...
    async def close_position(self, position_id: int, lots: Decimal | None = None) -> None: ...
    async def amend_sltp(self, position_id: int, sl: Decimal, tp: Decimal) -> None: ...
    async def reconcile(self) -> tuple[list[Position], list[OrderIntent]]: ...
    def events(self) -> AsyncIterator[ExecutionReport | AccountState]: ...

class Strategy(Protocol):
    strategy_id: str
    def warmup(self, bars: Sequence[Bar]) -> None: ...
    def on_tick(self, tick: Tick) -> Signal | None: ...
    def on_bar(self, bar: Bar) -> Signal | None: ...

class RiskEngine(Protocol):
    def evaluate(self, signal: Signal, account: AccountState, positions: Sequence[Position],
                 spec: SymbolSpec, market: MarketState, expected_margin_per_min_lot: Decimal,
                 now_ns: int) -> RiskDecision: ...
    def check_limits(self, account: AccountState, closed_trades_today: Sequence[ClosedTrade],
                     positions: Sequence[Position], market: MarketState, now_ns: int
                     ) -> tuple[list[RiskEvent], list[RiskAction]]: ...

class SharpeGate(Protocol):
    def update(self, trade: ClosedTrade) -> None: ...
    def is_enabled(self, strategy_id: str) -> bool: ...
    def ranking(self) -> list[tuple[str, float]]: ...
```
`ClosedTrade`: position_id, strategy_id, side, lots, entry, exit, pnl_gross, costs, pnl_net, opened_ts_ns, closed_ts_ns.

## 6. Event bus (`engine/bus.py`, asyncio pub/sub)
Topics: `tick`, `bar`, `signal`, `risk.decision`, `order.intent`, `order.report`, `account`, `positions`, `risk.event`, `risk.action`, `latency`, `connection`, `gate`.
The payload is the model named above. `latency` = `{stage: str, ms: float, ts_ns: int}`. `connection` = `{state: "connected"|"reconnecting"|"down", ts_ns}`.

## 7. API (owner of implementation: dashboard)
REST:
- `GET /state` → account, positions, open orders, market, gate, kill flag
- `GET /trades?from&to`
- `GET /equity?from&to`
- `GET /risk-events?limit`
- `GET /latency/summary`
- `GET /backtests`
- `GET /backtests/{run_id}`
- `POST /kill` (body `{confirm: "KILL"}`)
- **No reset endpoint.**

WebSocket `/ws`: `{"type": <bus topic>, "ts_ns": int, "data": <model JSON>}`. Ticks throttled to ~4 Hz.

## 8. Storage (owner of implementation: dashboard)
SQLite tables: `orders`, `executions`, `positions`, `closed_trades`, `equity_snapshots`, `risk_events`, `latency_samples`, `kill_state`, `schema_version`.
Parquet: `data/ticks/XAUUSD/date=YYYY-MM-DD/*.parquet` (`ts_ns, recv_ts_ns, bid, ask`).

## 9. Backtest output (owner: quant-research)
`research/runs/<run_id>/`: `meta.json` (config, data range, seed, git sha), `metrics.json`, `equity.parquet`, `trades.parquet`.

## 10. Config
- `config/default.yaml`: env, symbol, timeframes, api, storage paths, strategy params.
- `config/risk.yaml`: **locked**, see that file.
- `config/news_calendar.yaml`: events with UTC time and impact.
