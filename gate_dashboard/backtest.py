"""Deterministic candle-based strategy research using Gate public data."""

import math
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from nautilus_trader.indicators import RelativeStrengthIndex

from .gate import (
    GateRest,
    current_ms,
    settle_for,
)

STEP = 300
HOUR = 3600
RISK_WINDOW = 24
LOOKBACK = 14


@dataclass(frozen=True)
class Candle:
    t: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal = Decimal(1)


class WilderRsi:
    """Expose the Nautilus RSI through the original study interface."""

    def __init__(self) -> None:
        self.indicator = RelativeStrengthIndex(LOOKBACK)

    def update(self, close: Decimal) -> Decimal | None:
        self.indicator.update_raw(float(close))
        return (
            Decimal(str(self.indicator.value)) if self.indicator.initialized else None
        )


def shock(bar: Candle, history: list[Candle]) -> bool:
    from .native import manager

    def spread(item):
        return format((item.high - item.low) / item.open, "f")

    return manager().shock(
        spread(bar), [spread(item) for item in history[-RISK_WINDOW:]]
    )


async def run_gate_backtest(gate: GateRest, symbol: str, days: int) -> dict:
    if settle_for(symbol) != "usdt" or days not in {2, 7, 14}:
        raise ValueError("Choose a USDT perpetual and a 2, 7, or 14 day window")
    end = current_ms() // 1000 // HOUR * HOUR
    start = end - days * 86400
    from .portfolio import load_history

    spec, bars, settlements = await load_history(gate, symbol, start, end, step=STEP)
    candles = [
        Candle(t, b.open, b.high, b.low, b.close, b.volume)
        for t, b in sorted(bars.items())
    ]
    return simulate(
        candles,
        symbol,
        start,
        spec.multiplier,
        Decimal(math.ceil(spec.minimum)),
        spec.maximum,
        spec.taker,
        settlements,
        tick=spec.tick,
    )


def simulate(
    candles: list[Candle],
    symbol: str,
    start: int,
    multiplier: Decimal,
    lot: Decimal,
    max_contracts: Decimal,
    fee: Decimal,
    funding: dict,
    *,
    slippage: Decimal = Decimal("0.0002"),
    tick: Decimal | None = None,
) -> dict:
    """Run the legacy CLI request through the same Rust strategy as the dashboard."""
    from .backtest_worker import _report
    from .engine import replay
    from .portfolio import Contract, MarketBar
    from .strategy_imports import BacktestRequest

    if not candles:
        raise ValueError("Missing candles")
    precision = max(
        -value.normalize().as_tuple().exponent
        for bar in candles
        for value in (bar.open, bar.high, bar.low, bar.close)
    )
    # The old CLI accepts OHLC without a tick or volumes. Use the observed
    # decimal precision and a unit volume marker for these already traded bars.
    contract = Contract(
        multiplier,
        lot,
        max_contracts,
        fee,
        tick if tick is not None else Decimal(1).scaleb(-max(0, precision)),
    )
    bars = {b.t: MarketBar(b.open, b.close, b.high, b.low, b.volume) for b in candles}
    if len(bars) != len(candles):
        raise ValueError("Duplicate candle timestamp")
    with TemporaryDirectory() as directory:
        request = BacktestRequest(
            "rsi_pullback", "cli", start, candles[-1].t + STEP, {}, Path(directory)
        )
        result = replay(
            request, Path(directory), symbol, contract, bars, funding, slippage
        )
        report = _report(result, request, symbol)
        return {k: str(v) if isinstance(v, Decimal) else v for k, v in report.items()}
