// Turns a run's metrics.json (quant-research's format, not a pydantic contract) into display
// rows. Known keys get labels and units in a fixed order; unknown keys are still shown
// (as-is) so a newer writer never silently loses a metric. AFTER-COST metrics come first;
// pre-cost figures only appear in their own clearly labelled section.

export interface Row {
  key: string;
  label: string;
  value: string;
  hint?: string;
}
export interface Section {
  id: string;
  title: string;
  note?: string;
  muted?: boolean;
  rows: Row[];
}

type Unit = "usd" | "pct" | "pct_frac" | "ratio" | "int" | "secs" | "num" | "text";
interface Spec {
  label: string;
  unit: Unit;
  hint?: string;
}

const AFTER: Record<string, Spec> = {
  net_pnl_usd: { label: "Net P&L", unit: "usd" },
  total_return_pct: { label: "Total return", unit: "pct" },
  final_equity_usd: { label: "Final equity", unit: "usd" },
  sharpe_per_trade_gate: { label: "Sharpe (per trade, gate basis)", unit: "ratio", hint: "primary; not annualised" },
  sharpe_per_trade_equity: { label: "Sharpe (per trade, on equity)", unit: "ratio" },
  sharpe_daily_annualised: { label: "Sharpe (daily, annualised)", unit: "ratio" },
  sortino_per_trade_gate: { label: "Sortino (per trade, gate basis)", unit: "ratio" },
  sortino_per_trade_equity: { label: "Sortino (per trade, on equity)", unit: "ratio" },
  sortino_daily_annualised: { label: "Sortino (daily, annualised)", unit: "ratio" },
  max_drawdown_pct: { label: "Max drawdown (%)", unit: "pct", hint: "mark-to-market, from peak" },
  max_drawdown_usd: { label: "Max drawdown (USD)", unit: "usd" },
  n_trades: { label: "Trades", unit: "int" },
  n_trading_days: { label: "Trading days", unit: "int" },
  trades_per_day: { label: "Trades per day", unit: "num" },
  win_rate: { label: "Win rate", unit: "pct_frac" },
  profit_factor: { label: "Profit factor", unit: "ratio" },
  expectancy_usd: { label: "Expectancy per trade", unit: "usd" },
  expectancy_r: { label: "Expectancy (R)", unit: "ratio" },
  expectancy_return_equity: { label: "Expectancy (% of equity)", unit: "pct_frac" },
  avg_win_usd: { label: "Average win", unit: "usd" },
  avg_loss_usd: { label: "Average loss", unit: "usd" },
  avg_hold_s: { label: "Average hold", unit: "secs" },
  median_hold_s: { label: "Median hold", unit: "secs" },
};

const COSTS: Record<string, Spec> = {
  spread_usd: { label: "Spread cost", unit: "usd" },
  commission_usd: { label: "Commission", unit: "usd" },
  slippage_usd: { label: "Slippage", unit: "usd" },
  total_execution_and_commission_usd: { label: "Total costs", unit: "usd" },
  avg_cost_per_trade_usd: { label: "Cost per trade", unit: "usd" },
  costs_pct_of_pre_cost_pnl: { label: "Costs as share of pre-cost P&L", unit: "pct" },
};

const EXECUTION: Record<string, Spec> = {
  fill_rate: { label: "Fill rate", unit: "pct_frac", hint: "filled entry orders / entry orders sent" },
  orders_sent: { label: "Entry orders sent", unit: "int" },
  orders_filled: { label: "Entry orders filled", unit: "int" },
};

const GATE: Record<string, Spec> = {
  threshold: { label: "Sharpe threshold", unit: "num" },
  min_trades: { label: "Min trades", unit: "int" },
  window_trades: { label: "Window (trades)", unit: "int" },
  final_rolling_sharpe: { label: "Final rolling Sharpe", unit: "ratio" },
  final_window_n: { label: "Trades in final window", unit: "int" },
  fraction_of_trades_gate_open: { label: "Share of trades with gate open", unit: "pct_frac" },
  net_pnl_usd_of_gate_open_trades: { label: "Net P&L of gate-open trades", unit: "usd" },
  open_at_end: { label: "Gate open at end", unit: "text" },
};

const RISK: Record<string, Spec> = {
  killed: { label: "Kill switch fired", unit: "text" },
  kill_reason: { label: "Kill reason", unit: "text" },
};

const MC: Record<string, Spec> = {
  p_kill_any: { label: "P(any kill)", unit: "pct_frac" },
  p_trailing_dd_kill: { label: "P(trailing drawdown kill)", unit: "pct_frac" },
  p_hard_loss_kill: { label: "P(hard loss kill)", unit: "pct_frac" },
  p_daily_limit_any: { label: "P(daily limit hit)", unit: "pct_frac" },
  p_terminal_below_start: { label: "P(end below start)", unit: "pct_frac" },
  median_days_to_ruin: { label: "Median days to ruin", unit: "num" },
  horizon_days: { label: "Horizon (days)", unit: "int" },
  n_paths: { label: "Paths", unit: "int" },
};

export function formatValue(v: unknown, unit: Unit): string {
  if (v === null || v === undefined) return "n/a";
  if (typeof v === "boolean") return v ? "yes" : "no";
  if (unit === "text") return String(v);
  const n = typeof v === "number" ? v : Number(v);
  if (!Number.isFinite(n)) return String(v);
  const grp = (x: number, d: number) =>
    x.toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d });
  switch (unit) {
    case "usd":
      return `${n < 0 ? "-" : ""}$${grp(Math.abs(n), 2)}`;
    case "pct":
      return `${grp(n, 2)}%`;
    case "pct_frac":
      return `${grp(n * 100, 1)}%`;
    case "ratio":
      return grp(n, 3);
    case "int":
      return grp(n, 0);
    case "secs":
      return n < 120 ? `${grp(n, 0)} s` : n < 7200 ? `${grp(n / 60, 1)} min` : `${grp(n / 3600, 1)} h`;
    default:
      return grp(n, 2);
  }
}

function asRecord(x: unknown): Record<string, unknown> | null {
  return x !== null && typeof x === "object" && !Array.isArray(x) ? (x as Record<string, unknown>) : null;
}

function rowsFor(block: unknown, specs: Record<string, Spec>, skip: ReadonlySet<string> = new Set()): Row[] {
  const rec = asRecord(block);
  if (!rec) return [];
  const rows: Row[] = [];
  for (const [key, spec] of Object.entries(specs)) {
    if (key in rec) rows.push({ key, label: spec.label, value: formatValue(rec[key], spec.unit), hint: spec.hint });
  }
  for (const [key, v] of Object.entries(rec)) {
    if (key in specs || skip.has(key) || (asRecord(v) !== null) || Array.isArray(v)) continue;
    rows.push({ key, label: key.replace(/_/g, " "), value: formatValue(v, "num") });
  }
  return rows;
}

/** After-cost sections first; pre-cost last and labelled. Empty sections are dropped. */
export function metricsSections(metrics: Record<string, unknown>): Section[] {
  const mc = asRecord(asRecord(metrics["monte_carlo"])?.["combined"]);
  const pre = asRecord(metrics["pre_cost"]);
  const preRows: Row[] = pre
    ? [
        { key: "net_pnl_usd", label: "Net P&L (pre-cost)", value: formatValue(pre["net_pnl_usd"], "usd") },
        {
          key: "sharpe_per_trade_gate",
          label: "Sharpe (pre-cost, per trade)",
          value: formatValue(pre["sharpe_per_trade_gate"], "ratio"),
        },
      ]
    : [];
  const sections: Section[] = [
    { id: "after", title: "After costs", rows: rowsFor(metrics["after_costs"], AFTER) },
    { id: "costs", title: "Costs", rows: rowsFor(metrics["costs"], COSTS) },
    { id: "execution", title: "Execution", rows: rowsFor(metrics["execution"], EXECUTION, new Set(["by_type"])) },
    { id: "gate", title: "Sharpe gate replay", rows: rowsFor(metrics["gate"], GATE) },
    { id: "risk", title: "Risk engine", rows: rowsFor(metrics["risk"], RISK, new Set(["events"])) },
    { id: "mc", title: "Monte Carlo (risk of ruin)", rows: rowsFor(mc, MC) },
    {
      id: "pre",
      title: "Pre-cost (comparison only)",
      note: typeof pre?.["label"] === "string" ? String(pre["label"]) : "Before spread, slippage and commission. Never use these to judge the strategy.",
      muted: true,
      rows: preRows,
    },
  ];
  return sections.filter((s) => s.rows.length > 0);
}
