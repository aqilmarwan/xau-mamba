import type { AlertItem } from "../lib/alerts";
import { fmtAge } from "../lib/format";
import type { LiveState } from "../lib/live";

/** Shown whenever what is on screen cannot be trusted to be current. */
export function StaleBanner(props: { s: LiveState; now: number; marketStale: boolean }) {
  const { s, now } = props;
  const msgAge = s.lastMsgAt === null ? null : (now - s.lastMsgAt) / 1000;
  const brokerDown = s.connections["openapi"] && s.connections["openapi"].state !== "connected";
  let text: string | null = null;
  if (s.ws !== "open") {
    text = s.loaded
      ? `Lost contact with the engine (last data ${fmtAge(msgAge)} ago). Figures below are STALE. Reconnecting...`
      : "Connecting to the engine...";
  } else if (brokerDown) {
    text = `Broker link is ${s.connections["openapi"]?.state}. Market data and positions may be stale.`;
  } else if (props.marketStale && s.loaded) {
    text = "No fresh ticks from the broker. Prices below are stale.";
  }
  if (!text) return null;
  const hard = s.ws !== "open" && s.loaded;
  return (
    <div className={`banner ${hard ? "banner-bad" : "banner-warn"}`} role="status" data-testid="stale-banner">
      {text}
    </div>
  );
}

export function Toasts(props: { toasts: AlertItem[]; dismiss(id: number): void }) {
  if (props.toasts.length === 0) return null;
  return (
    <div className="toasts" aria-live="assertive">
      {props.toasts.map((t) => (
        <div key={t.id} className={`toast ${t.critical ? "toast-bad" : "toast-warn"}`} role="alert">
          <div>
            <strong>{t.title}</strong>
            <div className="small">{t.body}</div>
          </div>
          <button type="button" className="btn btn-small" onClick={() => props.dismiss(t.id)} aria-label="Dismiss">
            x
          </button>
        </div>
      ))}
    </div>
  );
}
