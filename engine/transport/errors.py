"""Public broker-gateway exceptions. The order manager relies on these semantics:

- ``NotConnected``: nothing was sent. Safe to retry later (after reconcile).
- ``ConnectionLost`` / ``RequestTimeout``: the request MAY have reached the broker. Outcome
  unknown: reconcile before any resend (BRIEF §12).
- ``OpenApiError``: the broker answered and refused (``error_code`` = ProtoOAErrorCode name).
- ``TradingNotPermitted``: refused locally before sending (e.g. view-only token, missing SL/TP).
"""

from __future__ import annotations


class BrokerError(Exception):
    """Base class for every gateway/transport error."""


class NotConnected(BrokerError, ConnectionError):
    """No authorised connection right now; nothing was sent."""


class ConnectionLost(BrokerError, ConnectionError):
    """The connection dropped while the request was in flight: outcome UNKNOWN, reconcile."""


class RequestTimeout(BrokerError, TimeoutError):
    """No response within the timeout: outcome UNKNOWN, reconcile before any resend."""


class OpenApiError(BrokerError):
    """The server answered with an error (``ProtoOAErrorRes``, ``ProtoErrorRes`` or
    ``ProtoOAOrderErrorEvent``)."""

    def __init__(self, request: str, error_code: str, description: str = "") -> None:
        super().__init__(f"{request}: {error_code} {description}".strip())
        self.request = request
        self.error_code = error_code
        self.description = description


class TradingNotPermitted(BrokerError):
    """Refused locally, nothing was sent (view-only token, invalid SL/TP, bad volume...)."""


class FatalSessionError(BrokerError):
    """Raised by ``session_init`` when retrying cannot help (stop reconnecting)."""
