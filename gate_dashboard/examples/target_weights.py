"""Minimal research plugin showing signed weights and a five-minute execution delay."""

from decimal import Decimal

from gate_dashboard.execution import DAY, TargetStudy, Weights, market_data
from gate_dashboard.strategy_imports import BacktestRequest, StrategyPlugin

SYMBOLS = ("BTC_USDT", "ETH_USDT")
STEP = 300


def targets(frame):
    """Example signal only. Replace with the strategy's closed-panel calculation."""
    btc, eth = SYMBOLS
    direction = 1 if frame[btc].close >= frame[btc].open else -1
    weight = Decimal("0.1") * direction
    return {btc: weight, eth: -weight}


class Decisions:
    def __init__(self):
        self.pending = None

    def close(self, timestamp, frame, *, active, enabled):
        # Freeze at 00:00 UTC. Release the decision at 00:05, before that open.
        if timestamp % DAY == 0 and frame.keys() == set(SYMBOLS):
            self.pending = Weights(targets(frame), "Daily rebalance")
        if timestamp % DAY == STEP:
            action, self.pending = self.pending, None
            return action if enabled else None
        return None


def study(request: BacktestRequest) -> TargetStudy:
    return TargetStudy(
        data=market_data(request, SYMBOLS, STEP),
        make_decisions=Decisions,
        step=STEP,
        capital=Decimal(1000),
        stop_fraction=Decimal("0.10"),
    )


def build_strategy() -> StrategyPlugin:
    return StrategyPlugin.targets(
        "Delayed weights example",
        {"delayed_weights": "BTC and ETH · delayed weights"},
        study,
    )
