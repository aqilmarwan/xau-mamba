from __future__ import annotations

import subprocess
import sys


def test_pb_modules_import_without_twisted() -> None:
    code = (
        "import sys\n"
        "from engine.transport import openapi_pb as pb\n"
        "assert pb.messages.ProtoOASymbolByIdReq is not None\n"
        "assert pb.common.ProtoMessage is not None\n"
        "print('twisted' in sys.modules)\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    ).stdout.strip()
    assert out == "False"


def test_proto_message_roundtrip() -> None:
    from engine.transport import openapi_pb as pb

    inner = pb.messages.ProtoOAVersionReq()
    env = pb.common.ProtoMessage(
        payloadType=inner.payloadType, payload=inner.SerializeToString(), clientMsgId="abc"
    )
    parsed = pb.common.ProtoMessage()
    parsed.ParseFromString(env.SerializeToString())
    assert parsed.payloadType == inner.payloadType
    assert parsed.clientMsgId == "abc"
