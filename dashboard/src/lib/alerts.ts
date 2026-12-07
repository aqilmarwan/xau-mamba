import type { ConnectionStatus, RiskEvent, RiskEventKind } from "../api/types";
import type { WsState } from "./live";

export interface AlertItem {
  id: number;
  title: string;
  body: string;
  critical: boolean;
  ts: number;
}

// BRIEF §8 alert set: kill switch fired, daily limit hit, margin warnings,
// disconnects/reconnects, rejected orders, stale data.
const ALERT_KINDS: ReadonlySet<RiskEventKind> = new Set<RiskEventKind>([
  "KILL_SWITCH",
  "TRAILING_DD_KILL",
  "HARD_LOSS_KILL",
  "DAILY_LIMIT",
  "MARGIN_WARN",
  "MARGIN_CLOSE",
  "DISCONNECTED",
  "ORDER_REJECTED",
  "STALE_DATA",
  "UNPROTECTED_POSITION",
  "RECONCILE_MISMATCH",
  "GATE_NOT_SEEDED",
]);

const TITLES: Partial<Record<RiskEventKind, string>> = {
  KILL_SWITCH: "KILL SWITCH FIRED",
  TRAILING_DD_KILL: "KILL: trailing drawdown",
  HARD_LOSS_KILL: "KILL: hard loss",
  DAILY_LIMIT: "Daily loss limit hit",
  MARGIN_WARN: "Margin warning (below 100%)",
  MARGIN_CLOSE: "Margin critical (below 70%)",
  DISCONNECTED: "Broker disconnected",
  ORDER_REJECTED: "Order rejected",
  STALE_DATA: "Stale market data",
  UNPROTECTED_POSITION: "Position without SL/TP",
  RECONCILE_MISMATCH: "Reconciliation mismatch",
  GATE_NOT_SEEDED: "Sharpe gate not seeded: shadow only",
};

let seq = 0;

export function alertForEvent(e: RiskEvent, now = Date.now()): AlertItem | null {
  if (!ALERT_KINDS.has(e.kind)) return null;
  return {
    id: ++seq,
    title: TITLES[e.kind] ?? e.kind,
    body: e.message,
    critical: e.severity === "critical",
    ts: now,
  };
}

/** Reconnect notice: a link coming back after being away. */
export function alertForConnection(prev: ConnectionStatus | undefined, next: ConnectionStatus, now = Date.now()): AlertItem | null {
  if (!prev || prev.state === next.state) return null;
  if (next.state === "connected") {
    return { id: ++seq, title: "Broker reconnected", body: `${next.link} is back`, critical: false, ts: now };
  }
  if (next.state === "down") {
    return { id: ++seq, title: "Broker link DOWN", body: `${next.link} is down`, critical: true, ts: now };
  }
  return null;
}

export function alertForWs(prev: WsState, next: WsState, now = Date.now()): AlertItem | null {
  if (prev === "open" && next === "closed") {
    return { id: ++seq, title: "Dashboard lost the engine", body: "WebSocket closed, retrying", critical: true, ts: now };
  }
  if (prev === "closed" && next === "open") {
    return { id: ++seq, title: "Dashboard reconnected", body: "live feed restored", critical: false, ts: now };
  }
  return null;
}

export function notificationsSupported(): boolean {
  return typeof window !== "undefined" && "Notification" in window;
}

export function notify(a: AlertItem): void {
  if (!notificationsSupported() || Notification.permission !== "granted") return;
  try {
    new Notification(a.title, { body: a.body, tag: a.title, requireInteraction: a.critical });
  } catch {
    // Some mobile browsers only allow notifications through a service worker. In-page toasts remain.
  }
}
