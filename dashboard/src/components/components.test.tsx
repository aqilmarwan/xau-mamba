import type { GateStatus } from "../api/types";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { limits } from "../test/fixtures";
import { KillSwitch } from "./KillSwitch";
import { LimitBar } from "./LimitBar";
import { MarginGauge, marginZone } from "./MarginGauge";
import { StaleBanner } from "./Banners";
import { pricesStatus } from "./Header";
import { EventsFeed, StrategyCard } from "./Cards";
import { OrdersTable } from "./Tables";
import { initialState } from "../lib/live";

describe("MarginGauge", () => {
  it("draws markers at the configured 100% and 70% thresholds", () => {
    render(<MarginGauge level={250} limits={limits} />);
    expect(screen.getByTestId("marker-warn")).toHaveTextContent("100%");
    expect(screen.getByTestId("marker-warn")).toHaveStyle({ left: "50%" });
    expect(screen.getByTestId("marker-close")).toHaveTextContent("70%");
    expect(screen.getByTestId("marker-close")).toHaveStyle({ left: "35%" });
  });

  it.each([
    [250, "ok"],
    [100, "ok"],
    [99.9, "warn"],
    [70, "warn"],
    [69.9, "bad"],
    [null, "none"],
  ] as const)("level %s is zone %s", (level, zone) => {
    expect(marginZone(level, 100, 70)).toBe(zone);
    render(<MarginGauge level={level} limits={limits} />);
    expect(screen.getByTestId("margin-gauge")).toHaveAttribute("data-zone", zone);
  });

  it("shows a friendly label with no positions", () => {
    render(<MarginGauge level={null} limits={limits} />);
    expect(screen.getByText("no positions")).toBeInTheDocument();
  });
});

describe("risk limit bars are scaled to the limit", () => {
  const width = (name: string) => (screen.getByRole("meter", { name }).firstElementChild as HTMLElement).style.width;
  const tone = (name: string) => (screen.getByRole("meter", { name }).firstElementChild as HTMLElement).className;

  it.each([
    // [used = value/limit, expected width, expected tone]
    [0, "0%", "fill-ok"],
    [0.52, "52%", "fill-ok"], // 26% loss vs 50% limit
    [0.7, "70%", "fill-warn"],
    [31.25 / 31.25, "100%", "fill-bad"], // exactly at the limit
    [32.5 / 31.25, "100%", "fill-bad"], // daily loss over the limit
    [0.445 / 0.4, "100%", "fill-bad"], // drawdown 44.5% vs 40%
  ])("used %s -> width %s (%s)", (used, w, cls) => {
    render(<LimitBar used={used} label="L" left="x" right="y" />);
    expect(width("L")).toBe(w);
    expect(tone("L")).toContain(cls);
  });

  it("no data or a profit gives an empty bar", () => {
    render(<LimitBar used={null} label="L" left="-" right="-" />);
    expect(width("L")).toBe("0%");
  });
});

describe("LimitBar", () => {
  it("fills proportionally and caps at the limit", () => {
    const { rerender } = render(<LimitBar used={0.4} label="Daily loss" left="-$12" right="25%" />);
    expect(screen.getByRole("meter", { name: "Daily loss" })).toHaveAttribute("aria-valuenow", "40");
    rerender(<LimitBar used={3} label="Daily loss" left="-$99" right="25%" />);
    expect(screen.getByRole("meter", { name: "Daily loss" })).toHaveAttribute("aria-valuenow", "100");
  });
});

describe("KillSwitch", () => {
  const notKilled = { killed: false, reason: null, ts_ns: 0 };

  afterEach(() => vi.unstubAllGlobals());

  it("requires typing KILL exactly before the confirm button works", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(JSON.stringify({ accepted: true, already_killed: false, kill: notKilled }), { status: 202 }),
    );
    vi.stubGlobal("fetch", fetchMock);
    render(<KillSwitch kill={notKilled} tz="UTC" />);
    fireEvent.click(screen.getByTestId("kill-open"));
    const confirm = screen.getByTestId("kill-confirm");
    expect(confirm).toBeDisabled();
    for (const wrong of ["kill", "KIL", "KILL ", " KILL", "KILLL"]) {
      fireEvent.change(screen.getByTestId("kill-input"), { target: { value: wrong } });
      expect(confirm).toBeDisabled();
    }
    fireEvent.click(confirm);
    expect(fetchMock).not.toHaveBeenCalled();
    fireEvent.change(screen.getByTestId("kill-input"), { target: { value: "KILL" } });
    expect(confirm).toBeEnabled();
    fireEvent.click(confirm);
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/kill");
    expect(init.method).toBe("POST");
    expect(JSON.parse(String(init.body))).toEqual({ confirm: "KILL" });
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
  });

  it("Escape and Cancel close the dialog without calling the API", () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    render(<KillSwitch kill={notKilled} tz="UTC" />);
    fireEvent.click(screen.getByTestId("kill-open"));
    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    fireEvent.click(screen.getByTestId("kill-open"));
    fireEvent.click(screen.getByText("Cancel"));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("shows the server error and stays open when the request fails", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response("nope", { status: 500 })));
    render(<KillSwitch kill={notKilled} tz="UTC" />);
    fireEvent.click(screen.getByTestId("kill-open"));
    fireEvent.change(screen.getByTestId("kill-input"), { target: { value: "KILL" } });
    fireEvent.click(screen.getByTestId("kill-confirm"));
    expect(await screen.findByText(/HTTP 500/)).toBeInTheDocument();
    expect(screen.getByRole("dialog")).toBeInTheDocument();
  });

  it("warns loudly when the engine never confirms the kill", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response("{}", { status: 202 })));
    render(<KillSwitch kill={notKilled} tz="UTC" />);
    fireEvent.click(screen.getByTestId("kill-open"));
    fireEvent.change(screen.getByTestId("kill-input"), { target: { value: "KILL" } });
    fireEvent.click(screen.getByTestId("kill-confirm"));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    await act(async () => {
      await vi.advanceTimersByTimeAsync(8100);
    });
    expect(screen.getByTestId("kill-no-confirm")).toBeInTheDocument();
    vi.useRealTimers();
  });

  it("shows the killed state and offers NO reset control", () => {
    render(<KillSwitch kill={{ killed: true, reason: "hard loss kill", ts_ns: 1_765_000_000_000_000_000 }} tz="UTC" />);
    expect(screen.getByTestId("kill-fired")).toHaveTextContent("hard loss kill");
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
    expect(document.body.textContent?.toLowerCase()).not.toMatch(/reset kill|un-?kill|re-?enable/);
    expect(screen.getByText(/command line/i)).toBeInTheDocument();
  });

  it("can be disabled while the feed is down", () => {
    render(<KillSwitch kill={notKilled} tz="UTC" disabled />);
    expect(screen.getByTestId("kill-open")).toBeDisabled();
  });
});

describe("StaleBanner", () => {
  it("is hidden when everything is fresh", () => {
    const s = { ...initialState, ws: "open" as const, loaded: true };
    const { container } = render(<StaleBanner s={s} now={0} marketStale={false} />);
    expect(container).toBeEmptyDOMElement();
  });
  it("shouts when the feed is lost after loading", () => {
    const s = { ...initialState, ws: "closed" as const, loaded: true, lastMsgAt: 0 };
    render(<StaleBanner s={s} now={30_000} marketStale={false} />);
    expect(screen.getByTestId("stale-banner")).toHaveTextContent(/STALE/);
    expect(screen.getByTestId("stale-banner")).toHaveTextContent("30s");
  });
  it("warns on stale ticks while the feed itself is fine", () => {
    const s = { ...initialState, ws: "open" as const, loaded: true };
    render(<StaleBanner s={s} now={0} marketStale />);
    expect(screen.getByTestId("stale-banner")).toHaveTextContent(/No fresh ticks/);
  });
});

describe("OrdersTable", () => {
  it("labels the execution feed and uses one row format", () => {
    const rep = (state: "FILLED" | "REJECTED") => ({
      client_order_id: "00000000-0000-4000-8000-000000000001",
      broker_order_id: 1,
      position_id: null,
      state,
      filled_lots: "0.01",
      fill_price: state === "FILLED" ? "2666.51" : null,
      ts_ns: 1_765_000_000_000_000_000,
      send_ts_ns: null,
      ack_latency_ms: state === "FILLED" ? 205 : null,
      error: state === "REJECTED" ? "MARKET_CLOSED" : null,
      route: "openapi" as const,
      exec_id: null,
    });
    render(<OrdersTable orders={[]} reports={[rep("FILLED"), rep("REJECTED")]} tz="UTC" />);
    expect(screen.getByRole("heading", { name: "Last executions" })).toBeInTheDocument();
    const rows = screen.getAllByRole("listitem");
    expect(rows[0]).toHaveTextContent("FILLED");
    expect(rows[0]).toHaveTextContent("2666.51");
    expect(rows[0]).toHaveTextContent("205 ms");
    expect(rows[1]).toHaveTextContent("MARKET_CLOSED");
  });
});

describe("pricesStatus", () => {
  it("never says live while the broker link is down", () => {
    expect(pricesStatus(true, "reconnecting", false)).toEqual({ text: "unknown", tone: "bad" });
    expect(pricesStatus(true, "down", false).text).toBe("unknown");
    expect(pricesStatus(true, "connected", false)).toEqual({ text: "live", tone: "ok" });
    expect(pricesStatus(true, "connected", true)).toEqual({ text: "stale", tone: "warn" });
    expect(pricesStatus(false, undefined, true).text).toBe("unknown");
  });
});

describe("StrategyCard seeded badge", () => {
  const gate = (over: Partial<GateStatus> = {}): Record<string, GateStatus> => ({
    momentum_v1: {
      strategy_id: "momentum_v1",
      enabled: true,
      rolling_sharpe: 1.2,
      n_trades: 34,
      threshold: 1,
      min_trades: 30,
      rank: 1,
      seeded_trades: 30,
      ts_ns: 1,
      ...over,
    },
  });

  it("shows an amber 'seeded from backtest' badge when seeds are in the window", () => {
    render(<StrategyCard gate={gate()} />);
    expect(screen.getByTestId("seed-badge")).toHaveTextContent("seeded from backtest: 30 of 34 trades");
    expect(screen.getByTestId("seed-badge")).toHaveTextContent(/not live evidence/);
  });

  it("is absent when every trade is live", () => {
    render(<StrategyCard gate={gate({ seeded_trades: 0 })} />);
    expect(screen.queryByTestId("seed-badge")).not.toBeInTheDocument();
  });

  it("never claims more seeds than trades in the window", () => {
    render(<StrategyCard gate={gate({ seeded_trades: 50, n_trades: 34 })} />);
    expect(screen.getByTestId("seed-badge")).toHaveTextContent("34 of 34");
  });
});

describe("EventsFeed", () => {
  it("shows the gate-not-seeded event as a readable warning", () => {
    render(
      <EventsFeed
        tz="UTC"
        events={[{ kind: "GATE_NOT_SEEDED", severity: "warn", ts_ns: 1_765_000_000_000_000_000, message: "no backtest seed" }]}
      />,
    );
    const row = screen.getByTestId("events-feed").querySelector("li");
    expect(row).toHaveClass("sev-warn");
    expect(row).toHaveTextContent("GATE NOT SEEDED");
    expect(row).toHaveTextContent("no backtest seed");
  });
});
