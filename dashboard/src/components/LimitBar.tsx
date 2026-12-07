import { clamp } from "../lib/decimal";

export type Tone = "ok" | "warn" | "bad";

export function toneForUse(used: number | null): Tone {
  if (used === null) return "ok";
  if (used >= 1) return "bad";
  if (used >= 0.7) return "warn";
  return "ok";
}

/** A bar filling toward a limit. The right edge IS the limit (kill/limit line). */
export function LimitBar(props: { used: number | null; label: string; left: string; right: string; testId?: string }) {
  const pct = props.used === null ? 0 : clamp(props.used, 0, 1) * 100;
  const tone = toneForUse(props.used);
  return (
    <div className="limitbar" data-testid={props.testId}>
      <div className="limitbar-row">
        <span className="limitbar-label">{props.label}</span>
        <span className={`limitbar-val tone-${tone}`}>{props.left}</span>
      </div>
      <div
        className="track"
        role="meter"
        aria-label={props.label}
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={Math.round(pct)}
      >
        <div className={`fill fill-${tone}`} style={{ width: `${pct}%` }} />
        <div className="limit-mark" style={{ left: "calc(100% - 1px)" }} />
      </div>
      <div className="limitbar-foot">
        <span>0</span>
        <span>limit {props.right}</span>
      </div>
    </div>
  );
}
