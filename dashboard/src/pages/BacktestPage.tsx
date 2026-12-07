import { useCallback, useEffect, useMemo, useState } from "react";
import { api } from "../api/client";
import type { BacktestComparison, BacktestDetail, BacktestRun } from "../api/types";
import { Panel, Pill, Stat } from "../components/Panel";
import { TimeChart, type Line } from "../components/TimeChart";
import { compareRows } from "../lib/comparison";
import { num } from "../lib/decimal";
import { fmtDateTime } from "../lib/format";
import { formatValue, metricsSections } from "../lib/metrics";
import { runHref } from "../lib/route";

type Load<T> = { state: "loading" } | { state: "error"; message: string } | { state: "ok"; data: T };

function useLoad<T>(fn: () => Promise<T>, key: string): [Load<T>, () => void] {
  const [s, setS] = useState<Load<T>>({ state: "loading" });
  const [tick, setTick] = useState(0);
  useEffect(() => {
    let alive = true;
    setS((p) => (p.state === "ok" ? p : { state: "loading" }));
    fn()
      .then((data) => alive && setS({ state: "ok", data }))
      .catch((e: unknown) => alive && setS({ state: "error", message: e instanceof Error ? e.message : "failed" }));
    return () => {
      alive = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key, tick]);
  return [s, useCallback(() => setTick((t) => t + 1), [])];
}

const usd = (s: string | null | undefined) => formatValue(s === null || s === undefined ? null : Number(s), "usd");
const signed = (s: string | null | undefined) => {
  const n = s === null || s === undefined ? null : Number(s);
  return n === null ? "n/a" : `${n > 0 ? "+" : ""}${usd(s)}`;
};

export function BacktestPage(props: { runId: string | null }) {
  const [list, reload] = useLoad(() => api.backtests(), "list");
  const [limits] = useLoad(() => api.limits(), "limits");
  const tz = limits.state === "ok" ? limits.data.display_tz : "UTC";
  const runs = list.state === "ok" ? list.data : [];
  const selected = props.runId ?? runs[0]?.run_id ?? null;

  return (
    <div className="bt-layout">
      <Panel
        title="Runs"
        className="bt-list"
        right={
          <button type="button" className="btn btn-small" onClick={reload}>
            Refresh
          </button>
        }
      >
        <RunList list={list} selected={selected} tz={tz} />
      </Panel>
      <div className="bt-detail">
        {selected ? (
          <RunDetail key={selected} runId={selected} tz={tz} />
        ) : list.state === "ok" ? (
          <Panel title="Backtest">
            <div className="empty">Select a run.</div>
          </Panel>
        ) : null}
      </div>
    </div>
  );
}

export function RunList(props: { list: Load<BacktestRun[]>; selected: string | null; tz: string }) {
  const { list } = props;
  if (list.state === "loading") return <div className="empty">Loading runs...</div>;
  if (list.state === "error") return <div className="kill-warn" role="alert">Could not load runs: {list.message}</div>;
  if (list.data.length === 0) {
    return (
      <div className="empty" data-testid="no-runs">
        No backtest runs yet. Runs appear here when the backtester writes them to <code>research/runs/</code>.
      </div>
    );
  }
  return (
    <ul className="runs" data-testid="run-list">
      {list.data.map((r) => (
        <li key={r.run_id}>
          <a href={runHref(r.run_id)} aria-current={r.run_id === props.selected ? "true" : undefined}>
            <div className="row">
              <strong className="runid">{r.strategy_id ?? r.run_id}</strong>
              <span className="dim small">{r.created_utc ? fmtDateTime(Date.parse(r.created_utc) * 1e6, props.tz) : ""}</span>
            </div>
            <div className="row small">
              <span className={num(r.net_pnl_usd) !== null && (num(r.net_pnl_usd) as number) < 0 ? "tone-bad" : "tone-ok"}>
                {signed(r.net_pnl_usd)}
              </span>
              <span className="dim">Sharpe {formatValue(r.sharpe_per_trade_gate, "ratio")}</span>
              <span className="dim">{r.n_trades ?? "n/a"} trades</span>
              {r.killed ? <span className="tone-bad">KILLED</span> : null}
            </div>
            <div className="dim small mono runid-sub">{r.run_id}</div>
          </a>
        </li>
      ))}
    </ul>
  );
}

function RunDetail(props: { runId: string; tz: string }) {
  const [run] = useLoad(() => api.backtest(props.runId), `run:${props.runId}`);
  const [cmp] = useLoad(() => api.comparison(props.runId), `cmp:${props.runId}`);

  if (run.state === "loading") return <Panel title="Backtest"><div className="empty">Loading run...</div></Panel>;
  if (run.state === "error") {
    return (
      <Panel title="Backtest">
        <div className="kill-warn" role="alert">Could not load run {props.runId}: {run.message}</div>
      </Panel>
    );
  }
  return (
    <>
      <Summary run={run.data} tz={props.tz} />
      <Charts run={run.data} tz={props.tz} />
      <MetricsPanel run={run.data} />
      <ComparisonPanel cmp={cmp} />
    </>
  );
}

function Summary(props: { run: BacktestDetail; tz: string }) {
  const r = props.run;
  const data = (r.meta["data"] ?? {}) as Record<string, unknown>;
  const pnl = num(r.net_pnl_usd);
  return (
    <Panel
      title={`${r.strategy_id ?? "run"} (after costs)`}
      right={
        <>
          {r.data_source === "synthetic" ? <Pill tone="warn" title="Not market data">synthetic data</Pill> : null}
          {r.killed ? <Pill tone="bad">kill switch fired</Pill> : null}
        </>
      }
    >
      <div className="stats">
        <Stat label="Net P&L" value={signed(r.net_pnl_usd)} tone={pnl === null ? "muted" : pnl < 0 ? "bad" : "ok"} />
        <Stat label="Return" value={formatValue(r.total_return_pct, "pct")} />
        <Stat label="Sharpe (per trade)" value={formatValue(r.sharpe_per_trade_gate, "ratio")} sub="after costs" />
        <Stat label="Max drawdown" value={formatValue(r.max_drawdown_pct, "pct")} tone={(r.max_drawdown_pct ?? 0) >= 40 ? "bad" : undefined} />
        <Stat label="Trades" value={r.n_trades ?? "n/a"} />
        <Stat label="Fill rate" value={formatValue(r.fill_rate, "pct_frac")} />
      </div>
      <div className="meta small dim">
        <span>run {r.run_id}</span>
        {typeof data["first_ts_ns"] === "number" ? (
          <span>
            data {fmtDateTime(data["first_ts_ns"], props.tz)} to {fmtDateTime(Number(data["last_ts_ns"]), props.tz)}
          </span>
        ) : null}
        {r.meta["seed"] !== undefined ? <span>seed {String(r.meta["seed"])}</span> : null}
        {typeof r.meta["git_sha"] === "string" ? <span>git {r.meta["git_sha"].slice(0, 8)}</span> : null}
      </div>
    </Panel>
  );
}

const dollars = (v: number) => `$${v.toFixed(0)}`;
const pctAxis = (v: number) => `${v.toFixed(0)}%`;

function Charts(props: { run: BacktestDetail; tz: string }) {
  const { equity } = props.run;
  const eq = useMemo<Line[]>(
    () => [
      { name: "balance", color: "#6f8bb5", dashed: true, data: equity.map((p) => ({ t: Math.floor(p.ts_ns / 1e9), v: Number(p.balance) })) },
      { name: "equity", color: "#e0b84c", data: equity.map((p) => ({ t: Math.floor(p.ts_ns / 1e9), v: Number(p.equity) })) },
    ],
    [equity],
  );
  const dd = useMemo<Line[]>(
    () => [{ name: "drawdown", color: "#ff5c5c", area: true, data: equity.map((p) => ({ t: Math.floor(p.ts_ns / 1e9), v: p.drawdown_pct })) }],
    [equity],
  );
  if (equity.length === 0) {
    return (
      <Panel title="Equity and drawdown">
        <div className="empty" data-testid="no-equity">This run has no equity curve.</div>
      </Panel>
    );
  }
  return (
    <>
      <Panel title="Equity (after costs, mark-to-market)">
        <TimeChart lines={eq} tz={props.tz} format={dollars} testId="bt-equity" />
      </Panel>
      <Panel title="Drawdown from peak">
        <TimeChart lines={dd} tz={props.tz} format={pctAxis} invert height={180} testId="bt-drawdown" />
      </Panel>
    </>
  );
}

export function MetricsPanel(props: { run: Pick<BacktestDetail, "metrics"> }) {
  const sections = metricsSections(props.run.metrics);
  if (sections.length === 0) {
    return (
      <Panel title="Metrics">
        <div className="empty">This run has no metrics.</div>
      </Panel>
    );
  }
  return (
    <Panel title="Metrics" className="metrics" >
      {sections.map((s) => (
        <section key={s.id} className={`msec ${s.muted ? "msec-muted" : ""}`} data-testid={`metrics-${s.id}`}>
          <h3 className="subhead">{s.title}</h3>
          {s.note ? <div className="small tone-warn">{s.note}</div> : null}
          <dl>
            {s.rows.map((r) => (
              <div key={r.key} className="mrow" title={r.hint}>
                <dt>{r.label}</dt>
                <dd>{r.value}</dd>
              </div>
            ))}
          </dl>
        </section>
      ))}
    </Panel>
  );
}

export function ComparisonPanel(props: { cmp: Load<BacktestComparison> }) {
  const { cmp } = props;
  if (cmp.state === "loading") return <Panel title="Backtest vs live"><div className="empty">Loading...</div></Panel>;
  if (cmp.state === "error") {
    return (
      <Panel title="Backtest vs live">
        <div className="empty">Comparison unavailable: {cmp.message}</div>
      </Panel>
    );
  }
  const c = cmp.data;
  const rows = compareRows(c);
  return (
    <Panel title={`Backtest vs ${c.live.label}`}>
      {c.notes.map((n) => (
        <div key={n} className="banner banner-warn" data-testid="cmp-note">
          {n}
        </div>
      ))}
      <div className="table-wrap">
        <table data-testid="comparison-table">
          <thead>
            <tr>
              <th>Metric</th>
              <th className="r">Backtest</th>
              <th className="r">{c.live.label}</th>
              <th className="r">Diff</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => (
              <tr key={r.key} title={r.hint}>
                <td>{r.label}</td>
                <td className="r">{r.backtest}</td>
                <td className={`r ${r.live === "no data" ? "dim" : ""}`}>{r.live}</td>
                <td className={`r ${r.worse === true ? "tone-bad" : r.worse === false ? "tone-ok" : "dim"}`}>
                  {r.delta || "-"}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <div className="small dim cmp-foot">
        Red diff = {c.live.label} is worse than the backtest assumed. Same definitions on both sides; all figures after costs.
      </div>
    </Panel>
  );
}
