"""Synchronized multi-contract signals and a deterministic candle replay."""

import asyncio
import hashlib
import json
import math
from collections import deque
from dataclasses import dataclass, replace
from decimal import ROUND_DOWN, Decimal
from itertools import pairwise
from pathlib import Path
from statistics import fmean, pstdev

from .gate import FUNDING_CLOCK_SKEW, UNIVERSE, GateError, GateRest, number

STEP = 900
HOUR = 3600
DAY = 86400
ZERO = Decimal(0)
CAPITAL = Decimal(10_000)
LEG_CAP = Decimal(1000)
SLIPPAGE = Decimal("0.0002")
UNIVERSES = {"pairs": UNIVERSE["usdt"][:2], "momentum": UNIVERSE["usdt"]}
LABELS = {"pairs": "BTC–ETH pairs", "momentum": "Cross-sectional momentum"}


@dataclass(frozen=True)
class MarketBar:
    open: Decimal
    close: Decimal
    high: Decimal | None = None
    low: Decimal | None = None
    volume: Decimal | None = None


@dataclass(frozen=True)
class Contract:
    multiplier: Decimal
    minimum: Decimal
    maximum: Decimal
    taker: Decimal
    tick: Decimal | None = None
    fractional: bool = False

    @classmethod
    def parse(cls, payload: dict) -> "Contract":
        multiplier, minimum, maximum, taker = (
            number(payload.get(field))
            for field in (
                "quanto_multiplier",
                "order_size_min",
                "order_size_max",
                "taker_fee_rate",
            )
        )
        if (
            None in (multiplier, minimum, maximum, taker)
            or min(multiplier, minimum) <= 0
            or maximum < minimum
            or taker < 0
        ):
            raise GateError("Gate contract sizing or taker schedule unavailable")
        return cls(
            multiplier,
            minimum,
            maximum,
            taker,
            number(payload.get("order_price_round")),
            payload.get("enable_decimal") is True,
        )

    @classmethod
    def historical(cls, payload: dict) -> "Contract":
        """Use whole contracts when the archived decimal minimum was truncated to zero."""
        if (
            payload.get("enable_decimal") is True
            and number(payload.get("order_size_min")) == 0
        ):
            payload = {**payload, "order_size_min": "1", "enable_decimal": False}
        return cls.parse(payload)

    def size(self, notional: Decimal, price: Decimal) -> Decimal:
        contracts = min(abs(notional) / price / self.multiplier, self.maximum)
        whole = contracts.to_integral_value(rounding=ROUND_DOWN)
        return (
            whole.copy_sign(notional) * self.multiplier
            if whole >= self.minimum
            else ZERO
        )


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


@dataclass(frozen=True)
class Signal:
    notionals: dict[str, Decimal]
    reason: str
    score: float | None = None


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


async def load_history(
    gate: GateRest, symbol: str, start: int, end: int, *, step: int = STEP
) -> tuple[Contract, dict, dict]:
    """Load either CLI study with the same validation and scheduled funding boundaries."""
    from .scenarios import FIVE_MINUTES, candle

    bar_interval, mark_interval, mark_step = {
        FIVE_MINUTES: ("5m", "1h", HOUR),
        STEP: ("15m", "15m", STEP),
    }[step]
    warmup = start - 3 * DAY
    spec = await gate.contract(symbol)
    contract = Contract.historical(spec)
    interval = int(spec["funding_interval"])
    if interval <= 0 or interval % mark_step:
        raise GateError(f"Unsupported funding interval for {symbol}")
    bars = {}
    for first in range(warmup, end, 1850 * step):
        last = min(end, first + 1850 * step)
        rows = await gate.historical_candles(symbol, bar_interval, first, last)
        for row in rows:
            t = int(row["t"])
            if not first <= t < last or t % step or t in bars:
                raise GateError(f"Invalid candle time for {symbol}")
            bar = candle(symbol, t, *(str(row[k]) for k in "ohlcv"))
            if bar.volume:
                bars[t] = bar
    if not bars or (step == FIVE_MINUTES and len(bars) != (end - warmup) // step):
        raise GateError(f"Missing traded candles for {symbol}")
    funding = {}
    # Each page fits Gate's funding limit even with hourly settlement.
    for first in range(start, end, 3 * DAY):
        last = min(end, first + 3 * DAY)
        rates, marks = await asyncio.gather(
            gate.funding(symbol, first, last),
            gate.historical_candles(
                symbol, mark_interval, first - mark_step, last, mark=True
            ),
        )
        at = {int(row["t"]) + mark_step: number(row["c"]) for row in marks}
        for row in rates:
            t, rate = int(row["t"]), number(row["r"])
            boundary = t // mark_step * mark_step
            mark = at.get(boundary)
            if not (
                first <= boundary <= t < last
                and t - boundary <= FUNDING_CLOCK_SKEW
                and rate is not None
                and mark is not None
                and mark > 0
            ):
                raise GateError(f"Invalid settlement for {symbol} at {boundary}")
            if funding.setdefault(boundary, (rate, mark)) != (rate, mark):
                raise GateError(f"Conflicting funding for {symbol} at {boundary}")
    if not funding or any(
        b - a > interval for a, b in pairwise([start, *sorted(funding), end])
    ):
        raise GateError(f"Missing settlement for {symbol}")
    return contract, bars, funding


@dataclass(frozen=True)
class Position:
    opened: int


class CandlePortfolio:
    """Compatibility facade for the Nautilus target strategy and simulated exchange."""

    def __init__(
        self, contracts: dict[str, Contract], slippage: Decimal = SLIPPAGE
    ) -> None:
        from .native import manager
        from .native_catalog import perpetual

        specs = []
        for symbol, contract in contracts.items():
            # Old in-memory studies predate the tick field. Catalogs require Gate terms.
            if contract.tick is None:
                contract = replace(contract, tick=Decimal("0.00000001"))
            instrument = perpetual(symbol, contract, 0)
            specs.append(
                (json.dumps(instrument.to_dict()), format(contract.taker, "f"))
            )
        self.venue = manager().TargetAccount(specs, format(slippage, "f"))
        self.rejected = 0
        self.snapshots = {}

    @property
    def open(self) -> dict[str, Position]:
        return {s: Position(t) for s, t in self.venue.opened().items()}

    @property
    def trades(self) -> list[dict]:
        return json.loads(self.venue.trades())

    def apply(self, timestamp: int, frame: dict, signal: Signal) -> bool:
        # A decision from the previous completed candle first sees this open
        # after settlement. Close replaced legs before submitting new entries.
        entered = self.venue.apply(
            timestamp * NS + 1,
            {s: format(b.open, "f") for s, b in frame.items()},
            {s: format(v, "f") for s, v in signal.notionals.items()},
            signal.reason,
        )
        if entered is None:
            self.rejected += 1
        else:
            self.capture(timestamp)
        return bool(entered)

    def capture(self, timestamp: int) -> None:
        self.snapshots[timestamp] = [
            {"symbol": symbol, "quantity": qty, "price": price}
            for symbol, qty, price in self.venue.holdings()
        ]

    def settle(self, t: int, data: dict) -> None:
        payments = {
            s: tuple(format(v, "f") for v in funding[t])
            for s, (_, _, funding) in data.items()
            if t in funding
        }
        if payments:
            self.venue.settle(t * NS, payments)


NS = 1_000_000_000


def simulate_portfolio(
    strategy: str, data: dict, start: int, end: int, slippage: Decimal = SLIPPAGE
) -> dict:
    signals = PortfolioSignals(strategy)
    portfolio = CandlePortfolio({s: data[s][0] for s in signals.symbols}, slippage)
    try:
        return _run_portfolio(strategy, data, start, end, signals, portfolio)
    finally:
        portfolio.venue.dispose()


def _run_portfolio(
    strategy: str,
    data: dict,
    start: int,
    end: int,
    signals: PortfolioSignals,
    account: CandlePortfolio,
) -> dict:
    peak, drawdown = CAPITAL, ZERO
    missing = 0
    curve, decisions = [], []
    events = sorted(
        {t for _, _, funding in data.values() for t in funding if start <= t < end}
    )
    payments = iter(events)
    due = next(payments, None)
    pending = None
    depleted_at = None
    for t in range(start - 3 * DAY, end, STEP):
        frame = {
            symbol: data[symbol][1][t]
            for symbol in signals.symbols
            if t in data[symbol][1]
        }
        if t >= start:
            if due == t:
                account.settle(due, data)
                due = next(payments, None)
            if len(frame) != len(signals.symbols):
                missing += 1
                if pending is not None:
                    account.rejected += 1
            elif (
                pending is not None
                and account.apply(t, frame, pending)
                and strategy == "pairs"
            ):
                signals.acknowledge_entry(t)
            # Schema 2 archives may contain actual late publication timestamps.
            while due is not None and due < t + STEP:
                if not t < due <= t + FUNDING_CLOCK_SKEW:
                    raise GateError(f"Invalid settlement timestamp {due}")
                account.settle(due, data)
                due = next(payments, None)
        pending = signals.close(
            t + STEP,
            frame,
            active=bool(account.open),
            enabled=t + STEP >= start and depleted_at is None,
        )
        if pending is not None:
            decisions.append(
                {
                    "t": t + STEP,
                    "reason": pending.reason,
                    "score": pending.score,
                    "targets": {s: str(v) for s, v in pending.notionals.items()},
                }
            )
        if t < start:
            continue
        closed = t + STEP
        prices = {s: format(b.close, "f") for s, b in frame.items()}
        # Reserve the final nanoseconds for flattening before the next boundary.
        equity = Decimal(account.venue.mark(closed * NS - 10, prices))
        reason = None
        if equity <= 0 and depleted_at is None and account.open.keys() <= frame.keys():
            depleted_at = closed
            pending = None
            reason = "Capital exhausted"
        elif closed == end:
            reason = "End of data"
        if reason and account.open:
            if account.venue.apply(closed * NS - 4, prices, {}, reason) is None:
                raise GateError("Final quotes missing for open portfolio exposure")
            account.capture(closed)
            equity = Decimal(account.venue.mark(closed * NS - 1, {}))
        peak = max(peak, equity)
        drawdown = max(drawdown, (peak - equity) / peak)
        if closed % HOUR == 0 or closed == end:
            curve.append({"t": closed, "c": str(equity)})
    balance = Decimal(account.venue.finish())
    trades = account.trades
    if balance != Decimal(curve[-1]["c"]) or balance != CAPITAL + sum(
        Decimal(row["net"]) for row in trades
    ):
        raise GateError("Portfolio P&L does not reconcile with the exchange")

    def totals(items):
        return {
            field: str(sum(Decimal(item[field]) for item in items))
            for field in ("gross", "fee", "funding", "net")
        }

    summary = totals(trades)
    holdout = (
        [row for row in trades if row["opened"] >= end - 30 * DAY]
        if end - start == 90 * DAY
        else []
    )
    return {
        "strategy": strategy,
        "engine": "NautilusTrader BacktestEngine",
        "fill_model": "Synthetic L1 at candle opens and closes with outward tick rounding",
        **({"depleted_at": depleted_at} if depleted_at is not None else {}),
        "symbol": LABELS[strategy],
        "start": start,
        "end": end,
        "net": summary["net"],
        "commission": summary["fee"],
        "funding": summary["funding"],
        "drawdown": str(drawdown),
        "trade_count": len(trades),
        "wins": sum(Decimal(row["net"]) > 0 for row in trades),
        "trades": trades,
        "position_snapshots": [
            {"t": t, "positions": positions}
            for t, positions in account.snapshots.items()
        ],
        "curve": curve,
        "decisions": decisions,
        "skipped": account.rejected,
        "missing_frames": missing,
        "instruments": {
            symbol: totals([row for row in trades if row["symbol"] == symbol])
            for symbol in signals.symbols
        },
        "holdout": {**totals(holdout), "trades": len(holdout)}
        if end - start == 90 * DAY
        else None,
    }


def portfolio_inputs(data: dict) -> tuple[dict[str, bytes], dict]:
    inputs, manifest = {}, {}
    for symbol, (contract, bars, funding) in data.items():
        payload = {
            "contract": {
                "quanto_multiplier": contract.multiplier,
                "order_size_min": contract.minimum,
                "order_size_max": contract.maximum,
                "taker_fee_rate": contract.taker,
                "order_price_round": contract.tick,
                "enable_decimal": contract.fractional,
            },
            "bars": [
                (t, bar.open, bar.close, bar.high, bar.low, bar.volume)
                for t, bar in sorted(bars.items())
            ],
            "funding": [(t, rate, mark) for t, (rate, mark) in sorted(funding.items())],
        }
        encoded = json.dumps(payload, default=str, separators=(",", ":")).encode()
        inputs[symbol] = encoded
        manifest[symbol] = {
            "bars": len(bars),
            "funding": len(funding),
            "sha256": hashlib.sha256(encoded).hexdigest(),
        }
    return inputs, manifest


def portfolio_report(
    strategy: str,
    data: dict,
    manifest: dict,
    start: int,
    end: int,
    catalog: Path | None,
) -> dict:
    result = simulate_portfolio(strategy, data, start, end)
    result["stress_net"] = simulate_portfolio(strategy, data, start, end, SLIPPAGE * 3)[
        "net"
    ]
    result["manifest"] = manifest
    if catalog:
        from .native_catalog import verify_native_replay

        result["catalog_id"] = catalog.name
        result["native_replay"] = verify_native_replay(catalog, manifest, STEP)
    result["output_sha256"] = hashlib.sha256(
        json.dumps(result, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return result


def replay_catalog(strategy: str, catalog: Path) -> dict:
    from .native_catalog import read_catalog_inputs

    description, inputs = read_catalog_inputs(catalog, UNIVERSES[strategy])
    if description["step"] != STEP:
        raise ValueError("Catalog bars use an unsupported interval")
    data = {}
    for symbol, encoded in inputs.items():
        payload = json.loads(encoded)
        bars = {
            row[0]: MarketBar(*(Decimal(value) for value in row[1:]))
            for row in payload["bars"]
        }
        funding = {
            t: (Decimal(rate), Decimal(mark)) for t, rate, mark in payload["funding"]
        }
        data[symbol] = (Contract.parse(payload["contract"]), bars, funding)
    return portfolio_report(
        strategy,
        data,
        description["contracts"],
        description["start"],
        description["end"],
        catalog,
    )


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
