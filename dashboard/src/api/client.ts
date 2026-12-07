import type {
  BacktestComparison,
  BacktestDetail,
  BacktestRun,
  EquityPoint,
  KillResponse,
  LatencySummary,
  LimitsView,
  RiskEvent,
  StateResponse,
} from "./types";

async function get<T>(path: string): Promise<T> {
  const r = await fetch(path, { headers: { accept: "application/json" } });
  if (!r.ok) throw new Error(`${path}: HTTP ${r.status}`);
  return (await r.json()) as T;
}

export const api = {
  state: () => get<StateResponse>("/state"),
  limits: () => get<LimitsView>("/limits"),
  equity: () => get<EquityPoint[]>("/equity"),
  riskEvents: (limit = 50) => get<RiskEvent[]>(`/risk-events?limit=${limit}`),
  latency: () => get<LatencySummary>("/latency/summary"),
  backtests: () => get<BacktestRun[]>("/backtests"),
  backtest: (id: string) => get<BacktestDetail>(`/backtests/${encodeURIComponent(id)}`),
  comparison: (id: string) => get<BacktestComparison>(`/backtests/${encodeURIComponent(id)}/comparison`),
  async kill(): Promise<KillResponse> {
    const r = await fetch("/kill", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ confirm: "KILL" }),
    });
    if (!r.ok) throw new Error(`kill failed: HTTP ${r.status}`);
    return (await r.json()) as KillResponse;
  },
};
