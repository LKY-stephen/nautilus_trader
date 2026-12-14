"""Read only closed, traded Gate five-minute candles from the shared public archives."""

import gzip
from datetime import UTC
from datetime import datetime
from decimal import Decimal
from functools import lru_cache

from .binance_gate import POSITION


INTERVAL = 300
HOUR = 3600


@lru_cache(maxsize=256)
def _closes(symbol: str, month: str) -> dict[int, Decimal]:
    path = POSITION / "gate" / month / f"{symbol}_USDT.gz"
    prices = {}

    for raw in gzip.decompress(path.read_bytes()).splitlines():
        timestamp, size, close, _ = raw.split(b",", 3)
        t = int(timestamp)
        volume = Decimal(size.decode())
        if not volume.is_finite() or volume < 0:
            raise ValueError(f"Invalid Gate volume for {symbol} at {t}")

        if not volume:
            continue
        price = Decimal(close.decode())
        if not price.is_finite() or price <= 0 or t % INTERVAL or t in prices:
            raise ValueError(f"Invalid Gate candle for {symbol} at {t}")
        prices[t] = price
    return prices


@lru_cache(maxsize=160_000)
def trade_closes(symbol: str, hour: int) -> tuple[Decimal | None, ...]:
    """Return twelve close prices, leaving empty five-minute periods unpriced."""
    if hour % HOUR or not symbol.isalnum():
        raise ValueError("Expected a Gate token and UTC hour")
    candles = _closes(symbol, datetime.fromtimestamp(hour, UTC).strftime("%Y%m"))
    return tuple(candles.get(t) for t in range(hour, hour + HOUR, INTERVAL))
