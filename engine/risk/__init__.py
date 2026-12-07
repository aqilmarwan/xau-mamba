"""Risk engine (BRIEF §5). Pure, deterministic, no I/O and no clock reads.

Entry point: ``DefaultRiskEngine(config, news, spec=None, *, killed=False, kill_reason=None)``
implements ``engine.contracts.RiskEngine``.
Building blocks: ``sizing`` (§5.1 modes), ``checks`` (pre-trade checks), ``plan`` (sizing
pipeline), ``limits`` (§5.2), ``margin_guard`` (§5.3), ``filters`` (§5.4).
"""

from engine.risk.engine import CHECK_NAMES, DefaultRiskEngine

__all__ = ["CHECK_NAMES", "DefaultRiskEngine"]
