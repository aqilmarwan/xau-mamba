import {
  ColorType,
  LineSeries,
  createChart,
  type IChartApi,
  type ISeriesApi,
  type UTCTimestamp,
} from "lightweight-charts";
import { useEffect, useRef } from "react";
import { fmtDateTime, fmtTime } from "../lib/format";
import type { EquitySample } from "../lib/live";

const css = (name: string) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();

export function EquityChart(props: { data: EquitySample[]; tz: string }) {
  const host = useRef<HTMLDivElement>(null);
  const chart = useRef<IChartApi | null>(null);
  const eq = useRef<ISeriesApi<"Line"> | null>(null);
  const bal = useRef<ISeriesApi<"Line"> | null>(null);
  const shown = useRef<{ n: number; lastT: number }>({ n: 0, lastT: 0 });

  useEffect(() => {
    if (!host.current) return;
    const c = createChart(host.current, {
      autoSize: true,
      layout: {
        background: { type: ColorType.Solid, color: "transparent" },
        textColor: css("--text-dim") || "#8a94a6",
        fontFamily: "inherit",
        attributionLogo: false,
      },
      grid: { vertLines: { color: "rgba(255,255,255,0.04)" }, horzLines: { color: "rgba(255,255,255,0.05)" } },
      rightPriceScale: { borderVisible: false, scaleMargins: { top: 0.15, bottom: 0.1 } },
      timeScale: {
        borderVisible: false,
        timeVisible: true,
        secondsVisible: true,
        tickMarkMaxCharacterLength: 8,
        fixLeftEdge: true,
        tickMarkFormatter: (t: number) => fmtTime(t * 1e9, props.tz),
      },
      localization: { timeFormatter: (t: number) => fmtDateTime(t * 1e9, props.tz) },
      crosshair: { mode: 0 },
      handleScale: { axisPressedMouseMove: false },
    });
    eq.current = c.addSeries(LineSeries, { color: "#e0b84c", lineWidth: 2, priceLineVisible: true, lastValueVisible: false });
    bal.current = c.addSeries(LineSeries, { color: "#6f8bb5", lineWidth: 1, lineStyle: 2, priceLineVisible: false, lastValueVisible: false });
    chart.current = c;
    return () => {
      c.remove();
      chart.current = eq.current = bal.current = null;
      shown.current = { n: 0, lastT: 0 };
    };
  }, [props.tz]);

  useEffect(() => {
    const e = eq.current;
    const b = bal.current;
    if (!e || !b) return;
    const d = props.data;
    const last = d[d.length - 1];
    const prev = shown.current;
    // Incremental update when only the tail changed, full reload otherwise.
    const tailOnly = last && prev.n > 0 && (d.length === prev.n || d.length === prev.n + 1) && last.t >= prev.lastT;
    if (tailOnly && last) {
      e.update({ time: last.t as UTCTimestamp, value: last.equity });
      b.update({ time: last.t as UTCTimestamp, value: last.balance });
    } else {
      e.setData(d.map((p) => ({ time: p.t as UTCTimestamp, value: p.equity })));
      b.setData(d.map((p) => ({ time: p.t as UTCTimestamp, value: p.balance })));
      chart.current?.timeScale().fitContent();
    }
    shown.current = { n: d.length, lastT: last?.t ?? 0 };
  }, [props.data, props.tz]);

  return <div className="chart" ref={host} data-testid="equity-chart" />;
}
