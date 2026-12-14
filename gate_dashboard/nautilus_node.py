"""Run one Nautilus v2 data node in a dedicated process."""

import asyncio
import json
import os
import signal
import time
from collections import defaultdict
from decimal import Decimal

import httpx
from nautilus_trader.common import DataActor, Environment
from nautilus_trader.config import DataClientConfig, RoutingConfig
from nautilus_trader.live import LiveNode
from nautilus_trader.live.clients import DataClientFactory, MarketDataClient
from nautilus_trader.model import (
    AggressorSide,
    CryptoPerpetual,
    Currency,
    FundingRateUpdate,
    InstrumentId,
    MarkPriceUpdate,
    Price,
    Quantity,
    QuoteTick,
    Symbol,
    TradeId,
    TraderId,
    TradeTick,
    Venue,
)

from .gate import (
    UNIVERSE,
    GateRest,
    market_messages,
    number,
    quote_update,
    timestamp_ms,
)

VENUE = Venue("GATE_IO")
BY_SYMBOL = {
    symbol: InstrumentId.from_str(f"{symbol}-PERP.GATE_IO")
    for symbols in UNIVERSE.values()
    for symbol in symbols
}


def make_instrument(spec: dict, *, observed_ns: int | None = None) -> CryptoPerpetual:
    symbol = spec["name"]
    base, quote = symbol.split("_")
    tick = Decimal(spec["order_price_round"])
    multiplier = Decimal(spec["quanto_multiplier"])
    minimum = Decimal(str(spec["order_size_min"]))
    maximum = Decimal(str(spec["order_size_max"]))
    # Gate documents fractional support and configured limits but does not return a size step.
    # The data node uses the documented limit precision for its quantity representation.
    precision = (
        max(0, -minimum.normalize().as_tuple().exponent)
        if spec.get("enable_decimal")
        else 0
    )
    step = Decimal(1).scaleb(-precision)
    if min(tick, multiplier, minimum) <= 0 or maximum < minimum:
        raise ValueError(f"Invalid Gate instrument metadata for {symbol}")
    now = time.time_ns() if observed_ns is None else observed_ns
    currency = Currency.from_str(quote)
    return CryptoPerpetual(
        BY_SYMBOL[symbol],
        Symbol(symbol),
        Currency.from_str(base),
        currency,
        currency,
        False,
        max(0, -tick.normalize().as_tuple().exponent),
        precision,
        Price.from_str(format(tick, "f")),
        Quantity.from_str(format(step, "f")),
        now,
        now,
        multiplier=Quantity.from_str(format(multiplier, "f")),
        min_quantity=Quantity.from_str(format(minimum, "f")),
        max_quantity=Quantity.from_str(format(maximum, "f")),
    )


class GateDataClient(MarketDataClient):
    """Publish Gate top-of-book, trades, mark, and funding events to the core."""

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self._subscriptions = defaultdict(set)
        self._streams = []
        self._intervals = {}
        self._precision = {}
        self._testnet = getattr(self.config, "testnet", False)
        self._universe = {"usdt": UNIVERSE["usdt"]} if self._testnet else UNIVERSE
        selected = getattr(self.config, "symbols", None)
        if selected is not None:
            active = {
                symbol for symbols in self._universe.values() for symbol in symbols
            }
            if not selected or not set(selected) <= active:
                raise ValueError("Unsupported Gate data client instrument selection")
            self._universe = {
                settle: tuple(symbol for symbol in symbols if symbol in selected)
                for settle, symbols in self._universe.items()
                if set(symbols) & set(selected)
            }

    async def _connect(self) -> None:
        async with httpx.AsyncClient(timeout=10) as http:
            gate = GateRest(http, testnet=self._testnet)
            specs = await asyncio.gather(
                *(
                    gate.contract(symbol)
                    for symbols in self._universe.values()
                    for symbol in symbols
                )
            )
        for spec in specs:
            instrument = make_instrument(spec)
            self._handle_instrument(instrument)
            symbol = spec["name"]
            self._intervals[symbol] = int(spec["funding_interval"]) // 60
            self._precision[symbol] = (
                instrument.price_precision,
                instrument.size_precision,
            )
        for settle, symbols in self._universe.items():
            self._streams.append(
                self.create_task(self._consume(settle, symbols), f"gate-{settle}")
            )

    async def _disconnect(self) -> None:
        for task in self._streams:
            if not task.done() and not task.cancelling():
                task.cancel()
        await asyncio.gather(*self._streams, return_exceptions=True)
        self._streams.clear()

    async def _subscribe_quotes(self, command) -> None:
        self._subscriptions["quote"].update(command.instrument_ids)

    async def _unsubscribe_quotes(self, command) -> None:
        self._subscriptions["quote"].difference_update(command.instrument_ids)

    async def _subscribe_trades(self, command) -> None:
        self._subscriptions["trade"].update(command.instrument_ids)

    async def _unsubscribe_trades(self, command) -> None:
        self._subscriptions["trade"].difference_update(command.instrument_ids)

    async def _subscribe_mark_prices(self, command) -> None:
        self._subscriptions["mark"].update(command.instrument_ids)

    async def _unsubscribe_mark_prices(self, command) -> None:
        self._subscriptions["mark"].difference_update(command.instrument_ids)

    async def _subscribe_funding_rates(self, command) -> None:
        self._subscriptions["funding"].update(command.instrument_ids)

    async def _unsubscribe_funding_rates(self, command) -> None:
        self._subscriptions["funding"].difference_update(command.instrument_ids)

    async def _consume(self, settle: str, symbols: tuple[str, ...]) -> None:
        async for channel, row, received_at in market_messages(
            settle,
            symbols,
            testnet=self._testnet,
        ):
            symbol = row.get("s") or row.get("contract")
            if symbol not in symbols:
                continue
            ts_init = time.time_ns()
            ts_event = (
                timestamp_ms(row.get("t") or row.get("create_time_ms")) or received_at
            ) * 1_000_000 or ts_init
            instrument = BY_SYMBOL[symbol]
            if (
                channel == "futures.book_ticker"
                and instrument in self._subscriptions["quote"]
            ):
                quote = quote_update(*(row.get(key) for key in ("b", "a", "B", "A")))
                if quote["bid"]:
                    price_precision, size_precision = self._precision[symbol]
                    bid, ask = (Decimal(quote[key]) for key in ("bid", "ask"))
                    bid_size, ask_size = (
                        Decimal(quote[key]) for key in ("bid_size", "ask_size")
                    )
                    price_precision = max(
                        price_precision,
                        *(
                            -value.normalize().as_tuple().exponent
                            for value in (bid, ask)
                        ),
                    )
                    size_precision = max(
                        size_precision,
                        *(
                            -value.normalize().as_tuple().exponent
                            for value in (bid_size, ask_size)
                        ),
                    )
                    self._handle_data(
                        QuoteTick(
                            instrument,
                            Price.from_str(f"{bid:.{price_precision}f}"),
                            Price.from_str(f"{ask:.{price_precision}f}"),
                            Quantity.from_str(f"{bid_size:.{size_precision}f}"),
                            Quantity.from_str(f"{ask_size:.{size_precision}f}"),
                            ts_event,
                            ts_init,
                        )
                    )
            elif (
                channel == "futures.trades"
                and instrument in self._subscriptions["trade"]
            ):
                price, size = number(row.get("price")), number(row.get("size"))
                if (
                    price is not None
                    and price > 0
                    and size
                    and row.get("id") is not None
                ):
                    self._handle_data(
                        TradeTick(
                            instrument,
                            Price.from_str(format(price, "f")),
                            Quantity.from_str(format(abs(size), "f")),
                            AggressorSide.BUY if size > 0 else AggressorSide.SELL,
                            TradeId(str(row["id"])),
                            ts_event,
                            ts_init,
                        )
                    )
            elif channel == "futures.tickers":
                mark = number(row.get("mark_price"))
                if (
                    instrument in self._subscriptions["mark"]
                    and mark is not None
                    and mark > 0
                ):
                    self._handle_data(
                        MarkPriceUpdate(
                            instrument,
                            Price.from_str(format(mark, "f")),
                            ts_event,
                            ts_init,
                        )
                    )
                funding = number(
                    row.get("funding_rate_indicative") or row.get("funding_rate")
                )
                if instrument in self._subscriptions["funding"] and funding is not None:
                    self._handle_data(
                        FundingRateUpdate(
                            instrument,
                            funding,
                            ts_event,
                            ts_init,
                            self._intervals[symbol],
                        )
                    )


class GateDataFactory(DataClientFactory):
    @staticmethod
    def create(*, name, config, cache, clock) -> GateDataClient:
        return GateDataClient(
            name=name, config=config, cache=cache, clock=clock, venue=VENUE
        )


class GateDataConfig(DataClientConfig):
    def __init__(
        self, *, testnet: bool = False, symbols: tuple[str, ...] | None = None, **kwargs
    ) -> None:
        self.testnet = testnet
        self.symbols = symbols


class FeedMonitor(DataActor):
    """Prove quotes reach a Nautilus consumer and report a throttled activity count."""

    def __init__(self, symbols: tuple[str, ...] | None = None) -> None:
        super().__init__()
        self.symbols = symbols or tuple(BY_SYMBOL)
        self.messages = 0
        self.trade_messages = 0
        self.last_status = 0.0

    def on_start(self) -> None:
        for symbol in self.symbols:
            instrument_id = BY_SYMBOL[symbol]
            self.subscribe_quotes(instrument_id)
            self.subscribe_trades(instrument_id)
            self.subscribe_mark_prices(instrument_id)
            self.subscribe_funding_rates(instrument_id)
        status_event(state="running")

    def on_quote(self, quote: QuoteTick) -> None:
        self.messages += 1
        now = time.monotonic()
        if now - self.last_status >= 1:
            status_event(
                quotes=self.messages,
                trades=self.trade_messages,
                last_quote_at=time.time_ns() // 1_000_000,
            )
            self.last_status = now

    def on_trade(self, trade: TradeTick) -> None:
        self.trade_messages += 1


def status_event(**fields) -> None:
    print("GATE_NODE " + json.dumps(fields), flush=True)


async def main() -> None:
    node = (
        LiveNode.builder("Gate Data", TraderId("GATE-001"), Environment.LIVE)
        .with_reconciliation(False)
        .add_data_client(
            "GATE_IO",
            GateDataFactory,
            DataClientConfig(),
            RoutingConfig(venues=["GATE_IO"]),
        )
        .build()
    )
    node.add_actor(FeedMonitor())
    await run_node(node)


async def run_node(node) -> None:
    loop = asyncio.get_running_loop()
    handle = node.handle()
    if os.name != "nt":
        for signum in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(signum, handle.stop)

    # The pinned v2 hosted runner can finish native teardown after its last Python task exits.
    # A periodic owner-loop wakeup lets the completed native drain reach its awaiting coroutine.
    async def keep_loop_awake() -> None:
        while True:
            await asyncio.sleep(0.25)

    wakeup = asyncio.create_task(keep_loop_awake())
    try:
        await node.run_async()
    finally:
        wakeup.cancel()
        await asyncio.gather(wakeup, return_exceptions=True)
        node.dispose()


if __name__ == "__main__":
    asyncio.run(main())
