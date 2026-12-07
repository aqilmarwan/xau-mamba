import type { WsMessage } from "../api/types";

export interface Backoff {
  next(): number;
  reset(): void;
}

export function makeBackoff(initialMs = 500, maxMs = 10_000, jitter = 0.2): Backoff {
  let cur = initialMs;
  return {
    next() {
      const wait = cur * (1 + (Math.random() * 2 - 1) * jitter);
      cur = Math.min(maxMs, cur * 2);
      return Math.max(0, wait);
    },
    reset() {
      cur = initialMs;
    },
  };
}

export function wsUrl(loc: Pick<Location, "protocol" | "host"> = window.location): string {
  return `${loc.protocol === "https:" ? "wss" : "ws"}://${loc.host}/ws`;
}

export interface LiveSocketHandlers {
  onState(state: "connecting" | "open" | "closed"): void;
  onMessage(msg: WsMessage): void;
}

export interface LiveSocket {
  close(): void;
}

/**
 * Reconnecting WebSocket. `onOpen` is awaited (the caller loads its REST snapshot there);
 * messages that arrive meanwhile are buffered and replayed in order afterwards, so the
 * snapshot can never overwrite a newer event.
 */
export function openLiveSocket(
  h: LiveSocketHandlers,
  onOpen: () => Promise<void>,
  opts: { url?: string; WS?: typeof WebSocket; backoff?: Backoff; staleMs?: number } = {},
): LiveSocket {
  const WS = opts.WS ?? WebSocket;
  const backoff = opts.backoff ?? makeBackoff();
  const url = opts.url ?? wsUrl();
  const staleMs = opts.staleMs ?? 15_000;
  let ws: WebSocket | null = null;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let watchdog: ReturnType<typeof setInterval> | undefined;
  let lastRx = 0;
  let stopped = false;

  const schedule = () => {
    if (stopped) return;
    timer = setTimeout(connect, backoff.next());
  };

  function connect() {
    if (stopped) return;
    h.onState("connecting");
    const sock = new WS(url);
    ws = sock;
    let buffer: WsMessage[] | null = [];
    sock.onopen = () => {
      lastRx = Date.now();
      backoff.reset();
      onOpen()
        .catch(() => undefined)
        .finally(() => {
          if (ws !== sock) return;
          h.onState("open");
          const queued = buffer ?? [];
          buffer = null;
          for (const m of queued) h.onMessage(m);
        });
    };
    sock.onmessage = (ev) => {
      lastRx = Date.now();
      let msg: WsMessage;
      try {
        msg = JSON.parse(String(ev.data)) as WsMessage;
      } catch {
        return;
      }
      if (buffer) buffer.push(msg);
      else h.onMessage(msg);
    };
    sock.onclose = () => {
      if (ws !== sock) return;
      ws = null;
      h.onState("closed");
      schedule();
    };
    sock.onerror = () => sock.close();
  }

  // A half-open TCP connection (phone sleeping, wifi roam) never fires onclose. The server
  // sends account/tick updates constantly, so prolonged silence means the link is dead.
  watchdog = setInterval(() => {
    if (ws && ws.readyState === WS.OPEN && Date.now() - lastRx > staleMs) ws.close();
  }, 5_000);

  connect();
  return {
    close() {
      stopped = true;
      if (timer) clearTimeout(timer);
      if (watchdog) clearInterval(watchdog);
      ws?.close();
    },
  };
}
