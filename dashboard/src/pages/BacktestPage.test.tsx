import { render, screen, waitFor } from "@testing-library/react";
import type { BacktestComparison, BacktestDetail, BacktestRun } from "../api/types";
import { limits } from "../test/fixtures";
import { BacktestPage, ComparisonPanel, MetricsPanel } from "./BacktestPage";

vi.mock("lightweight-charts", () => {
  const series = { setData: vi.fn() };
  const chart = { addSeries: vi.fn(() => series), timeScale: () => ({ fitContent: vi.fn() }), remove: vi.fn() };
  return { createChart: vi.fn(() => chart), LineSeries: {}, AreaSeries: {}, ColorType: { Solid: "solid" } };
});

const run = (id: string, over: Partial<BacktestRun> = {}): BacktestRun => ({
  run_id: id,
  strategy_id: "toy",
  created_utc: "2026-01-01T00:00:00+00:00",
  n_trades: 9,
  net_pnl_usd: "42.80",
  sharpe_per_trade_gate: 0.26,
  fill_rate: 0.43,
  killed: false,
  ...over,
});

const detail = (id: string, over: Partial<BacktestDetail> = {}): BacktestDetail => ({
  ...run(id),
  meta: { seed: 1, git_sha: "abcdef1234", data: { first_ts_ns: 1_765_000_000_000_000_000, last_ts_ns: 1_765_000_100_000_000_000 } },
  metrics: { after_costs: { net_pnl_usd: "42.80" }, pre_cost: { label: "PRE-COST", net_pnl_usd: "77.52" } },
  equity: [
    { ts_ns: 1_765_000_000_000_000_000, equity: "125", balance: "125", drawdown_pct: 0 },
    { ts_ns: 1_765_000_060_000_000_000, equity: "120", balance: "125", drawdown_pct: 4 },
  ],
  n_trades_file: 9,
  ...over,
});

const comparison = (over: Partial<BacktestComparison> = {}): BacktestComparison => {
  const empty = {
    n_trades: 0, orders_sent: null, orders_filled: null, fill_rate: null, avg_slippage_usd_per_oz: null,
    sharpe_per_trade: null, net_pnl_usd: null, latency_p50_ms: null, latency_p95_ms: null,
    latency_note: null, first_ts_ns: null, last_ts_ns: null,
  };
  return {
    run_id: "r",
    backtest: { ...empty, label: "backtest", fill_rate: 0.43, n_trades: 9 },
    live: { ...empty, label: "demo" },
    notes: ["No demo trades or orders recorded yet."],
    ...over,
  };
};

function stubApi(routes: Record<string, unknown>) {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      const hit = routes[url];
      if (hit === undefined) return new Response("nope", { status: 404 });
      return new Response(JSON.stringify(hit), { status: 200 });
    }),
  );
}

afterEach(() => vi.unstubAllGlobals());

describe("BacktestPage", () => {
  it("shows a clear empty state when there are no runs", async () => {
    stubApi({ "/backtests": [], "/limits": limits });
    render(<BacktestPage runId={null} />);
    expect(await screen.findByTestId("no-runs")).toHaveTextContent(/No backtest runs yet/);
  });

  it("lists runs, opens the newest, and renders charts, metrics and the comparison", async () => {
    stubApi({
      "/backtests": [run("r-new"), run("r-old", { killed: true })],
      "/limits": limits,
      "/backtests/r-new": detail("r-new"),
      "/backtests/r-new/comparison": comparison(),
    });
    render(<BacktestPage runId={null} />);
    const list = await screen.findByTestId("run-list");
    expect(list.querySelectorAll("li")).toHaveLength(2);
    expect(list).toHaveTextContent("KILLED");
    expect(await screen.findByTestId("bt-equity")).toBeInTheDocument();
    expect(screen.getByTestId("bt-drawdown")).toBeInTheDocument();
    expect(screen.getByTestId("metrics-after")).toBeInTheDocument();
    expect(await screen.findByTestId("comparison-table")).toBeInTheDocument();
    expect(screen.getByTestId("cmp-note")).toHaveTextContent("No demo trades");
    expect(screen.getAllByText("no data").length).toBeGreaterThan(0);
  });

  it("marks the selected run and loads it", async () => {
    stubApi({
      "/backtests": [run("a"), run("b")],
      "/limits": limits,
      "/backtests/b": detail("b"),
      "/backtests/b/comparison": comparison(),
    });
    render(<BacktestPage runId="b" />);
    const link = (await screen.findAllByRole("link")).find((a) => a.getAttribute("aria-current") === "true");
    expect(link).toHaveAttribute("href", "#/backtests/b");
    await screen.findByTestId("bt-equity");
  });

  it("says so when a run has no equity curve", async () => {
    stubApi({
      "/backtests": [run("a")],
      "/limits": limits,
      "/backtests/a": detail("a", { equity: [] }),
      "/backtests/a/comparison": comparison(),
    });
    render(<BacktestPage runId="a" />);
    expect(await screen.findByTestId("no-equity")).toBeInTheDocument();
  });

  it("shows an error when the run fails to load, without crashing the list", async () => {
    stubApi({ "/backtests": [run("a")], "/limits": limits });
    render(<BacktestPage runId="a" />);
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent(/Could not load run a/));
    expect(screen.getByTestId("run-list")).toBeInTheDocument();
  });

  it("flags synthetic data and a fired kill switch on the summary", async () => {
    stubApi({
      "/backtests": [run("a")],
      "/limits": limits,
      "/backtests/a": detail("a", { data_source: "synthetic", killed: true }),
      "/backtests/a/comparison": comparison(),
    });
    render(<BacktestPage runId="a" />);
    expect(await screen.findByText("synthetic data")).toBeInTheDocument();
    expect(screen.getAllByText("kill switch fired").length).toBeGreaterThan(0);
  });
});

describe("MetricsPanel", () => {
  it("renders after-cost first and the pre-cost section last and labelled", () => {
    render(<MetricsPanel run={{ metrics: detail("a").metrics }} />);
    const secs = screen.getAllByTestId(/^metrics-/).map((e) => e.getAttribute("data-testid"));
    expect(secs).toEqual(["metrics-after", "metrics-pre"]);
    expect(screen.getByTestId("metrics-pre")).toHaveTextContent(/comparison only/i);
    expect(screen.getByTestId("metrics-pre")).toHaveTextContent("PRE-COST");
  });
  it("copes with no metrics", () => {
    render(<MetricsPanel run={{ metrics: {} }} />);
    expect(screen.getByText(/no metrics/i)).toBeInTheDocument();
  });
});

describe("ComparisonPanel", () => {
  it("shows errors gracefully", () => {
    render(<ComparisonPanel cmp={{ state: "error", message: "HTTP 500" }} />);
    expect(screen.getByText(/Comparison unavailable: HTTP 500/)).toBeInTheDocument();
  });
});
