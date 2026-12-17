"""Gate API v4 product names and instrument identifiers."""

import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation, localcontext
from enum import StrEnum


class GateProduct(StrEnum):
    FUTURES = "futures"
    DELIVERY = "delivery"
    OPTIONS = "options"
    STOCK_OPTIONS = "stock_options"
    TRADFI = "tradfi"
    TRADFI_SPOT = "tradfi_spot"

    @property
    def path(self) -> str:
        if self == GateProduct.TRADFI_SPOT:
            return "/stock"
        if self in (GateProduct.DELIVERY, GateProduct.FUTURES):
            return f"/{self}/usdt"
        return f"/{self}"

    @property
    def price_only(self) -> bool:
        return self in (
            GateProduct.TRADFI,
            GateProduct.TRADFI_SPOT,
            GateProduct.STOCK_OPTIONS,
        )

    def validate(self, symbol: str) -> None:
        if not isinstance(symbol, str) or not _SYMBOLS[self].fullmatch(symbol):
            raise ValueError(f"Invalid Gate {self} symbol")

    def underlying(self, symbol: str) -> str:
        self.validate(symbol)
        if self == GateProduct.STOCK_OPTIONS:
            return symbol[:-15]
        if self == GateProduct.OPTIONS:
            return symbol.partition("-")[0]
        if self == GateProduct.DELIVERY:
            return symbol.rpartition("_")[0]
        raise ValueError(f"Gate {self} has no contract underlying")


_TICKER = r"[A-Za-z0-9][A-Za-z0-9._-]{0,47}"
_SYMBOLS = {
    GateProduct.FUTURES: re.compile(r"[A-Z0-9\u4e00-\u9fff]{1,64}_(?:USDT|USD1)"),
    GateProduct.DELIVERY: re.compile(r"[A-Z0-9]{1,64}_USDT_[0-9]{8}"),
    GateProduct.OPTIONS: re.compile(
        r"[A-Z0-9]{1,64}_USDT-[0-9]{8}-[0-9]{1,16}(?:\.[0-9]{1,16})?-[CP]"
    ),
    GateProduct.STOCK_OPTIONS: re.compile(_TICKER + r"[0-9]{6}[CP][0-9]{8}"),
    GateProduct.TRADFI: re.compile(_TICKER),
    GateProduct.TRADFI_SPOT: re.compile(_TICKER),
}


def positive(row: dict, key: str, *, allow_zero: bool = False) -> Decimal:
    try:
        value = Decimal(str(row.get(key)))
    except InvalidOperation as e:
        raise ValueError(f"Invalid Gate {key}") from e
    if allow_zero and value.is_zero():
        return value
    if (
        not value.is_finite()
        or not 0 < value < Decimal("1e19")
        or value < Decimal("1e-16")
    ):
        raise ValueError(f"Invalid Gate {key}")
    return value


def price_tick(row: dict) -> Decimal:
    precision = row.get("price_precision")
    if type(precision) is not int or not 0 <= precision <= 16:
        raise ValueError("Invalid Gate price precision")
    return Decimal(1).scaleb(-precision)


@dataclass(frozen=True)
class GateTerms:
    tick: Decimal
    step: Decimal
    minimum: Decimal
    maximum: Decimal
    multiplier: Decimal
    min_notional: Decimal

    @classmethod
    def from_spec(cls, product: GateProduct, row: dict) -> "GateTerms":
        min_notional = Decimal(0)
        if product == GateProduct.STOCK_OPTIONS:
            symbol = row["symbol"]
            expiry = date.fromisoformat(row["expiration_date"])
            if (
                row.get("exchange") != "us"
                or row.get("underlying") != product.underlying(symbol)
                or expiry.strftime("%y%m%d") != symbol[-15:-9]
                or row.get("option_type") != ("call" if symbol[-9] == "C" else "put")
                or positive(row, "strike_price") != Decimal(symbol[-8:]).scaleb(-3)
            ):
                raise ValueError(
                    "Gate stock option terms disagree with the contract symbol"
                )
        elif product == GateProduct.OPTIONS:
            symbol = row["name"]
            underlying = product.underlying(symbol)
            _, expiry, strike, side = symbol.split("-")
            expiry_day = (date.fromisoformat(expiry) - date(1970, 1, 1)).days
            if (
                row.get("underlying") != underlying
                or row.get("is_call") is not (side == "C")
                or positive(row, "expiration_time") // 86400 != expiry_day
                or (
                    "strike_price" in row
                    and positive(row, "strike_price") != Decimal(strike)
                )
            ):
                raise ValueError(
                    "Gate crypto option terms disagree with the contract symbol"
                )
        elif product == GateProduct.TRADFI_SPOT and "min_order_amount" in row:
            min_notional = positive(row, "min_order_amount", allow_zero=True)

        if product.price_only:
            tick = price_tick(row)
            minimum = positive(row, "min_order_volume")
            maximum = positive(row, "max_order_volume")
            if product == GateProduct.TRADFI:
                multiplier = positive(row, "contract_volume")
                step = minimum
            else:
                step = positive(row, "step_order_volume")
                multiplier = (
                    positive(row, "multiplier")
                    if product == GateProduct.STOCK_OPTIONS
                    else Decimal(1)
                )
        else:
            tick = positive(row, "order_price_round")
            minimum = positive(row, "order_size_min")
            maximum = positive(row, "order_size_max")
            multiplier = positive(
                row,
                "multiplier" if product == GateProduct.OPTIONS else "quanto_multiplier",
            )
            if row.get("type", "direct") != "direct":
                raise ValueError("Only direct Gate contracts are supported")

            # Gate reports a minimum and decimal capability, but no perpetual size step
            precision = (
                max(0, -minimum.normalize().as_tuple().exponent)
                if product == GateProduct.FUTURES and row.get("enable_decimal") is True
                else 0
            )
            step = Decimal(1).scaleb(-precision)

        if maximum < minimum or minimum % step:
            raise ValueError("Invalid Gate quantity limits")
        return cls(tick, step, minimum, maximum, multiplier, min_notional)

    def check_order(
        self,
        size: Decimal,
        price: Decimal,
        max_notional: Decimal,
        *,
        cap_price: Decimal,
    ) -> None:
        with localcontext() as context:
            context.prec = 110
            if (
                not all(
                    value.is_finite()
                    for value in (size, price, max_notional, cap_price)
                )
                or not self.minimum <= abs(size) <= self.maximum
                or not self.tick <= price <= cap_price < Decimal("1e19")
                or abs(size) % self.step
                or price % self.tick
                or abs(size) * self.multiplier * price < self.min_notional
                or abs(size) * self.multiplier * cap_price > max_notional
            ):
                raise ValueError(
                    "Order exceeds Gate instrument constraints or its notional cap"
                )
