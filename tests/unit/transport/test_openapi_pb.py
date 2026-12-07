from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

from engine.transport import openapi_pb as pb

PROTO_DIR = Path(__file__).resolve().parents[3] / "engine" / "transport" / "proto"


def test_vendored_protos_match_manifest() -> None:
    manifest = json.loads((PROTO_DIR / "VENDOR.json").read_text())
    assert manifest["sha256"], "manifest lists no files"
    for name, want in manifest["sha256"].items():
        assert hashlib.sha256((PROTO_DIR / name).read_bytes()).hexdigest() == want, name


def test_no_twisted_or_legacy_package_imported() -> None:
    code = (
        "import sys\n"
        "from engine.transport import openapi_pb\n"
        "print('twisted' in sys.modules, 'ctrader_open_api' in sys.modules)\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    ).stdout.strip()
    assert out == "False False"


def test_proto_message_roundtrip() -> None:
    inner = pb.messages.ProtoOAVersionReq()
    env = pb.common.ProtoMessage(
        payloadType=inner.payloadType, payload=inner.SerializeToString(), clientMsgId="abc"
    )
    parsed = pb.common.ProtoMessage()
    parsed.ParseFromString(env.SerializeToString())
    assert parsed.payloadType == inner.payloadType
    assert parsed.clientMsgId == "abc"


def test_new_order_carries_sl_tp_fields() -> None:
    req = pb.messages.ProtoOANewOrderReq(
        ctidTraderAccountId=1,
        symbolId=41,
        orderType=pb.model.LIMIT,
        tradeSide=pb.model.BUY,
        volume=100,
        limitPrice=2600.5,
        stopLoss=2590.0,
        takeProfit=2620.0,
    )
    back = pb.messages.ProtoOANewOrderReq.FromString(req.SerializeToString())
    assert back.HasField("stopLoss")
    assert back.HasField("takeProfit")
