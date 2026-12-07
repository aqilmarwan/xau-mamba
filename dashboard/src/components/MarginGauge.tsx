import { clamp, fmtPct, num } from "../lib/decimal";
import type { LimitsView } from "../api/types";

const SCALE_MAX = 200; // the bar spans 0..200%; higher levels pin to the right edge

export function marginZone(level: number | null, warn: number, close: number): "none" | "ok" | "warn" | "bad" {
  if (level === null) return "none";
  if (level < close) return "bad";
  if (level < warn) return "warn";
  return "ok";
}

export function MarginGauge(props: { level: number | null; limits: LimitsView | null }) {
  const warn = num(props.limits?.margin_warn_pct) ?? 100;
  const close = num(props.limits?.margin_close_pct) ?? 70;
  const zone = marginZone(props.level, warn, close);
  const pos = props.level === null ? 0 : (clamp(props.level, 0, SCALE_MAX) / SCALE_MAX) * 100;
  const w = (v: number) => `${(v / SCALE_MAX) * 100}%`;
  return (
    <div className="gauge" data-testid="margin-gauge" data-zone={zone}>
      <div className="gauge-head">
        <div className={`gauge-value tone-${zone === "none" ? "muted" : zone}`}>
          {props.level === null ? "no positions" : fmtPct(props.level, 0)}
        </div>
        <div className="gauge-state">
          {zone === "bad" ? "CLOSING WORST POSITION" : zone === "warn" ? "ENTRIES BLOCKED" : zone === "ok" ? "healthy" : ""}
        </div>
      </div>
      <div
        className="gauge-track"
        role="meter"
        aria-label="Margin level"
        aria-valuemin={0}
        aria-valuemax={SCALE_MAX}
        aria-valuenow={props.level === null ? undefined : Math.round(props.level)}
      >
        <div className="zone zone-bad" style={{ width: w(close) }} />
        <div className="zone zone-warn" style={{ left: w(close), width: w(warn - close) }} />
        <div className="zone zone-ok" style={{ left: w(warn), right: 0 }} />
        {props.level !== null ? <div className="gauge-pointer" style={{ left: `${pos}%` }} /> : null}
      </div>
      <div className="gauge-scale">
        <span style={{ left: "0%" }}>0</span>
        <span style={{ left: w(close) }} data-testid="marker-close">{close}%</span>
        <span style={{ left: w(warn) }} data-testid="marker-warn">{warn}%</span>
        <span style={{ left: "100%" }}>{SCALE_MAX}%+</span>
      </div>
    </div>
  );
}
