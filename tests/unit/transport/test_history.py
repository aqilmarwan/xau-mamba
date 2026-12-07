from __future__ import annotations

import itertools
from collections.abc import Sequence
from decimal import Decimal

import pytest
from google.protobuf.message import Message

from engine.transport.history import (
    HistoryDecodeError,
    HistoryDownloader,
    decode_tick_data,
    merge_bid_ask,
    trendbar_to_bar,
)
from engine.transport.proto import OpenApiMessages_pb2 as oa
from engine.transport.proto import OpenApiModelMessages_pb2 as model


def encode(
    ticks_oldest_first: Sequence[tuple[int, int]], *, subtractive: bool
) -> list[model.ProtoOATickData]:
    """Encode like the server: newest first, first absolute, then deltas."""
    newest = list(reversed(ticks_oldest_first))
    out = [model.ProtoOATickData(timestamp=newest[0][0], tick=newest[0][1])]
    for (pt, pp), (ct, cp) in itertools.pairwise(newest):
        if subtractive:  # delta = previous - current (positive in time)
            out.append(model.ProtoOATickData(timestamp=pt - ct, tick=pp - cp))
        else:  # delta = current - previous (negative in time)
            out.append(model.ProtoOATickData(timestamp=ct - pt, tick=cp - pp))
    return out


TICKS = [(1000, 265_000_000), (1005, 265_010_000), (1005, 265_005_000), (1100, 264_990_000)]


@pytest.mark.parametrize("subtractive", [True, False])
def test_decode_both_delta_conventions(subtractive: bool) -> None:
    ticks, sign = decode_tick_data(encode(TICKS, subtractive=subtractive), 900, 2000)
    assert ticks == TICKS
    assert sign == (-1 if subtractive else 1)


def test_same_ms_page_needs_a_known_sign() -> None:
    same_ms = [(1000, 265_000_000), (1000, 265_000_100)]
    data = encode(same_ms, subtractive=True)
    with pytest.raises(HistoryDecodeError, match="cannot infer"):
        decode_tick_data(data, 0, 2000)
    assert decode_tick_data(data, 0, 2000, sign=-1) == (same_ms, -1)
    with pytest.raises(HistoryDecodeError, match="changed"):
        decode_tick_data(encode(TICKS, subtractive=False), 900, 2000, sign=-1)


def test_decode_rejects_inconsistent_data() -> None:
    bad = [
        model.ProtoOATickData(timestamp=1000, tick=1),
        model.ProtoOATickData(timestamp=5, tick=1),
        model.ProtoOATickData(timestamp=-5, tick=1),
    ]
    with pytest.raises(HistoryDecodeError, match="mixed"):
        decode_tick_data(bad, 0, 2000)
    with pytest.raises(HistoryDecodeError, match="window"):
        decode_tick_data(encode(TICKS, subtractive=True), 1050, 2000)
    neg = [
        model.ProtoOATickData(timestamp=1000, tick=5),
        model.ProtoOATickData(timestamp=1, tick=10),
    ]
    with pytest.raises(HistoryDecodeError, match="non-positive"):
        decode_tick_data(neg, 0, 2000)
    assert decode_tick_data([], 0, 1) == ([], None)


def test_merge_bid_ask_forward_fills_and_combines_same_ms() -> None:
    bids = [(1000, 265_000_000), (1010, 265_010_000)]
    asks = [(1000, 265_020_000), (1020, 265_030_000)]
    ticks = merge_bid_ask(bids, asks, 2)
    assert [(t.ts_ns // 10**6, str(t.bid), str(t.ask)) for t in ticks] == [
        (1000, "2650.00", "2650.20"),
        (1010, "2650.10", "2650.20"),
        (1020, "2650.10", "2650.30"),
    ]
    assert ticks[0].recv_ts_ns == ticks[0].ts_ns


def test_merge_skips_until_both_sides_and_crossed() -> None:
    ticks = merge_bid_ask([(1, 200), (3, 500)], [(2, 300)], 5)
    assert [t.ts_ns // 10**6 for t in ticks] == [2]  # t=3 is crossed (bid 500 > ask 300)


def test_trendbar_decoding() -> None:
    tb = model.ProtoOATrendbar(
        volume=42,
        period=model.M1,
        low=264_900_000,
        deltaOpen=50_000,
        deltaHigh=200_000,
        deltaClose=150_000,
        utcTimestampInMinutes=29_933_333,
    )
    bar = trendbar_to_bar(tb, "1m", 2)
    assert (bar.o, bar.h, bar.l, bar.c) == (
        Decimal("2649.50"),
        Decimal("2651.00"),
        Decimal("2649.00"),
        Decimal("2650.50"),
    )
    assert bar.n_ticks == 42
    assert bar.open_ts_ns == 29_933_333 * 60 * 10**9


class ScriptedHistory:
    """Serves tick pages newest-first in chunks of ``page`` with hasMore paging."""

    def __init__(self, bid: list[tuple[int, int]], ask: list[tuple[int, int]], page: int) -> None:
        self.sides = {model.BID: bid, model.ASK: ask}
        self.page = page
        self.calls: list[tuple[int, int, int]] = []

    async def __call__(self, msg: Message) -> Message:
        assert isinstance(msg, oa.ProtoOAGetTickDataReq)
        self.calls.append((msg.type, msg.fromTimestamp, msg.toTimestamp))
        rows = [x for x in self.sides[msg.type] if msg.fromTimestamp <= x[0] <= msg.toTimestamp]
        chunk = rows[-self.page :]
        return oa.ProtoOAGetTickDataRes(
            ctidTraderAccountId=1,
            tickData=encode(chunk, subtractive=True) if chunk else [],
            hasMore=len(rows) > len(chunk),
        )


async def test_downloader_pages_without_losing_same_ms_ticks() -> None:
    bid = [(1000 + i // 3, 265_000_000 + i) for i in range(20)]  # 3 ticks per ms
    ask = [(t, p + 20_000) for t, p in bid]
    srv = ScriptedHistory(bid, ask, page=4)
    dl = HistoryDownloader(srv, 1, 41, 5)
    ticks = await dl.ticks(1000 * 10**6, 2000 * 10**6)
    # every bid update appears (forward-filled pairing with the latest ask at that ms)
    assert len({t.ts_ns for t in ticks}) == len({t for t, _ in bid})
    assert dl.requests == len(srv.calls) > 2  # really paged
    bids_seen = await dl._side(model.BID, 1000, 2000)
    assert bids_seen == bid


async def test_trendbar_download_pages_and_filters() -> None:
    calls: list[tuple[int, int]] = []

    async def serve(msg: Message) -> Message:
        assert isinstance(msg, oa.ProtoOAGetTrendbarsReq)
        calls.append((msg.fromTimestamp, msg.toTimestamp))
        res = oa.ProtoOAGetTrendbarsRes(ctidTraderAccountId=1, period=msg.period)
        for minute in range(msg.fromTimestamp // 60_000, msg.toTimestamp // 60_000 + 1)[-3:]:
            res.trendbar.add(volume=1, low=100_000, utcTimestampInMinutes=minute)
        res.hasMore = False
        return res

    dl = HistoryDownloader(serve, 1, 41, 5)
    bars = await dl.trendbars("1m", 0, 10 * 60 * 10**9)
    assert [b.open_ts_ns // (60 * 10**9) for b in bars] == [8, 9, 10]
    with pytest.raises(ValueError, match="no Open API trendbar period"):
        await dl.trendbars("7s", 0, 1)
