"""Assemble Gate options for the shared BTC/ETH paper signal."""

import asyncio
import math
import time
from collections.abc import Iterable
from contextlib import aclosing
from datetime import date
from decimal import Decimal
from typing import NamedTuple

import httpx
from nautilus_trader.model import (
    FIXED_PRECISION,
    CryptoOption,
    InstrumentId,
    OptionGreeks,
    OptionKind,
    QuoteTick,
)

from .gate import GateError, GateRest, number, option_messages
from .instruments import as_price, as_quantity, instrument_id, make_instrument
from .pair_markets import DAY, STEP, market_number
from .products import GateProduct

NS = 1_000_000_000
UNDERLYINGS = ("BTC_USDT", "ETH_USDT")


class _TickerMark(NamedTuple):
    instrument_id: InstrumentId
    mark_iv: float
    delta: float | None
    ts_event: int
    ts_init: int


def _window(day: int, event: int, receipt: int) -> bool:
    return (day - 60) * NS <= event <= day * NS and event <= receipt < (day + STEP) * NS


def _ticker_times(
    day: int, book: int, book_receipt: int, event: int, receipt: int
) -> bool:
    # The publication second can include later quotes, including after midnight.
    return (
        book % 1_000_000 == 0
        and event % NS == 0
        and book // NS <= event // NS < day
        and book_receipt <= receipt
    )


def _expiry(day: int, option: CryptoOption) -> int:
    expiry, ns = divmod(option.expiration_ns, NS)
    if ns or expiry % DAY != 8 * 3600 or not 3 <= (expiry - day) // DAY <= 10:
        raise ValueError("Expected Gate expiry in 3 to 10 days at 08:00 UTC")
    return expiry


def native_snapshot(
    day: int, observations: Iterable[tuple[CryptoOption, QuoteTick, OptionGreeks]]
) -> dict:
    """Freeze complete native quote and Greek pairs, keeping both clocks for audit."""
    return _snapshot(day, observations, greek_clock="event")


def _snapshot(
    day: int,
    observations: Iterable[tuple[CryptoOption, QuoteTick, OptionGreeks | _TickerMark]],
    *,
    greek_clock: str,
) -> dict:
    if type(day) is not int or day <= 0 or day % DAY:
        raise ValueError("Expected UTC midnight in seconds")
    rows = []
    depth_only = False

    for instrument, quote, greeks in observations:
        name = str(instrument.raw_symbol)
        key = instrument_id(GateProduct.OPTIONS, name)

        if (
            key != instrument.id
            or key != quote.instrument_id
            or key != greeks.instrument_id
        ):
            raise ValueError("Mismatched Gate option IDs")
        underlying, label, strike, side = name.split("-")
        expiry = _expiry(day, instrument)

        if (
            underlying not in UNDERLYINGS
            or str(instrument.underlying) != underlying.removesuffix("_USDT")
            or str(instrument.quote_currency) != "USDT"
            or instrument.strike_currency != instrument.quote_currency
            or instrument.settlement_currency != instrument.quote_currency
            or instrument.is_inverse
            or (instrument.option_kind == OptionKind.CALL) != (side == "C")
            or instrument.strike_price.as_decimal() != Decimal(strike)
            or (date.fromisoformat(label) - date(1970, 1, 1)).days != expiry // DAY
            or instrument.activation_ns > min(quote.ts_event, greeks.ts_event)
        ):
            raise ValueError("Invalid Gate option terms")
        bid, ask = quote.bid_price, quote.ask_price
        sizes = quote.bid_size, quote.ask_size

        if (
            any(p.precision != instrument.price_precision for p in (bid, ask))
            or any(q.precision != instrument.size_precision for q in sizes)
            or any(
                q.as_decimal() % instrument.size_increment.as_decimal() for q in sizes
            )
            or any(
                p.as_decimal() % instrument.price_increment.as_decimal()
                for p in (bid, ask)
            )
        ):
            raise ValueError("Invalid option quote precision or tick")
        rows.append(
            {
                "name": name,
                "asof": min(quote.ts_event, greeks.ts_event) // NS,
                "bid1_price": str(bid),
                "ask1_price": str(ask),
                "bid1_size": str(sizes[0]),
                "ask1_size": str(sizes[1]),
                "mark_iv": greeks.mark_iv,
                "delta": greeks.delta,
                "quote_event_ns": quote.ts_event,
                "quote_receipt_ns": quote.ts_init,
                "greeks_event_ns": greeks.ts_event,
                "greeks_receipt_ns": greeks.ts_init,
            }
        )

        if greek_clock == "ticker_publication" and greeks.delta is None:
            del rows[-1]["delta"]
            depth_only = True

    validate_option_rows(
        day, rows, greek_clock=greek_clock, require_delta=not depth_only
    )
    result = {"time": day, "options": rows, "greek_clock": greek_clock}
    if depth_only:
        result["depth_only"] = True
    return result


def validate_option_rows(
    day: int, rows: list[dict], *, greek_clock: str, require_delta: bool = True
) -> None:
    """Check the chain and clocks, allowing omitted delta only for depth-only signals."""
    if not isinstance(rows, list) or not rows:
        raise ValueError("Expected a nonempty Gate options array")
    size_precision = 0 if greek_clock == "ticker_publication" else FIXED_PRECISION
    seen = set()
    strikes = {}
    expiries = {asset: set() for asset in UNDERLYINGS}

    for row in rows:
        if not isinstance(row, dict) or "name" not in row:
            raise ValueError("Invalid Gate option row")
        GateProduct.OPTIONS.validate(row["name"])
        asset, label, strike, side = row["name"].split("-")
        expiry = (date.fromisoformat(label) - date(1970, 1, 1)).days * DAY + 8 * 3600
        strike_price = market_number(strike)

        if (
            asset not in UNDERLYINGS
            or strike_price is None
            or strike_price <= 0
            or not 3 <= (expiry - day) // DAY <= 10
        ):
            raise ValueError("Invalid Gate option terms")
        identity = asset, expiry, strike_price, side
        # Both readers index strikes by float. Reject collisions without rounding the wire values.
        lookup = asset, expiry, float(strike_price)
        if identity in seen or strikes.setdefault(lookup, strike_price) != strike_price:
            raise ValueError("Duplicate option contract")
        seen.add(identity)
        expiries[asset].add(expiry)

        for source in ("quote", "greeks"):
            event, receipt = row[f"{source}_event_ns"], row[f"{source}_receipt_ns"]

            if (
                type(event) is not int
                or type(receipt) is not int
                or not _window(day, event, receipt)
            ):
                raise ValueError(
                    "Option event or receipt outside the UTC signal window"
                )

        if greek_clock == "ticker_publication" and not _ticker_times(
            day,
            row["quote_event_ns"],
            row["quote_receipt_ns"],
            row["greeks_event_ns"],
            row["greeks_receipt_ns"],
        ):
            raise ValueError("Inconsistent Gate book and ticker timestamps")

        top = _top(row, ("bid1_price", "ask1_price", "bid1_size", "ask1_size"))

        if (
            type(row.get("asof")) is not int
            or row["asof"] != min(row["quote_event_ns"], row["greeks_event_ns"]) // NS
            or top is None
            or _iv_delta(row, require_delta=require_delta) is None
        ):
            raise ValueError("Invalid option quote or Greeks")

        # Saved rows omit the individual tick, but each value must still fit a QuoteTick
        bid, ask, bids, asks = top
        as_price(bid, FIXED_PRECISION)
        as_price(ask, FIXED_PRECISION)
        as_quantity(bids, size_precision)
        as_quantity(asks, size_precision)
    common = set.intersection(*expiries.values())
    if not common:
        raise ValueError("No common BTC and ETH option expiry")
    # The plugins pick the nearest week before looking for matching call and put strikes
    selected = min(common, key=lambda t: abs(t - day - 7 * DAY))
    paired = {
        asset
        for asset, expiry, strike, side in seen
        if expiry == selected and side == "C" and (asset, expiry, strike, "P") in seen
    }

    if paired != set(UNDERLYINGS):
        raise ValueError("Incomplete option chain for BTC and ETH")


def _iv_delta(row: dict, *, require_delta: bool) -> tuple[float, float | None] | None:
    iv = market_number(row.get("mark_iv"))
    if iv is None or not 0 < float(iv) < 10:
        return None

    if require_delta is False and "delta" not in row:
        return float(iv), None
    delta = market_number(row.get("delta"))
    if delta is None or not (
        0 <= delta <= 1 if row["name"].endswith("-C") else -1 <= delta <= 0
    ):
        return None
    return float(iv), float(delta)


def _top(row: dict, fields: tuple[str, ...]) -> tuple[Decimal, ...] | None:
    values = [market_number(row.get(k)) for k in fields]
    if any(x is None for x in values):
        return None
    bid, ask, bids, asks = values
    bids, asks = bids.copy_abs(), asks.copy_abs()
    if not 0 < bid <= ask or min(bids, asks) < 1:
        return None
    return bid, ask, bids, asks


class GateOptionWindow:
    """Match timestamped top-of-book updates to Gate's whole-second ticker publications."""

    def __init__(self, day: int, contracts: Iterable[dict]) -> None:
        self.day = day
        self.instruments: dict[str, CryptoOption] = {}
        self.books = {}
        self.seen = set()
        self.pairs = {}
        identities = set()
        active_assets = set()

        for spec in contracts:
            active = spec.get("is_active")
            if type(active) is not bool:
                raise ValueError("Expected a boolean is_active for each Gate option")

            name = spec.get("name")
            GateProduct.OPTIONS.validate(name)
            asset, label, strike, side = name.split("-")
            identity = asset, label, Decimal(strike), side
            if identity in identities:
                raise ValueError("Duplicate Gate option definition")
            identities.add(identity)

            if not active:
                continue
            option = make_instrument(spec, product=GateProduct.OPTIONS)
            expiry = option.expiration_ns // NS
            if not 3 <= (expiry - day) // DAY <= 10:
                continue

            _expiry(day, option)
            active_assets.add(asset)
            self.instruments[name] = option

        if active_assets != set(UNDERLYINGS):
            raise ValueError("Missing active Gate chain for BTC or ETH")

    def observe(self, channel: str, row: dict, published: int, receipt: int) -> None:
        """Keep the newest matching observation for each active instrument."""
        book = channel == "options.book_ticker"
        name = row.get("s" if book else "name")
        if not isinstance(name, str) or name not in self.instruments:
            raise ValueError("Unexpected Gate option contract")

        if book:
            stamp = row.get("t")
            if type(stamp) is not int or not _window(
                self.day, stamp * 1_000_000, receipt
            ):
                return

            if name not in self.books or self.books[name][0] < stamp:
                self.books[name] = stamp, receipt, _top(row, ("b", "a", "B", "A"))
            return

        # A publication stamped 00:00:00 can include up to a second of post-cutoff data
        event = published * NS
        if published >= self.day or not _window(self.day, event, receipt):
            return
        self.seen.add(name)
        if name not in self.books:
            return
        stamp, received, top = self.books[name]
        if top is None or not _ticker_times(
            self.day, stamp * 1_000_000, received, event, receipt
        ):
            return

        if top != _top(row, ("bid1_price", "ask1_price", "bid1_size", "ask1_size")):
            return
        instrument = self.instruments[name]
        bid, ask, bids, asks = top
        iv_delta = _iv_delta(row, require_delta=False)
        if iv_delta is None:
            return
        iv, delta = iv_delta

        quote = QuoteTick(
            instrument.id,
            as_price(bid, instrument.price_precision),
            as_price(ask, instrument.price_precision),
            as_quantity(bids, instrument.size_precision),
            as_quantity(asks, instrument.size_precision),
            stamp * 1_000_000,
            received,
        )

        # OptionGreeks requires all three sensitivities even though neither signal uses them
        values = [number(row.get(key)) for key in ("gamma", "theta", "vega")]

        if delta is None or any(
            v is None or not math.isfinite(float(v)) for v in values
        ):
            greeks = _TickerMark(instrument.id, iv, delta, event, receipt)
        else:
            gamma, theta, vega = map(float, values)

            greeks = OptionGreeks(
                instrument.id,
                delta=delta,
                gamma=gamma,
                theta=theta,
                vega=vega,
                mark_iv=iv,
                ts_event=event,
                ts_init=receipt,
            )

        if name not in self.pairs or event > self.pairs[name][2].ts_event:
            self.pairs[name] = instrument, quote, greeks

    def snapshot(self) -> dict:
        """Require coverage of the subscribed chain before filtering unpaired contracts."""
        missing = len(self.instruments) - len(self.seen)
        if missing:
            raise ValueError(f"Incomplete Gate ticker coverage ({missing} missing)")
        snapshot = _snapshot(
            self.day,
            (self.pairs[name] for name in self.instruments if name in self.pairs),
            greek_clock="ticker_publication",
        )
        snapshot["rejected"] = len(self.seen) - len(self.pairs)
        return snapshot


async def capture_options(client: httpx.AsyncClient, day: int) -> dict:
    """Rediscover active strikes and freeze the minute ending at UTC midnight."""
    gate = GateRest(client)
    contracts = []

    for asset in UNDERLYINGS:
        rows = await gate.instruments(GateProduct.OPTIONS, underlying=asset)
        if not rows or any(row.get("underlying") != asset for row in rows):
            raise GateError(f"Incomplete or mismatched chain for {asset}")
        contracts.extend(rows)
    window = GateOptionWindow(day, contracts)
    deadline = asyncio.timeout(max(0, day + 2 - time.time()))
    try:
        async with (
            aclosing(option_messages(tuple(window.instruments))) as messages,
            deadline,
        ):
            async for update in messages:
                window.observe(*update)
    except TimeoutError:
        if not deadline.expired():
            raise
    return window.snapshot()
