"""REST + WebSocket API for the dashboard (CONTRACTS §7)."""

from engine.api.app import build_openapi, create_app, resolve_bind
from engine.api.mock_source import MockSource

__all__ = ["MockSource", "build_openapi", "create_app", "resolve_bind"]
