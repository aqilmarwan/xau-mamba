import { useCallback, useEffect, useReducer, useRef, useState } from "react";
import { api } from "../api/client";
import { alertForConnection, alertForEvent, alertForWs, notify, type AlertItem } from "./alerts";
import { openLiveSocket } from "./connection";
import { initialState, reduce, type LiveState } from "./live";

const LATENCY_POLL_MS = 3000;
const MAX_TOASTS = 5;

export interface Live {
  state: LiveState;
  now: number;
  toasts: AlertItem[];
  dismiss(id: number): void;
}

export function useLive(): Live {
  const [state, dispatch] = useReducer(reduce, initialState);
  const [toasts, setToasts] = useState<AlertItem[]>([]);
  const [now, setNow] = useState(() => Date.now());
  const ref = useRef(state);
  ref.current = state;

  const raise = useCallback((a: AlertItem | null) => {
    if (!a) return;
    notify(a);
    setToasts((t) => [a, ...t].slice(0, MAX_TOASTS));
  }, []);

  useEffect(() => {
    const tick = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(tick);
  }, []);

  useEffect(() => {
    let alive = true;
    api.limits().then((limits) => alive && dispatch({ kind: "limits", limits })).catch(() => undefined);

    const sock = openLiveSocket(
      {
        onState(next) {
          raise(alertForWs(ref.current.ws, next));
          dispatch({ kind: "ws", state: next });
        },
        onMessage(msg) {
          if (msg.type === "risk.event") raise(alertForEvent(msg.data));
          if (msg.type === "connection") {
            raise(alertForConnection(ref.current.connections[msg.data.link], msg.data));
          }
          dispatch({ kind: "message", msg, now: Date.now() });
        },
      },
      async () => {
        const [st, equity, events, limits] = await Promise.all([
          api.state(),
          api.equity(),
          api.riskEvents(50),
          api.limits(),
        ]);
        if (!alive) return;
        dispatch({ kind: "limits", limits });
        dispatch({ kind: "snapshot", state: st, equity, events, now: Date.now() });
      },
    );

    const poll = setInterval(() => {
      api.latency().then((summary) => alive && dispatch({ kind: "latency", summary })).catch(() => undefined);
    }, LATENCY_POLL_MS);
    api.latency().then((summary) => alive && dispatch({ kind: "latency", summary })).catch(() => undefined);

    return () => {
      alive = false;
      sock.close();
      clearInterval(poll);
    };
  }, [raise]);

  const dismiss = useCallback((id: number) => setToasts((t) => t.filter((x) => x.id !== id)), []);
  return { state, now, toasts, dismiss };
}
