"""Opt in to the compiled Gate BTC pullback with synthetic candle liquidity."""

from gate_dashboard.strategy_imports import StrategyPlugin


def build_strategy() -> StrategyPlugin:
    return StrategyPlugin.native(
        "Gate BTC perpetual · Rust",
        "rsi_pullback",
        {"rsi_pullback": "BTC RSI pullback · synthetic open-low-high-close"},
    )
