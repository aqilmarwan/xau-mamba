"""The ONE place QA tests construct the real risk engine (owner: qa-verifier).

Entry point (from the public signature, 2026-12-07):
``engine.risk.DefaultRiskEngine(config, news, spec, *, killed=False, kill_reason=None)``.
The import is lazy so a missing or renamed entry point fails the test, not collection.

``QA_RISK_ENGINE="module:factory"`` points the suite at another implementation, called as
``factory(risk, news, spec)`` (used to validate the tests themselves; run with
``--runxfail``).
"""

from __future__ import annotations

import importlib
import os

from engine.config import NewsCalendar, RiskConfig
from engine.contracts import RiskEngine, SymbolSpec
from tests.fakes.specs import xauusd_spec


def make_risk_engine(
    risk: RiskConfig, spec: SymbolSpec | None = None, news: NewsCalendar | None = None
) -> RiskEngine:
    target = os.environ.get("QA_RISK_ENGINE", "engine.risk:DefaultRiskEngine")
    module_name, _, factory = target.partition(":")
    build = getattr(importlib.import_module(module_name), factory)
    engine = build(risk, news or NewsCalendar(), spec or xauusd_spec())
    assert isinstance(engine, RiskEngine), f"{target} must return a RiskEngine"
    return engine
