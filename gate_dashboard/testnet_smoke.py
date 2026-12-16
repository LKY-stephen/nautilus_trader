"""Exercise a capped Nautilus order lifecycle and verify Gate testnet closeout."""

import asyncio
from decimal import ROUND_UP, Decimal

import httpx
from nautilus_trader.model import OrderSide, TimeInForce
from nautilus_trader.trading import Strategy, StrategyConfig

from .gate import Credentials, GateError, GateTestnet
from .instruments import instrument_id
from .nautilus_execution import as_price, as_quantity, decimal_field, profile_balance
from .products import GateProduct


class OrderLifecycle(Strategy):
    """Place one resting and one capped IOC order per contract, then close any fill."""

    def __new__(
        cls,
        symbols: tuple[str, ...],
        cap: Decimal,
        finished: asyncio.Event,
        *,
        product: GateProduct = GateProduct.FUTURES,
    ):
        return super().__new__(cls, StrategyConfig(use_uuid_client_order_ids=True))

    def __init__(
        self,
        symbols: tuple[str, ...],
        cap: Decimal,
        finished: asyncio.Event,
        *,
        product: GateProduct = GateProduct.FUTURES,
    ) -> None:
        self.symbols = symbols
        self.product = product
        self.identifiers = {
            symbol: instrument_id(product, symbol) for symbol in symbols
        }
        self.cap = cap
        self.finished = finished
        self.index = 0
        self.stage = "rest"
        self.order = None
        self.outcome = None
        self.exposure = Decimal(0)
        self.close_attempts = 0
        self.original_failure = None
        self.evidence = []

    def on_start(self) -> None:
        for symbol in self.symbols:
            self.subscribe_quotes(self.identifiers[symbol])

    def on_quote(self, quote) -> None:
        if (
            self.finished.is_set()
            or self.order is not None
            or quote.instrument_id != self.identifiers[self.symbols[self.index]]
        ):
            return
        delay = self.clock.timestamp_ns() - quote.ts_event
        if not 0 <= delay < 3_000_000_000:
            return
        instrument = self.cache.instrument(quote.instrument_id)
        if not instrument or (
            not instrument.min_quantity and self.product != GateProduct.TRADFI
        ):
            self.fail("Missing instrument metadata")
            return
        tick = instrument.price_increment.as_decimal()
        minimum = (
            (instrument.min_quantity or instrument.size_increment)
            .as_decimal()
            .to_integral_value(rounding=ROUND_UP)
        )
        side = OrderSide.SELL if self.stage == "reduce" else OrderSide.BUY
        price = (
            quote.bid_price.as_decimal()
            if side == OrderSide.SELL
            else quote.ask_price.as_decimal()
        )
        qty = self.exposure if side == OrderSide.SELL else minimum
        if self.stage == "rest":
            price = quote.bid_price.as_decimal() - tick
        if (
            price <= 0
            or not qty
            or qty * price * instrument.multiplier.as_decimal() > self.cap
        ):
            self.fail(
                "Minimum size or closing exposure exceeds the approved notional cap"
            )
            return
        calm = self.stage == "rest"
        self.order = self.order_factory.limit(
            quote.instrument_id,
            side,
            as_quantity(qty),
            as_price(price),
            TimeInForce.GTC if calm else TimeInForce.IOC,
            post_only=calm,
            reduce_only=side == OrderSide.SELL,
        )
        if self.stage == "reduce":
            self.close_attempts += 1
        self.submit_order(self.order)

    def _matches(self, event) -> bool:
        return (
            self.order is not None
            and self.order.client_order_id == event.client_order_id
        )

    def on_order_accepted(self, event) -> None:
        if self._matches(event) and self.stage == "rest":
            self.evidence.append(
                (
                    self.symbols[self.index],
                    "resting accepted",
                    str(event.venue_order_id),
                )
            )
            self.cancel_order(event.client_order_id)

    def on_order_filled(self, event) -> None:
        if not self._matches(event):
            return
        qty = event.last_qty.as_decimal()
        self.exposure += qty if event.order_side == OrderSide.BUY else -qty
        self.evidence.append(
            (self.symbols[self.index], f"{self.stage} fill", str(event.trade_id))
        )
        if self.stage == "rest":
            self.original_failure = "A resting order filled before cancellation"
        current = self.cache.order(event.client_order_id)
        if current and current.is_closed:
            self._terminal()

    def on_order_canceled(self, event) -> None:
        if self._matches(event):
            if self.stage == "rest":
                self.evidence.append(
                    (
                        self.symbols[self.index],
                        "resting canceled",
                        str(event.venue_order_id),
                    )
                )
            self._terminal()

    def on_order_expired(self, event) -> None:
        if self._matches(event):
            self._terminal()

    def on_order_denied(self, event) -> None:
        if self._matches(event):
            self.fail(f"Order denied in {self.stage}")

    def on_order_rejected(self, event) -> None:
        if self._matches(event):
            self.fail(f"Order rejected in {self.stage}")

    def on_order_cancel_rejected(self, event) -> None:
        if self._matches(event):
            self.fail("Could not confirm the resting order cancellation")

    def _terminal(self) -> None:
        self.order = None
        if self.stage == "rest" and not self.exposure:
            self.stage = "open"
            return
        if self.stage == "open" and not self.exposure:
            self.fail("IOC did not fill at the visible quote")
            return
        if self.exposure > 0:
            self.stage = "reduce"
            if self.close_attempts >= 2:
                self.fail("Residual exposure after two bounded reduce-only attempts")
            return
        if self.exposure or self.original_failure:
            self.fail(
                self.original_failure or "Unexpected short position after reduction"
            )
            return
        self.index += 1
        self.close_attempts = 0
        self.stage = "rest"
        if self.index == len(self.symbols):
            self.finished.set()

    def on_stop(self) -> None:
        if self.order:
            cached = self.cache.order(self.order.client_order_id)
            if cached and cached.is_open and not cached.is_pending_cancel:
                self.cancel_order(cached.client_order_id)

    def fail(self, message: str) -> None:
        self.outcome = message
        self.finished.set()


async def verify_flat(credentials: Credentials) -> dict:
    async with httpx.AsyncClient(timeout=12, follow_redirects=False) as http:
        state = await GateTestnet(http, credentials).account_state()
    balance = profile_balance(state["account"])
    if state["orders"] or any(
        decimal_field(position, "size") for position in state["positions"]
    ):
        raise GateError(
            "Gate testnet still has open orders or positions. Review the dedicated account."
        )
    return {
        "balance": str(balance.total),
        "available": str(balance.free),
        "positions": 0,
        "orders": 0,
    }
