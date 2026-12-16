"""Synchronized multi-contract signals and a deterministic candle replay."""

import hashlib
import json
import math
from collections import deque
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from statistics import fmean, pstdev
from typing import TYPE_CHECKING

from .execution import (
    CAPITAL,
    HOUR,
    LEG_CAP,
    SLIPPAGE,
    STEP,
    ZERO,
    MarketBar,
    MarketData,
    Signal,
    TargetStudy,
    market_data,
)
from .gate import UNIVERSE, GateError

if TYPE_CHECKING:
    from .strategy_imports import BacktestRequest

# Version 1 TestStrategy plugins and research scripts still import the three constants.
__all__ = [
    "CAPITAL",
    "LABELS",
    "SLIPPAGE",
    "UNIVERSES",
    "ZERO",
    "PortfolioSignals",
    "fit_spread",
    "replay_catalog",
    "study",
]

UNIVERSES = {"pairs": UNIVERSE["usdt"][:2], "momentum": UNIVERSE["usdt"]}
LABELS = {"pairs": "BTC–ETH pairs", "momentum": "Cross-sectional momentum"}


@dataclass(frozen=True)
class Spread:
    beta: float
    intercept: float
    sigma: float

    def score(self, btc: Decimal, eth: Decimal) -> float:
        return (
            math.log(float(btc)) - self.intercept - self.beta * math.log(float(eth))
        ) / self.sigma


def fit_spread(past: list[dict[str, MarketBar]]) -> Spread | None:
    btc = [math.log(float(frame["BTC_USDT"].close)) for frame in past]
    eth = [math.log(float(frame["ETH_USDT"].close)) for frame in past]
    x, y = fmean(eth), fmean(btc)
    variance = sum((value - x) ** 2 for value in eth)
    if variance < 1e-14:
        return None
    beta = sum((a - x) * (b - y) for a, b in zip(eth, btc, strict=True)) / variance
    intercept = y - beta * x
    sigma = pstdev([b - intercept - beta * a for a, b in zip(eth, btc, strict=True)])
    return Spread(beta, intercept, sigma) if beta > 0 and sigma > 1e-8 else None


class PortfolioSignals:
    """Consume one complete UTC frame at a time, including pre-run warm-up."""

    def __init__(self, strategy: str) -> None:
        self.strategy = strategy
        self.symbols = UNIVERSES[strategy]
        self.previous_bars = deque(maxlen=96)
        self.last_close = None
        self.entry_model: Spread | None = None
        self.entry_sign = 0
        self.entry_time = 0
        self.pending_model: tuple[Spread, int] | None = None

    def close(
        self,
        timestamp: int,
        frame: dict[str, MarketBar],
        *,
        active: bool,
        enabled: bool,
    ) -> Signal | None:
        if self.last_close is not None and timestamp <= self.last_close:
            return None
        if self.last_close is not None and timestamp != self.last_close + STEP:
            self.previous_bars.clear()
        self.last_close = timestamp
        if set(frame) != set(self.symbols):
            self.previous_bars.clear()
            return None
        past = list(self.previous_bars)
        self.previous_bars.append(frame)
        if not enabled:
            return None
        if self.strategy == "momentum":
            if timestamp % HOUR or len(past) < 16:
                return None
            returns = {
                symbol: frame[symbol].close / past[-16][symbol].close - 1
                for symbol in self.symbols
            }
            ranked = sorted(self.symbols, key=lambda symbol: (returns[symbol], symbol))
            return Signal(
                {ranked[-1]: LEG_CAP, ranked[0]: -LEG_CAP},
                f"Momentum long {ranked[-1]} · short {ranked[0]}",
            )
        btc, eth = (frame[symbol].close for symbol in self.symbols)
        if active:
            if self.entry_model is None:
                return Signal({}, "Missing pair entry model")
            score = self.entry_model.score(btc, eth)
            distance = score * self.entry_sign
            if (
                distance <= 0.5
                or distance >= 3.5
                or timestamp - self.entry_time >= 8 * HOUR
            ):
                reason = (
                    "Convergence"
                    if distance <= 0.5
                    else "Adverse spread"
                    if distance >= 3.5
                    else "Time limit"
                )
                return Signal({}, reason, score)
            return None
        if len(past) < 96 or (model := fit_spread(past)) is None:
            return None
        score = model.score(btc, eth)
        if not 2 <= abs(score) < 3.5:
            return None
        sign = 1 if score > 0 else -1
        ratio = Decimal(str(model.beta))
        first = LEG_CAP / max(Decimal(1), ratio)
        self.pending_model = (model, sign)
        return Signal(
            {"BTC_USDT": -sign * first, "ETH_USDT": sign * first * ratio},
            "Spread entry",
            score,
        )

    def acknowledge_entry(self, timestamp: int) -> None:
        if self.pending_model:
            self.entry_model, self.entry_sign = self.pending_model
            self.entry_time = timestamp
        self.pending_model = None


def study(request: "BacktestRequest", *, data: MarketData | None = None) -> TargetStudy:
    strategy = request.variant
    if data is None:
        data = market_data(request, UNIVERSES[strategy], STEP)
    return TargetStudy(data, lambda: PortfolioSignals(strategy))


def replay_catalog(strategy: str, catalog: Path) -> dict:
    """Reopen a pinned run with the same costs, alignment and reporting as the desk."""
    from .engine import run_targets
    from .native_catalog import load_catalog
    from .performance import report
    from .strategy_imports import BacktestRequest

    description, data, _ = load_catalog(catalog, UNIVERSES[strategy], STEP)
    slip = Decimal(description.get("slippage_rate", SLIPPAGE))
    options = {"slippage_bp": format((slip * 10000).normalize(), "f")}
    request = BacktestRequest(
        strategy, "cli", description["start"], description["end"], options, catalog
    )
    raw = run_targets(request, catalog, study(request, data=data), description)
    result = report(raw, request, LABELS[strategy])
    result = {k: str(v) if isinstance(v, Decimal) else v for k, v in result.items()}
    result["output_sha256"] = hashlib.sha256(
        json.dumps(result, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return result


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(
        description="Replay a saved Gate portfolio catalog"
    )
    parser.add_argument("strategy", choices=UNIVERSES)
    parser.add_argument("catalog", type=Path)
    args = parser.parse_args()
    try:
        print(json.dumps(replay_catalog(args.strategy, args.catalog)))
    except (GateError, OSError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
