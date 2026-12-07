import { account, event, limits, stateResponse, T0 } from "../test/fixtures";
import type { WsMessage } from "../api/types";
import { derive, initialState, mergeEvents, pushEquity, reduce, type LiveState } from "./live";

const withLimits = (s: LiveState = initialState): LiveState => reduce(s, { kind: "limits", limits });
const apply = (s: LiveState, msg: WsMessage, now = 1000) => reduce(s, { kind: "message", msg, now });

describe("reducer", () => {
  it("applies the REST snapshot", () => {
    const s = reduce(withLimits(), {
      kind: "snapshot",
      state: stateResponse({ kill: { killed: true, reason: "x", ts_ns: 5 } }),
      equity: [
        { ts_ns: T0, equity: "100", balance: "125" },
        { ts_ns: T0 + 2e9, equity: "101", balance: "125" },
      ],
      events: [event("MARGIN_WARN")],
      now: 1,
    });
    expect(s.loaded).toBe(true);
    expect(s.kill.killed).toBe(true);
    expect(s.equity.map((e) => e.equity)).toEqual([100, 101]);
    expect(s.events).toHaveLength(1);
  });

  it("account messages update the account and extend the equity curve", () => {
    let s = withLimits();
    s = apply(s, { type: "account", ts_ns: T0, data: account({ ts_ns: T0 }) });
    s = apply(s, { type: "account", ts_ns: T0 + 3e9, data: account({ ts_ns: T0 + 3e9, equity: "90" }) });
    expect(s.account?.equity).toBe("90");
    expect(s.equity).toHaveLength(2);
  });

  it("kill and connection messages are applied", () => {
    let s = apply(initialState, { type: "kill", ts_ns: 1, data: { killed: true, reason: "r", ts_ns: 1 } });
    expect(s.kill).toEqual({ killed: true, reason: "r", ts_ns: 1 });
    s = apply(s, { type: "connection", ts_ns: 1, data: { state: "down", ts_ns: 1, link: "openapi" } });
    expect(s.connections["openapi"]?.state).toBe("down");
  });

  it("tracks tick arrival time and spread history", () => {
    const s = apply(
      initialState,
      { type: "tick", ts_ns: T0, data: { ts_ns: T0, recv_ts_ns: T0, bid: "2650.10", ask: "2650.25" } },
      5000,
    );
    expect(s.lastTickAt).toBe(5000);
    expect(s.spreadHistory[0]).toBeCloseTo(0.15, 6);
  });

  it("dedupes risk events that arrive both in the snapshot and over the socket", () => {
    const e = event("DAILY_LIMIT", { severity: "critical" });
    const merged = mergeEvents([e], [e, event("STALE_DATA", { ts_ns: T0 + 1e9 })]);
    expect(merged).toHaveLength(2);
    expect(merged[0]?.kind).toBe("STALE_DATA"); // newest first
  });

  it("keeps the equity series strictly increasing in time", () => {
    let l = pushEquity([], { t: 10, equity: 1, balance: 1 });
    l = pushEquity(l, { t: 10, equity: 2, balance: 1 }); // same second: replace
    l = pushEquity(l, { t: 9, equity: 3, balance: 1 }); // older: ignored
    expect(l).toEqual([{ t: 10, equity: 2, balance: 1 }]);
  });
});

describe("derived risk numbers", () => {
  it("computes day pnl, daily limit use and drawdowns from the locked limits", () => {
    let s = withLimits();
    s = apply(s, { type: "account", ts_ns: T0, data: account({ equity: "100", peak_equity: "150", day_start_equity: "125", start_capital: "125" }) });
    const d = derive(s, 0);
    expect(d.pnlDay).toBe(-25);
    expect(d.dailyLimitUsd).toBe(31.25);
    expect(d.dailyUsed).toBeCloseTo(0.8, 6);
    expect(d.ddPeak).toBeCloseTo(1 / 3, 6);
    expect(d.ddStart).toBeCloseTo(0.2, 6);
    expect(d.marginLevel).toBe(250);
  });

  it("a profit consumes none of the daily limit", () => {
    let s = withLimits();
    s = apply(s, { type: "account", ts_ns: T0, data: account({ equity: "130" }) });
    expect(derive(s, 0).dailyUsed).toBe(0);
  });

  it("flags stale ticks using the configured threshold", () => {
    let s = withLimits();
    expect(derive(s, 1000).spreadStale).toBe(true); // no tick yet
    s = apply(s, { type: "tick", ts_ns: T0, data: { ts_ns: T0, recv_ts_ns: T0, bid: "1", ask: "2" } }, 1000);
    expect(derive(s, 5000).spreadStale).toBe(false);
    expect(derive(s, 6500).spreadStale).toBe(true); // > 5 s
  });

  it("is safe before anything has loaded", () => {
    const d = derive(initialState, 0);
    expect(d.equity).toBeNull();
    expect(d.dailyUsed).toBeNull();
  });
});

describe("limit usage fed to the bars", () => {
  const at = (equity: string, peak = "150") => {
    const s = reduce(initialState, { kind: "limits", limits });
    return derive(
      reduce(s, { kind: "message", now: 0, msg: { type: "account", ts_ns: T0, data: account({ equity, peak_equity: peak }) } }),
      0,
    );
  };
  it("daily loss: below, at and above the -31.25 limit; profit is zero", () => {
    expect(at("100").dailyUsed).toBeCloseTo(0.8, 6);
    expect(at("93.75").dailyUsed).toBeCloseTo(1, 6);
    expect(at("92.5").dailyUsed).toBeCloseTo(1.04, 6);
    expect(at("130").dailyUsed).toBe(0);
  });
  it("drawdown from peak vs 40% and loss from start vs 50%", () => {
    const d = at("83.25", "150"); // 44.5% below peak, 33.4% below start
    expect((d.ddPeak ?? 0) / 0.4).toBeGreaterThan(1);
    expect((d.ddStart ?? 0) / 0.5).toBeCloseTo(0.668, 3);
  });
});
