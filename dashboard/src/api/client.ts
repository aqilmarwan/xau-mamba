import type { EquityPoint, KillResponse, LatencySummary, LimitsView, RiskEvent, StateResponse } from "./types";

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
