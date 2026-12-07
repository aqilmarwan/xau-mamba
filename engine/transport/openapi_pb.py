"""Import the compiled Open API ``_pb2`` modules without the Twisted networking layer.

``ctrader_open_api/__init__.py`` eagerly imports its Twisted client. The generated ``_pb2``
modules import each other via ``ctrader_open_api.messages``, which would execute that
``__init__``. We pre-register a bare package module with the right ``__path__`` so Python
resolves the submodules without running the package initialiser.
"""

from __future__ import annotations

import importlib
import importlib.util
import sys
import types
from typing import Any

_PKG = "ctrader_open_api"


def _install_stub_package() -> None:
    existing = sys.modules.get(_PKG)
    if existing is not None:
        return  # already imported (possibly the real package); submodules resolve fine
    spec = importlib.util.find_spec(_PKG)
    if spec is None or not spec.submodule_search_locations:
        raise ImportError("ctrader-open-api is not installed")
    stub = types.ModuleType(_PKG)
    stub.__path__ = list(spec.submodule_search_locations)
    stub.__package__ = _PKG
    sys.modules[_PKG] = stub


_install_stub_package()

common: Any = importlib.import_module(f"{_PKG}.messages.OpenApiCommonMessages_pb2")
common_model: Any = importlib.import_module(f"{_PKG}.messages.OpenApiCommonModelMessages_pb2")
messages: Any = importlib.import_module(f"{_PKG}.messages.OpenApiMessages_pb2")
model: Any = importlib.import_module(f"{_PKG}.messages.OpenApiModelMessages_pb2")

__all__ = ["common", "common_model", "messages", "model"]
