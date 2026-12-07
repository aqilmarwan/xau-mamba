import { useState, type ReactNode } from "react";
import { notificationsSupported } from "../lib/alerts";
import { fmtAge, fmtTime } from "../lib/format";
import type { LiveState } from "../lib/live";
import { Pill } from "./Panel";

export function connectionTone(state: string | undefined): "ok" | "warn" | "bad" | "muted" {
  if (state === "connected") return "ok";
  if (state === "reconnecting") return "warn";
  if (state === "down") return "bad";
  return "muted";
}

/** Text and colour always agree: "live" only when the broker link is up AND ticks are fresh. */
export function pricesStatus(
  loaded: boolean,
  broker: string | undefined,
  stale: boolean,
): { text: "live" | "stale" | "unknown"; tone: "ok" | "warn" | "bad" | "muted" } {
  if (!loaded) return { text: "unknown", tone: "muted" };
  if (broker !== undefined && broker !== "connected") return { text: "unknown", tone: "bad" };
  return stale ? { text: "stale", tone: "warn" } : { text: "live", tone: "ok" };
}

export function Header(props: { s: LiveState; now: number; marketStale: boolean; nav?: ReactNode }) {
  const { s, now } = props;
  const env = s.limits?.env;
  const tz = s.limits?.display_tz ?? "UTC";
  const [perm, setPerm] = useState(() => (notificationsSupported() ? Notification.permission : "denied"));
  const age = s.lastMsgAt === null ? null : (now - s.lastMsgAt) / 1000;
  const api = s.connections["openapi"];
  const prices = pricesStatus(s.loaded, api?.state, props.marketStale);
  return (
    <header className="topbar">
      <div className="brand">
        <span className="logo" aria-hidden="true" />
        <strong>xau-exec</strong>
        {env ? (
          <span className={`env env-${env}`} data-testid="env-badge">
            {env.toUpperCase()}
          </span>
        ) : null}
        <span className="dim sym">{s.limits?.symbol}</span>
        {props.nav}
      </div>
      <div className="topbar-right">
        <Pill tone={s.ws === "open" ? "ok" : s.ws === "connecting" ? "warn" : "bad"} title={`last message ${fmtAge(age)} ago`}>
          dashboard link: {s.ws === "open" ? "live" : s.ws}
        </Pill>
        <Pill tone={connectionTone(api?.state)} title="Broker link (Open API)">
          broker: {api?.state ?? "unknown"}
        </Pill>
        <Pill tone={prices.tone} title="Freshness of the XAUUSD price feed">
          prices: {prices.text}
        </Pill>
        {perm === "default" ? (
          <button
            type="button"
            className="btn btn-small"
            onClick={() => void Notification.requestPermission().then(setPerm)}
          >
            Enable alerts
          </button>
        ) : null}
        <span className="clock dim" data-testid="clock">
          {fmtTime(now * 1e6, tz)}
        </span>
      </div>
    </header>
  );
}
