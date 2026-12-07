// Aliases over the GENERATED schema (schema.d.ts, from the pydantic contracts via
// `npm run gen:types`). Nothing in here is hand-copied from the Python side.
import type { components } from "./schema";

type S = components["schemas"];

export type Account = S["AccountState"];
export type Position = S["Position"];
export type WorkingOrder = S["WorkingOrder"];
export type Tick = S["Tick"];
export type GateStatus = S["GateStatus"];
export type ConnectionStatus = S["ConnectionStatus"];
export type KillState = S["KillState"];
export type RiskEvent = S["RiskEvent"];
export type ExecutionReport = S["ExecutionReport"];
export type StateResponse = S["StateResponse"];
export type LimitsView = S["LimitsView"];
export type EquityPoint = S["EquityPoint"];
export type LatencySummary = S["LatencySummary"];
export type KillResponse = S["KillResponse"];
export type BacktestRun = S["BacktestRun"];
export type WsMessage = S["WsMessage"];
export type RiskEventKind = RiskEvent["kind"];
export type Severity = RiskEvent["severity"];
export type BacktestDetail = S["BacktestDetail"];
export type BacktestEquityPoint = S["BacktestEquityPoint"];
export type BacktestComparison = S["BacktestComparison"];
export type ComparisonSide = S["ComparisonSide"];
