"""Opt in to synthetic open and close quotes for the bundled portfolio studies."""

from gate_dashboard.portfolio import LABELS, study
from gate_dashboard.strategy_imports import StrategyPlugin


def build_strategy() -> StrategyPlugin:
    return StrategyPlugin.targets(
        "Gate USDT portfolios · synthetic L1", LABELS.copy(), study
    )
