import { event } from "../test/fixtures";
import { alertForConnection, alertForEvent, alertForWs, notify } from "./alerts";

describe("alerts (BRIEF §8)", () => {
  it.each([
    "KILL_SWITCH",
    "DAILY_LIMIT",
    "MARGIN_WARN",
    "MARGIN_CLOSE",
    "DISCONNECTED",
    "ORDER_REJECTED",
    "STALE_DATA",
    "GATE_NOT_SEEDED",
  ] as const)("raises an alert for %s", (kind) => {
    const a = alertForEvent(event(kind));
    expect(a).not.toBeNull();
    expect(a?.body).toContain(kind);
  });

  it("ignores routine events", () => {
    expect(alertForEvent(event("SPREAD_BLOCK"))).toBeNull();
    expect(alertForEvent(event("COOLDOWN"))).toBeNull();
  });

  it("marks critical severity", () => {
    expect(alertForEvent(event("KILL_SWITCH", { severity: "critical" }))?.critical).toBe(true);
    expect(alertForEvent(event("MARGIN_WARN"))?.critical).toBe(false);
  });

  it("raises on broker reconnect and on a link going down, not on first sight", () => {
    const c = (state: "connected" | "reconnecting" | "down") => ({ state, ts_ns: 1, link: "openapi" as const });
    expect(alertForConnection(undefined, c("connected"))).toBeNull();
    expect(alertForConnection(c("reconnecting"), c("connected"))?.title).toMatch(/reconnected/i);
    expect(alertForConnection(c("connected"), c("down"))?.critical).toBe(true);
    expect(alertForConnection(c("connected"), c("connected"))).toBeNull();
  });

  it("raises when the dashboard loses and regains the engine", () => {
    expect(alertForWs("open", "closed")?.critical).toBe(true);
    expect(alertForWs("closed", "open")?.title).toMatch(/reconnected/i);
    expect(alertForWs("connecting", "open")).toBeNull();
  });

  it("only uses the Notification API once permission was granted", () => {
    const ctor = vi.fn();
    vi.stubGlobal("Notification", Object.assign(ctor, { permission: "default" }));
    const a = alertForEvent(event("KILL_SWITCH", { severity: "critical" }));
    if (!a) throw new Error("expected alert");
    notify(a);
    expect(ctor).not.toHaveBeenCalled();
    vi.stubGlobal("Notification", Object.assign(ctor, { permission: "granted" }));
    notify(a);
    expect(ctor).toHaveBeenCalledWith("KILL SWITCH FIRED", expect.objectContaining({ requireInteraction: true }));
    vi.unstubAllGlobals();
  });
});
