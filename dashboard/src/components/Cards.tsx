import type { GateStatus, LatencySummary, LimitsView, RiskEvent } from "../api/types";
import { fmtNum, num } from "../lib/decimal";
import { fmtTime } from "../lib/format";
import { Pill } from "./Panel";

export function Sparkline(props: { values: number[]; max?: number; height?: number }) {
  const h = props.height ?? 36;
  const w = 160;
  if (props.values.length < 2) return <svg className="spark" viewBox={`0 0 ${w} ${h}`} aria-hidden="true" />;
  const hi = Math.max(props.max ?? 0, ...props.values) * 1.1 || 1;
  const pts = props.values.map((v, i) => `${((i / (props.values.length - 1)) * w).toFixed(1)},${(h - (v / hi) * h).toFixed(1)}`);
  const limitY = props.max ? h - (props.max / hi) * h : null;
  return (
    <svg className="spark" viewBox={`0 0 ${w} ${h}`} preserveAspectRatio="none" aria-hidden="true">
      {limitY !== null ? <line x1="0" x2={w} y1={limitY} y2={limitY} className="spark-limit" /> : null}
      <polyline points={pts.join(" ")} className="spark-line" fill="none" />
    </svg>
  );
}

export function SpreadCard(props: { spread: number | null; stale: boolean; limits: LimitsView | null; history: number[] }) {
  const max = num(props.limits?.max_spread) ?? null;
  const over = props.spread !== null && max !== null && props.spread > max;
  return (
    <div data-testid="spread-card">
      <div className="bigrow">
        <span className={`big ${over ? "tone-bad" : props.stale ? "tone-muted" : ""}`}>{fmtNum(props.spread)}</span>
        <span className="dim">USD/oz{max !== null ? ` (max ${fmtNum(max)})` : ""}</span>
      </div>
      <Sparkline values={props.history} max={max ?? undefined} />
      {over ? <div className="tone-bad small">Above max spread: entries blocked</div> : null}
      {props.stale ? <div className="tone-warn small">No fresh ticks</div> : null}
    </div>
  );
}

export function StrategyCard(props: { gate: Record<string, GateStatus> }) {
  const items = Object.values(props.gate);
  if (items.length === 0) return <div className="empty">No strategy reported yet</div>;
  return (
    <ul className="strategies" data-testid="strategy-card">
      {items.map((g) => (
        <li key={g.strategy_id}>
          <div className="row">
            <strong>{g.strategy_id}</strong>
            <Pill tone={g.enabled ? "ok" : "bad"}>{g.enabled ? "GATE OPEN" : "GATE CLOSED (shadow)"}</Pill>
          </div>
          {g.seeded_trades > 0 ? (
            <div className="seed-badge" role="note" data-testid="seed-badge">
              seeded from backtest: {Math.min(g.seeded_trades, g.n_trades)} of {g.n_trades} trades
              <span className="small"> (not live evidence)</span>
            </div>
          ) : null}
          <div className="row dim small">
            <span>
              rolling Sharpe {g.rolling_sharpe === null ? "n/a" : fmtNum(g.rolling_sharpe)} / need {fmtNum(g.threshold)}
            </span>
            <span>
              trades {g.n_trades}/{g.min_trades}
            </span>
            {g.rank !== null ? <span>rank #{g.rank}</span> : null}
          </div>
        </li>
      ))}
    </ul>
  );
}

export function LatencyCard(props: { latency: LatencySummary }) {
  const rows = Object.entries(props.latency.stages);
  if (rows.length === 0) return <div className="empty">No latency samples yet</div>;
  return (
    <div className="table-wrap">
      <table data-testid="latency-table">
        <thead>
          <tr>
            <th>Stage</th>
            <th className="r">p50</th>
            <th className="r">p95</th>
            <th className="r">p99</th>
            <th className="r">n</th>
          </tr>
        </thead>
        <tbody>
          {rows.map(([stage, p]) => (
            <tr key={stage}>
              <td>{stage}</td>
              <td className="r">{Math.round(p.p50)}</td>
              <td className="r">{Math.round(p.p95)}</td>
              <td className="r">{Math.round(p.p99)}</td>
              <td className="r dim">{p.n}</td>
            </tr>
          ))}
        </tbody>
      </table>
      <div className="dim small">milliseconds</div>
    </div>
  );
}

export function EventsFeed(props: { events: RiskEvent[]; tz: string }) {
  if (props.events.length === 0) return <div className="empty">No risk events</div>;
  return (
    <ul className="events" data-testid="events-feed">
      {props.events.slice(0, 30).map((e) => (
        <li key={`${e.ts_ns}-${e.kind}-${e.message}`} className={`sev-${e.severity}`}>
          <span className="dim time">{fmtTime(e.ts_ns, props.tz)}</span>
          <span className="kind">{e.kind.replace(/_/g, " ")}</span>
          <span className="msg">{e.message}</span>
        </li>
      ))}
    </ul>
  );
}
