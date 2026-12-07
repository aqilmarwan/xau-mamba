"""Risk engine (BRIEF §5). Pure, deterministic, no I/O and no clock reads.

Entry point: ``build_risk_engine(risk, news=None, spec=None, *, killed=False)`` returns a
``DefaultRiskEngine``, which implements ``engine.contracts.RiskEngine``.
Building blocks: ``sizing`` (§5.1 modes), ``checks`` (pre-trade checks), ``plan`` (sizing
pipeline), ``limits`` (§5.2), ``margin_guard`` (§5.3), ``filters`` (§5.4).
"""

from engine.risk.engine import CHECK_NAMES, DefaultRiskEngine, build_risk_engine

__all__ = ["CHECK_NAMES", "DefaultRiskEngine", "build_risk_engine"]
