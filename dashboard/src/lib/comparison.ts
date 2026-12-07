import type { BacktestComparison, ComparisonSide } from "../api/types";

export interface CompareRow {
  key: string;
  label: string;
  backtest: string;
  live: string;
  delta: string;
  /** true when live is meaningfully worse than the backtest assumed; null = unknown */
  worse: boolean | null;
  hint?: string;
}

const dash = "no data";

function fmt(n: number | null | undefined, digits: number, suffix = ""): string {
  if (n === null || n === undefined || !Number.isFinite(n)) return dash;
  return `${n.toLocaleString("en-US", { minimumFractionDigits: digits, maximumFractionDigits: digits })}${suffix}`;
}

function money(s: string | null | undefined): string {
  if (s === null || s === undefined) return dash;
  const n = Number(s);
  if (!Number.isFinite(n)) return dash;
  return `${n < 0 ? "-" : ""}$${Math.abs(n).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
}

function delta(bt: number | null, live: number | null, digits: number, suffix: string, scale = 1): string {
  if (bt === null || live === null) return "";
  const d = (live - bt) * scale;
  return `${d > 0 ? "+" : ""}${d.toLocaleString("en-US", { minimumFractionDigits: digits, maximumFractionDigits: digits })}${suffix}`;
}

/** `lowerIsWorse`: true for fill rate / Sharpe, false for slippage / latency. */
function worse(bt: number | null, live: number | null, lowerIsWorse: boolean, tol: number): boolean | null {
  if (bt === null || live === null) return null;
  const d = live - bt;
  if (Math.abs(d) <= tol) return false;
  return lowerIsWorse ? d < 0 : d > 0;
}

export function compareRows(c: BacktestComparison): CompareRow[] {
  const b: ComparisonSide = c.backtest;
  const l: ComparisonSide = c.live;
  const lv = (x: number | null | undefined) => (x === undefined ? null : x);
  return [
    {
      key: "sharpe",
      label: "Sharpe, after costs",
      backtest: fmt(b.sharpe_per_trade, 3),
      live: fmt(l.sharpe_per_trade, 3),
      delta: delta(lv(b.sharpe_per_trade), lv(l.sharpe_per_trade), 3, ""),
      worse: worse(lv(b.sharpe_per_trade), lv(l.sharpe_per_trade), true, 0.05),
      hint: "per trade, not annualised; same statistic as the Sharpe gate",
    },
    {
      key: "fill",
      label: "Fill rate",
      backtest: fmt(b.fill_rate === null ? null : b.fill_rate * 100, 1, "%"),
      live: fmt(l.fill_rate === null ? null : l.fill_rate * 100, 1, "%"),
      delta: delta(lv(b.fill_rate), lv(l.fill_rate), 1, " pp", 100),
      worse: worse(lv(b.fill_rate), lv(l.fill_rate), true, 0.03),
      hint: "filled entry orders / entry orders sent",
    },
    {
      key: "slip",
      label: "Slippage vs limit price",
      backtest: fmt(b.avg_slippage_usd_per_oz, 3, " USD/oz"),
      live: fmt(l.avg_slippage_usd_per_oz, 3, " USD/oz"),
      delta: delta(lv(b.avg_slippage_usd_per_oz), lv(l.avg_slippage_usd_per_oz), 3, ""),
      worse: worse(lv(b.avg_slippage_usd_per_oz), lv(l.avg_slippage_usd_per_oz), false, 0.01),
      hint: "average ADVERSE move on filled limit/stop orders; positive = worse than the order price",
    },
    {
      key: "lat50",
      label: "Latency p50",
      backtest: fmt(b.latency_p50_ms, 0, " ms"),
      live: fmt(l.latency_p50_ms, 0, " ms"),
      delta: delta(lv(b.latency_p50_ms), lv(l.latency_p50_ms), 0, " ms"),
      worse: worse(lv(b.latency_p50_ms), lv(l.latency_p50_ms), false, 25),
      hint: b.latency_note ?? undefined,
    },
    {
      key: "lat95",
      label: "Latency p95",
      backtest: fmt(b.latency_p95_ms, 0, " ms"),
      live: fmt(l.latency_p95_ms, 0, " ms"),
      delta: delta(lv(b.latency_p95_ms), lv(l.latency_p95_ms), 0, " ms"),
      worse: worse(lv(b.latency_p95_ms), lv(l.latency_p95_ms), false, 50),
      hint: l.latency_note ?? undefined,
    },
    {
      key: "trades",
      label: "Trades",
      backtest: fmt(b.n_trades, 0),
      live: fmt(l.n_trades, 0),
      delta: "",
      worse: null,
    },
    {
      key: "pnl",
      label: "Net P&L, after costs",
      backtest: money(b.net_pnl_usd),
      live: money(l.net_pnl_usd),
      delta: "",
      worse: null,
      hint: "different windows and sizes: do not compare directly",
    },
  ];
}
