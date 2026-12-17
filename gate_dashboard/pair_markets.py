"""Read public perpetual prices and settled funding for BTC/ETH paper accounts."""

from decimal import Decimal, DecimalException, Inexact, localcontext

import httpx

from .gate import INTERVALS, GateRest, current_ms, number

SYMBOLS = ("BTCUSDT", "ETHUSDT")
BINANCE = "https://fapi.binance.com/fapi/v1"
DAY = 86_400
STEP = INTERVALS["5m"]
FUNDING_INTERVAL = 8 * INTERVALS["1h"]
FUNDING_SKEW_MS = 10_000


def _check_day(day: int, delay: int = 0) -> None:
    if type(day) is not int or day <= 0 or day % DAY:
        raise ValueError("Expected UTC midnight in epoch seconds")

    if current_ms() < (day + delay) * 1000:
        raise ValueError("The requested perpetual candle has not closed")


def market_number(value: object) -> Decimal | None:
    """Keep the numerical range accepted by all three paper readers."""
    amount = number(value)

    if (
        amount is None
        or amount.copy_abs() > 10**15
        or (amount and amount.copy_abs() < Decimal("1e-30"))
    ):
        return None
    return amount


def _amount(value: object) -> Decimal:
    amount = market_number(value)
    if amount is None:
        raise ValueError("Invalid BTC/ETH market observation")
    return amount


def _close(symbol: str, values: list) -> str:
    opening, high, low, close, volume = map(_amount, values)
    if not 0 < low <= min(opening, close) <= max(opening, close) <= high or volume <= 0:
        raise ValueError(f"Invalid or untraded five-minute candle for {symbol}")
    return format(close, "f")


def _price(value: object) -> Decimal:
    price = _amount(value)
    if price <= 0:
        raise ValueError("Expected a positive BTC/ETH price")
    return price


async def _binance(
    client: httpx.AsyncClient, path: str, symbol: str, **params: int | str
) -> list:
    response = await client.get(
        f"{BINANCE}/{path}",
        params={"symbol": symbol, **params},
        follow_redirects=False,
    )
    response.raise_for_status()
    rows = response.json(parse_float=Decimal)
    if not isinstance(rows, list) or not rows:
        raise ValueError(f"Invalid Binance {path} response for {symbol}")
    return rows


async def _binance_closes(client: httpx.AsyncClient, start: int) -> dict[str, str]:
    first = start * 1000
    last = (start + STEP) * 1000 - 1
    prices = {}

    for symbol in SYMBOLS:
        rows = await _binance(
            client, "klines", symbol, interval="5m", startTime=first, endTime=last
        )

        if (
            len(rows) != 1
            or not isinstance(rows[0], list)
            or len(rows[0]) < 7
            or type(rows[0][0]) is not int
            or type(rows[0][6]) is not int
            or rows[0][0] != first
            or rows[0][6] != last
        ):
            raise ValueError(f"Expected one complete Binance candle for {symbol}")
        prices[symbol] = _close(symbol, rows[0][1:6])
    return prices


async def binance_reference(client: httpx.AsyncClient, day: int) -> dict[str, str]:
    """Return the Binance perpetual closes at UTC midnight for sizing."""
    _check_day(day)
    return await _binance_closes(client, day - STEP)


async def gate_reference(client: httpx.AsyncClient, day: int) -> dict[str, str]:
    """Return the Gate perpetual closes at UTC midnight for strike selection."""
    _check_day(day)
    gate = GateRest(client)
    prices = {}

    for symbol in SYMBOLS:
        contract = symbol.removesuffix("USDT") + "_USDT"
        rows = await gate.historical_candles(contract, "5m", day - STEP, day)
        if (
            not isinstance(rows, list)
            or len(rows) != 1
            or not isinstance(rows[0], dict)
            or type(rows[0].get("t")) is not int
            or rows[0]["t"] != day - STEP
            or rows[0].get("contract", contract) != contract
        ):
            raise ValueError(f"Expected one complete Gate candle for {contract}")
        prices[symbol] = _close(contract, [rows[0].get(k) for k in "ohlcv"])
    return prices


def _rate(value: object, symbol: str) -> Decimal:
    rate = _amount(value)
    # The version 1 funding reader checks the bounds after conversion to float
    if not -1 < float(rate) < 1:
        raise ValueError(f"Expected a fractional funding rate for {symbol}")
    return rate


async def _funding(
    client: httpx.AsyncClient, symbol: str, times: range
) -> dict[int, tuple[Decimal, object]]:
    # Binance can timestamp the midnight settlement a few milliseconds after midnight
    rows = await _binance(
        client,
        "fundingRate",
        symbol,
        startTime=times[0] * 1000 - FUNDING_SKEW_MS,
        endTime=times[-1] * 1000 + FUNDING_SKEW_MS,
        limit=len(times) + 1,
    )
    events = {}

    for row in rows:
        if not isinstance(row, dict) or row.get("symbol") != symbol:
            raise ValueError(f"Expected Binance funding for {symbol}")
        stamp = row.get("fundingTime")
        if type(stamp) is not int:
            raise ValueError(f"Invalid Binance funding timestamp for {symbol}")
        slot = (stamp + FUNDING_SKEW_MS) // (FUNDING_INTERVAL * 1000)
        boundary = slot * FUNDING_INTERVAL

        if (
            boundary not in times
            or abs(stamp - boundary * 1000) > FUNDING_SKEW_MS
            or boundary in events
        ):
            raise ValueError(
                f"Unexpected or duplicate Binance funding time for {symbol}"
            )
        events[boundary] = _rate(row.get("fundingRate"), symbol), row.get("markPrice")

    if len(events) != len(times):
        raise ValueError(f"Incomplete Binance funding history for {symbol}")
    return events


def reference_prices(reference: dict) -> dict[str, str]:
    """Validate the two perpetual closes in a reference or fill."""
    if not isinstance(reference, dict) or reference.keys() != set(SYMBOLS):
        raise ValueError("Expected BTCUSDT and ETHUSDT reference prices")
    return {s: format(_price(reference[s]), "f") for s in SYMBOLS}


def validate_rates(day: int, rates: list[dict]) -> None:
    """Verify the prior week of saved funding before reporting a completed signal."""
    times = range(day - 7 * DAY, day, FUNDING_INTERVAL)
    if not isinstance(rates, list) or len(rates) != len(times):
        raise ValueError("Incomplete week of Binance funding")

    for row, stamp in zip(rates, times, strict=True):
        if (
            not isinstance(row, dict)
            or type(row.get("time")) is not int
            or row["time"] != stamp
        ):
            raise ValueError("Invalid Binance funding date")

        for symbol in SYMBOLS:
            _rate(row.get(symbol), symbol)


def validate_settlement(row: dict, day: int) -> None:
    """Check an existing daily file before advancing the settlement cursor."""
    if (
        not isinstance(row, dict)
        or type(row.get("time")) is not int
        or row["time"] != day
    ):
        raise ValueError("Invalid BTC/ETH settlement date")
    reference_prices(row["fill"])
    cash = row["cash"]
    if not isinstance(cash, dict) or cash.keys() != set(SYMBOLS):
        raise ValueError("Expected BTCUSDT and ETHUSDT funding cash")

    for amount in cash.values():
        _amount(amount)


async def funding_signal(
    client: httpx.AsyncClient, day: int, reference: dict[str, str]
) -> dict:
    """Return the 21 settled Binance rates strictly before the decision."""
    _check_day(day)
    prices = reference_prices(reference)
    times = range(day - 7 * DAY, day, FUNDING_INTERVAL)
    rates: list[dict] = [{"time": t} for t in times]
    for symbol in SYMBOLS:
        events = await _funding(client, symbol, times)
        for row in rates:
            rate, _ = events[row["time"]]
            row[symbol] = format(rate, "f") if rate else "0"
    return {"time": day, "reference": prices, "rates": rates}


async def settlement(client: httpx.AsyncClient, day: int) -> dict:
    """Return the 00:05 trade closes and signed cash per unit through midnight."""
    _check_day(day, STEP)
    fill = await _binance_closes(client, day)
    times = range(day - DAY + FUNDING_INTERVAL, day + 1, FUNDING_INTERVAL)
    cash = {}

    for symbol in SYMBOLS:
        events = await _funding(client, symbol, times)
        try:
            with localcontext() as context:
                context.prec = 100
                context.traps[Inexact] = True
                total = sum(rate * _price(mark) for rate, mark in events.values())
        except DecimalException as e:
            raise ValueError(f"Inexact Binance funding cash for {symbol}") from e
        cash[symbol] = format(_amount(total), "f") if total else "0"
    return {"time": day, "fill": fill, "cash": cash}
