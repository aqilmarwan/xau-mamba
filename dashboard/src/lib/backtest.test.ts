import type { BacktestComparison, ComparisonSide } from "../api/types";
import { compareRows } from "./comparison";
import { formatValue, metricsSections } from "./metrics";
import { parseRoute, runHref } from "./route";

describe("routes", () => {
  it("parses hash routes", () => {
    expect(parseRoute("")).toEqual({ page: "live" });
    expect(parseRoute("#/")).toEqual({ page: "live" });
    expect(parseRoute("#/backtests")).toEqual({ page: "backtests", runId: null });
    expect(parseRoute("#/backtests/toy-1")).toEqual({ page: "backtests", runId: "toy-1" });
    expect(parseRoute(runHref("a b/c"))).toEqual({ page: "backtests", runId: "a b/c" });
    expect(parseRoute("#/nonsense")).toEqual({ page: "live" });
  });
});

describe("metrics sections", () => {
  const metrics = {
    pre_cost: { label: "PRE-COST (mid-to-mid)", net_pnl_usd: "77.52", sharpe_per_trade_gate: 0.36 },
    after_costs: { net_pnl_usd: "42.80", n_trades: 9, win_rate: 0.5555, max_drawdown_pct: 40.27, brand_new_metric: 1.5, sharpe_daily_annualised: null },
    costs: { spread_usd: "20.64" },
    execution: { fill_rate: 0.4286, by_type: { LIMIT: { fill_rate: 1 } } },
    risk: { killed: true, kill_reason: "dd", events: { KILL_SWITCH: 1 } },
    monte_carlo: { combined: { p_kill_any: 1, horizon_days: 250 } },
  };

  it("puts after-cost first and pre-cost last, labelled", () => {
    const ids = metricsSections(metrics).map((s) => s.id);
    expect(ids[0]).toBe("after");
    expect(ids.at(-1)).toBe("pre");
    const pre = metricsSections(metrics).at(-1);
    expect(pre?.title).toMatch(/pre-cost/i);
    expect(pre?.muted).toBe(true);
    expect(pre?.note).toContain("PRE-COST");
  });

  it("formats units and keeps unknown metrics visible", () => {
    const after = metricsSections(metrics)[0]!;
    const by = Object.fromEntries(after.rows.map((r) => [r.key, r.value]));
    expect(by["net_pnl_usd"]).toBe("$42.80");
    expect(by["win_rate"]).toBe("55.6%");
    expect(by["max_drawdown_pct"]).toBe("40.27%");
    expect(by["sharpe_daily_annualised"]).toBe("n/a");
    expect(by["brand_new_metric"]).toBe("1.50");
  });

  it("skips nested objects, and tolerates empty or odd input", () => {
    const ex = metricsSections(metrics).find((s) => s.id === "execution")!;
    expect(ex.rows.map((r) => r.key)).toEqual(["fill_rate"]);
    expect(metricsSections({})).toEqual([]);
    expect(metricsSections({ after_costs: "oops", costs: [1] })).toEqual([]);
  });

  it("formats values", () => {
    expect(formatValue(-35.35, "usd")).toBe("-$35.35");
    expect(formatValue(1369, "secs")).toBe("22.8 min");
    expect(formatValue(null, "ratio")).toBe("n/a");
    expect(formatValue(true, "text")).toBe("yes");
    expect(formatValue("x", "num")).toBe("x");
  });
});

const side = (over: Partial<ComparisonSide>): ComparisonSide => ({
  label: "demo",
  n_trades: 0,
  orders_sent: null,
  orders_filled: null,
  fill_rate: null,
  avg_slippage_usd_per_oz: null,
  sharpe_per_trade: null,
  net_pnl_usd: null,
  latency_p50_ms: null,
  latency_p95_ms: null,
  latency_note: null,
  first_ts_ns: null,
  last_ts_ns: null,
  ...over,
});
const cmp = (bt: Partial<ComparisonSide>, live: Partial<ComparisonSide>): BacktestComparison => ({
  run_id: "r",
  backtest: side({ label: "backtest", ...bt }),
  live: side(live),
  notes: [],
});

describe("comparison rows", () => {
  const by = (rows: ReturnType<typeof compareRows>, k: string) => rows.find((r) => r.key === k)!;

  it("handles a live side with no data at all", () => {
    const rows = compareRows(cmp({ sharpe_per_trade: 0.26, fill_rate: 0.43, latency_p50_ms: 200 }, {}));
    expect(by(rows, "sharpe").backtest).toBe("0.260");
    expect(by(rows, "sharpe").live).toBe("no data");
    expect(by(rows, "sharpe").delta).toBe("");
    expect(by(rows, "sharpe").worse).toBeNull();
    expect(by(rows, "fill").live).toBe("no data");
  });

  it("flags live as worse in the right direction per metric", () => {
    const rows = compareRows(
      cmp(
        { sharpe_per_trade: 0.5, fill_rate: 0.8, avg_slippage_usd_per_oz: 0.05, latency_p50_ms: 200 },
        { sharpe_per_trade: 0.1, fill_rate: 0.5, avg_slippage_usd_per_oz: 0.3, latency_p50_ms: 400 },
      ),
    );
    for (const k of ["sharpe", "fill", "slip", "lat50"]) expect(by(rows, k).worse, k).toBe(true);
    expect(by(rows, "fill").delta).toBe("-30.0 pp");
    expect(by(rows, "lat50").delta).toBe("+200 ms");
  });

  it("does not flag live when it is the same or better", () => {
    const rows = compareRows(
      cmp(
        { sharpe_per_trade: 0.5, fill_rate: 0.5, avg_slippage_usd_per_oz: 0.2, latency_p50_ms: 200 },
        { sharpe_per_trade: 0.9, fill_rate: 0.5, avg_slippage_usd_per_oz: 0.1, latency_p50_ms: 190 },
      ),
    );
    for (const k of ["sharpe", "fill", "slip", "lat50"]) expect(by(rows, k).worse, k).toBe(false);
  });

  it("never invents a delta for P&L and trade counts", () => {
    const rows = compareRows(cmp({ net_pnl_usd: "42.80", n_trades: 9 }, { net_pnl_usd: "-1.5", n_trades: 3 }));
    expect(by(rows, "pnl").delta).toBe("");
    expect(by(rows, "pnl").live).toBe("-$1.50");
    expect(by(rows, "trades").live).toBe("3");
  });
});
