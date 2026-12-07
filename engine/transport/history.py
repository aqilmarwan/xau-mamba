"""Historical ticks and trendbars over the Open API (5 req/s historical limit applies; the
client's limiter enforces it).

Wire facts (docs; the delta sign convention is UNVERIFIED on demo, so it is inferred and
validated, never assumed):
- ``ProtoOAGetTickDataRes.tickData`` is newest-first. The first entry holds the absolute
  timestamp (ms) and price (1e-5); each later entry holds the difference to the previous
  one. Bid and ask come from separate requests (``type`` BID / ASK). ``hasMore`` pages.
- ``ProtoOATrendbar``: absolute ``low`` (1e-5) plus unsigned ``deltaOpen/High/Close``;
  ``utcTimestampInMinutes`` is the open time; ``volume`` is the tick count. Trendbars are
  **bid** bars with no spread information, unlike live bars (mid + spread). Prefer
  rebuilding bars from downloaded ticks with ``engine.market_data.bars.BarBuilder``.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from decimal import Decimal
from typing import Final

from google.protobuf.message import Message

from engine.contracts import Bar, Tick
from engine.transport.convert import MS_NS, price_from_points
from engine.transport.proto import OpenApiMessages_pb2 as oa
from engine.transport.proto import OpenApiModelMessages_pb2 as model

log = logging.getLogger(__name__)

Requester = Callable[[Message], Awaitable[Message]]

PERIOD_TF: Final = {
    model.M1: "1m",
    model.M2: "2m",
    model.M3: "3m",
    model.M4: "4m",
    model.M5: "5m",
    model.M10: "10m",
    model.M15: "15m",
    model.M30: "30m",
    model.H1: "1h",
    model.H4: "4h",
    model.H12: "12h",
    model.D1: "24h",
}
TF_PERIOD: Final = {tf: p for p, tf in PERIOD_TF.items()}
_DAY_MS: Final = 86_400_000
_WINDOW_MS: Final = {
    "1m": 7 * _DAY_MS,
    "2m": 14 * _DAY_MS,
    "3m": 21 * _DAY_MS,
    "4m": 28 * _DAY_MS,
    "5m": 35 * _DAY_MS,
}
_MAX_PAGES: Final = 100_000


class HistoryDecodeError(ValueError):
    """Tick data that cannot be decoded consistently (would corrupt research data)."""


def infer_delta_sign(data: Sequence[model.ProtoOATickData]) -> int | None:
    """+1 if deltas mean "current - previous", -1 if "previous - current" (newest-first data,
    so true time deltas are <= 0). None if every time delta is zero (undecidable)."""
    deltas = [int(d.timestamp) for d in data[1:]]
    pos, neg = any(x > 0 for x in deltas), any(x < 0 for x in deltas)
    if pos and neg:
        raise HistoryDecodeError("tick timestamp deltas have mixed signs")
    if pos:
        return -1
    if neg:
        return 1
    return None


def decode_tick_data(
    data: Sequence[model.ProtoOATickData], from_ms: int, to_ms: int, sign: int | None = None
) -> tuple[list[tuple[int, int]], int | None]:
    """Delta-decode one page into ``(ts_ms, price_points)`` oldest first, plus the sign
    convention used. The convention comes from the time deltas, else from ``sign`` (learned on
    an earlier page); if neither decides it and prices move, it raises rather than guess.
    The result must lie inside the requested window with positive prices."""
    if not data:
        return [], sign
    inferred = infer_delta_sign(data)
    if inferred is not None and sign is not None and inferred != sign:
        raise HistoryDecodeError("tick delta sign convention changed between pages")
    used = inferred if inferred is not None else sign
    if used is None:
        if any(int(d.tick) for d in data[1:]):
            raise HistoryDecodeError("cannot infer the tick delta sign from this page")
        used_mult = 1
    else:
        used_mult = used
    ts, px = int(data[0].timestamp), int(data[0].tick)
    out = [(ts, px)]
    for d in data[1:]:
        ts += used_mult * int(d.timestamp)
        px += used_mult * int(d.tick)
        out.append((ts, px))
    out.reverse()
    if out[0][0] < from_ms or out[-1][0] > to_ms:
        raise HistoryDecodeError("decoded ticks fall outside the requested window")
    if any(p <= 0 for _, p in out):
        raise HistoryDecodeError("decoded a non-positive tick price")
    return out, used


def merge_bid_ask(
    bids: Sequence[tuple[int, int]], asks: Sequence[tuple[int, int]], digits: int
) -> list[Tick]:
    """Combine the two sides into ``Tick``s (forward-filled; same-ms updates are combined).
    ``recv_ts_ns`` = ``ts_ns`` for historical data (there is no receive time)."""
    events = sorted([(t, 0, p) for t, p in bids] + [(t, 1, p) for t, p in asks])
    out: list[Tick] = []
    bid = ask = None
    i = 0
    while i < len(events):
        t = events[i][0]
        while i < len(events) and events[i][0] == t:
            _, side, p = events[i]
            if side == 0:
                bid = p
            else:
                ask = p
            i += 1
        if bid is not None and ask is not None and ask >= bid:
            ns = t * MS_NS
            out.append(
                Tick(
                    ts_ns=ns,
                    recv_ts_ns=ns,
                    bid=price_from_points(bid, digits),
                    ask=price_from_points(ask, digits),
                )
            )
    return out


def trendbar_to_bar(tb: model.ProtoOATrendbar, tf: str, digits: int) -> Bar:
    low = int(tb.low)

    def px(delta: int) -> Decimal:
        return price_from_points(low + delta, digits)

    return Bar(
        tf=tf,
        open_ts_ns=int(tb.utcTimestampInMinutes) * 60 * 1_000_000_000,
        o=px(int(tb.deltaOpen)),
        h=px(int(tb.deltaHigh)),
        l=px(0),
        c=px(int(tb.deltaClose)),
        n_ticks=int(tb.volume),
        spread_avg=Decimal(0),  # unknown: trendbars carry bid prices only
        closed=True,
    )


class HistoryDownloader:
    def __init__(self, request: Requester, account_id: int, symbol_id: int, digits: int) -> None:
        self._request = request
        self._account = account_id
        self._symbol = symbol_id
        self._digits = digits
        self.requests = 0
        self.delta_sign: int | None = None  # learned from data, kept across pages

    async def _side(
        self, quote_type: model.ProtoOAQuoteType, from_ms: int, to_ms: int
    ) -> list[tuple[int, int]]:
        collected: list[tuple[int, int]] = []
        upper = to_ms
        boundary_seen: Counter[tuple[int, int]] = Counter()
        for _ in range(_MAX_PAGES):
            res = await self._request(
                oa.ProtoOAGetTickDataReq(
                    ctidTraderAccountId=self._account,
                    symbolId=self._symbol,
                    type=quote_type,
                    fromTimestamp=from_ms,
                    toTimestamp=upper,
                )
            )
            self.requests += 1
            assert isinstance(res, oa.ProtoOAGetTickDataRes)
            page, self.delta_sign = decode_tick_data(res.tickData, from_ms, upper, self.delta_sign)
            if not page:
                break
            # The next page is requested up to (and including) the oldest ms we hold, so
            # skip as many entries at that ms as we already have.
            skip = Counter(boundary_seen)
            fresh = []
            for item in page:
                if skip[item] > 0:
                    skip[item] -= 1
                    continue
                fresh.append(item)
            oldest = page[0][0]
            collected = fresh + collected
            if not res.hasMore:
                break
            if fresh:
                boundary_seen = Counter(x for x in collected if x[0] == oldest)
                upper = oldest
            else:
                # A whole page inside one millisecond that we already hold: ms resolution
                # cannot page further, so step past it and say so (never loop forever).
                log.warning(
                    "tick page saturated at ms %d (more ticks than one page); "
                    "some ticks at that ms may be missing",
                    oldest,
                )
                boundary_seen = Counter()
                upper = oldest - 1
            if upper < from_ms:
                break
        else:
            log.error("tick download hit the page cap; data truncated")
        return collected

    async def ticks(self, start_ns: int, end_ns: int) -> list[Tick]:
        """All ticks with ``start_ns <= ts <= end_ns`` (ms resolution)."""
        from_ms, to_ms = start_ns // MS_NS, end_ns // MS_NS
        bids = await self._side(model.BID, from_ms, to_ms)
        asks = await self._side(model.ASK, from_ms, to_ms)
        return merge_bid_ask(bids, asks, self._digits)

    async def trendbars(self, tf: str, start_ns: int, end_ns: int) -> list[Bar]:
        period = TF_PERIOD.get(tf)
        if period is None:
            raise ValueError(f"no Open API trendbar period for {tf!r}")
        window = _WINDOW_MS.get(tf, 365 * _DAY_MS)
        from_ms, to_ms = start_ns // MS_NS, end_ns // MS_NS
        bars: dict[int, Bar] = {}
        lo = from_ms
        while lo <= to_ms:
            hi = min(to_ms, lo + window)
            upper = hi
            for _ in range(_MAX_PAGES):
                res = await self._request(
                    oa.ProtoOAGetTrendbarsReq(
                        ctidTraderAccountId=self._account,
                        symbolId=self._symbol,
                        period=period,
                        fromTimestamp=lo,
                        toTimestamp=upper,
                    )
                )
                self.requests += 1
                assert isinstance(res, oa.ProtoOAGetTrendbarsRes)
                page = [trendbar_to_bar(tb, tf, self._digits) for tb in res.trendbar]
                for b in page:
                    bars[b.open_ts_ns] = b
                if not res.hasMore or not page:
                    break
                oldest_ms = min(b.open_ts_ns for b in page) // MS_NS
                if oldest_ms - 1 < lo:
                    break
                upper = oldest_ms - 1
            lo = hi + 1
        return [bars[k] for k in sorted(bars) if start_ns <= k <= end_ns]
