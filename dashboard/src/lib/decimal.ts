// Money, prices and lots arrive as decimal STRINGS (CONTRACTS §0). They are converted to JS
// numbers ONLY for display and for drawing gauges; nothing here is ever sent back to the
// engine and no accounting is done with floats. `ts_ns` values exceed 2^53, so they are
// good to roughly microsecond precision after JSON.parse, which is plenty for charts.

export function num(s: string | null | undefined): number | null {
  if (s === null || s === undefined || s === "") return null;
  const n = Number(s);
  return Number.isFinite(n) ? n : null;
}

/** Ratio a/b as a number, or null when either is missing or b is not positive. */
export function ratio(a: number | null, b: number | null): number | null {
  if (a === null || b === null || b <= 0) return null;
  return a / b;
}

export function clamp(x: number, lo: number, hi: number): number {
  return Math.min(hi, Math.max(lo, x));
}

export function fmtMoney(n: number | null, opts: { sign?: boolean; digits?: number } = {}): string {
  if (n === null) return "-";
  const digits = opts.digits ?? 2;
  const body = Math.abs(n).toLocaleString("en-US", {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
  const sign = n < 0 ? "-" : opts.sign && n > 0 ? "+" : "";
  return `${sign}$${body}`;
}

export function fmtPct(n: number | null, digits = 1): string {
  if (n === null) return "-";
  return `${n.toLocaleString("en-US", { minimumFractionDigits: digits, maximumFractionDigits: digits })}%`;
}

export function fmtNum(n: number | null, digits = 2): string {
  if (n === null) return "-";
  return n.toLocaleString("en-US", { minimumFractionDigits: digits, maximumFractionDigits: digits });
}

/** Keep the string's own precision for prices/lots, trimming nothing the broker sent. */
export function fmtRaw(s: string | null | undefined): string {
  return s === null || s === undefined ? "-" : s;
}
