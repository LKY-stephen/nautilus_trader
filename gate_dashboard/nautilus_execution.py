"""Nautilus execution client for a dedicated Gate USDT test account."""

import asyncio
import logging
import sqlite3
from decimal import Decimal
from pathlib import Path
from secrets import randbelow

import httpx
from nautilus_trader.common import Environment
from nautilus_trader.config import ExecutionClientConfig, RoutingConfig
from nautilus_trader.live import LiveNode
from nautilus_trader.live.clients import ExecutionClient, ExecutionClientFactory
from nautilus_trader.model import (
    AccountBalance,
    AccountId,
    AccountType,
    ClientOrderId,
    Currency,
    FillReport,
    InstrumentId,
    LiquiditySide,
    Money,
    OmsType,
    OrderSide,
    OrderStatus,
    OrderStatusReport,
    OrderType,
    PositionSide,
    PositionStatusReport,
    TimeInForce,
    TradeId,
    TraderId,
    VenueOrderId,
)

from .gate import (
    UNIVERSE,
    Credentials,
    GateError,
    GateTestnet,
    number,
    testnet_notifications,
    timestamp_ms,
)
from .instruments import VENUE, as_price, as_quantity, instrument_id
from .nautilus_node import (
    FeedMonitor,
    GateDataConfig,
    GateDataFactory,
)
from .products import GateProduct
from .testnet_journal import JournalConflict, OrderJournal

LOG = logging.getLogger(__name__)
USDT = Currency.from_str("USDT")
TEST_SYMBOLS = frozenset(UNIVERSE["usdt"])
TIFS = {
    "gtc": TimeInForce.GTC,
    "ioc": TimeInForce.IOC,
    "poc": TimeInForce.GTC,
    "fok": TimeInForce.FOK,
}


def decimal_field(row: dict, name: str) -> Decimal:
    value = number(row.get(name))
    if value is None:
        raise GateError(f"Gate testnet omitted a valid {name}")
    return value


def as_money(value: Decimal) -> Money:
    return Money.from_str(f"{value:f} USDT")


def ts_ns(raw, default: int) -> int:
    return timestamp_ms(raw) * 1_000_000 or default


def _report_instrument(symbol: str) -> InstrumentId:
    if symbol in TEST_SYMBOLS:
        return instrument_id(GateProduct.FUTURES, symbol)
    product = GateProduct.OPTIONS if "-" in symbol else GateProduct.DELIVERY
    try:
        return instrument_id(product, symbol)
    except ValueError as e:
        raise GateError("Unexpected Gate testnet contract") from e


def profile_balance(
    row: dict, product: GateProduct = GateProduct.FUTURES
) -> AccountBalance:
    one_way = (
        product == GateProduct.OPTIONS
        or row.get("position_mode") == "single"
        or (
            row.get("position_mode") is None
            and row.get("in_dual_mode") is False
            and not row.get("enable_new_dual_mode")
            and not row.get("enable_dual_plus")
        )
    )
    if (
        row.get("currency", "").upper() != "USDT"
        or not one_way
        or row.get("margin_mode", 0) != 0
    ):
        raise GateError(
            "Gate testnet requires a classic USDT account in single-position mode"
        )
    total, free = (decimal_field(row, field) for field in ("total", "available"))
    if total < 0 or free < 0 or free > total:
        raise GateError(
            "Gate cash balance is incompatible with the configured account profile"
        )
    total_money = as_money(total)
    free_money = as_money(free)
    locked = Money.from_raw(total_money.raw - free_money.raw, total_money.currency)
    return AccountBalance(total_money, locked, free_money)


class GateExecutionConfig(ExecutionClientConfig):
    def __init__(
        self,
        *,
        account_tag: str,
        journal: str,
        max_notional: Decimal,
        user_id: str | None = None,
        product: str = GateProduct.FUTURES,
        **kwargs,
    ) -> None:
        self.product = GateProduct(product)
        if self.product.price_only:
            raise ValueError(
                "Use simulated execution for Gate stock and CFD instruments"
            )
        if user_id and self.product != GateProduct.FUTURES:
            raise ValueError(
                "Gate private futures notifications require a perpetual account"
            )
        self.account_tag = account_tag
        self.journal = journal
        self.max_notional = max_notional
        self.user_id = user_id


class GateExecutionClient(ExecutionClient):
    """Use authoritative REST order and fill reports for a test-only adapter."""

    def __init__(
        self,
        *,
        credentials: Credentials,
        symbols: tuple[str, ...] | None = None,
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)
        self.credentials = credentials
        self.symbols = symbols
        self.account_key = str(self.account_id)
        self.rest = None
        self.http = None
        self.journal = None
        self.poller = None
        self.notifications = None
        self.wake = None
        self.ready = False
        self.tracked: dict[str, str] = {}
        self.last_report = {}
        self.poll_lock = None

    @property
    def gate(self) -> GateTestnet:
        if self.rest is None:
            raise GateError("Gate testnet client is disconnected")
        return self.rest

    async def _connect(self) -> None:
        if not self.config.max_notional.is_finite() or self.config.max_notional <= 0:
            raise GateError("A positive testnet order cap is required")
        self.journal = OrderJournal(Path(self.config.journal))
        self.tracked.update(self.journal.outstanding_reports(self.account_key))
        self.poll_lock = asyncio.Lock()
        self.wake = asyncio.Event()
        self.http = httpx.AsyncClient(timeout=10, follow_redirects=False)
        try:
            self.rest = GateTestnet(
                self.http,
                self.credentials,
                product=self.config.product,
                symbols=self.symbols,
            )
            if not set(self.tracked.values()) <= self.rest.symbols:
                raise GateError(
                    "Include the outstanding Gate contracts before reconnecting"
                )
            await self._snapshot()
            self.ready = not (self.tracked or self.journal.unresolved(self.account_key))
            self.poller = asyncio.create_task(self._poll(), name="gate-testnet-orders")
            self.poller.add_done_callback(self._poll_done)
            if self.config.user_id:
                self.notifications = asyncio.create_task(
                    self._stream_notifications(), name="gate-testnet-private"
                )
                self.notifications.add_done_callback(self._poll_done)
        except Exception:
            await self.http.aclose()
            self.rest = self.http = None
            raise

    async def _disconnect(self) -> None:
        self.ready = False
        tasks = [
            task
            for task in (self.poller, self.notifications)
            if task and not task.done()
        ]
        for task in tasks:
            if not task.cancelling():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.http:
            await self.http.aclose()
        self.rest = self.http = None

    def _poll_done(self, task: asyncio.Task) -> None:
        if not task.cancelled() and (error := task.exception()) is not None:
            self.ready = False
            LOG.error("Gate testnet reconciliation stopped: %s", error)

    async def _snapshot(self) -> None:
        balance = profile_balance(await self.gate.account(), self.gate.product)
        self.generate_account_state([balance], [], True, self.clock.timestamp_ns())

    def _symbol(self, identifier: InstrumentId) -> str:
        for symbol in self.gate.symbols:
            if instrument_id(self.gate.product, symbol) == identifier:
                return symbol
        raise GateError("Execution supports allowlisted USDT testnet instruments")

    def _client_id(self, row: dict) -> ClientOrderId | None:
        try:
            found = self.journal.find(
                self.account_key,
                reference=row.get("text"),
                venue_id=str(row.get("order_id", row.get("id"))),
                symbol=row.get("contract"),
            )
        except JournalConflict as exc:
            self.ready = False
            raise GateError(str(exc)) from exc
        return ClientOrderId(found["client_id"]) if found else None

    def order_report(self, row: dict) -> OrderStatusReport:
        symbol = row["contract"]
        size, left, price = (
            decimal_field(row, key) for key in ("size", "left", "price")
        )
        filled = abs(size) - abs(left)
        tif, state = row.get("tif"), row.get("status")
        if (
            not size
            or filled < 0
            or tif not in TIFS
            or state not in {"open", "finished"}
        ):
            raise GateError("Unsupported or incomplete Gate order report")
        if state == "open":
            status = OrderStatus.PARTIALLY_FILLED if filled else OrderStatus.ACCEPTED
        else:
            status = (
                OrderStatus.FILLED
                if row.get("finish_as") == "filled"
                else OrderStatus.CANCELED
            )
        now = self.clock.timestamp_ns()
        return OrderStatusReport(
            self.account_id,
            _report_instrument(symbol),
            VenueOrderId(str(row["id"])),
            OrderSide.BUY if size > 0 else OrderSide.SELL,
            OrderType.LIMIT if price else OrderType.MARKET,
            TIFS[tif],
            status,
            as_quantity(abs(size)),
            as_quantity(filled),
            ts_ns(row.get("create_time"), now),
            ts_ns(
                row.get("finish_time")
                or row.get("update_time")
                or row.get("create_time"),
                now,
            ),
            now,
            client_order_id=self._client_id(row),
            price=as_price(price) if price else None,
            avg_px=number(row.get("fill_price")) or None,
            post_only=tif == "poc",
            reduce_only=bool(row.get("is_reduce_only") or row.get("reduce_only")),
            cancel_reason=row.get("finish_as"),
        )

    def fill_report(self, row: dict) -> FillReport:
        symbol = row["contract"]
        size, price, fee = (decimal_field(row, key) for key in ("size", "price", "fee"))
        role = row.get("role")
        if (
            not size
            or price <= 0
            or role not in {"maker", "taker"}
            or number(row.get("point_fee"))
        ):
            raise GateError("Unsupported Gate fill or fee asset")
        now = self.clock.timestamp_ns()
        return FillReport(
            self.account_id,
            _report_instrument(symbol),
            VenueOrderId(str(row["order_id"])),
            TradeId(str(row["id"])),
            OrderSide.BUY if size > 0 else OrderSide.SELL,
            as_quantity(abs(size)),
            as_price(price),
            as_money(fee),
            LiquiditySide.MAKER if role == "maker" else LiquiditySide.TAKER,
            ts_ns(row.get("create_time_ms") or row.get("create_time"), now),
            now,
            client_order_id=self._client_id(row),
        )

    def position_report(self, row: dict) -> PositionStatusReport:
        symbol = row["contract"]
        size = decimal_field(row, "size")
        mode = row.get("mode")
        if mode not in {None, "single"}:
            raise GateError("Unsupported Gate testnet position")
        now = self.clock.timestamp_ns()
        side = (
            PositionSide.LONG
            if size > 0
            else PositionSide.SHORT
            if size < 0
            else PositionSide.FLAT
        )
        return PositionStatusReport(
            self.account_id,
            _report_instrument(symbol),
            side,
            as_quantity(abs(size)),
            ts_ns(row.get("update_time"), now),
            now,
            avg_px_open=number(row.get("entry_price")) if size else None,
        )

    async def _report_row(self, row: dict, *, history_only: bool = False) -> None:
        order_id = str(row["id"])
        report = self.order_report(row)
        cumulative = report.filled_qty.as_decimal()
        key = (
            row.get("status"),
            row.get("left"),
            row.get("finish_as"),
            row.get("update_time"),
        )
        previous = self.last_report.get(order_id)
        if previous:
            last_time, last_filled, last_key = previous
            if key == last_key or (
                report.ts_last < last_time and cumulative <= last_filled
            ):
                return
            if cumulative < last_filled:
                raise GateError("Gate order report regressed on cumulative fills")
        fills = {}
        if cumulative:
            for item in await self.gate.fills(row["contract"], order_id):
                fill = self.fill_report(item)
                if (
                    fill.instrument_id != report.instrument_id
                    or fill.venue_order_id != report.venue_order_id
                    or fill.client_order_id != report.client_order_id
                    or fill.order_side != report.order_side
                ):
                    raise GateError(
                        "Gate fill disagrees with the order identity or side"
                    )
                trade_id = str(fill.trade_id)
                earlier = fills.get(trade_id)
                if earlier and (
                    earlier.last_qty != fill.last_qty
                    or earlier.last_px != fill.last_px
                    or earlier.commission != fill.commission
                ):
                    raise GateError(
                        "Gate returned conflicting values for the same trade ID"
                    )
                fills[trade_id] = fill
        if sum(fill.last_qty.as_decimal() for fill in fills.values()) != cumulative:
            raise GateError(
                "Gate fills have not caught up to the cumulative order report"
            )
        if report.client_order_id:
            try:
                self.journal.record_report(
                    self.account_key,
                    {
                        "id": order_id,
                        "symbol": row["contract"],
                        "side": report.order_side.name,
                        "size": str(report.quantity.as_decimal()),
                        "filled": str(cumulative),
                        "price": str(report.price.as_decimal())
                        if report.price
                        else None,
                        "status": report.order_status.name,
                        "open": report.is_open,
                        "at": report.ts_last // 1_000_000,
                    },
                    [
                        {
                            "id": trade_id,
                            "order_id": order_id,
                            "symbol": row["contract"],
                            "side": fill.order_side.name,
                            "size": format(fill.last_qty.as_decimal().normalize(), "f"),
                            "price": format(fill.last_px.as_decimal().normalize(), "f"),
                            "fee": str(fill.commission.as_decimal()),
                            "liquidity": fill.liquidity_side.name,
                            "at": fill.ts_event // 1_000_000,
                        }
                        for trade_id, fill in fills.items()
                    ],
                )
            except (JournalConflict, sqlite3.Error) as exc:
                raise GateError(
                    "Could not persist reconciled Gate testnet reports"
                ) from exc
        if history_only:
            return
        self._handle_report(
            report,
            sorted(
                fills.values(), key=lambda fill: (fill.ts_event, str(fill.trade_id))
            ),
        )
        if report.is_open:
            self.tracked[order_id] = row["contract"]
            self.last_report[order_id] = (report.ts_last, cumulative, key)
        else:
            self.tracked.pop(order_id, None)
            self.last_report.pop(order_id, None)

    async def _recover(self) -> bool:
        unresolved = self.journal.unresolved(self.account_key)
        for item in unresolved:
            try:
                row = await self.gate.get_order(item["reference"])
            except GateError:
                continue
            if (
                row.get("text") != item["reference"]
                or row.get("contract") != item["symbol"]
            ):
                raise GateError("Gate recovery response disagrees with the journal")
            venue_order_id = str(row["id"])
            self.tracked[venue_order_id] = row["contract"]
            self.journal.confirm(self.account_key, item["client_id"], venue_order_id)
            await self._report_row(row)
        return not self.journal.unresolved(self.account_key)

    async def _poll(self) -> None:
        try:
            await self._archive_legacy_orders()
        except (GateError, KeyError, ValueError) as exc:
            LOG.warning("Gate legacy testnet history unavailable: %s", exc)
        while True:
            try:
                await asyncio.wait_for(self.wake.wait(), 2)
            except TimeoutError:
                pass
            self.wake.clear()
            async with self.poll_lock:
                try:
                    await self._snapshot()
                    recovered = await self._recover()
                    for order_id in list(self.tracked):
                        await self._report_row(await self.gate.get_order(order_id))
                    self.ready = recovered
                except (GateError, ValueError, KeyError) as exc:
                    self.ready = False
                    LOG.warning("Gate testnet reports degraded: %s", exc)
            await asyncio.sleep(0.1)

    async def _archive_legacy_orders(self) -> None:
        known = self.journal.legacy_report_ids(self.account_key)
        if not known:
            return
        rows = await self.gate.orders("finished")
        for row in rows:
            if str(row["id"]) not in known:
                continue
            try:
                await self._report_row(row, history_only=True)
            except (GateError, KeyError, ValueError) as exc:
                LOG.warning("Gate legacy testnet order history incomplete: %s", exc)

    async def _stream_notifications(self) -> None:
        async for event in testnet_notifications(self.credentials, self.config.user_id):
            if event == "disconnected":
                self.ready = False
            self.wake.set()

    async def _submit_order(self, command) -> None:
        order = command.order
        async with self.poll_lock:
            try:
                if not self.ready:
                    raise GateError("Gate testnet reconciliation is incomplete")
                symbol = self._symbol(order.instrument_id)
                if (
                    order.order_type != OrderType.LIMIT
                    or order.is_quote_quantity
                    or order.time_in_force not in {TimeInForce.GTC, TimeInForce.IOC}
                ):
                    raise ValueError(
                        "Gate testnet supports base contract limit orders with GTC or IOC"
                    )
                if order.is_post_only and order.time_in_force != TimeInForce.GTC:
                    raise ValueError("Post-only order requires GTC")
                client_id = str(order.client_order_id)
                reference = self.journal.reserve(self.account_key, client_id, symbol)
            except (GateError, JournalConflict, ValueError) as exc:
                self.generate_order_denied(order, str(exc))
                return
            tif = (
                "poc"
                if order.is_post_only
                else "ioc"
                if order.time_in_force == TimeInForce.IOC
                else "gtc"
            )
            size = order.quantity.as_decimal() * (
                1 if order.side == OrderSide.BUY else -1
            )
            self.generate_order_submitted(order)
            try:
                row = await self.gate.submit_limit(
                    symbol,
                    size=size,
                    price=order.price.as_decimal(),
                    reference=reference,
                    tif=tif,
                    reduce_only=order.is_reduce_only,
                    max_notional=self.config.max_notional,
                )
            except (GateError, ValueError) as exc:
                if isinstance(exc, GateError) and exc.uncertain:
                    self.ready = False
                    return
                self.journal.reject(self.account_key, client_id)
                self.generate_order_rejected(
                    order, str(exc), self.clock.timestamp_ns(), False
                )
                return
            if (
                row.get("contract") != symbol
                or row.get("text") != reference
                or row.get("id") is None
            ):
                self.ready = False
                raise GateError(
                    "Gate acknowledgement could not be matched to the submitted order"
                )
            order_id = str(row["id"])
            self.tracked[order_id] = symbol
            self.journal.confirm(self.account_key, client_id, order_id)
            self.generate_order_accepted(
                order, VenueOrderId(order_id), self.clock.timestamp_ns()
            )
            try:
                await self._report_row(row)
            except GateError:
                self.ready = False

    async def _cancel_order(self, command) -> None:
        order = self.cache.order(command.client_order_id)
        if order is None:
            raise GateError("Gate testnet cancel requires a cached order")
        async with self.poll_lock:
            symbol = self._symbol(command.instrument_id)
            try:
                found = self.journal.find(
                    self.account_key,
                    client_id=str(command.client_order_id),
                    venue_id=str(command.venue_order_id)
                    if command.venue_order_id
                    else None,
                    symbol=symbol,
                )
            except JournalConflict as exc:
                self.ready = False
                raise GateError(str(exc)) from exc
            order_id = (found or {}).get("venue_id")
            if order.instrument_id != command.instrument_id or (
                order.venue_order_id and str(order.venue_order_id) != order_id
            ):
                self.ready = False
                raise GateError("Cached order disagrees with the Gate cancel request")
            if not order_id:
                self.generate_order_cancel_denied(
                    order,
                    "Venue order ID unavailable",
                    self.clock.timestamp_ns(),
                    command.command_id,
                )
                return
            self.tracked[order_id] = symbol
            try:
                row = await self.gate.cancel(order_id)
            except GateError as exc:
                self.ready = False
                if not exc.uncertain:
                    self.generate_order_cancel_rejected(
                        order,
                        VenueOrderId(order_id),
                        str(exc),
                        self.clock.timestamp_ns(),
                        command.command_id,
                    )
                return
            if str(row.get("id")) != order_id or row.get("contract") != symbol:
                self.ready = False
                raise GateError(
                    "Gate cancel response disagrees with the requested order"
                )
            await self._report_row(row)

    async def _query_account(self, command) -> None:
        await self._snapshot()

    async def _query_order(self, command) -> None:
        report = await self._generate_order_status_report(command)
        if report:
            self._handle_report(report)

    async def _generate_order_status_report(self, command) -> OrderStatusReport | None:
        order_id = str(command.venue_order_id) if command.venue_order_id else None
        if order_id is None and command.client_order_id:
            found = self.journal.find(
                self.account_key, client_id=str(command.client_order_id)
            )
            order_id = (found["venue_id"] or found["reference"]) if found else None
        if order_id is None:
            return None
        try:
            return self.order_report(await self.gate.get_order(order_id))
        except GateError as exc:
            if "ORDER_NOT_FOUND" in str(exc):
                return None
            raise

    async def _generate_order_status_reports(self, command) -> list[OrderStatusReport]:
        symbol = self._symbol(command.instrument_id) if command.instrument_id else None
        open_rows = await self.gate.orders("open", symbol)
        for row in open_rows:
            self.tracked[str(row["id"])] = row["contract"]
        finished = (
            [] if command.open_only else await self.gate.orders("finished", symbol)
        )
        return [
            report
            for row in open_rows + finished
            if (report := self.order_report(row))
            and (
                report.is_open or in_window(report.ts_last, command.start, command.end)
            )
        ]

    async def _generate_fill_reports(self, command) -> list[FillReport]:
        symbol = self._symbol(command.instrument_id) if command.instrument_id else None
        rows = (
            await self.gate.fills(symbol, str(command.venue_order_id))
            if symbol and command.venue_order_id
            else await self.gate.fill_history(symbol)
        )
        return [
            report
            for row in rows
            if (report := self.fill_report(row))
            and (
                not command.venue_order_id
                or report.venue_order_id == command.venue_order_id
            )
            and in_window(report.ts_event, command.start, command.end)
        ]

    async def _generate_position_status_reports(
        self, command
    ) -> list[PositionStatusReport]:
        symbol = self._symbol(command.instrument_id) if command.instrument_id else None
        return [
            self.position_report(row)
            for row in await self.gate.positions()
            if (symbol is None or row.get("contract") == symbol)
            and (row.get("contract") in self.gate.symbols or decimal_field(row, "size"))
        ]


def in_window(value: int, start: int | None, end: int | None) -> bool:
    return (start is None or value >= start) and (end is None or value <= end)


class GateExecutionFactory(ExecutionClientFactory):
    def __init__(
        self, credentials: Credentials, symbols: tuple[str, ...] | None = None
    ) -> None:
        self.credentials = credentials
        self.symbols = symbols

    def create(self, *, name, config, cache, clock, trader_id) -> GateExecutionClient:
        tag = config.account_tag
        if config.product != GateProduct.FUTURES:
            tag = f"{tag}-{config.product.upper()}"
        return GateExecutionClient(
            name=name,
            config=config,
            cache=cache,
            clock=clock,
            trader_id=trader_id,
            venue=VENUE,
            account_id=AccountId(f"GATE_IO-{tag}"),
            account_type=AccountType.MARGIN,
            oms_type=OmsType.NETTING,
            base_currency=USDT,
            credentials=self.credentials,
            symbols=self.symbols,
        )


def build_testnet_node(
    credentials: Credentials, config: GateExecutionConfig, symbols: tuple[str, ...]
) -> LiveNode:
    """Build a reconciled Gate test node; callers explicitly add any trading strategy."""
    route = RoutingConfig(venues=[str(VENUE)])
    node = (
        LiveNode.builder(
            "Gate Testnet",
            TraderId(f"GATE-{randbelow(999_000) + 1000}"),
            Environment.LIVE,
        )
        .add_data_client(
            "GATE_IO",
            GateDataFactory,
            GateDataConfig(testnet=True, symbols=symbols, product=config.product),
            route,
        )
        .add_exec_client(
            "GATE_IO", GateExecutionFactory(credentials, symbols), config, route
        )
        .with_reconciliation(True)
        .build()
    )
    node.add_actor(FeedMonitor(symbols, product=config.product))
    return node
