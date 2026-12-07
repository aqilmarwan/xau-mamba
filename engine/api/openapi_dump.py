"""Print the OpenAPI document (REST + WebSocket message schemas) as stable JSON.

``npm run gen:types`` in ``dashboard/`` feeds this into ``openapi-typescript`` so the UI's
types always come from the pydantic contracts and are never hand-copied.
"""

from __future__ import annotations

import json

from engine.api.app import build_openapi, create_app
from engine.bus import Bus
from engine.config import load_config


def dump() -> str:
    # The app is never started: no DB file is touched, so a placeholder object is enough.
    app = create_app(load_config(), Bus(), None, run_background=False)  # type: ignore[arg-type]
    return json.dumps(build_openapi(app), indent=2, sort_keys=True) + "\n"


def main() -> None:
    print(dump(), end="")


if __name__ == "__main__":
    main()
