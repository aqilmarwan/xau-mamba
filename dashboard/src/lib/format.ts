export function nsToMs(ns: number): number {
  return ns / 1e6;
}

export function nsToSec(ns: number): number {
  return Math.floor(ns / 1e9);
}

export function fmtTime(ns: number, tz: string, withSeconds = true): string {
  try {
    return new Intl.DateTimeFormat("en-GB", {
      timeZone: tz,
      hour: "2-digit",
      minute: "2-digit",
      second: withSeconds ? "2-digit" : undefined,
      hour12: false,
    }).format(new Date(nsToMs(ns)));
  } catch {
    return new Date(nsToMs(ns)).toISOString().slice(11, 19);
  }
}

export function fmtDateTime(ns: number, tz: string): string {
  try {
    return new Intl.DateTimeFormat("en-GB", {
      timeZone: tz,
      day: "2-digit",
      month: "short",
      hour: "2-digit",
      minute: "2-digit",
      hour12: false,
    }).format(new Date(nsToMs(ns)));
  } catch {
    return new Date(nsToMs(ns)).toISOString().slice(0, 16);
  }
}

export function fmtAge(seconds: number | null): string {
  if (seconds === null) return "never";
  if (seconds < 1) return "<1s";
  if (seconds < 120) return `${Math.floor(seconds)}s`;
  if (seconds < 7200) return `${Math.floor(seconds / 60)}m`;
  return `${Math.floor(seconds / 3600)}h`;
}
