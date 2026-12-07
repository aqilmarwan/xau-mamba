import type {
  Account,
  ConnectionStatus,
  EquityPoint,
  ExecutionReport,
  GateStatus,
  KillState,
  LatencySummary,
  LimitsView,
  Position,
  RiskEvent,
  StateResponse,
  Tick,
  WorkingOrder,
  WsMessage,
} from "../api/types";
import { num } from "./decimal";
import { nsToSec } from "./format";

export type WsState = "connecting" | "open" | "closed";

export const MAX_EVENTS = 100;
export const MAX_REPORTS = 30;
export const MAX_EQUITY = 5000;
export const MAX_SPREAD = 120;

export interface EquitySample {
  t: number; // unix seconds
  equity: number;
  balance: number;
}

export interface LiveState {
  ws: WsState;
  loaded: boolean;
  limits: LimitsView | null;
  account: Account | null;
  positions: Position[];
  workingOrders: WorkingOrder[];
  lastTick: Tick | null;
  /** wall-clock ms when the last tick message arrived (for the stale banner) */
  lastTickAt: number | null;
  /** wall-clock ms of the last WebSocket message of any kind */
  lastMsgAt: number | null;
  spreadHistory: number[];
  gate: Record<string, GateStatus>;
  connections: Record<string, ConnectionStatus>;
  kill: KillState;
  events: RiskEvent[];
  reports: ExecutionReport[];
  equity: EquitySample[];
  latency: LatencySummary;
}

export const initialState: LiveState = {
  ws: "connecting",
  loaded: false,
  limits: null,
  account: null,
  positions: [],
  workingOrders: [],
  lastTick: null,
  lastTickAt: null,
  lastMsgAt: null,
  spreadHistory: [],
  gate: {},
  connections: {},
  kill: { killed: false, reason: null, ts_ns: 0 },
  events: [],
  reports: [],
  equity: [],
  latency: { stages: {} },
};

export type Action =
  | { kind: "ws"; state: WsState }
  | { kind: "limits"; limits: LimitsView }
  | { kind: "snapshot"; state: StateResponse; equity: EquityPoint[]; events: RiskEvent[]; now: number }
  | { kind: "latency"; summary: LatencySummary }
  | { kind: "message"; msg: WsMessage; now: number };

export function equitySample(p: { ts_ns: number; equity: string; balance: string }): EquitySample | null {
  const equity = num(p.equity);
  const balance = num(p.balance);
  if (equity === null || balance === null) return null;
  return { t: nsToSec(p.ts_ns), equity, balance };
}

/** Append keeping `t` strictly increasing (lightweight-charts requirement). */
export function pushEquity(list: EquitySample[], s: EquitySample): EquitySample[] {
  const last = list[list.length - 1];
  if (last && s.t < last.t) return list; // out of order: ignore
  const next = last && s.t === last.t ? [...list.slice(0, -1), s] : [...list, s];
  return next.length > MAX_EQUITY ? next.slice(next.length - MAX_EQUITY) : next;
}

const eventKey = (e: RiskEvent) => `${e.ts_ns}|${e.kind}|${e.message}`;

export function mergeEvents(existing: RiskEvent[], incoming: RiskEvent[]): RiskEvent[] {
  const seen = new Set(existing.map(eventKey));
  const fresh = incoming.filter((e) => !seen.has(eventKey(e)));
  return [...existing, ...fresh].sort((a, b) => b.ts_ns - a.ts_ns).slice(0, MAX_EVENTS);
}

export function reduce(s: LiveState, a: Action): LiveState {
  switch (a.kind) {
    case "ws":
      return { ...s, ws: a.state };
    case "limits":
      return { ...s, limits: a.limits };
    case "latency":
      return { ...s, latency: a.summary };
    case "snapshot": {
      const st = a.state;
      let equity: EquitySample[] = [];
      for (const p of a.equity) {
        const e = equitySample(p);
        if (e) equity = pushEquity(equity, e);
      }
      return {
        ...s,
        loaded: true,
        account: st.account,
        positions: st.positions,
        workingOrders: st.working_orders,
        lastTick: st.market.last_tick ?? s.lastTick,
        // The server knows tick age better than we do right after a (re)connect.
        lastTickAt: st.market.last_tick && !st.market.stale ? a.now : s.lastTickAt,
        gate: Object.fromEntries(st.gate.map((g) => [g.strategy_id, g])),
        connections: Object.fromEntries(st.connections.map((c) => [c.link, c])),
        kill: st.kill,
        events: mergeEvents([], a.events),
        equity,
      };
    }
    case "message":
      return applyMessage({ ...s, lastMsgAt: a.now }, a.msg, a.now);
  }
}

export function applyMessage(s: LiveState, m: WsMessage, now: number): LiveState {
  switch (m.type) {
    case "tick": {
      const spread = num(m.data.ask) !== null && num(m.data.bid) !== null
        ? (num(m.data.ask) as number) - (num(m.data.bid) as number)
        : null;
      const hist = spread === null ? s.spreadHistory : [...s.spreadHistory, spread].slice(-MAX_SPREAD);
      return { ...s, lastTick: m.data, lastTickAt: now, spreadHistory: hist };
    }
    case "account": {
      const e = equitySample(m.data);
      return { ...s, account: m.data, equity: e ? pushEquity(s.equity, e) : s.equity };
    }
    case "positions":
      return { ...s, positions: m.data.positions, workingOrders: m.data.working_orders };
    case "connection":
      return { ...s, connections: { ...s.connections, [m.data.link]: m.data } };
    case "gate":
      return { ...s, gate: { ...s.gate, [m.data.strategy_id]: m.data } };
    case "kill":
      return { ...s, kill: m.data };
    case "risk.event":
      return { ...s, events: mergeEvents(s.events, [m.data]) };
    case "order.report": {
      const reports = [m.data, ...s.reports].slice(0, MAX_REPORTS);
      return { ...s, reports };
    }
    default:
      return s; // signal, risk.decision, order.intent, risk.action, latency, bar: not shown
  }
}

// ----------------------------------------------------------------------------- derived

export interface Gauge {
  value: number | null; // 0..1+ fraction of the limit consumed
  label: string;
}

export interface Derived {
  equity: number | null;
  pnlDay: number | null;
  dailyLimitUsd: number | null;
  dailyUsed: number | null;
  ddPeak: number | null;
  ddStart: number | null;
  marginLevel: number | null;
  spread: number | null;
  spreadStale: boolean;
}

export function derive(s: LiveState, nowMs: number): Derived {
  const a = s.account;
  const lim = s.limits;
  const equity = a ? num(a.equity) : null;
  const dayStart = a ? num(a.day_start_equity) : null;
  const peak = a ? num(a.peak_equity) : null;
  const start = a ? num(a.start_capital) : null;
  const dailyPct = lim ? num(lim.daily_loss_pct) : null;
  const pnlDay = equity !== null && dayStart !== null ? equity - dayStart : null;
  const dailyLimitUsd = dayStart !== null && dailyPct !== null ? dayStart * dailyPct : null;
  const dailyUsed =
    pnlDay !== null && dailyLimitUsd !== null && dailyLimitUsd > 0 ? Math.max(0, -pnlDay) / dailyLimitUsd : null;
  const ddPeak = equity !== null && peak !== null && peak > 0 ? Math.max(0, (peak - equity) / peak) : null;
  const ddStart = equity !== null && start !== null && start > 0 ? Math.max(0, (start - equity) / start) : null;
  const staleAfter = lim ? (num(lim.stale_after_seconds) ?? 5) : 5;
  const spreadStale = s.lastTickAt === null || nowMs - s.lastTickAt > staleAfter * 1000;
  const spread = s.lastTick ? (num(s.lastTick.ask) ?? 0) - (num(s.lastTick.bid) ?? 0) : null;
  return {
    equity,
    pnlDay,
    dailyLimitUsd,
    dailyUsed,
    ddPeak,
    ddStart,
    marginLevel: a ? num(a.margin_level_pct) : null,
    spread,
    spreadStale,
  };
}
