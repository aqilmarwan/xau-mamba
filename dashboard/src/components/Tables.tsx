import type { ExecutionReport, Position, WorkingOrder } from "../api/types";
import { fmtMoney, num } from "../lib/decimal";
import { fmtTime } from "../lib/format";

const sideClass = (s: string) => (s === "BUY" ? "tone-ok" : "tone-bad");

export function PositionsTable(props: { positions: Position[] }) {
  if (props.positions.length === 0) return <div className="empty">No open positions</div>;
  return (
    <div className="table-wrap">
      <table data-testid="positions-table">
        <thead>
          <tr>
            <th>Side</th>
            <th className="r">Lots</th>
            <th className="r hide-sm">Entry</th>
            <th className="r">SL</th>
            <th className="r">TP</th>
            <th className="r">P&amp;L</th>
          </tr>
        </thead>
        <tbody>
          {props.positions.map((p) => {
            const pnl = num(p.unrealized_pnl);
            const unprotected = p.sl === null || p.tp === null;
            return (
              <tr key={p.position_id}>
                <td className={sideClass(p.side)}>{p.side}</td>
                <td className="r">{p.lots}</td>
                <td className="r hide-sm">{p.entry_price}</td>
                <td className={`r ${p.sl === null ? "tone-bad" : ""}`}>{p.sl ?? "NONE"}</td>
                <td className={`r ${p.tp === null ? "tone-bad" : ""}`}>{p.tp ?? "NONE"}</td>
                <td className={`r ${pnl !== null && pnl < 0 ? "tone-bad" : "tone-ok"}`}>
                  {fmtMoney(pnl, { sign: true })}
                  {unprotected ? <span className="badge-bad" title="No SL/TP">!</span> : null}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

export function OrdersTable(props: { orders: WorkingOrder[]; reports: ExecutionReport[]; tz: string }) {
  const recent = props.reports.slice(0, 5);
  return (
    <div>
      {props.orders.length === 0 ? (
        <div className="empty">No pending orders</div>
      ) : (
        <div className="table-wrap">
          <table data-testid="orders-table">
            <thead>
              <tr>
                <th>Side</th>
                <th>Type</th>
                <th className="r">Lots</th>
                <th className="r">Price</th>
                <th>State</th>
              </tr>
            </thead>
            <tbody>
              {props.orders.map((o) => (
                <tr key={o.broker_order_id}>
                  <td className={sideClass(o.side)}>{o.side}</td>
                  <td>{o.order_type}</td>
                  <td className="r">{o.lots}</td>
                  <td className="r">{o.price ?? "mkt"}</td>
                  <td>{o.state}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {recent.length > 0 ? (
        <div className="subsection">
          <h3 className="subhead">Last executions</h3>
          <ul className="reports" aria-label="Last executions">
            {recent.map((r, i) => (
              <li key={`${r.client_order_id}-${r.state}-${i}`} className={r.state === "REJECTED" ? "tone-bad" : ""}>
                <span className="dim">{fmtTime(r.ts_ns, props.tz)}</span>
                <span>{r.state}</span>
                <span className="r">{r.fill_price ?? "-"}</span>
                <span className="dim r">{r.error ?? (r.ack_latency_ms !== null ? `${Math.round(r.ack_latency_ms)} ms` : "")}</span>
              </li>
            ))}
          </ul>
        </div>
      ) : null}
    </div>
  );
}
