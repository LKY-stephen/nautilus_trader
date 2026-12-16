"""Define historical study periods and read the optional local public archive."""

import gzip
import json
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from decimal import Decimal
from itertools import pairwise
from pathlib import Path

from .backtest import STEP as FIVE_MINUTES
from .backtest import Candle
from .gate import FUNDING_CLOCK_SKEW, GateError
from .portfolio import DAY, HOUR, MarketBar

MARKET = Path(__file__).resolve().parents[1] / "shared_data" / "market"
END = int(datetime(2026, 12, 14, tzinfo=UTC).timestamp())
SCENARIOS = {
    "1y": ("1 year", END - 365 * DAY),
    "2y": ("2 years", END - 730 * DAY),
    "record": (
        "Since BTC ATH",
        int(datetime(2025, 10, 6, 18, 55, tzinfo=UTC).timestamp()),
    ),
    "cycle": (
        "Since BTC cycle low",
        int(datetime(2022, 11, 21, 21, 50, tzinfo=UTC).timestamp()),
    ),
    "crash": (
        "Binance 10/10 · 24h before",
        int(datetime(2025, 10, 9, 21, 15, tzinfo=UTC).timestamp()),
    ),
}


# The compiled strategies can also run on a short, complete archive. Keep the
# version 1 study identifiers and dates unchanged for imported strategies.
NATIVE_SCENARIOS = {"14d": ("14 days", END - 14 * DAY), **SCENARIOS}


def archived_funding(
    root: Path, symbol: str, start: int, end: int
) -> tuple[dict, dict]:
    """Return all available Gate funding and mark observations, including partial windows."""
    filename = symbol.replace("_", "") + ".json.gz"
    rates, marks = {}, {}
    for field, values in (("settlements", rates), ("marks", marks)):
        group = "funding" if field == "settlements" else field
        files = sorted((root / field).glob(f"*/{filename}"))
        for folder in (root / "hourly_rl", root / "hourly_rl" / "risk" / "cycle"):
            path = folder / group / filename
            if path.is_file():
                files.append(path)
        for path in files:
            with gzip.open(path) as stream:
                rows = json.load(stream, parse_float=Decimal)
            for row in rows:
                t, value = (row["t"], row["r"]) if isinstance(row, dict) else row
                boundary = t // HOUR * HOUR
                if not start <= boundary < end:
                    continue
                if t % HOUR > (FUNDING_CLOCK_SKEW if field == "settlements" else 0):
                    raise GateError(f"Unexpected {field} timestamp for {symbol}")
                amount = Decimal(value)
                if (
                    not amount.is_finite()
                    or values.setdefault(boundary, amount) != amount
                ):
                    raise GateError(f"Invalid or conflicting {field} for {symbol}")

    return rates, marks


def _settlements(root: Path, symbol: str, start: int, end: int, interval: int) -> dict:
    rates, marks = archived_funding(root, symbol, start, end)
    times = sorted(rates)
    if (
        not times
        or any(b - a > interval for a, b in pairwise([start, *times, end]))
        or any(marks.get(t, 0) <= 0 for t in times)
    ):
        raise GateError(f"Incomplete funding or mark history for {symbol}")
    return {t: (rates[t], marks[t]) for t in times}


def archived_candles(
    root: Path,
    symbol: str,
    start: int,
    end: int,
) -> Iterator[tuple[int, MarketBar]]:
    """Read available five-minute candles, retaining zero volume as an observation."""
    previous = start - FIVE_MINUTES
    months = {
        datetime.fromtimestamp(t, UTC).strftime("%Y%m")
        for t in range(start // DAY * DAY, end, DAY)
    }
    for month in sorted(months):
        path = root / "positioning" / "gate" / month / f"{symbol}.gz"
        if not path.is_file():
            continue
        with gzip.open(path, "rt", encoding="utf-8") as stream:
            for line in stream:
                ts, v, c, h, low, o = line.strip().split(",")
                t = int(ts)
                if not start <= t < end:
                    continue
                if t <= previous or t % FIVE_MINUTES:
                    raise GateError(f"Invalid candle time for {symbol} at {t}")
                previous = t
                yield t, candle(symbol, t, o, h, low, c, v)


def candle(symbol: str, t: int, o: str, h: str, low: str, c: str, v: str) -> MarketBar:
    """Validate the same price and volume constraints for archive and public data."""
    opening, high, bottom, close, volume = map(Decimal, (o, h, low, c, v))
    if (
        not all(x.is_finite() for x in (opening, high, bottom, close, volume))
        or not 0 < bottom <= min(opening, close) <= max(opening, close) <= high
        or volume < 0
    ):
        raise GateError(f"Invalid candle for {symbol} at {t}")
    return MarketBar(opening, close, high, bottom, volume)


def aggregate(
    rows: Iterable[tuple[int, MarketBar]],
    step: int,
) -> dict[int, MarketBar]:
    """Aggregate only contiguous, traded candles aligned to UTC interval boundaries."""
    bars = {}
    bucket = []
    previous = None
    for t, bar in rows:
        if t % step == 0 or previous is None or t != previous + FIVE_MINUTES:
            bucket.clear()
        previous = t
        if not bar.volume:
            bucket.clear()
            continue
        if step == FIVE_MINUTES:
            bars[t] = bar
            continue
        bucket.append(bar)
        if len(bucket) == step // FIVE_MINUTES:
            bars[t + FIVE_MINUTES - step] = MarketBar(
                bucket[0].open,
                bar.close,
                max(b.high for b in bucket),
                min(b.low for b in bucket),
                sum(b.volume for b in bucket),
            )
    return bars


def _bars(root: Path, symbol: str, start: int, end: int, step: int) -> dict:
    bars = aggregate(archived_candles(root, symbol, start, end), step)
    if end - step not in bars:
        raise GateError(f"Missing final candle for {symbol}")
    if step == FIVE_MINUTES:
        return {t: Candle(t, b.open, b.high, b.low, b.close) for t, b in bars.items()}
    return bars
