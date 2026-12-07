"""Vendor and compile Spotware's Open API .proto files (ADR-007).

The four upstream files live in ``engine/transport/proto/`` together with ``VENDOR.json``
(upstream repo, commit, sha256 per file). This script:

  generate   verify the vendored .proto sha256s, run protoc (grpcio-tools, pinned, in an
             ephemeral ``uv run --with`` environment so it is not a project dependency),
             rewrite the generated cross-imports to package-relative imports, and write
             ``*_pb2.py`` + ``*_pb2.pyi`` next to the .proto files.
  check      regenerate into a temp dir and fail if the committed files differ.
  fetch SHA  download the .proto files and LICENSE from upstream at commit SHA and update
             VENDOR.json (review the diff before committing).

Run: uv run python scripts/gen_openapi_proto.py generate|check|fetch <sha>
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROTO_DIR = ROOT / "engine" / "transport" / "proto"
MANIFEST = PROTO_DIR / "VENDOR.json"
UPSTREAM = "spotware/openapi-proto-messages"
# protoc comes from grpcio-tools; its protobuf gencode version sets the runtime floor
# (pyproject: protobuf >= that version, same major).
GRPCIO_TOOLS = "grpcio-tools==1.86.0"
FILES = (
    "OpenApiCommonModelMessages",
    "OpenApiCommonMessages",
    "OpenApiModelMessages",
    "OpenApiMessages",
)
_IMPORT_RE = re.compile(r"^import (OpenApi\w+_pb2) as (\w+)$", re.MULTILINE)


def sha256(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def verify_vendored() -> dict[str, object]:
    manifest = json.loads(MANIFEST.read_text())
    for name in FILES:
        p = PROTO_DIR / f"{name}.proto"
        want = manifest["sha256"][f"{name}.proto"]
        if sha256(p) != want:
            raise SystemExit(f"{p.name}: sha256 mismatch with VENDOR.json (edited by hand?)")
    return manifest


def run_protoc(out: Path) -> None:
    cmd = [
        "uv",
        "run",
        "--no-project",
        "--with",
        GRPCIO_TOOLS,
        "python",
        "-m",
        "grpc_tools.protoc",
        f"-I{PROTO_DIR}",
        f"--python_out={out}",
        f"--pyi_out={out}",
        *(str(PROTO_DIR / f"{n}.proto") for n in FILES),
    ]
    subprocess.run(cmd, check=True, cwd=out)


def postprocess(text: str) -> str:
    # protoc emits top-level imports (``import OpenApiModelMessages_pb2 as ...``); make them
    # package-relative so the modules work as ``engine.transport.proto.*``.
    return _IMPORT_RE.sub(r"from . import \1 as \2", text)


def build(out: Path) -> list[Path]:
    run_protoc(out)
    written = []
    for name in FILES:
        for ext in (".py", ".pyi"):
            p = out / f"{name}_pb2{ext}"
            p.write_text(postprocess(p.read_text()))
            written.append(p)
    return written


def cmd_generate() -> int:
    verify_vendored()
    with tempfile.TemporaryDirectory() as tmp:
        for p in build(Path(tmp)):
            (PROTO_DIR / p.name).write_text(p.read_text())
            print(f"wrote {(PROTO_DIR / p.name).relative_to(ROOT)}")
    return 0


def cmd_check() -> int:
    verify_vendored()
    stale = []
    with tempfile.TemporaryDirectory() as tmp:
        for p in build(Path(tmp)):
            committed = PROTO_DIR / p.name
            if not committed.exists() or committed.read_text() != p.read_text():
                stale.append(committed.name)
    if stale:
        print(f"generated code is stale: {', '.join(stale)}; run `generate`")
        return 1
    print("generated code is up to date")
    return 0


def cmd_fetch(sha: str) -> int:
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise SystemExit("pass a full 40-hex commit sha")
    base = f"https://raw.githubusercontent.com/{UPSTREAM}/{sha}"
    hashes = {}
    for fname in [*(f"{n}.proto" for n in FILES), "LICENSE"]:
        with urllib.request.urlopen(f"{base}/{fname}", timeout=30) as r:
            data = r.read()
        (PROTO_DIR / fname).write_bytes(data)
        if fname.endswith(".proto"):
            hashes[fname] = hashlib.sha256(data).hexdigest()
    manifest = {
        "upstream": f"https://github.com/{UPSTREAM}",
        "commit": sha,
        "license": "MIT (see LICENSE)",
        "protoc": GRPCIO_TOOLS,
        "sha256": hashes,
    }
    MANIFEST.write_text(json.dumps(manifest, indent=2) + "\n")
    print(f"fetched {len(hashes)} .proto files at {sha}; now run `generate`")
    return 0


def main() -> None:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("cmd", choices=["generate", "check", "fetch"])
    ap.add_argument("sha", nargs="?")
    args = ap.parse_args()
    if args.cmd == "fetch":
        if not args.sha:
            raise SystemExit("fetch needs a commit sha")
        sys.exit(cmd_fetch(args.sha))
    sys.exit(cmd_generate() if args.cmd == "generate" else cmd_check())


if __name__ == "__main__":
    main()
