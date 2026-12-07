"""Phase 0 read-only Open API spike (T0.1a) against the cTrader DEMO endpoint.

Reference code for the T1.1 Open API client: asyncio + ssl, 4-byte big-endian length-prefixed
``ProtoMessage`` frames, ``clientMsgId`` correlation, heartbeat every 10 s, compiled ``_pb2``
classes (no Twisted). Read-only: it never sends a trading request except one harmless probe
(amend SL/TP of a non-existent position id) to observe what the token's scope refuses.

Sub-commands:
  info      app+account auth, accounts/scope, trader state, XAUUSD symbol spec, dynamic
            leverage, ExpectedMargin(min lot), reconcile, scope probe
  rtt       ProtoOAVersionReq round trip (N samples)
  spots     subscribe to XAUUSD spots for --seconds; tick rate / inter-arrival / spread
  history   how far back M1 trendbars and ticks go (respects 5 req/s historical limit)
  compare   Open API spots and FIX QUOTE spots side by side; who delivers a price first
  all       info, rtt, spots, history

Run: uv run python scripts/spike_openapi.py info|rtt|spots|history|compare|all
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import itertools
import json
import logging
import ssl
import struct
import sys
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from google.protobuf.json_format import MessageToDict

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from engine.auth.credentials import (  # noqa: E402
    CTRADER_ACCOUNT_ID,
    CredentialError,
    OpenApiCredentials,
    load_env,
    load_openapi_credentials,
    require_demo_env,
)
from engine.transport import openapi_pb as pb  # noqa: E402

log = logging.getLogger("spike_openapi")
OUT_DIR = ROOT / "data" / "spike"
M = pb.messages
C = pb.common
PRICE_SCALE = Decimal(100000)  # spot/trendbar/tick prices are integers in 1e-5 units
REDACT_FIELDS = {"clientSecret", "accessToken", "refreshToken"}


def pct(samples: list[float], p: float) -> float:
    s = sorted(samples)
    return s[max(0, min(len(s) - 1, round(p / 100 * (len(s) - 1))))]


def summarize(samples: list[float]) -> dict[str, float]:
    return {
        "n": len(samples),
        "min": min(samples),
        "p50": pct(samples, 50),
        "p95": pct(samples, 95),
        "p99": pct(samples, 99),
        "max": max(samples),
        "mean": sum(samples) / len(samples),
    }


def to_dict(msg: Any) -> dict[str, Any]:
    d = MessageToDict(msg, preserving_proto_field_name=True)
    for k in REDACT_FIELDS:
        if k in d:
            d[k] = "***"
    return d


def save_json(name: str, data: Any) -> Path:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    p = OUT_DIR / name
    p.write_text(json.dumps(data, indent=2, default=str))
    log.info("wrote %s", p.relative_to(ROOT))
    return p


# payloadType -> message class (built from the descriptors, so nothing is hardcoded)
def _payload_map() -> dict[int, Any]:
    out: dict[int, Any] = {}
    for mod in (M, C):
        for name in dir(mod):
            cls = getattr(mod, name)
            if isinstance(cls, type) and hasattr(cls, "DESCRIPTOR") and name.startswith("Proto"):
                fields = cls.DESCRIPTOR.fields_by_name
                if "payloadType" in fields:
                    default = fields["payloadType"].default_value
                    if default:
                        out[int(default)] = cls
    return out


PAYLOADS = _payload_map()


class OpenApiError(RuntimeError):
    pass


@dataclass
class OpenApiClient:
    """Minimal asyncio Open API client. T1.1 adds reconnect, rate limiting and metrics."""

    host: str
    port: int
    reader: asyncio.StreamReader | None = None
    writer: asyncio.StreamWriter | None = None
    pending: dict[str, asyncio.Future[tuple[Any, int]]] = field(default_factory=dict)
    listeners: list[Callable[[Any, int], None]] = field(default_factory=list)
    _tasks: list[asyncio.Task[None]] = field(default_factory=list)
    _last_sent: float = 0.0

    async def connect(self) -> float:
        t0 = time.perf_counter_ns()
        self.reader, self.writer = await asyncio.wait_for(
            asyncio.open_connection(
                self.host, self.port, ssl=ssl.create_default_context(), server_hostname=self.host
            ),
            timeout=15,
        )
        ms = (time.perf_counter_ns() - t0) / 1e6
        import socket

        sock = self.writer.get_extra_info("socket")
        if sock is not None:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        peer = self.writer.get_extra_info("peername")
        log.info("Open API TLS connected to %s (%s) in %.1f ms", self.host, peer, ms)
        self._tasks = [
            asyncio.create_task(self._read_loop(), name="oa-read"),
            asyncio.create_task(self._heartbeat_loop(), name="oa-hb"),
        ]
        return ms

    async def close(self) -> None:
        for t in self._tasks:
            t.cancel()
        if self.writer is not None:
            self.writer.close()
            with contextlib.suppress(Exception):
                await self.writer.wait_closed()

    async def _write(self, inner: Any, client_msg_id: str | None) -> int:
        assert self.writer is not None
        env = C.ProtoMessage(payloadType=inner.payloadType, payload=inner.SerializeToString())
        if client_msg_id is not None:
            env.clientMsgId = client_msg_id
        data = env.SerializeToString()
        t = time.perf_counter_ns()
        self.writer.write(struct.pack(">I", len(data)) + data)
        await self.writer.drain()
        self._last_sent = time.monotonic()
        return t

    async def request(self, inner: Any, timeout_s: float = 10.0) -> tuple[Any, float]:
        """Send and await the response with the same clientMsgId. Returns (msg, rtt_ms)."""
        cid = uuid.uuid4().hex[:16]
        fut: asyncio.Future[tuple[Any, int]] = asyncio.get_running_loop().create_future()
        self.pending[cid] = fut
        try:
            t0 = await self._write(inner, cid)
            msg, t1 = await asyncio.wait_for(fut, timeout=timeout_s)
        finally:
            self.pending.pop(cid, None)
        if isinstance(msg, M.ProtoOAErrorRes | C.ProtoErrorRes):
            raise OpenApiError(f"{type(inner).__name__}: {msg.errorCode} {msg.description}")
        return msg, (t1 - t0) / 1e6

    async def _read_loop(self) -> None:
        assert self.reader is not None
        try:
            while True:
                hdr = await self.reader.readexactly(4)
                (n,) = struct.unpack(">I", hdr)
                data = await self.reader.readexactly(n)
                t = time.perf_counter_ns()
                env = C.ProtoMessage()
                env.ParseFromString(data)
                cls = PAYLOADS.get(env.payloadType)
                if cls is None:
                    log.warning("unknown payloadType %s", env.payloadType)
                    continue
                msg = cls()
                msg.ParseFromString(env.payload)
                cid = env.clientMsgId if env.HasField("clientMsgId") else None
                if cid and cid in self.pending and not self.pending[cid].done():
                    self.pending[cid].set_result((msg, t))
                    continue
                for fn in self.listeners:
                    fn(msg, t)
        except (asyncio.IncompleteReadError, ConnectionError, ssl.SSLError) as e:
            log.warning("Open API read loop ended: %r", e)
            for fut in self.pending.values():
                if not fut.done():
                    fut.set_exception(ConnectionError("Open API connection lost"))

    async def _heartbeat_loop(self) -> None:
        while True:
            await asyncio.sleep(1)
            if time.monotonic() - self._last_sent >= 10:
                await self._write(C.ProtoHeartbeatEvent(), None)


@dataclass
class Spike:
    creds: OpenApiCredentials
    symbol: str
    client: OpenApiClient | None = None
    account_id: int | None = None
    symbol_id: int | None = None
    sym: Any = None
    results: dict[str, Any] = field(default_factory=dict)

    async def open(self) -> OpenApiClient:
        if self.client is not None:
            return self.client
        c = OpenApiClient(self.creds.host, self.creds.port)
        self.results["tls_connect_ms"] = await c.connect()
        self.client = c
        _, ms = await c.request(
            M.ProtoOAApplicationAuthReq(
                clientId=self.creds.client_id,
                clientSecret=self.creds.client_secret.get_secret_value(),
            )
        )
        self.results["app_auth_ms"] = ms
        token = self.creds.access_token.get_secret_value()
        res, _ = await c.request(M.ProtoOAGetAccountListByAccessTokenReq(accessToken=token))
        accounts = [to_dict(a) for a in res.ctidTraderAccount]
        scope = pb.model.ProtoOAClientPermissionScope.Name(res.permissionScope)
        self.results["token_scope"] = scope
        self.results["accounts"] = accounts
        log.info("token scope=%s, %d account(s)", scope, len(accounts))
        demo = [a for a in res.ctidTraderAccount if not a.isLive]
        if self.creds.account_id is not None:
            chosen = [a for a in demo if a.ctidTraderAccountId == self.creds.account_id]
            if not chosen:
                raise SystemExit("CTRADER_ACCOUNT_ID is not a demo account granted to this token")
        else:
            chosen = demo
            if len(chosen) != 1:
                raise SystemExit(f"{len(chosen)} demo accounts on token; set CTRADER_ACCOUNT_ID")
        account = chosen[0]
        log.info(
            "using account ctidTraderAccountId=%s isLive=%s",
            account.ctidTraderAccountId,
            account.isLive,
        )
        if account.isLive:  # defence in depth: the filter above should make this unreachable
            raise SystemExit("refusing: selected account is live")
        self.account_id = int(account.ctidTraderAccountId)
        _, ms = await c.request(
            M.ProtoOAAccountAuthReq(ctidTraderAccountId=self.account_id, accessToken=token)
        )
        self.results["account_auth_ms"] = ms
        return c

    async def ensure_symbol(self) -> int:
        if self.symbol_id is not None:
            return self.symbol_id
        c = await self.open()
        res, _ = await c.request(
            M.ProtoOASymbolsListReq(
                ctidTraderAccountId=self.account_id, includeArchivedSymbols=False
            )
        )
        match = [s for s in res.symbol if s.symbolName.upper() == self.symbol.upper()]
        if not match:
            raise SystemExit(f"{self.symbol} not found")
        self.symbol_id = int(match[0].symbolId)
        self.results["light_symbol"] = to_dict(match[0])
        res, _ = await c.request(
            M.ProtoOASymbolByIdReq(ctidTraderAccountId=self.account_id, symbolId=[self.symbol_id])
        )
        self.sym = res.symbol[0]
        return self.symbol_id

    # ------------------------------------------------------------------------ info
    async def info(self) -> None:
        c = await self.open()
        sid = await self.ensure_symbol()
        sym = self.sym
        res, _ = await c.request(M.ProtoOATraderReq(ctidTraderAccountId=self.account_id))
        trader = res.trader
        md = trader.moneyDigits
        self.results["trader_raw"] = to_dict(trader)
        self.results["trader"] = {
            "balance": str(Decimal(trader.balance).scaleb(-md)),
            "money_digits": md,
            "leverage": str(Decimal(trader.leverageInCents) / 100),
            "max_leverage": trader.maxLeverage,
            "account_type": pb.model.ProtoOAAccountType.Name(trader.accountType),
            "access_rights": pb.model.ProtoOAAccessRights.Name(trader.accessRights),
            "total_margin_calc": pb.model.ProtoOATotalMarginCalculationType.Name(
                trader.totalMarginCalculationType
            ),
            "broker": trader.brokerName,
        }
        assets, _ = await c.request(M.ProtoOAAssetListReq(ctidTraderAccountId=self.account_id))
        asset_names = {a.assetId: a.name for a in assets.asset}
        self.results["trader"]["deposit_asset"] = asset_names.get(trader.depositAssetId)
        log.info("trader: %s", self.results["trader"])

        raw = to_dict(sym)
        self.results["symbol_raw"] = raw
        lot = Decimal(sym.lotSize) / 100  # lotSize is in cents of units
        spec = {
            "symbol_id": sid,
            "digits": sym.digits,
            "pip_position": sym.pipPosition,
            "lot_size_raw": sym.lotSize,
            "contract_size_units_per_lot": str(lot),
            "min_volume_raw": sym.minVolume,
            "step_volume_raw": sym.stepVolume,
            "max_volume_raw": sym.maxVolume,
            "min_lots": str(Decimal(sym.minVolume) / 100 / lot),
            "step_lots": str(Decimal(sym.stepVolume) / 100 / lot),
            "max_lots": str(Decimal(sym.maxVolume) / 100 / lot),
            "commission_raw": sym.commission,
            "commission_type": pb.model.ProtoOACommissionType.Name(sym.commissionType),
            "precise_trading_commission_rate": sym.preciseTradingCommissionRate,
            "precise_min_commission": sym.preciseMinCommission,
            "min_commission_type": pb.model.ProtoOAMinCommissionType.Name(sym.minCommissionType)
            if sym.HasField("minCommissionType")
            else None,
            "min_commission_asset": sym.minCommissionAsset,
            "sl_distance": sym.slDistance,
            "tp_distance": sym.tpDistance,
            "distance_set_in": pb.model.ProtoOASymbolDistanceType.Name(sym.distanceSetIn)
            if sym.HasField("distanceSetIn")
            else None,
            "trading_mode": pb.model.ProtoOATradingMode.Name(sym.tradingMode),
            "schedule_time_zone": sym.scheduleTimeZone,
            "schedule": [(i.startSecond, i.endSecond) for i in sym.schedule],
            "leverage_id": sym.leverageId if sym.HasField("leverageId") else None,
            "swap_long": sym.swapLong,
            "swap_short": sym.swapShort,
            "swap_calc": pb.model.ProtoOASwapCalculationType.Name(sym.swapCalculationType)
            if sym.HasField("swapCalculationType")
            else None,
            "holidays": len(sym.holiday),
        }
        self.results["symbol_spec"] = spec
        log.info("symbol spec: %s", json.dumps(spec, indent=1))

        if sym.HasField("leverageId"):
            res, _ = await c.request(
                M.ProtoOAGetDynamicLeverageByIDReq(
                    ctidTraderAccountId=self.account_id, leverageId=sym.leverageId
                )
            )
            tiers = [
                {
                    "volume_raw": t.volume,
                    "notional_usd_upto": str(Decimal(t.volume) / 100),
                    "leverage_raw": t.leverage,
                }
                for t in res.leverage.tiers
            ]
            self.results["dynamic_leverage"] = {"raw": to_dict(res.leverage), "tiers": tiers}
            log.info("dynamic leverage: %s", tiers)

        res, ms = await c.request(
            M.ProtoOAExpectedMarginReq(
                ctidTraderAccountId=self.account_id,
                symbolId=sid,
                volume=[sym.minVolume, sym.minVolume * 10, sym.minVolume * 100],
            )
        )
        emd = res.moneyDigits
        self.results["expected_margin"] = {
            "rtt_ms": ms,
            "money_digits": emd,
            "rows": [
                {
                    "volume_raw": m.volume,
                    "buy": str(Decimal(m.buyMargin).scaleb(-emd)),
                    "sell": str(Decimal(m.sellMargin).scaleb(-emd)),
                }
                for m in res.margin
            ],
        }
        log.info("expected margin: %s", self.results["expected_margin"])

        res, _ = await c.request(M.ProtoOAReconcileReq(ctidTraderAccountId=self.account_id))
        self.results["reconcile"] = {
            "positions": [to_dict(p) for p in res.position],
            "orders": [to_dict(o) for o in res.order],
        }
        log.info("reconcile: %d positions, %d orders", len(res.position), len(res.order))
        try:
            res, _ = await c.request(
                M.ProtoOAGetPositionUnrealizedPnLReq(ctidTraderAccountId=self.account_id)
            )
            self.results["unrealized_pnl"] = to_dict(res)
        except OpenApiError as e:
            self.results["unrealized_pnl_error"] = str(e)

        # Scope probe: amend SL/TP on a position id that cannot exist. A trade-scope token
        # answers POSITION_NOT_FOUND; a view-only token should be refused. Harmless either way.
        try:
            await c.request(
                M.ProtoOAAmendPositionSLTPReq(
                    ctidTraderAccountId=self.account_id, positionId=1, stopLoss=1.0
                )
            )
            self.results["scope_probe"] = "accepted?!"
        except OpenApiError as e:
            self.results["scope_probe"] = str(e)
        except TimeoutError:
            self.results["scope_probe"] = "timeout (no response)"
        log.info("scope probe: %s", self.results["scope_probe"])

    # ------------------------------------------------------------------------ rtt
    async def rtt(self, n: int, *, no_auth: bool = False) -> None:
        """ProtoOAVersionReq RTT. It is answered before application auth, so ``no_auth``
        measures the network path even while the application is not active."""
        if no_auth:
            if self.client is None:
                self.client = OpenApiClient(self.creds.host, self.creds.port)
                self.results["tls_connect_ms"] = await self.client.connect()
            c = self.client
        else:
            c = await self.open()
        samples: list[float] = []
        reconnects = 0
        while len(samples) < n:
            try:
                _, ms = await c.request(M.ProtoOAVersionReq())
            except ConnectionError:
                if not no_auth:
                    raise
                # Observed: the server drops connections that are not app-authorised ~30 s
                # after connect. Reconnect and keep sampling.
                reconnects += 1
                await c.close()
                c = self.client = OpenApiClient(self.creds.host, self.creds.port)
                await c.connect()
                continue
            samples.append(ms)
            await asyncio.sleep(0.025)  # stays far below 50 req/s
        self.results["version_req_reconnects"] = reconnects
        self.results["version_req_rtt_ms"] = summarize(samples)
        log.info("Open API RTT: %s", self.results["version_req_rtt_ms"])

    # ------------------------------------------------------------------------ spots
    async def spots(self, seconds: float, sink: list[dict[str, Any]] | None = None) -> None:
        c = await self.open()
        sid = await self.ensure_symbol()
        ticks: list[dict[str, Any]] = [] if sink is None else sink
        state = {"bid": None, "ask": None}

        def on(msg: Any, t: int) -> None:
            if isinstance(msg, M.ProtoOASpotEvent) and msg.symbolId == sid:
                if msg.HasField("bid"):
                    state["bid"] = msg.bid
                if msg.HasField("ask"):
                    state["ask"] = msg.ask
                ticks.append(
                    {
                        "recv_ts_ns": time.time_ns(),
                        "recv_mono_ns": t,
                        "server_ts_ms": msg.timestamp if msg.HasField("timestamp") else None,
                        "has_bid": msg.HasField("bid"),
                        "has_ask": msg.HasField("ask"),
                        "bid": str(Decimal(state["bid"]) / PRICE_SCALE) if state["bid"] else None,
                        "ask": str(Decimal(state["ask"]) / PRICE_SCALE) if state["ask"] else None,
                    }
                )

        c.listeners.append(on)
        await c.request(
            M.ProtoOASubscribeSpotsReq(ctidTraderAccountId=self.account_id, symbolId=[sid])
        )
        await asyncio.sleep(seconds)
        with contextlib.suppress(OpenApiError, TimeoutError):
            await c.request(
                M.ProtoOAUnsubscribeSpotsReq(ctidTraderAccountId=self.account_id, symbolId=[sid])
            )
        c.listeners.remove(on)
        if sink is None:
            self.results["spots"] = tick_stats(ticks, seconds)
            save_json(f"openapi_ticks_{int(time.time())}.json", ticks)
            log.info("spots: %s", self.results["spots"])

    # ------------------------------------------------------------------------ history
    async def history(self) -> None:
        c = await self.open()
        sid = await self.ensure_symbol()
        now = datetime.now(UTC)
        out: dict[str, Any] = {}
        hist_calls = 0

        async def hist(req: Any) -> Any:
            nonlocal hist_calls
            hist_calls += 1
            await asyncio.sleep(0.25)  # <= 4 req/s, under the 5 req/s historical limit
            res, _ = await c.request(req, timeout_s=30)
            return res

        # Ticks: probe a 1-hour window at increasing ages.
        probes = {}
        for label, age in [
            ("1d", timedelta(days=1)),
            ("7d", timedelta(days=7)),
            ("30d", timedelta(days=30)),
            ("90d", timedelta(days=90)),
            ("180d", timedelta(days=180)),
            ("365d", timedelta(days=365)),
            ("730d", timedelta(days=730)),
            ("1825d", timedelta(days=1825)),
        ]:
            # Probe a weekday 13:00-14:00 UTC window near that age.
            day = (now - age).replace(hour=13, minute=0, second=0, microsecond=0)
            while day.weekday() >= 5:
                day -= timedelta(days=1)
            frm, to = (
                int(day.timestamp() * 1000),
                int((day + timedelta(hours=1)).timestamp() * 1000),
            )
            try:
                res = await hist(
                    M.ProtoOAGetTickDataReq(
                        ctidTraderAccountId=self.account_id,
                        symbolId=sid,
                        type=pb.model.ProtoOAQuoteType.Value("BID"),
                        fromTimestamp=frm,
                        toTimestamp=to,
                    )
                )
                probes[label] = {
                    "window_start": day.isoformat(),
                    "n_ticks": len(res.tickData),
                    "has_more": res.hasMore,
                }
            except OpenApiError as e:
                probes[label] = {"error": str(e)}
            log.info("tick probe %s: %s", label, probes[label])
        out["tick_probes_1h_bid"] = probes

        # M1 trendbars: walk back in 1-week windows until empty (cap ~10y).
        earliest = None
        bars_total = 0
        to = now
        for _ in range(520):
            frm = to - timedelta(days=7)
            res = await hist(
                M.ProtoOAGetTrendbarsReq(
                    ctidTraderAccountId=self.account_id,
                    symbolId=sid,
                    period=pb.model.ProtoOATrendbarPeriod.Value("M1"),
                    fromTimestamp=int(frm.timestamp() * 1000),
                    toTimestamp=int(to.timestamp() * 1000),
                )
            )
            if not res.trendbar:
                # weekends/holidays never span a full week; an empty week means no more data
                break
            bars_total += len(res.trendbar)
            first = min(b.utcTimestampInMinutes for b in res.trendbar)
            earliest = datetime.fromtimestamp(first * 60, UTC)
            to = frm
            if bars_total and len(res.trendbar) and _ % 26 == 0:
                log.info("M1 history back to %s (%d bars so far)", earliest, bars_total)
        out["m1_earliest"] = earliest.isoformat() if earliest else None
        out["m1_bars_counted"] = bars_total
        # D1 for the long view
        res = await hist(
            M.ProtoOAGetTrendbarsReq(
                ctidTraderAccountId=self.account_id,
                symbolId=sid,
                period=pb.model.ProtoOATrendbarPeriod.Value("D1"),
                fromTimestamp=int((now - timedelta(days=365 * 30)).timestamp() * 1000),
                toTimestamp=int(now.timestamp() * 1000),
            )
        )
        if res.trendbar:
            out["d1_earliest"] = datetime.fromtimestamp(
                min(b.utcTimestampInMinutes for b in res.trendbar) * 60, UTC
            ).isoformat()
            out["d1_count"] = len(res.trendbar)
            out["trendbar_sample"] = to_dict(res.trendbar[-1])
        out["historical_requests"] = hist_calls
        self.results["history"] = out
        log.info("history: %s", out)

    # ------------------------------------------------------------------------ compare
    async def compare(self, seconds: float) -> None:
        """Run Open API spots and FIX QUOTE spots concurrently and match identical quotes."""
        from spike_fix import FixSession, get, parse_spot, resolve_symbol, subscribe_spot

        from engine.auth.credentials import load_fix_credentials

        fix_creds = load_fix_credentials(load_env())
        trade = FixSession(fix_creds.trade)
        quote = FixSession(fix_creds.quote)
        await trade.connect()
        await trade.logon()
        fix_sid, _ = await resolve_symbol(trade, self.symbol)
        await quote.connect()
        await quote.logon()
        fix_ticks: list[dict[str, Any]] = []

        def on_fix(r: Any) -> None:
            if get(r.msg, 35) == "W":
                bid, ask = parse_spot(r.msg)
                fix_ticks.append({"recv_mono_ns": r.recv_mono_ns, "bid": str(bid), "ask": str(ask)})

        quote.listeners.append(on_fix)
        oa_ticks: list[dict[str, Any]] = []
        await self.open()
        await self.ensure_symbol()
        await subscribe_spot(quote, fix_sid)
        drain = asyncio.create_task(_drain_forever(quote))
        await self.spots(seconds, sink=oa_ticks)
        drain.cancel()
        await quote.logout()
        await trade.logout()
        self.results["compare"] = compare_streams(oa_ticks, fix_ticks, seconds)
        save_json(f"compare_ticks_{int(time.time())}.json", {"openapi": oa_ticks, "fix": fix_ticks})
        log.info("compare: %s", json.dumps(self.results["compare"], indent=1))


async def _drain_forever(session: Any) -> None:
    while True:
        await asyncio.sleep(0.5)
        session.drain_inbox()


def tick_stats(ticks: list[dict[str, Any]], seconds: float) -> dict[str, Any]:
    out: dict[str, Any] = {"n_events": len(ticks), "seconds": seconds}
    if len(ticks) < 2:
        return out
    gaps = [(b["recv_mono_ns"] - a["recv_mono_ns"]) / 1e6 for a, b in itertools.pairwise(ticks)]
    out["events_per_s"] = len(ticks) / seconds
    out["inter_arrival_ms"] = summarize(gaps)
    out["partial_events"] = sum(1 for t in ticks if not (t["has_bid"] and t["has_ask"]))
    owl = [(t["recv_ts_ns"] / 1e6 - t["server_ts_ms"]) for t in ticks if t.get("server_ts_ms")]
    if owl:
        out["server_ts_to_recv_ms"] = summarize(owl)
    spreads = [Decimal(t["ask"]) - Decimal(t["bid"]) for t in ticks if t["bid"] and t["ask"]]
    if spreads:
        s = sorted(spreads)
        out["spread"] = {"min": str(s[0]), "median": str(s[len(s) // 2]), "max": str(s[-1])}
    return out


def compare_streams(
    oa: list[dict[str, Any]], fx: list[dict[str, Any]], seconds: float
) -> dict[str, Any]:
    """For each distinct (bid, ask) seen on both feeds, compare first-arrival times."""

    def first_seen(ticks: list[dict[str, Any]]) -> dict[tuple[str, str], int]:
        seen: dict[tuple[str, str], int] = {}
        for t in ticks:
            if t["bid"] and t["ask"]:
                key = (str(Decimal(t["bid"]).normalize()), str(Decimal(t["ask"]).normalize()))
                seen.setdefault(key, t["recv_mono_ns"])
        return seen

    a, b = first_seen(oa), first_seen(fx)
    common = set(a) & set(b)
    deltas = [(a[k] - b[k]) / 1e6 for k in common]  # >0: FIX arrived first
    out: dict[str, Any] = {
        "seconds": seconds,
        "openapi_events": len(oa),
        "fix_msgs": len(fx),
        "openapi_distinct_quotes": len(a),
        "fix_distinct_quotes": len(b),
        "common_quotes": len(common),
    }
    if deltas:
        out["openapi_minus_fix_ms"] = summarize(deltas)
        out["fix_first_share"] = sum(1 for d in deltas if d > 0) / len(deltas)
    return out


async def amain(args: argparse.Namespace) -> int:
    env = load_env()
    require_demo_env(env)  # CTRADER_ENV must be 'demo'
    try:
        creds = load_openapi_credentials(env)
    except CredentialError as e:
        if CTRADER_ACCOUNT_ID not in str(e):
            raise
        log.warning("%s; discovering the demo account from the access token instead", e)
        env = {k: v for k, v in env.items() if k != CTRADER_ACCOUNT_ID}
        creds = load_openapi_credentials(env)
    if not creds.is_demo:
        raise SystemExit("refusing: not the demo Open API endpoint")
    spike = Spike(creds, args.symbol)
    rc = 0
    try:
        steps = ["info", "rtt", "spots", "history"] if args.cmd == "all" else [args.cmd]
        for step in steps:
            log.info("===== step %s =====", step)
            if step == "info":
                await spike.info()
            elif step == "rtt":
                await spike.rtt(args.samples, no_auth=args.no_auth)
            elif step == "spots":
                await spike.spots(args.seconds)
            elif step == "history":
                await spike.history()
            elif step == "compare":
                await spike.compare(args.seconds)
    except Exception as e:
        log.exception("spike failed: %r", e)
        rc = 1
    finally:
        save_json(f"openapi_results_{args.cmd}_{int(time.time())}.json", spike.results)
        if spike.client is not None:
            await spike.client.close()
    return rc


def main() -> None:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("cmd", choices=["info", "rtt", "spots", "history", "compare", "all"])
    ap.add_argument("--symbol", default="XAUUSD")
    ap.add_argument("--samples", type=int, default=250)
    ap.add_argument("--seconds", type=float, default=120)
    ap.add_argument("--no-auth", action="store_true", help="rtt without application auth")
    args = ap.parse_args()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s.%(msecs)03d %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )
    sys.exit(asyncio.run(amain(args)))


if __name__ == "__main__":
    main()
