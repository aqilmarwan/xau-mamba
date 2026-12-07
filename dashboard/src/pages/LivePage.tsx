import type { ReactNode } from "react";
import { Toasts, StaleBanner } from "../components/Banners";
import { EventsFeed, LatencyCard, SpreadCard, StrategyCard } from "../components/Cards";
import { EquityChart } from "../components/EquityChart";
import { Header } from "../components/Header";
import { KillSwitch } from "../components/KillSwitch";
import { LimitBar } from "../components/LimitBar";
import { MarginGauge } from "../components/MarginGauge";
import { Panel, Stat } from "../components/Panel";
import { OrdersTable, PositionsTable } from "../components/Tables";
import { fmtMoney, fmtPct, num } from "../lib/decimal";
import { derive } from "../lib/live";
import { useLive } from "../lib/useLive";

export function LivePage(props: { nav: ReactNode }) {
  const { state: s, now, toasts, dismiss } = useLive();
  const d = derive(s, now);
  const lim = s.limits;
  const tz = lim?.display_tz ?? "UTC";
  const dailyPct = num(lim?.daily_loss_pct);
  const trailing = num(lim?.trailing_dd_kill_pct);
  const hard = num(lim?.hard_loss_kill_pct);

  return (
    <>
      <Header s={s} now={now} marketStale={d.spreadStale} nav={props.nav} />
      <StaleBanner s={s} now={now} marketStale={d.spreadStale} />
      <main className="grid">
        <KillSwitch kill={s.kill} tz={tz} disabled={s.ws !== "open"} />

        <Panel title="Account" className="span-2">
          <div className="stats">
            <Stat label="Equity" value={fmtMoney(d.equity)} />
            <Stat label="Balance" value={fmtMoney(num(s.account?.balance))} />
            <Stat
              label="Day P&L"
              value={fmtMoney(d.pnlDay, { sign: true })}
              tone={d.pnlDay === null ? "muted" : d.pnlDay < 0 ? "bad" : "ok"}
            />
            <Stat label="Free margin" value={fmtMoney(num(s.account?.free_margin))} />
          </div>
          <EquityChart data={s.equity} tz={tz} />
        </Panel>

        <Panel title="Margin level">
          <MarginGauge level={d.marginLevel} limits={lim} />
          <div className="stats stats-tight">
            <Stat label="Used" value={fmtMoney(num(s.account?.margin_used))} />
            <Stat label="Free" value={fmtMoney(num(s.account?.free_margin))} />
          </div>
        </Panel>

        <Panel title="Risk limits">
          <LimitBar
            testId="daily-bar"
            label="Daily loss"
            used={d.dailyUsed}
            left={fmtMoney(d.pnlDay, { sign: true })}
            right={
              dailyPct === null || d.dailyLimitUsd === null
                ? "-"
                : `-${fmtMoney(d.dailyLimitUsd)} (${fmtPct(dailyPct * 100, 0)})`
            }
          />
          <LimitBar
            testId="dd-peak-bar"
            label="Drawdown from peak (kill)"
            used={d.ddPeak !== null && trailing ? d.ddPeak / trailing : null}
            left={d.ddPeak === null ? "-" : fmtPct(d.ddPeak * 100)}
            right={trailing === null ? "-" : fmtPct(trailing * 100, 0)}
          />
          <LimitBar
            testId="dd-start-bar"
            label="Loss from start capital (kill)"
            used={d.ddStart !== null && hard ? d.ddStart / hard : null}
            left={d.ddStart === null ? "-" : fmtPct(d.ddStart * 100)}
            right={hard === null ? "-" : fmtPct(hard * 100, 0)}
          />
        </Panel>

        <Panel title="Open positions">
          <PositionsTable positions={s.positions} />
        </Panel>

        <Panel title="Pending orders">
          <OrdersTable orders={s.workingOrders} reports={s.reports} tz={tz} />
        </Panel>

        <Panel
          title="XAUUSD"
          right={s.lastTick ? <span className="mono">{`${s.lastTick.bid} / ${s.lastTick.ask}`}</span> : null}
        >
          <SpreadCard spread={d.spread} stale={d.spreadStale} limits={lim} history={s.spreadHistory} />
        </Panel>

        <Panel title="Strategy and Sharpe gate">
          <StrategyCard gate={s.gate} />
        </Panel>

        <Panel title="Latency">
          <LatencyCard latency={s.latency} />
        </Panel>

        <Panel title="Risk events" className="span-2">
          <EventsFeed events={s.events} tz={tz} />
        </Panel>
      </main>
      <Toasts toasts={toasts} dismiss={dismiss} />
    </>
  );
}
