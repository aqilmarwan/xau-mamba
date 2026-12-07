"""The dashboard's TypeScript types are GENERATED from the pydantic contracts. If this test
fails the committed schema is stale: run `npm run gen:types` in dashboard/."""

from __future__ import annotations

from pathlib import Path

from engine.api.openapi_dump import dump

OPENAPI_JSON = Path(__file__).resolve().parents[3] / "dashboard" / "openapi.json"


def test_dashboard_openapi_snapshot_is_current() -> None:
    assert OPENAPI_JSON.read_text() == dump(), "run `npm run gen:types` in dashboard/"
