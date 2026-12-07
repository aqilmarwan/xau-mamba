import { clamp, fmtMoney, fmtPct, num, ratio } from "./decimal";

describe("decimal helpers", () => {
  it("parses decimal strings and rejects junk", () => {
    expect(num("2650.12")).toBe(2650.12);
    expect(num("-0.35")).toBe(-0.35);
    expect(num(null)).toBeNull();
    expect(num("")).toBeNull();
    expect(num("abc")).toBeNull();
    expect(num("Infinity")).toBeNull();
  });
  it("ratio guards against zero and missing", () => {
    expect(ratio(1, 4)).toBe(0.25);
    expect(ratio(1, 0)).toBeNull();
    expect(ratio(null, 4)).toBeNull();
  });
  it("clamps", () => {
    expect(clamp(5, 0, 1)).toBe(1);
    expect(clamp(-5, 0, 1)).toBe(0);
  });
  it("formats money with sign and grouping", () => {
    expect(fmtMoney(1234.5)).toBe("$1,234.50");
    expect(fmtMoney(-3.2, { sign: true })).toBe("-$3.20");
    expect(fmtMoney(3.2, { sign: true })).toBe("+$3.20");
    expect(fmtMoney(null)).toBe("-");
  });
  it("formats percent", () => {
    expect(fmtPct(12.345)).toBe("12.3%");
    expect(fmtPct(null)).toBe("-");
  });
});
