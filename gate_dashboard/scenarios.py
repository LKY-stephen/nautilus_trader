"""Define historical study periods and read the optional local public archive."""

import gzip
import json
from collections.abc import Callable, Iterable, Iterator
from datetime import UTC, datetime
from decimal import Decimal
from functools import lru_cache
from itertools import pairwise
from pathlib import Path

from .execution import DAY, HOUR, MarketBar
from .gate import FUNDING_CLOCK_SKEW, INTERVALS, GateError, number

FIVE_MINUTES = INTERVALS["5m"]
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


# The paired study's cache_rows names files by Binance root. Their funding
# and marks are already in Gate units. Never infer aliases for other tokens.
_FUNDING_ROOTS = {
    "BONK_USDT": "1000BONK",
    "CHEEMS_USDT": "1000CHEEMS",
    "FLOKI_USDT": "1000FLOKI",
    "LUNC_USDT": "1000LUNC",
    "MOG_USDT": "1000000MOG",
    "PEPE_USDT": "1000PEPE",
    "RATS_USDT": "1000RATS",
    "SATS_USDT": "1000SATS",
    "SHIB_USDT": "1000SHIB",
}


class SettlementTimeError(GateError):
    """A funding record cannot safely be moved back to the scheduled hour."""

    def __init__(self, symbol: str, t: int) -> None:
        super().__init__(f"Unexpected settlements timestamp for {symbol} at {t}")
        self.boundary = t - t % HOUR


def _funding_files(root: Path, filename: str) -> dict[str, list[Path]]:
    hourly = root / "hourly_rl"
    files = {}
    for field, group in (("settlements", "funding"), ("marks", "marks")):
        files[field] = sorted((root / field).glob(f"*/{filename}"))
        for folder in (hourly, hourly / "risk" / "cycle"):
            path = folder / group / filename
            if path.is_file():
                files[field].append(path)
    files["supplement"] = sorted((hourly / "supplement").glob(f"*/{filename}"))
    return files


def archived_funding(
    root: Path,
    symbol: str,
    start: int,
    end: int,
    *,
    previous_boundary: int | None = None,
    verify_delay: Callable[[int, Decimal], None] | None = None,
) -> tuple[dict, dict]:
    """Return all available Gate funding and mark observations, including partial windows."""
    files = _funding_files(root, symbol.replace("_", "") + ".json.gz")
    alias = _FUNDING_ROOTS.get(symbol)
    if alias and not any(files.values()):
        files = _funding_files(root, f"{alias}USDT.json.gz")
        snapshot = root / "gate.json"
        if any(files.values()) and snapshot.is_file():
            contracts = json.loads(snapshot.read_bytes(), parse_float=Decimal)
            if any(row["name"] == f"{alias}_USDT" for row in contracts):
                raise GateError(f"Ambiguous funding archive for {symbol}")

    rates, marks, supplement = {}, {}, {}
    for field, values in (
        ("settlements", rates),
        ("marks", marks),
        ("supplement", supplement),
    ):
        for path in files[field]:
            with gzip.open(path) as stream:
                rows = json.load(stream, parse_float=Decimal)
            if not isinstance(rows, list):
                raise GateError(f"Invalid {field} archive for {symbol}")
            for row in rows:
                if field == "settlements" and isinstance(row, dict):
                    t, value = row.get("t"), row.get("r")
                elif isinstance(row, list) and len(row) == 2:
                    t, value = row
                else:
                    raise GateError(f"Invalid {field} row for {symbol}")
                if type(t) is not int:
                    raise GateError(f"Unexpected {field} timestamp for {symbol}")
                boundary = t // HOUR * HOUR
                # A prior settlement can establish the schedule for unchecked
                # hours. It already happened and cannot be charged in this run.
                previous = (
                    field == "settlements"
                    and boundary == previous_boundary
                    and t < start
                )
                if not previous and not start <= boundary < end:
                    continue
                if field != "settlements" and t % HOUR:
                    raise GateError(f"Unexpected {field} timestamp for {symbol}")
                if field == "supplement" and boundary in marks:
                    continue
                amount = number(value)
                if (
                    amount is None
                    or (field != "settlements" and amount <= 0)
                    or values.setdefault(boundary, amount) != amount
                ):
                    raise GateError(f"Invalid or conflicting {field} for {symbol}")
                if (
                    not previous
                    and field == "settlements"
                    and t % HOUR > FUNDING_CLOCK_SKEW
                ):
                    if verify_delay is None or t % HOUR >= FIVE_MINUTES:
                        raise SettlementTimeError(symbol, t)
                    verify_delay(t, amount)

    marks.update(supplement)
    return rates, marks


def checked_settlements(symbol, start, end, interval, rates, marks):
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


# Multi-year baskets hold millions of bars. Share immutable Decimals for
# recurring price strings without changing their scale or rounding them.
_price = lru_cache(maxsize=65_536)(Decimal)


def candle(symbol: str, t: int, o: str, h: str, low: str, c: str, v: str) -> MarketBar:
    """Validate the same price and volume constraints for archive and public data."""
    opening, high, bottom, close = map(_price, (o, h, low, c))
    volume = Decimal(v)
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
    *,
    include_quiet: bool = False,
) -> dict[int, MarketBar]:
    """Aggregate contiguous UTC intervals, optionally including verified flat candles."""
    bars = {}
    bucket = []
    previous = None
    for t, bar in rows:
        if t % step == 0 or previous is None or t != previous + FIVE_MINUTES:
            bucket.clear()
        previous = t
        if not bar.volume and not include_quiet:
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
