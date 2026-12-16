"""Opt in to synthetic open and close quotes for the bundled portfolio studies."""

from gate_dashboard.portfolio import LABELS
from gate_dashboard.strategy_imports import StrategyPlugin


def build_strategy() -> StrategyPlugin:
    return StrategyPlugin.native(
        "Gate USDT portfolios · synthetic L1", "portfolio", LABELS.copy()
    )
