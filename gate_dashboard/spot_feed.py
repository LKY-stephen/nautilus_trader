"""Closed Gate spot and perpetual observations shared by the spread paper accounts."""

import asyncio
from decimal import Decimal, localcontext
from itertools import pairwise
from types import ModuleType, SimpleNamespace
from typing import NamedTuple

from .execution import DAY, HOUR, ZERO
from .gate import FUNDING_CLOCK_SKEW, INTERVALS, GateError, GateRest, current_ms, number
from .history import _candle_page

STEP = INTERVALS["4h"]
FIVE = INTERVALS["5m"]
LOOKBACK = 84 * DAY


class Observation(NamedTuple):
    """Keep traded turnover separate from settlement marks and spot prices."""

    spot: Decimal
    spot_volume: Decimal
    close: Decimal
    high: Decimal
    low: Decimal
    volume: Decimal
    active: int
    payments: tuple[tuple[int, Decimal, Decimal], ...]

    @property
    def rate(self) -> Decimal:
        return sum((rate for _, rate, _ in self.payments), ZERO)


Frame = dict[str, Observation]


def _amount(value: object, symbol: str) -> Decimal:
    amount = number(value)
    if amount is None or amount.adjusted() >= 20 or amount.as_tuple().exponent < -18:
        raise GateError(f"Invalid Gate observation for {symbol}")
    return amount


async def _payments(
    gate: GateRest, symbol: str, start: int, end: int
) -> dict[int, tuple[Decimal, Decimal]]:
    # Ask for one earlier payment to distinguish a quiet interval from missing history
    rates = {}
    first = start - 8 * HOUR
    while first < end:
        stop = min(first + 96 * HOUR, end)
        for row in await gate.funding(symbol, first, stop):
            stamp = row["t"]
            t = stamp // HOUR * HOUR
            rate = _amount(row.get("r"), symbol)
            if (
                not first <= stamp < stop
                or stamp - t > FUNDING_CLOCK_SKEW
                or abs(rate) >= 1
                or t in rates
            ):
                raise GateError(f"Invalid settlement for {symbol} at {stamp}")
            rates[t] = rate
        first = stop

    times = sorted(rates)

    if (
        not times
        or times[0] > start
        or any(b - a > 8 * HOUR for a, b in pairwise([*times, end]))
    ):
        raise GateError(f"Incomplete funding for {symbol}")

    due = {t for t in rates if start <= t < end}
    if not due:
        return {}
    rows = await gate.historical_candles(symbol, "1h", start - HOUR, end, mark=True)
    if not isinstance(rows, list):
        raise GateError(f"Invalid settlement marks for {symbol}")
    result = {}

    for row in rows:
        if (
            not isinstance(row, dict)
            or type(row.get("t")) is not int
            or row.get("contract", symbol) not in (symbol, f"mark_{symbol}")
        ):
            raise GateError(f"Invalid settlement mark for {symbol}")
        t = row["t"] + HOUR
        if t not in due:
            continue
        mark = _amount(row.get("c"), symbol)
        if mark <= 0 or t in result:
            raise GateError(f"Invalid settlement mark for {symbol} at {t}")
        result[t] = rates[t], mark

    if result.keys() != due:
        raise GateError(f"Missing settlement marks for {symbol}")
    return result


async def _observations(
    gate: GateRest, symbol: str, start: int, end: int
) -> dict[int, Observation]:
    from shared_data.gate_spot import spot_candles

    raw = await gate.historical_spot(symbol, start, end, interval="4h")
    spot = list(spot_candles(raw, symbol, start, end))
    rows = await gate.historical_candles(symbol, "5m", start, end)
    if not isinstance(rows, list) or any(
        not isinstance(row, dict) or row.get("contract", symbol) != symbol
        for row in rows
    ):
        raise GateError(f"Invalid Gate perpetual page for {symbol}")
    candles = _candle_page(symbol, rows, start, end)
    if len(candles) != (end - start) // FIVE:
        raise GateError(f"Incomplete Gate perpetual history for {symbol}")

    turnover = {row["t"]: _amount(row.get("sum"), symbol) for row in rows}
    if any(v < 0 or bool(v) != bool(candles[t].volume) for t, v in turnover.items()):
        raise GateError(f"Invalid Gate perpetual volume for {symbol}")
    payments = await _payments(gate, symbol, start, end)
    result = {}
    with localcontext() as context:
        context.prec = 80

        for t, _, _, _, price, _, quote in spot:
            slots = range(t, t + STEP, FIVE)

            result[t + STEP] = Observation(
                price,
                quote,
                candles[t + STEP - FIVE].close,
                max(candles[s].high for s in slots),
                min(candles[s].low for s in slots),
                sum((turnover[s] for s in slots), ZERO),
                sum(candles[s].volume > 0 for s in slots),
                tuple(
                    (s, *payments[s]) for s in range(t, t + STEP, HOUR) if s in payments
                ),
            )
    return result


class SpotHistory(NamedTuple):
    """Hold an immutable slice of the archive and complete public market frames."""

    seed: SimpleNamespace | None
    frames: dict[int, Frame]

    def signals(self, module: ModuleType, day: int) -> tuple[dict, list, list]:
        """Run the upload's own rankings through the decision midnight only."""
        import numpy as np

        if day % DAY or not self.frames or day > max(self.frames):
            raise ValueError("Expected a completed Gate signal day")
        start = day - LOOKBACK
        split = min(day, min(self.frames) - STEP)
        inputs = {}

        for key, field in (
            ("sc", "spot"),
            ("sv", "spot_volume"),
            ("c", "close"),
            ("v", "volume"),
            ("active", "active"),
            ("rate", "rate"),
        ):
            parts = []

            if start < split:
                if (
                    self.seed is None
                    or start < self.seed.start
                    or split > self.seed.end
                ):
                    raise ValueError("Incomplete archived Gate signal history")
                a = (start - self.seed.start) // STEP
                b = (split - self.seed.start) // STEP
                parts.append(getattr(self.seed, key)[a:b])

            if split < day:
                parts.append(
                    np.array(
                        [
                            [
                                getattr(self.frames[t][asset], field)
                                for asset in module.NAMES
                            ]
                            for t in range(max(start, split) + STEP, day + 1, STEP)
                        ],
                        dtype=float,
                    )
                )
            inputs[key] = np.concatenate(parts)

        features, weights = module.inputs(SimpleNamespace(**inputs))
        order = module.ranked(features, module.HEDGE_RULE)[-1]

        if not np.isfinite(weights[-1]).all() or not all(
            np.isfinite(values[-1]).all() for values in features.values()
        ):
            raise ValueError("Invalid Gate spread signal")

        return (
            {key: rows[-1] for key, rows in features.items()},
            list(order),
            list(weights[-1]),
        )


class SpotFeed:
    """Cache verified public pages once for all six accounts on one dashboard."""

    def __init__(self, gate: GateRest) -> None:
        self.gate = gate
        self.lock = asyncio.Lock()
        self.seed = None
        self.recent: dict[str, dict[int, Observation]] = {}

    async def history(self, module: ModuleType, end: int, after: int) -> SpotHistory:
        """Return synchronized observations keyed by the exclusive close second."""
        if end % STEP or end * 1000 > current_ms() or after % STEP or after > end:
            raise ValueError("Expected a closed Gate four-hour interval")
        start = end // DAY * DAY - LOOKBACK
        if after and after < start:
            raise ValueError(
                "Shadow interruption exceeds the Gate signal history window"
            )
        split = max(start, min(module.END, end - STEP))
        if after:
            split = min(split, after)
        async with self.lock:
            if start < split and self.seed is None:
                self.seed = await asyncio.to_thread(module.fetch)
            slots = asyncio.Semaphore(4)

            async def update(asset: str) -> None:
                async with slots:
                    cache = self.recent.setdefault(asset, {})
                    for old in [t for t in cache if t <= start]:
                        del cache[old]
                    left = split
                    while left < end:
                        if left + STEP in cache:
                            left += STEP
                            continue
                        # Leave the request below Gate's 2,000 five-minute bar limit
                        right = min(left + (2000 * FIVE // STEP) * STEP, end)
                        cache.update(
                            await _observations(self.gate, f"{asset}_USDT", left, right)
                        )
                        left = right

            results = await asyncio.gather(
                *(update(asset) for asset in module.NAMES), return_exceptions=True
            )

            for result in results:
                if isinstance(result, BaseException):
                    raise result
            frames = {
                t: {name: self.recent[name][t] for name in module.NAMES}
                for t in range(split + STEP, end + 1, STEP)
            }
            return SpotHistory(self.seed, frames)
