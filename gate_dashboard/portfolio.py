"""Synchronized multi-contract signals and a deterministic candle replay."""

import asyncio
import hashlib
import json
import math
from collections import deque
from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal
from itertools import pairwise
from pathlib import Path
from statistics import fmean, pstdev

from .gate import FUNDING_CLOCK_SKEW, UNIVERSE, GateError, GateRest, current_ms, number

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
    gate: GateRest, symbol: str, start: int, end: int
) -> tuple[Contract, dict, dict]:
    warmup = start - 3 * DAY
    spec = await gate.contract(symbol)
    contract = Contract.parse(spec)
    interval = int(spec["funding_interval"])
    if interval <= 0 or interval % STEP:
        raise GateError(f"Unsupported funding interval for {symbol}")
    bars = {}
    for first in range(warmup, end, 1850 * STEP):
        rows = await gate.historical_candles(
            symbol, "15m", first, min(end, first + 1850 * STEP)
        )
        for row in rows:
            opening, close, volume, high, low = (
                number(row.get(field)) for field in ("o", "c", "v", "h", "l")
            )
            if all(
                value is not None and value > 0
                for value in (opening, close, volume, high, low)
            ):
                if not low <= min(opening, close) <= max(opening, close) <= high:
                    raise GateError(f"Invalid candle bounds for {symbol}")
                bars[int(row["t"])] = MarketBar(opening, close, high, low, volume)
    if not bars:
        raise GateError(f"No traded candles for {symbol}")
    funding = {}
    # Keep each request comfortably below Gate's endpoint limits, even at hourly settlement.
    for first in range(start, end, 3 * DAY):
        last = min(end, first + 3 * DAY)
        rates, marks = await asyncio.gather(
            gate.funding(symbol, first, last),
            gate.historical_candles(symbol, "15m", first - STEP, last, mark=True),
        )
        at = {int(row["t"]) + STEP: number(row["c"]) for row in marks}
        for row in rates:
            t, rate = int(row["t"]), number(row["r"])
            boundary = t // STEP * STEP
            mark = at.get(boundary)
            if (
                first <= t < last
                and t - boundary <= FUNDING_CLOCK_SKEW
                and rate is not None
                and mark is not None
                and mark > 0
            ):
                if boundary in funding and funding[boundary] != (rate, mark):
                    raise GateError(
                        f"Conflicting funding rates for {symbol} at {boundary}"
                    )
                funding[boundary] = (rate, mark)
    times = sorted(funding)
    if (
        not times
        or times[0] - start > interval
        or end - times[-1] > interval
        or any(
            next_time - time > interval + FUNDING_CLOCK_SKEW
            for time, next_time in pairwise(times)
        )
    ):
        raise GateError(
            f"Funding or mark history has a missing settlement for {symbol}"
        )
    return contract, bars, funding


@dataclass
class Position:
    quantity: Decimal
    entry: Decimal
    fee: Decimal
    opened: int
    group: int
    funding: Decimal = ZERO


class CandlePortfolio:
    def __init__(
        self, contracts: dict[str, Contract], slippage: Decimal = SLIPPAGE
    ) -> None:
        self.contracts = contracts
        self.slippage = slippage
        self.open: dict[str, Position] = {}
        self.trades = []
        self.balance = CAPITAL
        self.group = 0
        self.rejected = 0

    def price(self, raw: Decimal, delta: Decimal) -> Decimal:
        return raw * (1 + self.slippage.copy_sign(delta))

    def close_leg(self, timestamp: int, symbol: str, raw: Decimal, reason: str) -> None:
        leg = self.open.pop(symbol)
        exit_price = self.price(raw, -leg.quantity)
        fee = leg.fee + abs(leg.quantity) * exit_price * self.contracts[symbol].taker
        gross = leg.quantity * (exit_price - leg.entry)
        net = gross - fee + leg.funding
        self.balance += net
        self.trades.append(
            {
                "symbol": symbol,
                "side": "Long" if leg.quantity > 0 else "Short",
                "group": leg.group,
                "opened": leg.opened,
                "closed": timestamp,
                "entry": str(leg.entry),
                "exit": str(exit_price),
                "fee": str(fee),
                "gross": str(gross),
                "funding": str(leg.funding),
                "net": str(net),
                "reason": reason,
            }
        )

    def apply(self, timestamp: int, frame: dict, signal: Signal) -> bool:
        prices = {
            symbol: frame[symbol].open
            for symbol in signal.notionals.keys() | self.open.keys()
            if symbol in frame
        }
        if prices.keys() != signal.notionals.keys() | self.open.keys():
            self.rejected += 1
            return False
        entries = {}
        for symbol, notional in signal.notionals.items():
            entry = self.price(prices[symbol], notional)
            qty = self.contracts[symbol].size(notional, entry)
            if not qty or abs(abs(qty) * entry - abs(notional)) > abs(
                notional
            ) * Decimal("0.10"):
                self.rejected += 1
                return False
            entries[symbol] = (qty, entry)
        for symbol, leg in list(self.open.items()):
            target = signal.notionals.get(symbol, ZERO)
            if (
                target
                and leg.quantity * target > 0
                and abs(leg.quantity * prices[symbol] - target)
                <= abs(target) * Decimal("0.10")
            ):
                entries.pop(symbol)
            else:
                self.close_leg(timestamp, symbol, prices[symbol], signal.reason)
        if entries:
            self.group += 1
        for symbol, (qty, price) in entries.items():
            fee = abs(qty) * price * self.contracts[symbol].taker
            self.open[symbol] = Position(qty, price, fee, timestamp, self.group)
        return bool(entries)

    def equity(self, marks: dict[str, Decimal]) -> Decimal:
        return self.balance + sum(
            leg.quantity * (marks[symbol] - leg.entry)
            + leg.funding
            - leg.fee
            - abs(leg.quantity) * marks[symbol] * self.contracts[symbol].taker
            for symbol, leg in self.open.items()
        )


def simulate_portfolio(
    strategy: str, data: dict, start: int, end: int, slippage: Decimal = SLIPPAGE
) -> dict:
    signals = PortfolioSignals(strategy)
    account = CandlePortfolio(
        {symbol: data[symbol][0] for symbol in signals.symbols}, slippage
    )
    marks = {}
    peak, drawdown = CAPITAL, ZERO
    missing = 0
    curve, decisions = [], []
    pending = None
    close_frame = {}
    depleted_at = None
    for t in range(start - 3 * DAY, end, STEP):
        frame = {
            symbol: data[symbol][1][t]
            for symbol in signals.symbols
            if t in data[symbol][1]
        }
        for symbol, leg in account.open.items():
            if t in data[symbol][2]:
                rate, mark = data[symbol][2][t]
                leg.funding -= leg.quantity * mark * rate
        if t >= start and len(frame) != len(signals.symbols):
            missing += 1
        if pending is not None and t >= start:
            if len(frame) == len(signals.symbols):
                opened = account.apply(t, frame, pending)
                if opened and strategy == "pairs":
                    signals.acknowledge_entry(t)
            else:
                account.rejected += 1
        # Older saved catalogs retain the publication timestamp of delayed settlements.
        for symbol, leg in account.open.items():
            for observed in range(t + 1, t + FUNDING_CLOCK_SKEW + 1):
                if observed in data[symbol][2]:
                    rate, mark = data[symbol][2][observed]
                    leg.funding -= leg.quantity * mark * rate
        close_frame = frame
        marks.update({symbol: bar.close for symbol, bar in frame.items()})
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
                    "targets": {
                        symbol: str(value)
                        for symbol, value in pending.notionals.items()
                    },
                }
            )
        if t >= start:
            equity = account.equity(marks)
            if (
                equity <= 0
                and depleted_at is None
                and account.open.keys() <= frame.keys()
            ):
                depleted_at = t + STEP
                pending = None
                for symbol in list(account.open):
                    account.close_leg(
                        depleted_at, symbol, frame[symbol].close, "Capital exhausted"
                    )
                equity = account.balance
            peak = max(peak, equity)
            drawdown = max(drawdown, (peak - equity) / peak)
            if (t + STEP) % HOUR == 0:
                curve.append({"t": t + STEP, "c": str(equity)})
    if any(symbol not in close_frame for symbol in account.open):
        raise GateError("Final quotes missing for open portfolio exposure")
    for symbol in list(account.open):
        account.close_leg(end, symbol, close_frame[symbol].close, "End of data")
    curve[-1] = {"t": end, "c": str(account.balance)}
    drawdown = max(drawdown, (peak - account.balance) / peak)
    trades = account.trades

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


async def run_portfolio_backtest(
    gate: GateRest, strategy: str, days: int, *, catalog_root: Path | None = None
) -> dict:
    if strategy not in UNIVERSES or days not in {2, 7, 14, 90}:
        raise ValueError("Choose a portfolio strategy and a 2, 7, 14, or 90 day window")
    end = current_ms() // 1000 // HOUR * HOUR
    start = end - days * DAY
    symbols = UNIVERSES[strategy]
    data = dict(
        zip(
            symbols,
            await asyncio.gather(
                *(load_history(gate, symbol, start, end) for symbol in symbols)
            ),
            strict=True,
        )
    )

    def run():
        inputs, manifest = portfolio_inputs(data)
        catalog = None
        if catalog_root:
            from .native_catalog import write_catalog

            catalog = catalog_root / write_catalog(
                catalog_root, data, manifest, start, end, STEP, inputs=inputs
            )
        return portfolio_report(strategy, data, manifest, start, end, catalog)

    return await asyncio.to_thread(run)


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
