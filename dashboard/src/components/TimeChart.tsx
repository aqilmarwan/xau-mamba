import {
  AreaSeries,
  ColorType,
  LineSeries,
  createChart,
  type IChartApi,
  type UTCTimestamp,
} from "lightweight-charts";
import { useEffect, useRef } from "react";
import { fmtDateTime, fmtTime } from "../lib/format";

export interface Pt {
  t: number; // unix seconds, strictly increasing
  v: number;
}
export interface Line {
  name: string;
  color: string;
  data: Pt[];
  dashed?: boolean;
  area?: boolean;
}

/** Collapse equal-second points (keep the last) so lightweight-charts accepts the series. */
export function strictlyIncreasing(points: Pt[]): Pt[] {
  const out: Pt[] = [];
  for (const p of points) {
    const last = out[out.length - 1];
    if (last && p.t < last.t) continue;
    if (last && p.t === last.t) out[out.length - 1] = p;
    else out.push(p);
  }
  return out;
}

const css = (n: string) => getComputedStyle(document.documentElement).getPropertyValue(n).trim();

export function TimeChart(props: {
  lines: Line[];
  tz: string;
  height?: number;
  testId?: string;
  /** y-axis number formatter */
  format?: (v: number) => string;
  invert?: boolean;
}) {
  const host = useRef<HTMLDivElement>(null);
  const chart = useRef<IChartApi | null>(null);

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
      rightPriceScale: { borderVisible: false, invertScale: props.invert, scaleMargins: { top: 0.12, bottom: 0.1 } },
      timeScale: {
        borderVisible: false,
        timeVisible: true,
        tickMarkMaxCharacterLength: 8,
        fixLeftEdge: true,
        fixRightEdge: true,
        tickMarkFormatter: (t: number) => fmtTime(t * 1e9, props.tz, false),
      },
      localization: {
        timeFormatter: (t: number) => fmtDateTime(t * 1e9, props.tz),
        ...(props.format ? { priceFormatter: props.format } : {}),
      },
      handleScale: { axisPressedMouseMove: false },
    });
    for (const l of props.lines) {
      const data = strictlyIncreasing(l.data).map((p) => ({ time: p.t as UTCTimestamp, value: p.v }));
      if (l.area) {
        const s = c.addSeries(AreaSeries, {
          lineColor: l.color,
          topColor: `${l.color}55`,
          bottomColor: `${l.color}05`,
          lineWidth: 2,
          lastValueVisible: false,
          priceLineVisible: false,
        });
        s.setData(data);
      } else {
        const s = c.addSeries(LineSeries, {
          color: l.color,
          lineWidth: l.dashed ? 1 : 2,
          lineStyle: l.dashed ? 2 : 0,
          lastValueVisible: false,
          priceLineVisible: false,
        });
        s.setData(data);
      }
    }
    c.timeScale().fitContent();
    chart.current = c;
    return () => {
      c.remove();
      chart.current = null;
    };
  }, [props.lines, props.tz, props.format, props.invert]);

  return <div className="chart" style={{ height: props.height }} ref={host} data-testid={props.testId} />;
}
