"""Run one Nautilus v2 data node in a dedicated process."""

import argparse
import asyncio
import json
import logging
import os
import signal
import time
from collections import defaultdict
from decimal import Decimal
from typing import Self

import httpx
from nautilus_trader.common import DataActor, Environment
from nautilus_trader.config import DataClientConfig, RoutingConfig
from nautilus_trader.live import LiveNode
from nautilus_trader.live.clients import DataClientFactory, MarketDataClient
from nautilus_trader.model import (
    AggressorSide,
    FundingRateUpdate,
    MarkPriceUpdate,
    Price,
    Quantity,
    QuoteTick,
    TradeId,
    TraderId,
    TradeTick,
)

from .gate import (
    UNIVERSE,
    GateError,
    GateRest,
    current_ms,
    market_messages,
    number,
    quote_update,
    settle_for,
    timestamp_ms,
)
from .instruments import VENUE, instrument_id, make_instrument
from .products import GateProduct

LOG = logging.getLogger(__name__)
BY_SYMBOL = {
    symbol: instrument_id(GateProduct.FUTURES, symbol)
    for symbols in UNIVERSE.values()
    for symbol in symbols
}


def select_symbols(
    product: GateProduct, symbols: tuple[str, ...] | None, *, testnet: bool = False
) -> tuple[str, ...]:
    if product == GateProduct.FUTURES:
        active = UNIVERSE["usdt"] if testnet else tuple(BY_SYMBOL)
        if symbols is None:
            return active
        if testnet and not set(symbols) <= set(active):
            raise ValueError("Unsupported Gate testnet instrument selection")
        for symbol in symbols:
            settle_for(symbol, public_history=not testnet)
    if not symbols or len(symbols) != len(set(symbols)):
        raise ValueError("Select distinct Gate instruments")
    if product != GateProduct.FUTURES and len(symbols) > 5:
        raise ValueError("Select at most five instruments for REST polling")
    for symbol in symbols:
        product.validate(symbol)
    return symbols


def _trade_key(row: dict) -> tuple[int, int]:
    return timestamp_ms(row.get("create_time_ms") or row.get("create_time")), int(
        row["id"]
    )


class GateDataClient(MarketDataClient):
    """Publish Gate top-of-book, trades, mark, and funding events to the core."""

    def __init__(
        self,
        *,
        simulated_quote_size: Decimal = Decimal(0),
        simulated_currency: str | None = None,
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)
        self._subscriptions = defaultdict(set)
        self._streams = []
        self._intervals = {}
        self._precision = {}
        self._testnet = getattr(self.config, "testnet", False)
        self._product = GateProduct(
            getattr(self.config, "product", GateProduct.FUTURES)
        )
        self._quote_size = simulated_quote_size
        self._simulated_currency = simulated_currency
        selected = getattr(self.config, "symbols", None)
        symbols = select_symbols(self._product, selected, testnet=self._testnet)
        self._ids = {symbol: instrument_id(self._product, symbol) for symbol in symbols}

    async def _connect(self) -> None:
        async with httpx.AsyncClient(timeout=10) as http:
            gate = GateRest(http, testnet=self._testnet)
            specs = await asyncio.gather(
                *(gate.instrument(self._product, symbol) for symbol in self._ids)
            )
        groups = defaultdict(list)
        for symbol, spec in zip(self._ids, specs, strict=True):
            instrument = make_instrument(spec, product=self._product)
            if (
                self._simulated_currency
                and str(instrument.quote_currency) != self._simulated_currency
            ):
                raise GateError("Gate quote currency does not match sandbox balance")
            self._handle_instrument(instrument)
            if self._product == GateProduct.FUTURES:
                self._intervals[symbol] = int(spec["funding_interval"]) // 60
                groups[settle_for(symbol, public_history=not self._testnet)].append(
                    symbol
                )
            self._precision[symbol] = (
                instrument.price_precision,
                instrument.size_precision,
            )
        for settle, symbols in groups.items():
            self._streams.append(
                self.create_task(
                    self._consume(settle, tuple(symbols)), f"gate-{settle}"
                )
            )
        if not groups:
            self._streams.append(
                self.create_task(self._poll(), f"gate-{self._product}")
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
        if self._product.price_only:
            raise ValueError("Gate trades unavailable for this product")
        self._subscriptions["trade"].update(command.instrument_ids)

    async def _unsubscribe_trades(self, command) -> None:
        self._subscriptions["trade"].difference_update(command.instrument_ids)

    async def _subscribe_mark_prices(self, command) -> None:
        if self._product.price_only:
            raise ValueError("Gate mark prices unavailable for this product")
        self._subscriptions["mark"].update(command.instrument_ids)

    async def _unsubscribe_mark_prices(self, command) -> None:
        self._subscriptions["mark"].difference_update(command.instrument_ids)

    async def _subscribe_funding_rates(self, command) -> None:
        if self._product != GateProduct.FUTURES:
            raise ValueError("Gate funding rates unavailable for this product")
        self._subscriptions["funding"].update(command.instrument_ids)

    async def _unsubscribe_funding_rates(self, command) -> None:
        self._subscriptions["funding"].difference_update(command.instrument_ids)

    def _quote(self, symbol: str, quote: dict, ts_event: int, ts_init: int) -> None:
        if not quote["bid"]:
            return
        bid, ask = (Decimal(quote[key]) for key in ("bid", "ask"))
        bid_size, ask_size = (
            Decimal(quote[key]) if quote[key] is not None else self._quote_size
            for key in ("bid_size", "ask_size")
        )
        price_precision, size_precision = self._precision[symbol]
        price_precision = max(
            price_precision,
            *(-value.normalize().as_tuple().exponent for value in (bid, ask)),
        )
        size_precision = max(
            size_precision,
            *(-value.normalize().as_tuple().exponent for value in (bid_size, ask_size)),
        )
        self._handle_data(
            QuoteTick(
                self._ids[symbol],
                Price.from_str(f"{bid:.{price_precision}f}"),
                Price.from_str(f"{ask:.{price_precision}f}"),
                Quantity.from_str(f"{bid_size:.{size_precision}f}"),
                Quantity.from_str(f"{ask_size:.{size_precision}f}"),
                ts_event,
                ts_init,
            )
        )

    def _trade(self, symbol: str, row: dict, ts_event: int, ts_init: int) -> None:
        price, size = number(row.get("price")), number(row.get("size"))
        if price is not None and price > 0 and size and row.get("id") is not None:
            self._handle_data(
                TradeTick(
                    self._ids[symbol],
                    Price.from_str(format(price, "f")),
                    Quantity.from_str(format(abs(size), "f")),
                    AggressorSide.BUY if size > 0 else AggressorSide.SELL,
                    TradeId(str(row["id"])),
                    ts_event,
                    ts_init,
                )
            )

    def _mark(self, symbol: str, row: dict, ts_event: int, ts_init: int) -> None:
        mark = number(row.get("mark_price"))
        instrument = self._ids[symbol]
        if instrument in self._subscriptions["mark"] and mark is not None and mark > 0:
            self._handle_data(
                MarkPriceUpdate(
                    instrument, Price.from_str(format(mark, "f")), ts_event, ts_init
                )
            )

    async def _poll(self) -> None:
        async with httpx.AsyncClient(timeout=10) as http:
            gate = GateRest(http, testnet=self._testnet)
            last_trade = {}
            while True:
                for symbol, instrument in self._ids.items():
                    try:
                        if instrument in self._subscriptions["quote"]:
                            quote = await gate.best_quote(self._product, symbol)
                            if quote:
                                now = time.time_ns()
                                self._quote(
                                    symbol,
                                    quote,
                                    quote["timestamp"] * 1_000_000 or now,
                                    now,
                                )
                        if instrument in self._subscriptions["mark"]:
                            spec = await gate.instrument(self._product, symbol)
                            now = time.time_ns()
                            self._mark(symbol, spec, now, now)
                        if instrument in self._subscriptions["trade"]:
                            since = last_trade.setdefault(symbol, (current_ms(), -1))
                            rows = await gate.recent_trades(self._product, symbol)
                            for row in sorted(rows, key=_trade_key):
                                key = _trade_key(row)
                                if key > since:
                                    self._trade(
                                        symbol, row, key[0] * 1_000_000, time.time_ns()
                                    )
                                    since = last_trade[symbol] = key
                        else:
                            last_trade.pop(symbol, None)
                    except (GateError, KeyError, ValueError, TypeError) as e:
                        LOG.warning(
                            "Gate %s snapshot failed for %s (%s)",
                            self._product,
                            symbol,
                            e,
                        )
                await asyncio.sleep(2)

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
            instrument = self._ids[symbol]
            if (
                channel == "futures.book_ticker"
                and instrument in self._subscriptions["quote"]
            ):
                quote = quote_update(*(row.get(key) for key in ("b", "a", "B", "A")))
                self._quote(symbol, quote, ts_event, ts_init)
            elif (
                channel == "futures.trades"
                and instrument in self._subscriptions["trade"]
            ):
                self._trade(symbol, row, ts_event, ts_init)
            elif channel == "futures.tickers":
                self._mark(symbol, row, ts_event, ts_init)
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
        self,
        *,
        testnet: bool = False,
        symbols: tuple[str, ...] | None = None,
        product: str = GateProduct.FUTURES,
        **kwargs,
    ) -> None:
        self.testnet = testnet
        self.product = GateProduct(product)
        self.symbols = select_symbols(self.product, symbols, testnet=testnet)


class FeedMonitor(DataActor):
    """Prove quotes reach a Nautilus consumer and report a throttled activity count."""

    def __new__(
        cls,
        symbols: tuple[str, ...] | None = None,
        *,
        product: GateProduct = GateProduct.FUTURES,
    ) -> Self:
        return super().__new__(cls)

    def __init__(
        self,
        symbols: tuple[str, ...] | None = None,
        *,
        product: GateProduct = GateProduct.FUTURES,
    ) -> None:
        super().__init__()
        self.product = GateProduct(product)
        self.symbols = select_symbols(self.product, symbols)
        self.messages = 0
        self.trade_messages = 0
        self.last_status = 0.0

    def on_start(self) -> None:
        for symbol in self.symbols:
            identifier = instrument_id(self.product, symbol)
            self.subscribe_quotes(identifier)
            if not self.product.price_only:
                self.subscribe_trades(identifier)
                self.subscribe_mark_prices(identifier)
            if self.product == GateProduct.FUTURES:
                self.subscribe_funding_rates(identifier)
        status_event(state="running", product=self.product, symbols=self.symbols)

    def on_quote(self, quote: QuoteTick) -> None:
        self.messages += 1
        now = time.monotonic()
        if now - self.last_status >= 1:
            status_event(
                quotes=self.messages,
                instrument=str(quote.instrument_id),
                bid=str(quote.bid_price),
                ask=str(quote.ask_price),
                trades=self.trade_messages,
                last_quote_at=time.time_ns() // 1_000_000,
            )
            self.last_status = now

    def on_trade(self, trade: TradeTick) -> None:
        self.trade_messages += 1


def status_event(**fields) -> None:
    print("GATE_NODE " + json.dumps(fields), flush=True)


async def main() -> None:
    parser = argparse.ArgumentParser(description="Run a public Gate market-data node")
    parser.add_argument(
        "--product", choices=list(GateProduct), default=GateProduct.FUTURES
    )
    parser.add_argument(
        "--symbol", action="append", help="Gate instrument, repeat for multiple"
    )
    args = parser.parse_args()
    config = GateDataConfig(
        product=args.product, symbols=tuple(args.symbol) if args.symbol else None
    )
    node = (
        LiveNode.builder("Gate Data", TraderId("GATE-001"), Environment.LIVE)
        .with_reconciliation(False)
        .add_data_client(
            "GATE_IO",
            GateDataFactory,
            config,
            RoutingConfig(venues=["GATE_IO"]),
        )
        .build()
    )
    node.add_actor(FeedMonitor(config.symbols, product=config.product))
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
