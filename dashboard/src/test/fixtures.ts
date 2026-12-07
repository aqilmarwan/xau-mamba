import type { Account, LimitsView, RiskEvent, StateResponse, WsMessage } from "../api/types";

export const T0 = 1_765_000_000_000_000_000;

export const limits: LimitsView = {
  env: "demo",
  symbol: "XAUUSD",
  display_tz: "Asia/Kuala_Lumpur",
  daily_loss_pct: "0.25",
  trailing_dd_kill_pct: "0.40",
  hard_loss_kill_pct: "0.50",
  margin_warn_pct: "100",
  margin_close_pct: "70",
  max_spread: "0.50",
  stale_after_seconds: "5",
  ws_tick_hz: 4,
  sharpe_threshold: "1.0",
};

export const account = (over: Partial<Account> = {}): Account => ({
  ts_ns: T0,
  balance: "125",
  equity: "100",
  margin_used: "40",
  free_margin: "60",
  margin_level_pct: "250",
  start_capital: "125",
  day_start_equity: "125",
  peak_equity: "150",
  ...over,
});

export const event = (kind: RiskEvent["kind"], over: Partial<RiskEvent> = {}): RiskEvent => ({
  kind,
  severity: "warn",
  ts_ns: T0,
  message: `${kind} happened`,
  ...over,
});

export const stateResponse = (over: Partial<StateResponse> = {}): StateResponse => ({
  ts_ns: T0,
  account: account(),
  positions: [],
  working_orders: [],
  market: { last_tick: null, spread: "0", stale: true, connected: true },
  gate: [],
  connections: [],
  kill: { killed: false, reason: null, ts_ns: 0 },
  ...over,
});

export const msg = <T extends WsMessage>(m: T): WsMessage => m;
