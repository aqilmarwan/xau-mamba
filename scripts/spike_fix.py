"""Phase 0 FIX spike (T0.1c) against the cTrader FIX 4.4 DEMO server.

Reference code for the T1.1 FIX session layer: asyncio + ssl + simplefix, no threads.

What it does (each step is a sub-command; ``all`` runs the safe ones in order):

  rtt       Logon TRADE, measure TestRequest -> Heartbeat round trip (N samples).
  quote     Logon QUOTE, resolve the XAUUSD FIX symbol id (SecurityList on TRADE),
            subscribe to spot market data, record tick rate and inter-arrival stats.
  sltp-a    Place a 0.01-lot LIMIT far from market WITH cTrader SL/TP tags (1000-1003)
            to see whether NewOrderSingle accepts attached SL/TP; then cancel it.
  status    RequestForPositions + OrderMassStatusRequest: confirm nothing is left open.

Scope per ADR-009 (orders execute over the Open API; FIX is not used for orders): no step
opens a position. The former ``sltp-b`` (deliberately unprotected position) and ``ack``
(limit orders without SL/TP) steps are removed.

SAFETY
  * Refuses to run unless CTRADER_ENV=demo (require_demo_env).
  * Refuses to run unless the FIX host/SenderCompID are demo (engine.auth.credentials).
  * Volume is fixed at the minimum lot; the qty in FIX units is derived from the
    symbol's lot size, and must be confirmed with --qty-units (see findings).
  * The password tag (554) is redacted in every log line.

Run: uv run python scripts/spike_fix.py rtt|quote|sltp-a|status|all
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import itertools
import json
import logging
import signal
import ssl
import statistics
import sys
import time
import uuid
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import simplefix

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from engine.auth.credentials import (  # noqa: E402
    FixCredentials,
    FixSessionCredentials,
    load_env,
    load_fix_credentials,
    require_demo_env,
)

log = logging.getLogger("spike_fix")

SOH = b"\x01"
REDACT_TAGS = {554}  # Password
OUT_DIR = ROOT / "data" / "spike"

# --- tag numbers (FIX 4.4 + cTrader custom) -------------------------------------------------
T_BEGIN, T_MSGTYPE, T_SEQ, T_SENDER, T_TARGET = 8, 35, 34, 49, 56
T_SENDER_SUB, T_TARGET_SUB, T_SENDING_TIME = 50, 57, 52
T_TESTREQID, T_TEXT = 112, 58
T_CLORDID, T_ORIGCLORDID, T_ORDERID, T_EXECID = 11, 41, 37, 17
T_SYMBOL, T_SIDE, T_TRANSACT, T_QTY, T_ORDTYPE, T_PRICE, T_STOPPX = 55, 54, 60, 38, 40, 44, 99
T_EXECTYPE, T_ORDSTATUS, T_AVGPX, T_CUMQTY, T_LEAVES, T_LASTQTY = 150, 39, 6, 14, 151, 32
T_POSID, T_DESIGNATION = 721, 494
T_ABS_TP, T_REL_TP, T_ABS_SL, T_REL_SL = 1000, 1001, 1002, 1003
T_MDREQID, T_NOMDENTRIES, T_MDENTRYTYPE, T_MDENTRYPX = 262, 268, 269, 270


def utc_ts() -> str:
    return datetime.now(UTC).strftime("%Y%m%d-%H:%M:%S.%f")[:-3]


def now_ns() -> int:
    return time.time_ns()


def mono_ns() -> int:
    return time.perf_counter_ns()


def fmt_msg(msg: simplefix.FixMessage) -> str:
    """Render a message as tag=value|..., redacting secrets."""
    parts = []
    for tag_b, val_b in msg.pairs:
        tag = int(tag_b)
        val = "***" if tag in REDACT_TAGS else val_b.decode(errors="replace")
        parts.append(f"{tag}={val}")
    return "|".join(parts)


def get(msg: simplefix.FixMessage, tag: int, nth: int = 1) -> str | None:
    v = msg.get(tag, nth)
    return None if v is None else v.decode()


def all_values(msg: simplefix.FixMessage, tag: int) -> list[str]:
    out: list[str] = []
    for n in itertools.count(1):
        v = msg.get(tag, n)
        if v is None:
            return out
        out.append(v.decode())


def pct(samples: list[float], p: float) -> float:
    s = sorted(samples)
    k = max(0, min(len(s) - 1, round(p / 100 * (len(s) - 1))))
    return s[k]


def summarize(samples: list[float]) -> dict[str, float]:
    return {
        "n": len(samples),
        "min": min(samples),
        "p50": pct(samples, 50),
        "p95": pct(samples, 95),
        "p99": pct(samples, 99),
        "max": max(samples),
        "mean": statistics.fmean(samples),
    }


@dataclass
class Received:
    msg: simplefix.FixMessage
    recv_mono_ns: int
    recv_ts_ns: int


@dataclass
class FixSession:
    """Minimal asyncio FIX initiator. T1.1 hardens this (persisted seqnums, resend, backoff)."""

    creds: FixSessionCredentials
    heartbeat_s: int = 30
    out_seq: int = 1
    in_seq_expected: int = 1
    reader: asyncio.StreamReader | None = None
    writer: asyncio.StreamWriter | None = None
    inbox: asyncio.Queue[Received] = field(default_factory=asyncio.Queue)
    stash: deque[Received] = field(default_factory=lambda: deque(maxlen=1000))
    listeners: list[Callable[[Received], None]] = field(default_factory=list)
    transcript: list[dict[str, Any]] = field(default_factory=list)
    _reader_task: asyncio.Task[None] | None = None
    _hb_task: asyncio.Task[None] | None = None
    _last_sent_mono: float = 0.0
    _test_req_ids: itertools.count[int] = field(default_factory=lambda: itertools.count(1))
    logged_on: bool = False

    @property
    def name(self) -> str:
        return self.creds.target_sub_id

    async def connect(self) -> float:
        ctx = ssl.create_default_context()
        t0 = mono_ns()
        self.reader, self.writer = await asyncio.wait_for(
            asyncio.open_connection(
                self.creds.host, self.creds.port, ssl=ctx, server_hostname=self.creds.host
            ),
            timeout=15,
        )
        connect_ms = (mono_ns() - t0) / 1e6
        sock = self.writer.get_extra_info("socket")
        if sock is not None:
            import socket

            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        log.info("[%s] TLS connected in %.1f ms", self.name, connect_ms)
        self._reader_task = asyncio.create_task(self._read_loop(), name=f"fix-read-{self.name}")
        return connect_ms

    def _new(self, msg_type: str) -> simplefix.FixMessage:
        m = simplefix.FixMessage()
        m.append_pair(T_BEGIN, "FIX.4.4", header=True)
        m.append_pair(T_MSGTYPE, msg_type, header=True)
        m.append_pair(T_SENDER, self.creds.sender_comp_id, header=True)
        m.append_pair(T_TARGET, self.creds.target_comp_id, header=True)
        m.append_pair(T_TARGET_SUB, self.creds.target_sub_id, header=True)
        m.append_pair(T_SENDER_SUB, self.creds.sender_sub_id, header=True)
        m.append_pair(T_SEQ, self.out_seq, header=True)
        m.append_pair(T_SENDING_TIME, utc_ts(), header=True)
        return m

    async def send(self, msg_type: str, body: Iterable[tuple[int, Any]]) -> tuple[int, int]:
        """Send a message; returns (seq, send_mono_ns)."""
        assert self.writer is not None
        m = self._new(msg_type)
        for tag, val in body:
            m.append_pair(tag, val)
        seq = self.out_seq
        self.out_seq += 1
        raw = m.encode()
        t = mono_ns()
        self.writer.write(raw)
        await self.writer.drain()
        self._last_sent_mono = time.monotonic()
        if msg_type not in {"0", "1"}:
            log.info("[%s] >>> %s", self.name, fmt_msg(m))
        self.transcript.append({"dir": "out", "ts_ns": now_ns(), "msg": fmt_msg(m)})
        return seq, t

    async def _read_loop(self) -> None:
        assert self.reader is not None
        parser = simplefix.FixParser()
        try:
            while True:
                chunk = await self.reader.read(65536)
                if not chunk:
                    log.warning("[%s] connection closed by server", self.name)
                    return
                recv_mono, recv_ts = mono_ns(), now_ns()
                parser.append_buffer(chunk)
                while (msg := parser.get_message()) is not None:
                    await self._on_message(Received(msg, recv_mono, recv_ts))
        except (ConnectionError, ssl.SSLError) as e:
            log.warning("[%s] read loop ended: %r", self.name, e)

    async def _on_message(self, r: Received) -> None:
        msg = r.msg
        mt = get(msg, T_MSGTYPE)
        seq = int(get(msg, T_SEQ) or 0)
        if seq != self.in_seq_expected and mt != "4":
            log.warning("[%s] seq gap: expected %d got %d", self.name, self.in_seq_expected, seq)
        self.in_seq_expected = seq + 1
        if mt not in {"0", "W", "X"}:
            log.info("[%s] <<< %s", self.name, fmt_msg(msg))
        if mt != "W" and mt != "X":
            self.transcript.append({"dir": "in", "ts_ns": r.recv_ts_ns, "msg": fmt_msg(msg)})
        if mt == "1":  # TestRequest from server -> Heartbeat with the same TestReqID
            await self.send("0", [(T_TESTREQID, get(msg, T_TESTREQID))])
        for fn in self.listeners:
            fn(r)
        await self.inbox.put(r)

    async def wait_for(
        self, pred: Callable[[simplefix.FixMessage], bool], timeout_s: float = 10.0
    ) -> Received:
        """Wait for a message matching ``pred``. Unmatched application messages are kept
        (bounded stash) so replies that arrive out of order are not lost."""
        for i, r in enumerate(self.stash):
            if pred(r.msg):
                del self.stash[i]
                return r
        deadline = time.monotonic() + timeout_s
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("timed out waiting for FIX message")
            try:
                r = await asyncio.wait_for(self.inbox.get(), timeout=remaining)
            except TimeoutError:
                raise TimeoutError("timed out waiting for FIX message") from None
            if pred(r.msg):
                return r
            if get(r.msg, T_MSGTYPE) not in {"0", "W", "X"}:
                self.stash.append(r)

    def drain_inbox(self) -> None:
        while not self.inbox.empty():
            self.inbox.get_nowait()
        self.stash.clear()

    async def logon(self) -> float:
        _, t0 = await self.send(
            "A",
            [
                (98, 0),
                (108, self.heartbeat_s),
                (141, "Y"),
                (553, self.creds.username),
                (554, self.creds.password.get_secret_value()),
            ],
        )
        self.out_seq = 2  # ResetSeqNumFlag=Y: our logon is seq 1
        r = await self.wait_for(lambda m: get(m, T_MSGTYPE) in {"A", "5"}, timeout_s=15)
        if get(r.msg, T_MSGTYPE) == "5":
            raise RuntimeError(f"[{self.name}] logon refused: {get(r.msg, T_TEXT)}")
        self.logged_on = True
        ms = (r.recv_mono_ns - t0) / 1e6
        log.info("[%s] logged on in %.1f ms", self.name, ms)
        self._hb_task = asyncio.create_task(self._heartbeat_loop(), name=f"fix-hb-{self.name}")
        return ms

    async def _heartbeat_loop(self) -> None:
        while True:
            await asyncio.sleep(1)
            if time.monotonic() - self._last_sent_mono >= self.heartbeat_s * 0.8:
                await self.send("0", [])

    async def test_request(self, timeout_s: float = 5.0) -> float:
        req_id = f"T{next(self._test_req_ids)}"
        _, t0 = await self.send("1", [(T_TESTREQID, req_id)])
        r = await self.wait_for(
            lambda m: get(m, T_MSGTYPE) == "0" and get(m, T_TESTREQID) == req_id, timeout_s
        )
        return (r.recv_mono_ns - t0) / 1e6

    async def logout(self) -> None:
        if self.writer is None:
            return
        try:
            if self.logged_on:
                await self.send("5", [])
                with contextlib.suppress(TimeoutError):
                    await self.wait_for(lambda m: get(m, T_MSGTYPE) == "5", timeout_s=3)
        finally:
            for t in (self._hb_task, self._reader_task):
                if t is not None:
                    t.cancel()
            self.writer.close()
            with contextlib.suppress(Exception):
                await self.writer.wait_closed()
            self.logged_on = False


# --- helpers ---------------------------------------------------------------------------------


def is_exec_for(clordid: str) -> Callable[[simplefix.FixMessage], bool]:
    return lambda m: (
        get(m, T_MSGTYPE) in {"8", "j", "3", "9"}
        and (get(m, T_CLORDID) == clordid or get(m, 379) == clordid)
    )


def save_json(name: str, data: Any) -> Path:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    p = OUT_DIR / name
    p.write_text(json.dumps(data, indent=2, default=str))
    log.info("wrote %s", p.relative_to(ROOT))
    return p


async def resolve_symbol(trade: FixSession, name: str) -> tuple[int, int]:
    """SecurityListRequest (35=x) -> (fix_symbol_id, digits) for ``name``."""
    req = uuid.uuid4().hex[:12]
    await trade.send("x", [(320, req), (559, 0)])
    r = await trade.wait_for(
        lambda m: get(m, T_MSGTYPE) in {"y", "j"} and get(m, 320) in {req, None}, 15
    )
    if get(r.msg, T_MSGTYPE) != "y":
        raise RuntimeError(f"SecurityList rejected: {fmt_msg(r.msg)}")
    ids, names, digits = all_values(r.msg, 55), all_values(r.msg, 1007), all_values(r.msg, 1008)
    log.info("SecurityList: %d symbols", len(ids))
    for i, n in enumerate(names):
        if n.upper() == name.upper():
            return int(ids[i]), int(digits[i])
    raise RuntimeError(f"symbol {name} not in SecurityList")


async def subscribe_spot(quote: FixSession, symbol_id: int) -> str:
    req = f"MD{uuid.uuid4().hex[:10]}"
    await quote.send(
        "V",
        [
            (262, req),
            (263, 1),
            (264, 1),
            (265, 1),
            (146, 1),
            (55, symbol_id),
            (267, 2),
            (269, 0),
            (269, 1),
        ],
    )
    return req


def parse_spot(msg: simplefix.FixMessage) -> tuple[Decimal | None, Decimal | None]:
    """35=W spot snapshot: repeated (269 type, 270 px). Returns (bid, ask)."""
    types, pxs = all_values(msg, T_MDENTRYTYPE), all_values(msg, T_MDENTRYPX)
    bid = ask = None
    for t, p in zip(types, pxs, strict=False):
        if t == "0":
            bid = Decimal(p)
        elif t == "1":
            ask = Decimal(p)
    return bid, ask


@dataclass
class Spike:
    creds: FixCredentials
    symbol: str
    qty_units: str
    trade: FixSession | None = None
    quote: FixSession | None = None
    results: dict[str, Any] = field(default_factory=dict)
    created_clordids: list[str] = field(default_factory=list)  # entry/protective orders we made
    open_order_ids: dict[str, str] = field(default_factory=dict)  # clordid -> OrderID (pending)
    position_ids: set[str] = field(default_factory=set)
    symbol_id: int | None = None
    digits: int | None = None

    # ---------------------------------------------------------------- sessions
    async def open_trade(self) -> FixSession:
        if self.trade is None:
            self.trade = FixSession(self.creds.trade)
            self.results["trade_tls_connect_ms"] = await self.trade.connect()
            self.results["trade_logon_ms"] = await self.trade.logon()
        return self.trade

    async def open_quote(self) -> FixSession:
        if self.quote is None:
            self.quote = FixSession(self.creds.quote)
            self.results["quote_tls_connect_ms"] = await self.quote.connect()
            self.results["quote_logon_ms"] = await self.quote.logon()
        return self.quote

    async def ensure_symbol(self) -> int:
        if self.symbol_id is None:
            trade = await self.open_trade()
            self.symbol_id, self.digits = await resolve_symbol(trade, self.symbol)
            self.results["fix_symbol"] = {
                "name": self.symbol,
                "fix_symbol_id": self.symbol_id,
                "digits": self.digits,
            }
            log.info("FIX symbol %s -> id=%s digits=%s", self.symbol, self.symbol_id, self.digits)
        return self.symbol_id

    async def close(self) -> None:
        for s in (self.quote, self.trade):
            if s is not None:
                with contextlib.suppress(Exception):
                    await s.logout()
        transcripts = {
            n: s.transcript for n, s in (("TRADE", self.trade), ("QUOTE", self.quote)) if s
        }
        save_json(f"fix_transcript_{int(time.time())}.json", transcripts)

    # ---------------------------------------------------------------- rtt
    async def rtt(self, n: int) -> None:
        trade = await self.open_trade()
        samples = []
        for _ in range(n):
            samples.append(await trade.test_request())
            await asyncio.sleep(0.02)
        self.results["trade_testreq_rtt_ms"] = summarize(samples)
        log.info("TRADE TestRequest RTT: %s", self.results["trade_testreq_rtt_ms"])

    # ---------------------------------------------------------------- quote
    async def best_quote(self, timeout_s: float = 15) -> tuple[Decimal, Decimal]:
        quote = await self.open_quote()
        sym = await self.ensure_symbol()
        req = await subscribe_spot(quote, sym)
        r = await quote.wait_for(lambda m: get(m, T_MSGTYPE) in {"W", "Y"}, timeout_s)
        if get(r.msg, T_MSGTYPE) == "Y":
            raise RuntimeError(f"MD reject: {fmt_msg(r.msg)}")
        bid, ask = parse_spot(r.msg)
        await quote.send(
            "V",
            [
                (262, req),
                (263, 2),
                (264, 1),
                (265, 1),
                (146, 1),
                (55, sym),
                (267, 2),
                (269, 0),
                (269, 1),
            ],
        )
        await asyncio.sleep(0.2)
        quote.drain_inbox()
        if bid is None or ask is None:
            raise RuntimeError(f"incomplete spot snapshot: {fmt_msg(r.msg)}")
        return bid, ask

    async def quote_stream(self, seconds: float) -> None:
        quote = await self.open_quote()
        sym = await self.ensure_symbol()
        quote.drain_inbox()
        ticks: list[dict[str, Any]] = []
        sample: list[str] = []

        def on_msg(r: Received) -> None:
            mt = get(r.msg, T_MSGTYPE)
            if mt == "W":
                bid, ask = parse_spot(r.msg)
                ticks.append(
                    {
                        "recv_ts_ns": r.recv_ts_ns,
                        "sending_time": get(r.msg, T_SENDING_TIME),
                        "bid": str(bid) if bid is not None else None,
                        "ask": str(ask) if ask is not None else None,
                    }
                )
                if len(sample) < 5:
                    sample.append(fmt_msg(r.msg))
            elif mt in {"X", "Y"} and len(sample) < 10:
                sample.append(fmt_msg(r.msg))

        quote.listeners.append(on_msg)
        req = await subscribe_spot(quote, sym)
        t0 = time.monotonic()
        while time.monotonic() - t0 < seconds:
            await asyncio.sleep(1)
            quote.drain_inbox()
        await quote.send(
            "V",
            [
                (262, req),
                (263, 2),
                (264, 1),
                (265, 1),
                (146, 1),
                (55, sym),
                (267, 2),
                (269, 0),
                (269, 1),
            ],
        )
        quote.listeners.remove(on_msg)
        self.results["quote_stream"] = self._tick_stats(ticks, seconds)
        self.results["quote_sample_msgs"] = sample
        save_json(f"fix_ticks_{int(time.time())}.json", ticks)
        log.info("QUOTE stream: %s", self.results["quote_stream"])

    @staticmethod
    def _tick_stats(ticks: list[dict[str, Any]], seconds: float) -> dict[str, Any]:
        out: dict[str, Any] = {"n_msgs": len(ticks), "seconds": seconds}
        if len(ticks) < 2:
            return out
        gaps = [(b["recv_ts_ns"] - a["recv_ts_ns"]) / 1e6 for a, b in itertools.pairwise(ticks)]
        out["msgs_per_s"] = len(ticks) / seconds
        out["inter_arrival_ms"] = summarize(gaps)
        # Server SendingTime vs local receive: one-way latency + clock offset (NTP-dependent).
        owl = []
        for t in ticks:
            st = t["sending_time"]
            if st:
                dt = datetime.strptime(st, "%Y%m%d-%H:%M:%S.%f").replace(tzinfo=UTC)
                owl.append((t["recv_ts_ns"] - int(dt.timestamp() * 1e9)) / 1e6)
        if owl:
            out["sendingtime_to_recv_ms"] = summarize(owl)
        both = [t for t in ticks if t["bid"] and t["ask"]]
        if both:
            spreads = [Decimal(t["ask"]) - Decimal(t["bid"]) for t in both]
            out["spread"] = {
                "min": str(min(spreads)),
                "median": str(sorted(spreads)[len(spreads) // 2]),
                "max": str(max(spreads)),
            }
        return out

    # ---------------------------------------------------------------- orders
    def _q(self, px: Decimal) -> str:
        assert self.digits is not None
        return str(px.quantize(Decimal(1).scaleb(-self.digits)))

    async def _new_order(
        self, *, side: str, ord_type: str, extra: list[tuple[int, Any]], label: str
    ) -> tuple[str, int]:
        trade = await self.open_trade()
        sym = await self.ensure_symbol()
        clordid = uuid.uuid4().hex  # engine will use client_order_id (UUID) here
        self.created_clordids.append(clordid)
        body: list[tuple[int, Any]] = [
            (T_CLORDID, clordid),
            (T_SYMBOL, sym),
            (T_SIDE, side),
            (T_TRANSACT, utc_ts()),
            (T_QTY, self.qty_units),
            (T_ORDTYPE, ord_type),
            *extra,
            (T_DESIGNATION, label),
        ]
        _, t0 = await trade.send("D", body)
        return clordid, t0

    def _track(self, msg: simplefix.FixMessage) -> None:
        clordid, order_id = get(msg, T_CLORDID), get(msg, T_ORDERID)
        status, pos = get(msg, T_ORDSTATUS), get(msg, T_POSID)
        if clordid and order_id and status in {"0", "1"}:
            self.open_order_ids[clordid] = order_id
        elif clordid and status in {"2", "4", "8", "C"}:
            self.open_order_ids.pop(clordid, None)
        if pos and get(msg, T_EXECTYPE) == "F":
            self.position_ids.add(pos)

    async def _await_exec(
        self, clordid: str, t0: int, timeout_s: float = 10
    ) -> tuple[Received, float]:
        trade = await self.open_trade()
        r = await trade.wait_for(is_exec_for(clordid), timeout_s)
        self._track(r.msg)
        return r, (r.recv_mono_ns - t0) / 1e6

    async def cancel(self, clordid: str) -> dict[str, Any]:
        trade = await self.open_trade()
        cxl_id = uuid.uuid4().hex
        body: list[tuple[int, Any]] = [(T_ORIGCLORDID, clordid), (T_CLORDID, cxl_id)]
        if clordid in self.open_order_ids:
            body.append((T_ORDERID, self.open_order_ids[clordid]))
        _, t0 = await trade.send("F", body)
        r = await trade.wait_for(is_exec_for(cxl_id), 10)
        self._track(r.msg)
        if get(r.msg, T_ORDSTATUS) == "4":
            self.open_order_ids.pop(clordid, None)
        return {"cancel_ack_ms": (r.recv_mono_ns - t0) / 1e6, "reply": fmt_msg(r.msg)}

    async def order_status(self, clordid: str) -> str:
        trade = await self.open_trade()
        await trade.send("H", [(T_CLORDID, clordid)])
        r = await trade.wait_for(is_exec_for(clordid), 10)
        return fmt_msg(r.msg)

    async def sltp_a(self) -> None:
        """Non-filling LIMIT with cTrader SL/TP tags. Does NewOrderSingle accept them?"""
        bid, ask = await self.best_quote()
        log.info("quote bid=%s ask=%s", bid, ask)
        far = bid * Decimal("0.90")  # 10% below market: a BUY LIMIT here cannot fill
        variants: dict[str, list[tuple[int, Any]]] = {
            "absolute_sltp": [
                (T_PRICE, self._q(far)),
                (T_ABS_SL, self._q(far * Decimal("0.99"))),
                (T_ABS_TP, self._q(far * Decimal("1.01"))),
            ],
            "relative_sltp": [
                (T_PRICE, self._q(far)),
                (T_REL_SL, "1000"),  # docs: "distance in pips"; observe what the server does
                (T_REL_TP, "1000"),
            ],
        }
        out: dict[str, Any] = {"quote": {"bid": str(bid), "ask": str(ask)}}
        for name, extra in variants.items():
            clordid, t0 = await self._new_order(
                side="1", ord_type="2", extra=extra, label=f"spike-a-{name}"
            )
            entry: dict[str, Any] = {"clordid": clordid, "sent": [f"{t}={v}" for t, v in extra]}
            try:
                r, ms = await self._await_exec(clordid, t0)
                entry |= {"ack_ms": ms, "reply": fmt_msg(r.msg)}
                accepted = get(r.msg, T_MSGTYPE) == "8" and get(r.msg, T_ORDSTATUS) == "0"
                entry["accepted"] = accepted
                entry["sl_tp_echoed"] = {
                    str(t): get(r.msg, t) for t in (T_ABS_TP, T_REL_TP, T_ABS_SL, T_REL_SL)
                }
                if accepted:
                    entry["status"] = await self.order_status(clordid)
                    entry["cancel"] = await self.cancel(clordid)
            except TimeoutError:
                entry["timeout"] = True
            out[name] = entry
            log.info("sltp-a %s: %s", name, json.dumps(entry, indent=1, default=str))
        self.results["sltp_a"] = out

    async def positions(self, pos_id: str | None = None) -> list[str]:
        trade = await self.open_trade()
        req = uuid.uuid4().hex[:12]
        body: list[tuple[int, Any]] = [(710, req)]
        if pos_id:
            body.append((T_POSID, pos_id))
        await trade.send("AN", body)
        reports: list[str] = []
        while True:
            r = await trade.wait_for(
                lambda m: get(m, T_MSGTYPE) in {"AP", "j"} and get(m, 710) in {req, None}, 10
            )
            reports.append(fmt_msg(r.msg))
            total = int(get(r.msg, 727) or 0)
            if get(r.msg, T_MSGTYPE) == "j" or get(r.msg, 728) != "0" or len(reports) >= total:
                return reports

    async def mass_status(self) -> list[str]:
        trade = await self.open_trade()
        req = uuid.uuid4().hex[:12]
        await trade.send("AF", [(584, req), (585, 7)])
        out: list[str] = []
        while True:
            try:
                r = await trade.wait_for(
                    lambda m: get(m, T_MSGTYPE) in {"8", "j"} and get(m, 584) in {req, None}, 5
                )
            except TimeoutError:
                return out
            out.append(fmt_msg(r.msg))
            if get(r.msg, T_MSGTYPE) == "j" or len(out) >= int(get(r.msg, 911) or 1):
                return out

    async def status(self) -> dict[str, Any]:
        st = {"positions": await self.positions(), "orders": await self.mass_status()}
        self.results["final_status"] = st
        log.info("final status: %s", json.dumps(st, indent=1))
        return st

    async def cleanup(self) -> None:
        """Cancel every pending order we created and close every position we opened."""
        if self.trade is None or not self.trade.logged_on:
            return
        for clordid in list(self.open_order_ids):
            try:
                log.warning("cleanup: cancelling %s", clordid)
                await self.cancel(clordid)
            except Exception as e:
                log.error("cleanup cancel %s failed: %r", clordid, e)
        for pos_id in list(self.position_ids):
            reps = await self.positions(pos_id)
            still_open = any("|728=0|" in r for r in reps)
            if not still_open:
                self.position_ids.discard(pos_id)
                continue
            log.warning("cleanup: closing position %s at market", pos_id)
            cid, t0 = await self._new_order(
                side="2", ord_type="1", extra=[(T_POSID, pos_id)], label="spike-cleanup"
            )
            with contextlib.suppress(TimeoutError):
                while True:
                    r, _ = await self._await_exec(cid, t0)
                    if get(r.msg, T_ORDSTATUS) in {"2", "8", "4", "C"}:
                        break
            self.position_ids.discard(pos_id)


async def amain(args: argparse.Namespace) -> int:
    env = load_env()
    require_demo_env(env)  # CTRADER_ENV must be 'demo'
    creds = load_fix_credentials(env)  # raises LiveEnvironmentRefused unless demo
    if not creds.is_demo:
        raise SystemExit("refusing: not a demo FIX environment")
    spike = Spike(creds, symbol=args.symbol, qty_units=args.qty_units)
    loop = asyncio.get_running_loop()
    main_task = asyncio.current_task()
    assert main_task is not None
    loop.add_signal_handler(signal.SIGINT, main_task.cancel)
    rc = 0
    try:
        steps = ["rtt", "quote", "sltp-a", "status"] if args.cmd == "all" else [args.cmd]
        for step in steps:
            log.info("===== step %s =====", step)
            if step == "rtt":
                await spike.rtt(args.samples)
            elif step == "quote":
                await spike.quote_stream(args.seconds)
            elif step == "sltp-a":
                await spike.sltp_a()
            elif step == "status":
                await spike.status()
    except (Exception, asyncio.CancelledError) as e:
        log.exception("spike failed: %r", e)
        rc = 1
    finally:
        try:
            await asyncio.shield(spike.cleanup())
            if args.cmd != "status" and spike.trade is not None and spike.trade.logged_on:
                await spike.status()
        except Exception as e:
            log.critical("CLEANUP FAILED: %r - CHECK THE DEMO ACCOUNT MANUALLY", e)
            rc = 2
        save_json(f"fix_results_{args.cmd}_{int(time.time())}.json", spike.results)
        await spike.close()
    return rc


def main() -> None:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("cmd", choices=["rtt", "quote", "sltp-a", "status", "all"])
    ap.add_argument("--symbol", default="XAUUSD")
    ap.add_argument("--qty-units", default="1", help="FIX OrderQty for 0.01 lot (see findings)")
    ap.add_argument("--samples", type=int, default=250)
    ap.add_argument("--seconds", type=float, default=120)
    args = ap.parse_args()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s.%(msecs)03d %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )
    sys.exit(asyncio.run(amain(args)))


if __name__ == "__main__":
    main()
