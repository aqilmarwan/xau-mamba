import type { WsMessage } from "../api/types";
import { makeBackoff, openLiveSocket, wsUrl } from "./connection";

class FakeWS {
  static OPEN = 1;
  static instances: FakeWS[] = [];
  readyState = 0;
  onopen: (() => void) | null = null;
  onmessage: ((e: { data: string }) => void) | null = null;
  onclose: (() => void) | null = null;
  onerror: (() => void) | null = null;
  constructor(public url: string) {
    FakeWS.instances.push(this);
  }
  open() {
    this.readyState = 1;
    this.onopen?.();
  }
  push(m: object) {
    this.onmessage?.({ data: JSON.stringify(m) });
  }
  close() {
    this.readyState = 3;
    this.onclose?.();
  }
}

const kill = (killed: boolean): WsMessage => ({ type: "kill", ts_ns: 1, data: { killed, reason: null, ts_ns: 1 } });

beforeEach(() => {
  vi.useFakeTimers();
  FakeWS.instances = [];
});
afterEach(() => vi.useRealTimers());

const flush = async () => {
  await vi.advanceTimersByTimeAsync(0);
};

describe("backoff", () => {
  it("grows, caps and resets", () => {
    const b = makeBackoff(500, 2000, 0);
    expect([b.next(), b.next(), b.next(), b.next()]).toEqual([500, 1000, 2000, 2000]);
    b.reset();
    expect(b.next()).toBe(500);
  });
  it("derives ws/wss from the page protocol", () => {
    expect(wsUrl({ protocol: "http:", host: "192.168.1.5:8787" })).toBe("ws://192.168.1.5:8787/ws");
    expect(wsUrl({ protocol: "https:", host: "x" })).toBe("wss://x/ws");
  });
});

describe("live socket", () => {
  it("buffers messages that arrive during the snapshot and replays them in order after", async () => {
    const seen: string[] = [];
    let release!: () => void;
    const gate = new Promise<void>((r) => (release = r));
    openLiveSocket(
      { onState: (s) => seen.push(`state:${s}`), onMessage: (m) => seen.push(`msg:${m.type}`) },
      async () => {
        seen.push("snapshot:start");
        await gate;
        seen.push("snapshot:done");
      },
      { WS: FakeWS as unknown as typeof WebSocket, url: "ws://t/ws", backoff: makeBackoff(100, 100, 0) },
    );
    const ws = FakeWS.instances[0]!;
    ws.open();
    ws.push(kill(true));
    await flush();
    expect(seen).not.toContain("msg:kill");
    release();
    await flush();
    expect(seen).toEqual(["state:connecting", "snapshot:start", "snapshot:done", "state:open", "msg:kill"]);
    ws.push(kill(false));
    expect(seen.at(-1)).toBe("msg:kill");
  });

  it("reconnects with backoff after the socket closes and re-runs the snapshot", async () => {
    const states: string[] = [];
    const onOpen = vi.fn(async () => undefined);
    const sock = openLiveSocket(
      { onState: (s) => states.push(s), onMessage: () => undefined },
      onOpen,
      { WS: FakeWS as unknown as typeof WebSocket, url: "ws://t/ws", backoff: makeBackoff(100, 100, 0) },
    );
    FakeWS.instances[0]!.open();
    await flush();
    FakeWS.instances[0]!.close();
    expect(states.at(-1)).toBe("closed");
    expect(FakeWS.instances).toHaveLength(1);
    await vi.advanceTimersByTimeAsync(100);
    expect(FakeWS.instances).toHaveLength(2);
    FakeWS.instances[1]!.open();
    await flush();
    expect(onOpen).toHaveBeenCalledTimes(2);
    expect(states.at(-1)).toBe("open");
    sock.close();
    await vi.advanceTimersByTimeAsync(10_000);
    expect(FakeWS.instances).toHaveLength(2); // no reconnect after close()
  });

  it("drops a silent half-open connection (watchdog)", async () => {
    const states: string[] = [];
    openLiveSocket(
      { onState: (s) => states.push(s), onMessage: () => undefined },
      async () => undefined,
      { WS: FakeWS as unknown as typeof WebSocket, url: "ws://t/ws", staleMs: 10_000 },
    );
    FakeWS.instances[0]!.open();
    await flush();
    await vi.advanceTimersByTimeAsync(16_000);
    expect(states).toContain("closed");
  });

  it("ignores malformed frames", async () => {
    const onMessage = vi.fn();
    openLiveSocket({ onState: () => undefined, onMessage }, async () => undefined, {
      WS: FakeWS as unknown as typeof WebSocket,
      url: "ws://t/ws",
    });
    const ws = FakeWS.instances[0]!;
    ws.open();
    await flush();
    ws.onmessage?.({ data: "not json" });
    expect(onMessage).not.toHaveBeenCalled();
  });
});
