"""Read traded Gate closes from the published research database."""

from decimal import Decimal

from .market_db import connect

INTERVAL = 300
HOUR = 3600


def trade_closes(symbol: str, hour: int) -> tuple[Decimal | None, ...]:
    """Return twelve close prices, leaving empty five-minute periods unpriced."""
    if hour % HOUR or not symbol.isalnum():
        raise ValueError("Expected a Gate token and UTC hour")

    with connect() as db:
        candles = dict(
            db.execute(
                """SELECT t,close FROM candles
                WHERE venue='gate' AND symbol=? AND t>=? AND t<?
                  AND reported AND NOT synthetic AND volume>0""",
                [f"{symbol}_USDT", hour, hour + HOUR],
            ).fetchall(),
        )
    return tuple(candles.get(t) for t in range(hour, hour + HOUR, INTERVAL))
