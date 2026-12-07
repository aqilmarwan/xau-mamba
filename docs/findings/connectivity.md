# Connectivity findings (owner: broker-connectivity)

Status: **T0.2 written 2026-12-07, updated for ADR-009 (human decision: orders execute over the Open API with a trading-scope token and SL/TP attached at placement; FIX is not used for orders). Demo-dependent sections are PENDING.** Sections marked **PENDING** need demo runs that are blocked:
- **FIX:** the FIX credentials fail to load (`missing key FIX_HOST`); see §7 for the expected names.
- **Open API:** application auth fails on demo with `CH_CLIENT_AUTH_FAILURE: OA client is not in active state`. The app is awaiting Spotware approval, so no account-level request works, not even read-only.

Each fact is tagged by where it comes from: **[demo]** observed on the demo server from this Mac, **[docs]** official docs at help.ctrader.com (fetched 2026-12-07), **[pkg]** read from the installed package.

Spike scripts (reference code for T1.1):
- `scripts/spike_fix.py`: FIX 4.4 over SSL, asyncio + simplefix. Sub-commands `rtt`, `quote`, `sltp-a`, `status`, `all`. Per ADR-009, the former `sltp-b` (deliberately unprotected position) and `ack` (limit orders without SL/TP) steps are **removed**. No step opens a position.
- `scripts/spike_openapi.py`: Open API, asyncio + ssl + `_pb2`. Sub-commands `info`, `rtt [--no-auth]`, `spots`, `history`, `compare`, `all`.
- Raw outputs go to `data/spike/*.json` (git-ignored).

---

## 1. SL/TP over cTrader FIX, and the decision (ADR-009)

**Answer from the docs: cTrader FIX cannot attach SL/TP to an order at placement.** Demo confirmation (`sltp-a`) is **PENDING** until FIX keys exist.

**Decision (ADR-009, human):** orders execute over the **Open API** with a trading-scope token. SL/TP are attached at placement through `ProtoOANewOrderReq.stopLoss`/`takeProfit` (absolute), or `relativeStopLoss`/`relativeTakeProfit` (1e-5 price units; §4). BRIEF §5.1 and §12 are unchanged. FIX is not used for orders, and the separate-protective-orders approach (ADR-008) was rejected.

The evidence [docs]:
- In the official data dictionary `FIX44-CSERVER.xml` and the Rules of Engagement (`/fix/specification/`), `NewOrderSingle (35=D)` accepts only these fields: 11, 55, 54, 60, 38, 40, 44, 99, 59, 126, 721, 494. There is no SL or TP field.
- The cTrader custom tags `1000 AbsoluteTP`, `1001 RelativeTP`, `1002 AbsoluteSL`, `1003 RelativeSL`, `1004 TrailingSL`, `1005 TriggerMethodSL` and `1006 GuaranteedSL` are defined **only on `ExecutionReport (35=8)` and `PositionReport (35=AP)`**. They report SL/TP that was set some other way.
- `OrderCancelReplaceRequest (35=G)` can change only 38, 44, 99 and 126. You cannot amend SL/TP over FIX.
- The only FIX route would have been separate STOP/LIMIT orders linked by `721`. That works on hedged accounts only, is not OCO, and leaves an unprotected window after every fill. It was rejected (ADR-008 → ADR-009).

The remaining doc-confirmation test, `spike_fix.py sltp-a` (runs only on a **non-filling** order):
- Sends a 0.01-lot BUY LIMIT 10% below market, once with 1002/1000 (absolute) and once with 1003/1001 (relative).
- Records whether the server rejects it with a session Reject (35=3, 373=2), silently ignores the tags (1000-1003 echoed or not in the ER and in OrderStatus 35=H), or applies them. It then cancels the order.
- The final `status` step confirms no orders or positions are left.

## 2. FIX API facts [docs]

Sessions:
- There are two sessions, **QUOTE** (prices) and **TRADE** (orders), each with its own credentials and port. Trading messages are refused on the QUOTE credentials and vice versa.
- `49 SenderCompID = <env>.<BrokerUID>.<login>`, for example `demo.icmarkets.1234567`. `56 = CSERVER` (the only valid value). `57 TargetSubID = QUOTE|TRADE`. `50 SenderSubID` must be `QUOTE` on the quote session. `553 Username` is the numeric login and `554` is the password.
- Logon uses `98=0`, `108=HeartBtInt` (default 30) and `141=Y`. The spec says both sides **reset sequence numbers on establishing a session**. Consequence: after a reconnect, missed messages cannot be recovered with ResendRequest. **Recovery means reconciliation**: `OrderMassStatusRequest (AF, 585=7)` plus `RequestForPositions (AN)`. This makes BRIEF §12 "reconcile before resend" structural.
- An invalid Logon gets a Logout (35=5) with 58=reason. An invalid message (bad checksum, non-UTC time, wrong tag order) gets **no response at all** (FAQ). Every request therefore needs a timeout.
- The QUOTE session sends **no heartbeat while quotes are streaming** (FAQ). Liveness on QUOTE = "any message within N s".
- **Several simultaneous connections each receive a copy of every report** (FAQ). We must run exactly one TRADE connection per account, and dedupe reports anyway.
- FIX gives **no account information** (balance, margin, leverage) and **no historical data** (Limitations page). Those must come from the Open API.

Messages we use:

| Dir | Type | Purpose |
|---|---|---|
| → | A / 5 / 0 / 1 / 2 / 4 | session: logon, logout, heartbeat, test request, resend, seq reset |
| → | x (SecurityListRequest, 559=0) | resolve the FIX symbol id by name (1007) with digits (1008); **FIX symbol ids differ per broker** |
| → | V (MarketDataRequest) | 263=1 subscribe / 2 unsubscribe; 264=1 spot / 0 depth; 265=1; 267=2 with 269=0,1; 146=1 with 55=id |
| ← | W / X / Y | spot snapshot (repeated 269/270) / incremental (depth) / MD reject |
| → | D (NewOrderSingle) | 11 ClOrdID, 55, 54 (1 buy / 2 sell), 60, 38 OrderQty, 40 (1 mkt / 2 lmt / 3 stop), 44, 99, 126 ExpireTime, 721 PosMaintRptID, 494 Designation (label) |
| → | F (OrderCancelRequest) | 41 OrigClOrdID, 37 OrderID (optional), 11 new ClOrdID |
| → | G (OrderCancelReplaceRequest) | 41, 37, 11, 38, 44, 99, 126 |
| → | H / AF / AN | order status / mass status (585=7) / positions (optional 721) |
| ← | 8 ExecutionReport | 150 ExecType: 0 New, 4 Canceled, 5 Replace, 8 Rejected, C Expired, F Trade, I Status. 39 OrdStatus: 0, 1 partial, 2 filled, 4, 8, C. 6 AvgPx, 14 CumQty, 32 LastQty, 151 LeavesQty, 721 position id, 58 Text, 103 OrdRejReason |
| ← | 9 / j / 3 / AP | cancel reject (434) / business reject (379 ref id, 58 text) / session reject (45, 371, 373) / position report (704/705 qty, 730 avg px, 1000/1002 SL/TP) |

Order types and time in force:
- **Market orders are IOC.** Limit and stop orders are **GTC, or GTD when `126 ExpireTime` is set**. Tag 59 is ignored.
- **The limit-order TTL can be enforced server-side with 126.** The order manager should still cancel locally as a backstop. Note that 126 has whole-second resolution (`YYYYMMDD-HH:MM:SS`).

Quirks to design for:
- **No `17 ExecID`** appears in any cTrader ER example or in the dictionary's ExecutionReport. Our contract's `exec_id` dedupe key (ADR-006) therefore needs a synthetic fallback (§6).
- `38 OrderQty` is in **units of the base asset**, precision 0.01 (for EURUSD, `38=10000` is 0.1 lot). For XAUUSD the expected value is `38=1` per 0.01 lot (1 oz), assuming 100 oz per lot. **PENDING verification**: the `sltp-a` ER echo, then cross-checked against Open API volume once that works.
- `55 Symbol` is the numeric FIX symbol id, not the name. Resolve it at runtime with 35=x. Never hardcode it.
- `6 AvgPx` is typed "Integer" in the docs, but the examples show decimals. Parse it as Decimal.
- Rate limits for FIX are **not documented**. The engine applies the same client-side limiter as for the Open API (50/s). The real limit, if any, is **PENDING** observation.

## 3. Latency

| Path | Samples | p50 | p95 | p99 | Source |
|---|---|---|---|---|---|
| Open API `ProtoOAVersionReq` → `ProtoOAVersionRes` | 300 | **189.3 ms** | **195.0 ms** | **197.8 ms** | [demo] 2026-12-07 15:51 MYT, min 174, max 211 |
| Open API TLS connect (TCP + TLS handshake) | 4 | ~370-590 ms | | | [demo] |
| FIX TRADE TestRequest → Heartbeat | ≥200 | PENDING | | | `spike_fix.py rtt` |
| Open API `ProtoOANewOrderReq` → `ProtoOAExecutionEvent(ORDER_ACCEPTED)` | | PENDING | | | needs trading-scope token (ADR-009) |
| FIX QUOTE vs Open API spot first-arrival | | PENDING | | | `spike_openapi.py compare` |

- The Open API endpoint `demo.ctraderapi.com` resolves to `145.241.247.143`. Per the docs it sits behind AWS Global Accelerator, which routes to "the closest proxy". The 174-211 ms we measured is consistent with the BRIEF's 150-250 ms estimate for Malaysia → London. ICMP is blocked, so there is no network-only baseline.
- The Open API answers `ProtoOAVersionReq` (version **102**) **before** application auth.
- **The server closes a socket that has not been application-authorised 30 s after connect** [demo].

## 4. Open API facts and encodings [docs unless marked]

- Endpoints: `demo|live.ctraderapi.com:5035` (protobuf), `:5036` (JSON). Both TCP and WebSocket. Demo and live need separate connections. [docs, demo]
- Framing: 4-byte **big-endian** length, then `ProtoMessage{payloadType, payload, clientMsgId}`. Verified on demo: request/response correlation by `clientMsgId` works, and error responses come back as `ProtoOAErrorRes{errorCode, description}`.
- Rate limits: **50 req/s non-historical, 5 req/s historical, per connection**. This matches BRIEF §3.
- Heartbeat: the FAQ says to send `ProtoHeartbeatEvent` **at least once every 10 s** or be disconnected for inactivity. BRIEF §3 says "if silent ~30 s". The engine must use 10 s (our design already does).
- Volumes are in **cents of units** (`1000` = 10.00 units). `lotSize` is in cents of units too. Lots = `volume / lotSize`. For XAUUSD with 100 oz per lot, `lotSize = 10000` and 0.01 lot = `volume 100`. The real values are PENDING `info`.
- Spot, trendbar and tick prices are integers in **1e-5** price units. Relative SL/TP is also in 1e-5 (`123000` = 1.23). This confirms BRIEF §3's "0.00001 of price" (it is not in pips). Absolute SL/TP and limit prices on `ProtoOANewOrderReq` are doubles.
- Money (balance, margin, commission, P&L) is an integer scaled by **`10^moneyDigits`**, and `moneyDigits` comes with each response. Never assume 2.
- Dynamic leverage: `ProtoOADynamicLeverageTier{volume, leverage}`, where `volume` is the **max USD notional in cents per side** for that tier. The last tier applies above it.
- Commission: `commissionType` is USD_PER_MILLION_USD, USD_PER_LOT, PERCENTAGE_OF_VALUE or QUOTE_CCY_PER_LOT. Use `preciseTradingCommissionRate`, which is ×10^8 for non-percentage types and ×10^5 for percentage. `preciseMinCommission` is ×10^8. The deprecated `commission` field must not be used.
- `ProtoOAGetTickDataRes.tickData`: **newest first**, with the first tick's time absolute (ms) and the rest as deltas. Bid and ask come in separate requests. Time windows for the deals history are capped at 1 week. The tick-data window cap is PENDING `history`.
- Token scope: `ProtoOAGetAccountListByAccessTokenRes.permissionScope` is `SCOPE_VIEW` or `SCOPE_TRADE`. View-only tokens cannot trade.

## 5. Symbol spec, leverage, cost per round trip: PENDING (Open API app activation)

`spike_openapi.py info` prints and saves: lotSize, min/step/max volume, digits, pipPosition, schedule (+ `scheduleTimeZone`), `leverageId` → tiers, commission type/rate, SL/TP distance limits, swap, account type (hedged/netting), money digits, ExpectedMargin for 1/10/100 × min volume, and the reconcile snapshot.

Cost per round trip at 0.01 lot = spread (median from the FIX QUOTE / Open API spot recording) × contract size × 0.01 + 2 × commission per side. Nothing is assumed until we can measure it.

### 5a. T1.3 implementation notes (to verify once the app is active)
- **Dynamic leverage tier `leverage`**: used as a plain ratio. `ProtoOATrader.leverageInCents` is explicitly in cents; the tier field documents no scaling.
- **USD_PER_LOT commission**: treated as per side, since cTrader charges each deal. USD_PER_MILLION_USD and PERCENTAGE_OF_VALUE are converted to a per-lot figure at the current mid, so `commission_per_lot_side` is a snapshot at spec-load time.
- **Minimum commission per deal** (`preciseMinCommission`, ×10^8) now fills `SymbolSpec.min_commission_per_side` (ADR-014); cost per side = max(rate × lots, minimum). A minimum in any currency other than USD (`minCommissionAsset`, or the quote asset for QUOTE_CURRENCY) is refused at spec load rather than converted.
- **Rate limiter (accepted deviation from BRIEF §4.2):** it is a sliding-window log, not a token bucket. A full bucket admits about 2N requests in one sliding second; the sliding window guarantees at most 50 (general) or 5 (historical) in ANY 1-second window, which suits a hard server cap.
- **Labels:** `OrderIntent.label` goes to `tradeData.label` unchanged and comes back as `Position.label` (ADR-014). Labels over 100 characters (the API maximum) are refused, never truncated, so attribution stays exact.
- **Tick-history delta sign**: the docs don't say whether deltas mean previous-minus-current or current-minus-previous. The decoder infers the convention from the time deltas, keeps it across pages, and refuses ambiguous or inconsistent data. Verify against live-recorded ticks.
- **Trendbars** are bid-only with no spread. Research should rebuild bars from downloaded bid/ask ticks with the shared `BarBuilder`.
- **Marketable LIMIT** (BUY limit >= ask / SELL limit <= bid): does the server reject it or fill it at market? Unknown. The gateway does not pre-check, and the backtest assumes reject until demo answers (asked by quant-research).
- **MARKET relative SL/TP** are computed from the quote at send time and anchored by the broker on the fill price, so the effective SL equals fill minus (ask at send minus the intent's SL) for a BUY.
- **AccountState baselines**: `start_capital` is the first equity ever observed (persisted in `state/equity_baseline.json`); only a human resets it.

## 6. Contract changes requested

The lead has already folded in:
- the synthetic `exec_id` rule
- `SymbolSpec.fix_symbol_id`
- the ttl_ms → 126 rule (CONTRACTS §3)
- `Position.sl/tp: Dec | None`
- `WorkingOrder`
- `RiskEventKind.UNPROTECTED_POSITION`
- `ConnectionStatus.link`

The `protective_order_ids` ask is **dropped**: under ADR-009 SL/TP sit on the position itself.

**`exec_id` for the Open API route.** `ProtoOAExecutionEvent` carries `executionType` plus optional `order`, `position` and `deal` [pkg descriptor]. A unique, replay-stable dedupe key:
- **Fills** (`ORDER_FILLED`, `ORDER_PARTIAL_FILL`): `exec_id = f"oa:deal:{deal.dealId}"`. `dealId` identifies one execution (one fill), so a re-delivered or reconciled fill maps to the same key. A partial fill followed by the final fill produces two distinct deals.
- **Non-fill events** (`ORDER_ACCEPTED`, `ORDER_REPLACED` (including SL/TP amends), `ORDER_CANCELLED`, `ORDER_EXPIRED`, `ORDER_REJECTED`, `ORDER_CANCEL_REJECTED`): `exec_id = f"oa:{executionType}:{order.orderId}:{order.utcLastUpdateTimestamp}"`.
  - If the event has no `order` (for example a position-only `ORDER_REPLACED`), use `position.positionId` and `position.utcLastUpdateTimestamp`.
  - `ORDER_REJECTED` can arrive without an orderId; there the `clientOrderId` from the order is used instead.
- `SWAP`, `DEPOSIT_WITHDRAW` and `BONUS_DEPOSIT_WITHDRAW` are account events, not order reports. They trigger an `AccountState` refresh and produce no `ExecutionReport`.
- `ProtoOAOrderErrorEvent` has `errorCode`, `orderId`, `positionId` and `description`, but **no clientOrderId**. It is correlated to our order by the `clientMsgId` of the `ProtoMessage` envelope we sent, which the server is expected to echo (**unverified, check on demo**). It maps to a REJECTED report keyed `f"oa:err:{clientMsgId}:{errorCode}"`. The order manager therefore uses a fresh `clientMsgId` per request and keeps a `clientMsgId → client_order_id` map.
- **Caveat:** the uniqueness of `utcLastUpdateTimestamp` across two updates to the same order within one millisecond is **unverified**. If demo shows collisions, add `order.executedVolume` to the non-fill key.

Still open (additive):
1. `AccountState.source: Literal["broker", "estimated"] = "broker"`. This is **only** needed if a FIX-only mode is ever built (§10). Under ADR-009 it is not needed now, so I'm withdrawing it unless the lead wants it for the fake broker.

## 7. Credentials (names only)

Loaded at runtime by `engine/auth/credentials.py` from `.env.demo` plus the environment; the environment wins. Values are wrapped in `SecretStr`, and errors name keys, never values. The loader refuses non-demo hosts unless `allow_live=True` (human gate).

- FIX: `FIX_HOST`, `FIX_QUOTE_PORT`, `FIX_TRADE_PORT` (SSL ports), `FIX_SENDER_COMP_ID`, `FIX_USERNAME`, `FIX_PASSWORD`; optional `FIX_TARGET_COMP_ID` (default `CSERVER`) and `FIX_QUOTE_SENDER_SUB_ID` / `FIX_TRADE_SENDER_SUB_ID` (default `QUOTE` / `TRADE`). FIX credentials currently fail to load (`missing key FIX_HOST`).
- Open API: `CTRADER_ENV`, `CTRADER_CLIENT_ID`, `CTRADER_CLIENT_SECRET`, `CTRADER_ACCESS_TOKEN`, optional `CTRADER_REFRESH_TOKEN`, optional `CTRADER_ACCOUNT_ID`. The account id must be the integer `ctidTraderAccountId`. If it is absent or invalid, the spike discovers it via `ProtoOAGetAccountListByAccessTokenReq`, logs `isLive`, and refuses live accounts.
- `CTRADER_ENV` is **required** and must equal `demo`; both spikes call `require_demo_env()` before anything else. The FIX loader also refuses unless the SenderCompID starts with `demo.` and the host contains `demo`.
- Current state: the last run (after the human's 15:52 edit) failed with `missing key CTRADER_ENV` and `missing key FIX_HOST`.

## 8. Contradictions with BRIEF §3

| BRIEF says | Finding |
|---|---|
| Heartbeat "if silent ~30 s; send every ~10 s" | Docs: at least every **10 s** or you get disconnected. The 10 s cadence is mandatory, not a margin. |
| SL/TP attached at placement (§5.1, §12) | **Not possible over cTrader FIX** [docs; demo PENDING]. Possible over the Open API with a trade-scope token. |
| Relative SL/TP in 1e-5 of price | Confirmed [docs]. |
| ~150-250 ms RTT | **189 ms p50 / 198 ms p99** [demo, Open API]. |
| Endpoint in LD5 | The Open API is reached via AWS Global Accelerator proxies; the trading server location is not stated. The FIX host is PENDING. |

## 9. Transport recommendation (BRIEF §4.2, ADR-002/007/009)

**Asyncio-native Open API client for everything: market data, account state, history and orders (ADR-009). No OpenApiPy/Twisted fallback is needed. The FIX QUOTE session is optional.**

- The Open API client in `spike_openapi.py` is about 150 lines: TLS, framing, `clientMsgId` futures, a 10 s heartbeat, error mapping. It was verified against the real demo server, including error responses and server-side disconnects.
- `ctrader-open-api` 0.9.2 pins `protobuf==3.20.1`, `Twisted==24.3.0` and `pyOpenSSL==24.1.0` [pkg], and its `__init__` imports Twisted. **Done in T1.1 (ADR-007):** the `.proto` files are vendored in `engine/transport/proto/` (Spotware commit a9676f2, sha256-pinned) and compiled with protoc from grpcio-tools 1.86.0. Runtime is protobuf 7.36 with the upb C backend. `ctrader-open-api` and Twisted are no longer dependencies.
- T1.1 hardening for the Open API client:
  - reconnect with backoff and jitter → app auth → account auth → `ProtoOAReconcileReq` before any new order
  - token-bucket limits (50/s, 5/s historical)
  - per-request timeouts
  - a single connection per account
  - `ProtoOAClientDisconnectEvent` / `ProtoOAAccountsTokenInvalidatedEvent` handling
  - token refresh
- **FIX QUOTE (optional).** Build it only if `spike_openapi.py compare` shows the QUOTE session delivering prices measurably earlier or more reliably than Open API spots. If built, the session layer from `spike_fix.py` covers it:
  - persisted sequence numbers and gap → ResendRequest
  - TestRequest on silence (QUOTE sends no heartbeats while streaming)
  - per-request timeouts (the server ignores malformed messages)
  - reconnect with backoff
- No FIX TRADE path is built (ADR-009).

## 10. What FIX alone can and cannot provide (decision input for the human)

This is checked against the official cTrader FIX data dictionary `FIX44-CSERVER.xml` (fetched 2026-12-07 from help.ctrader.com/fix/) and the Rules of Engagement.

The dictionary defines exactly these application messages:
- `V`/`W`/`X`/`Y` (market data)
- `D` (new order), `F` (cancel), `G` (cancel/replace), `9` (cancel reject)
- `H` (order status), `AF` (mass status), `8` (execution report)
- `AN`/`AP` (positions)
- `x`/`y` (security list)
- `j` (business reject)

The MsgType enum also names `E` (OrderList), `v` (SecurityTypeRequest) and `AO` (RequestForPositionsAck), but **none of them has a message definition**, and the spec lists none of them as supported. The dictionary has **no** CollateralInquiry/CollateralReport (`BB`/`BA`), SecurityDefinition (`d`), TradingSessionStatus (`h`), UserRequest (`BE`) or any account message. There is **no** Commission (12), margin, leverage, balance, equity or P&L field anywhere in the dictionary. The Limitations page states it directly: *"with FIX API they will not be able to access cTrader account information such as current balance, leverage, margin and more"* and *"it does not support requests for historical market data."*

| Need (BRIEF §5 input) | Over FIX? | Exact source on FIX / what is missing |
|---|---|---|
| Symbol id | **Yes** | SecurityList `35=y`: tag 55 (numeric id), 1007 SymbolName |
| Price digits | **Yes** | SecurityList 1008 SymbolDigits (0-5) |
| Contract size (oz per lot) | **No** | Not in any message. `38 OrderQty` is in units, so a lot→units conversion needs the contract size from elsewhere |
| Min / step / max volume | **No** | Not in any message. Only discoverable by rejection (ER `39=8`, `58` text) |
| Pip position | **No** | Not in any message |
| Trading schedule, holidays, daily break | **No** | Not in any message. Only observable reactively: quotes stop and orders are rejected while closed |
| Commission rate / type | **No** | No field. Fills (`35=8`) carry no commission, so realised costs are unknown too |
| Swap | **No** | No field |
| Account leverage, symbol dynamic leverage tiers | **No** | No field or message |
| Balance | **No** | No message |
| Equity, used margin, free margin, margin level | **No** | No message. PositionReport (`AP`) has only qty (704/705), average price (730) and SL/TP (1000/1002/1004-1006): **no unrealised P&L and no margin** |
| ExpectedMargin equivalent | **No** | None. It would have to be computed locally from tiers and contract size, which FIX doesn't supply either |
| Stop-out level / margin-call thresholds | **No** | None |
| Positions (id, side, qty, avg price, SL/TP if set) | **Yes** | `AN` → `AP` (721, 704/705, 730, 1000/1002) |
| Working orders and their state | **Yes** | `AF` (585=7) → one `35=8` (150=I) per order; `H` per ClOrdID |
| Fills (price, qty, partials) | **Yes** | `35=8` with 150=F: 6 AvgPx, 31 LastPx, 32 LastQty, 14 CumQty, 151 LeavesQty |
| Live bid/ask (+ depth) | **Yes** | QUOTE session `V`→`W` (spot) / `X` (depth, with sizes 271) |
| Historical ticks / bars | **No** | Not supported |
| Realised P&L per trade (gross) | **Derivable** | From entry and exit fills × contract size, but only if the contract size is known. Net P&L needs commission and swap, which are not available |

**What a FIX-only engine would need instead:**
1. **Static symbol spec and costs in config.** Contract size, min/step/max lots, pip position, schedule, commission and leverage tiers would be entered by hand from the cTrader app's Symbol Info. This **directly contradicts BRIEF §12 ("do not hardcode symbol specifications, leverage or commission")**. It needs an explicit human waiver plus a procedure for re-checking the values, because the broker can change them at any time and FIX would never tell us.
2. **A locally estimated equity and margin.** The engine would start from a balance entered by hand, add realised P&L from fills (gross only), and compute unrealised P&L from quotes × contract size. Margin would come from the hand-entered tiers. The errors:
   - commission and swap are invisible
   - deposits and withdrawals are invisible
   - any broker-side adjustment is invisible
   - the broker's own margin rules (for example dynamic-leverage changes) are invisible

   With nothing to reconcile against, **drift goes undetected**.
3. **§5 consequences:**
   - `full_margin_compound` sizing (`margin_budget = equity × 0.90`, `volume = tranche_margin / expected_margin_per_min_lot`) would run on an **estimated** equity and an **estimated** margin per lot. It targets 90% usage, close to the broker's actual limits. A small estimation error turns into broker rejections, or into a margin level below what the system believes it is.
   - The §5.3 margin guard (act before the broker's 50% Smart Stop Out at the system's own 100%/70% levels) would compare against a margin level the broker never confirms.
   - The daily-loss and drawdown kill rules (−25% day, −40% peak, −50% start) would run on estimated equity that ignores commission. The bias is always toward **under**-stating losses.
   - The schedule-based session block (§5.4) could not be read from the broker. It would rely on config plus reactive detection.

**Assessment:** a FIX-only engine **can execute** orders and **can reconcile positions and orders** against the broker. It **cannot** run the BRIEF §5 risk rules on broker-sourced numbers. Doing it anyway requires a human decision to accept: (a) hand-maintained specs, leverage and commission in config (a waiver of §12), and (b) risk rules running on locally estimated equity and margin with no broker cross-check. If the human accepts that, the minimum mitigations are:
- conservative buffers (for example a lower `margin_usage`), which is itself a risk-default change and a human gate
- a startup check that refuses to trade if the configured spec is older than N days
- treating the first broker rejection for volume or margin as a kill-switch-level alarm

**Outcome:** the human chose Open API execution (ADR-009), so a FIX-only engine is not built. This section stays as the record of why.
