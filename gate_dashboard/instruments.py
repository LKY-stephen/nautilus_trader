"""Map Gate API v4 definitions to Nautilus instruments."""

import time
from datetime import date, datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from zoneinfo import ZoneInfo

from nautilus_trader.model import (
    AssetClass,
    Cfd,
    CryptoFuture,
    CryptoOption,
    CryptoPerpetual,
    Currency,
    Equity,
    InstrumentId,
    OptionContract,
    OptionKind,
    Price,
    Quantity,
    SettlementType,
    Symbol,
    Venue,
)

from .products import GateProduct, GateTerms, positive, price_tick

VENUE = Venue("GATE_IO")
_SUFFIXES = {
    GateProduct.FUTURES: "PERP",
    GateProduct.DELIVERY: "DELIVERY",
    GateProduct.OPTIONS: "OPTION",
    GateProduct.STOCK_OPTIONS: "STOCK-OPTION",
    GateProduct.TRADFI: "CFD",
    GateProduct.TRADFI_SPOT: "STOCK",
}

_CATEGORIES = {
    1: AssetClass.COMMODITY,
    2: AssetClass.EQUITY,
    3: AssetClass.INDEX,
    4: AssetClass.FX,
    5: AssetClass.COMMODITY,
    13: AssetClass.CRYPTOCURRENCY,
}


def instrument_id(product: GateProduct, symbol: str) -> InstrumentId:
    product = GateProduct(product)
    product.validate(symbol)
    return InstrumentId(Symbol(f"{symbol}-{_SUFFIXES[product]}"), VENUE)


def _exact_text(value: Decimal, precision: int | None) -> str:
    if not value.is_finite():
        raise ValueError("Expected a finite Gate amount")
    if precision is None:
        return format(value.normalize(), "f")
    return format(value, f".{precision}f")


def as_quantity(value: Decimal, precision: int | None = None) -> Quantity:
    quantity = Quantity.from_str(_exact_text(value, precision))
    if quantity.as_decimal() != value:
        raise ValueError("Gate quantity exceeds Nautilus precision")
    return quantity


def as_price(value: Decimal, precision: int | None = None) -> Price:
    price = Price.from_str(_exact_text(value, precision))
    if price.as_decimal() != value:
        raise ValueError("Gate price exceeds Nautilus precision")
    return price


def make_instrument(
    spec: dict,
    *,
    product: GateProduct = GateProduct.FUTURES,
    observed_ns: int | None = None,
) -> CryptoPerpetual | CryptoFuture | CryptoOption | OptionContract | Cfd | Equity:
    product = GateProduct(product)
    symbol = spec["symbol" if product.price_only else "name"]
    now = time.time_ns() if observed_ns is None else observed_ns
    common = {
        "instrument_id": instrument_id(product, symbol),
        "raw_symbol": Symbol(symbol),
        "ts_event": now,
        "ts_init": now,
    }
    if product == GateProduct.TRADFI:
        # The public symbol list omits MT5 lot sizes. Model prices per underlying unit
        tick = as_price(price_tick(spec))
        return Cfd(
            **common,
            asset_class=_CATEGORIES.get(
                spec.get("category_id"), AssetClass.ALTERNATIVE
            ),
            quote_currency=Currency.from_str(spec["settlement_currency"]),
            price_precision=tick.precision,
            price_increment=tick,
            size_precision=0,
            size_increment=Quantity.from_str("1"),
        )

    terms = GateTerms.from_spec(product, spec)
    tick = as_price(terms.tick)
    common.update(price_precision=tick.precision, price_increment=tick)
    if product == GateProduct.TRADFI_SPOT:
        # The native Equity model trades whole shares
        minimum = terms.minimum.to_integral_value(rounding=ROUND_CEILING)
        maximum = terms.maximum.to_integral_value(rounding=ROUND_FLOOR)
        if (
            maximum < minimum
            or (terms.step < 1 and 1 % terms.step)
            or (terms.step > 1 and terms.step % 1)
        ):
            raise ValueError("Gate volume step cannot be represented in whole shares")
        return Equity(
            **common,
            currency=Currency.from_str(spec["quote_currency"]),
            isin=spec.get("isin") or None,
            lot_size=as_quantity(max(Decimal(1), terms.step)),
            min_quantity=as_quantity(minimum),
            max_quantity=as_quantity(maximum),
        )

    common.update(
        multiplier=as_quantity(terms.multiplier),
        min_quantity=as_quantity(terms.minimum),
        max_quantity=as_quantity(terms.maximum),
    )
    if product == GateProduct.STOCK_OPTIONS:
        if terms.step % 1:
            raise ValueError("Gate stock option contracts require integer sizes")
        currency = Currency.from_str(spec["quote_currency"])

        # Gate publishes a date only. Use the regular US session close for the model
        expiry = date.fromisoformat(spec["expiration_date"])
        close = datetime(
            expiry.year,
            expiry.month,
            expiry.day,
            16,
            tzinfo=ZoneInfo("America/New_York"),
        )
        return OptionContract(
            **common,
            asset_class=AssetClass.EQUITY,
            underlying=spec["underlying"],
            option_kind=OptionKind.CALL
            if spec["option_type"] == "call"
            else OptionKind.PUT,
            strike_price=as_price(positive(spec, "strike_price")),
            strike_currency=currency,
            quote_currency=currency,
            settlement_currency=currency,
            settlement_type={
                "physical": SettlementType.PHYSICAL,
                "cash": SettlementType.CASH,
            }.get(spec.get("settlement_type")),
            activation_ns=0,
            expiration_ns=int(close.timestamp()) * 1_000_000_000,
            lot_size=as_quantity(terms.step),
        )

    underlying = (
        symbol if product == GateProduct.FUTURES else product.underlying(symbol)
    )
    if spec.get("underlying", underlying) != underlying:
        raise ValueError("Gate contract underlying mismatch")
    base, quote = (Currency.from_str(code) for code in underlying.split("_"))
    # Parquet decoding resolves currency codes through the Nautilus registry.
    Currency.register(base, overwrite=False)
    Currency.register(quote, overwrite=False)
    step = as_quantity(terms.step)
    common.update(
        quote_currency=quote,
        settlement_currency=quote,
        is_inverse=False,
        size_precision=step.precision,
        size_increment=step,
    )
    if product == GateProduct.FUTURES:
        return CryptoPerpetual(**common, base_currency=base)

    expiry_key = "expire_time" if product == GateProduct.DELIVERY else "expiration_time"
    expires = int(positive(spec, expiry_key) * 1_000_000_000)
    activation = (
        int(positive(spec, "create_time") * 1_000_000_000)
        if spec.get("create_time")
        else 0
    )
    if activation >= expires:
        raise ValueError("Invalid Gate contract lifetime")
    common.update(underlying=base, activation_ns=activation, expiration_ns=expires)
    if product == GateProduct.DELIVERY:
        return CryptoFuture(**common)
    _, _, strike, kind = symbol.split("-")
    if Decimal(strike) <= 0:
        raise ValueError("Invalid Gate option strike")
    return CryptoOption(
        **common,
        option_kind=OptionKind.CALL if kind == "C" else OptionKind.PUT,
        strike_price=as_price(Decimal(strike)),
        strike_currency=quote,
    )
