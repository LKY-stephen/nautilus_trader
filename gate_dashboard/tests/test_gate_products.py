"""Exercise product-specific Gate wire formats and native instrument identities offline."""

import asyncio
import gc
import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
from nautilus_trader.model import (
    AssetClass,
    Cfd,
    CryptoFuture,
    CryptoOption,
    CryptoPerpetual,
    Equity,
    OptionContract,
    OptionKind,
    OrderSide,
    Price,
    Quantity,
    SettlementType,
    TimeInForce,
)
from nautilus_trader.trading import Strategy

from gate_dashboard.gate import (
    Credentials,
    GateError,
    GateRest,
    GateTestnet,
    current_ms,
)
from gate_dashboard.instruments import instrument_id, make_instrument
from gate_dashboard.nautilus_execution import (
    GateExecutionClient,
    GateExecutionConfig,
    build_testnet_node,
)
from gate_dashboard.nautilus_node import BY_SYMBOL, GateDataConfig, run_node
from gate_dashboard.products import GateProduct
from gate_dashboard.sandbox import build_sandbox_node
from gate_dashboard.service import NodeProcess, create_app
from gate_dashboard.tradfi import GateTradFiTestnet, OrderReceipt

D = Decimal
TEST = Credentials("fixture", "secret")
PERP = {
    "name": "BTC_USDT",
    "order_size_min": 1,
    "order_size_max": 100,
    "order_price_round": "0.10",
    "quanto_multiplier": "0.0001",
    "status": "trading",
    "funding_interval": 28800,
}
DELIVERY = {
    "name": "BTC_USDT_20991225",
    "underlying": "BTC_USDT",
    "expire_time": 4101868800,
    "type": "direct",
    "in_delisting": False,
    "order_size_min": 1,
    "order_size_max": 100,
    "order_price_round": "0.1",
    "quanto_multiplier": "0.0001",
}
OPTION = {
    "name": "BTC_USDT-20991225-50000-P",
    "underlying": "BTC_USDT",
    "expiration_time": 4101868800,
    "create_time": 1797300000,
    "is_call": False,
    "strike_price": "50000",
    "is_active": True,
    "underlying_price": "45000",
    "order_size_min": 1,
    "order_size_max": 100,
    "order_price_round": "1",
    "multiplier": "0.01",
}
STOCK_OPTION = {
    "symbol": "AAPL991225C00260000",
    "underlying": "AAPL",
    "exchange": "us",
    "option_type": "call",
    "strike_price": "260",
    "expiration_date": "2099-12-25",
    "settlement_type": "physical",
    "quote_currency": "USD",
    "price_precision": 2,
    "trade_mode": 4,
    "trade_status": "open",
    "min_order_volume": "1",
    "max_order_volume": "16",
    "step_order_volume": "1",
    "multiplier": "100",
}
STOCK = {
    "symbol": "AAPL",
    "quote_currency": "USD",
    "settlement_currency": "USD",
    "price_precision": 2,
    "min_order_volume": "0.01",
    "max_order_volume": "2000",
    "min_order_amount": "0.50",
    "step_order_volume": "0.01",
    "trade_mode": 4,
    "trade_status": "open",
}
CFD = {
    "symbol": "XAUUSD",
    "price_precision": 2,
    "settlement_currency": "USD",
    "category_id": 1,
    "trade_mode": "4",
    "status": "open",
}
CFD_DETAIL = {
    **CFD,
    "contract_volume": "100",
    "min_order_volume": "0.01",
    "max_order_volume": "10",
}


def envelope(**kwargs: object) -> dict:
    return {"label": "", "timestamp": 1797300000123, "data": kwargs}


class TestNativeProducts(unittest.TestCase):
    def test_gate_products_keep_identity_precision_expiry_and_multiplier(self) -> None:
        perpetual = make_instrument(PERP)
        delivery = make_instrument(DELIVERY, product=GateProduct.DELIVERY)
        option = make_instrument(OPTION, product=GateProduct.OPTIONS)
        stock_option = make_instrument(STOCK_OPTION, product=GateProduct.STOCK_OPTIONS)
        stock = make_instrument(STOCK, product=GateProduct.TRADFI_SPOT)
        cfd = make_instrument(CFD, product=GateProduct.TRADFI)

        self.assertIsInstance(perpetual, CryptoPerpetual)
        self.assertEqual(perpetual.id, BY_SYMBOL["BTC_USDT"])
        self.assertEqual(str(perpetual.id), "BTC_USDT-PERP.GATE_IO")
        self.assertIsInstance(delivery, CryptoFuture)
        self.assertEqual(delivery.expiration_ns, DELIVERY["expire_time"] * 10**9)
        self.assertEqual(delivery.multiplier.as_decimal(), D("0.0001"))
        self.assertIsInstance(option, CryptoOption)
        self.assertEqual(option.option_kind, OptionKind.PUT)
        self.assertEqual(option.strike_price.as_decimal(), D(50000))
        self.assertEqual(option.multiplier.as_decimal(), D("0.01"))
        self.assertIsInstance(stock_option, OptionContract)
        self.assertEqual(stock_option.option_kind, OptionKind.CALL)
        self.assertEqual(stock_option.settlement_type, SettlementType.PHYSICAL)
        self.assertEqual(stock_option.multiplier.as_decimal(), D(100))
        self.assertEqual(stock_option.price_increment.as_decimal(), D("0.01"))
        self.assertIsInstance(stock, Equity)
        self.assertEqual(stock.min_quantity.as_decimal(), D(1))
        self.assertIsInstance(cfd, Cfd)
        self.assertEqual(cfd.asset_class, AssetClass.COMMODITY)
        self.assertNotEqual(stock.id, instrument_id(GateProduct.TRADFI, "AAPL"))

    def test_public_perpetual_discovery_does_not_expand_testnet_access(self) -> None:
        symbol = "币安人生_USDT"
        config = GateDataConfig(product="futures", symbols=(symbol,))
        self.assertEqual(config.symbols, (symbol,))
        self.assertEqual(
            str(make_instrument({**PERP, "name": symbol}).raw_symbol), symbol
        )
        with self.assertRaises(ValueError):
            GateDataConfig(product="futures", symbols=(symbol,), testnet=True)

    def test_reject_cross_product_selection_and_bad_terms(self) -> None:
        for product, symbol in (
            ("futures", "BTC_USDT_20991225"),
            ("delivery", "BTC_USDT"),
            ("options", "BTC_USDT-20991225-50000-X"),
            ("tradfi_spot", "../orders"),
            ("tradfi", "XAUUSD?foo"),
            ("stock_options", "AAPL"),
        ):
            with self.subTest(product=product), self.assertRaises(ValueError):
                GateDataConfig(product=product, symbols=(symbol,))
        for override in (
            {"is_call": True},
            {"expiration_time": OPTION["expiration_time"] + 86400},
            {"multiplier": "NaN"},
            {"order_price_round": "0"},
        ):
            with self.assertRaises(ValueError):
                make_instrument({**OPTION, **override}, product=GateProduct.OPTIONS)
        for override in (
            {"underlying": "TSLA"},
            {"option_type": "put"},
            {"strike_price": "259.99"},
            {"expiration_date": "2099-12-27"},
        ):
            with self.assertRaises(ValueError):
                make_instrument(
                    {**STOCK_OPTION, **override}, product=GateProduct.STOCK_OPTIONS
                )
        with self.assertRaises(ValueError):
            GateDataConfig(testnet=True, symbols=("BTC_USD1",))
        with self.assertRaises(ValueError):
            build_sandbox_node(GateProduct.TRADFI, ("XAUUSD",))
        with self.assertRaises(ValueError):
            GateExecutionConfig(
                account_tag="TESTNET",
                journal="fixture",
                max_notional=D(10),
                product="tradfi",
            )


class TestProductTransport(unittest.IsolatedAsyncioTestCase):
    async def test_market_discovery_and_book_shapes(self) -> None:
        paths = {
            "/delivery/usdt/contracts": [DELIVERY],
            "/options/contracts": [OPTION],
            "/tradfi/symbols": envelope(list=[CFD]),
            "/stock/symbols/detail": envelope(list=[STOCK]),
            "/tradfi/symbols/XAUUSD/tickers": envelope(
                bid_price="3001.32", ask_price="3001.37", status="open"
            ),
            "/stock/market/AAPL/orderbook": envelope(
                symbol="AAPL", bids=[{"p": "201.25"}], asks=[{"p": "201.26"}]
            ),
            f"/stock_options/market/{STOCK_OPTION['symbol']}/orderbook": envelope(
                symbol=STOCK_OPTION["symbol"],
                bids=[{"price": "2"}],
                asks=[{"price": "2.05"}],
            ),
        }

        def handle(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.method, "GET")
            self.assertNotIn("KEY", request.headers)
            path = request.url.path.removeprefix("/api/v4")
            if path == "/options/contracts":
                self.assertEqual(request.url.params["underlying"], "BTC_USDT")
            if path == "/stock_options/contracts":
                self.assertEqual(request.url.params["underlying"], "AAPL")
                page = int(request.url.params["page"])
                rows = (
                    [STOCK_OPTION] if page == 2 else [{"symbol": "AAPL991225C00250000"}]
                )
                return httpx.Response(200, json=envelope(list=rows, total_page=2))
            if path in ("/options/order_book", "/delivery/usdt/order_book"):
                return httpx.Response(
                    200,
                    content=b'{"bids":[{"p":"98","s":2}],"asks":[{"p":"99","s":1}],"update":1797300000.123}',
                )
            return httpx.Response(200, json=paths[path])

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            gate = GateRest(client)
            for product, spec, bid in (
                (GateProduct.DELIVERY, DELIVERY, "98"),
                (GateProduct.OPTIONS, OPTION, "98"),
                (GateProduct.STOCK_OPTIONS, STOCK_OPTION, "2"),
                (GateProduct.TRADFI_SPOT, STOCK, "201.25"),
                (GateProduct.TRADFI, CFD, "3001.32"),
            ):
                with self.subTest(product=product):
                    symbol = spec["symbol" if product.price_only else "name"]
                    if product.price_only:
                        self.assertEqual(await gate.instrument(product, symbol), spec)
                    else:
                        rows = await gate.instruments(product, underlying="BTC_USDT")
                        self.assertEqual(rows, [spec])
                    quote = await gate.best_quote(product, symbol)
                    self.assertEqual(quote["bid"], bid)
                    self.assertEqual(quote["timestamp"], 1797300000123)
                    self.assertEqual(
                        quote["bid_size"], None if product.price_only else "2"
                    )

    async def test_no_crossed_books_business_errors_or_mismatched_symbols(self) -> None:
        book = envelope(symbol="AAPL", bids=[{"p": "10"}], asks=[{"p": "9"}])
        replies = iter(
            [book, {**book, "label": "BAD_SYMBOL"}, envelope(symbol="OTHER")]
        )
        transport = httpx.MockTransport(
            lambda _: httpx.Response(200, json=next(replies))
        )
        async with httpx.AsyncClient(transport=transport) as http:
            gate = GateRest(http)
            self.assertIsNone(await gate.best_quote(GateProduct.TRADFI_SPOT, "AAPL"))
            for _ in range(2):
                with self.assertRaises(GateError):
                    await gate.best_quote(GateProduct.TRADFI_SPOT, "AAPL")

    async def test_delivery_and_option_signed_sizes_limits_and_fills(self) -> None:
        for product, spec, prefix in (
            (GateProduct.DELIVERY, DELIVERY, "/delivery/usdt"),
            (GateProduct.OPTIONS, OPTION, "/options"),
        ):
            await self._check_contract(product, spec, prefix)

    async def _check_contract(
        self, product: GateProduct, spec: dict, prefix: str
    ) -> None:
        symbol = spec["name"]
        writes = []

        def handle(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.url.host, "api-testnet.gateapi.io")
            self.assertNotIn("X-Gate-Size-Decimal", request.headers)
            path = request.url.path.removeprefix("/api/v4" + prefix)
            if path == f"/contracts/{symbol}":
                return httpx.Response(200, json=spec)
            self.assertIn("SIGN", request.headers)
            if path == "/my_trades":
                if product == GateProduct.OPTIONS:
                    self.assertEqual(request.url.params["underlying"], "BTC_USDT")
                    self.assertNotIn("order", request.url.params)
                    return httpx.Response(200, json=[{"order_id": 9}, {"order_id": 10}])
                self.assertEqual(request.url.params["order"], "9")
                return httpx.Response(200, json=[{"order_id": 9}])
            writes.append((request.method, path))
            if request.method == "POST":
                body = json.loads(request.content)
                self.assertEqual(body["size"], -2)
                self.assertTrue(body["reduce_only"])
            return httpx.Response(200, json={"id": 9, "contract": symbol})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
            gate = GateTestnet(http, TEST, product=product, symbols=(symbol,))
            args = {
                "price": D(100),
                "max_notional": D(900),
                "reference": "t-check",
                "reduce_only": True,
            }
            for invalid in ({"size": D("1.5")}, {"max_notional": D("0.001")}):
                with self.assertRaises(ValueError):
                    await gate.submit_limit(
                        symbol, **({"size": D(-2), **args} | invalid)
                    )
            if product == GateProduct.OPTIONS:
                with self.assertRaises(ValueError):
                    await gate.submit_limit(
                        symbol, size=D(-2), **(args | {"reduce_only": False})
                    )
            await gate.submit_limit(symbol, size=D(-2), **args)
            self.assertEqual(await gate.fills(symbol, "9"), [{"order_id": 9}])
            await gate.cancel("9")
            self.assertEqual(writes, [("POST", "/orders"), ("DELETE", "/orders/9")])

    async def test_mismatched_cancel_confirmation_remains_uncertain(self) -> None:
        response = {"id": 11, "contract": OPTION["name"]}
        transport = httpx.MockTransport(lambda _: httpx.Response(200, json=response))
        async with httpx.AsyncClient(transport=transport) as http:
            gate = GateTestnet(
                http, TEST, product=GateProduct.OPTIONS, symbols=(OPTION["name"],)
            )
            with self.assertRaises(GateError) as failure:
                await gate.cancel("12")
            self.assertTrue(failure.exception.uncertain)

    async def test_expired_delivery_refused_before_submission(self) -> None:
        calls = []

        def handle(request: httpx.Request) -> httpx.Response:
            calls.append(request.method)
            return httpx.Response(200, json={**DELIVERY, "expire_time": 1000})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
            symbol = DELIVERY["name"]
            gate = GateTestnet(
                http, TEST, product=GateProduct.DELIVERY, symbols=(symbol,)
            )
            with self.assertRaises(GateError):
                await gate.submit_limit(
                    symbol,
                    size=D(1),
                    price=D(100),
                    max_notional=D(10),
                    reference="t-check",
                )
            self.assertEqual(calls, ["GET"])

    async def test_stock_volume_and_option_quantity_use_separate_order_formats(
        self,
    ) -> None:
        for product, spec, path in (
            (GateProduct.TRADFI_SPOT, STOCK, "/stock"),
            (GateProduct.STOCK_OPTIONS, STOCK_OPTION, "/stock_options"),
        ):
            await self._check_stock(product, spec, path)

    async def _check_stock(self, product: GateProduct, spec: dict, path: str) -> None:
        symbol = spec["symbol"]
        writes = []

        def handle(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.url.host, "api-testnet.gateapi.io")
            resource = request.url.path.removeprefix("/api/v4" + path)
            if resource in ("/symbols/detail", "/contracts"):
                return httpx.Response(200, json=envelope(list=[spec]))
            self.assertIn("SIGN", request.headers)
            if request.method == "POST":
                writes.append(json.loads(request.content))
                self.assertEqual(resource, "/orders")
                return httpx.Response(200, json=envelope(id="12"))
            if request.method == "GET":
                row = {"symbol": symbol, "order_id": "17"}
                data = (
                    envelope(**row)
                    if resource == "/orders/17"
                    else envelope(list=[row])
                )
                return httpx.Response(200, json=data)
            self.assertEqual((request.method, resource), ("DELETE", "/orders/17"))
            return httpx.Response(200, json=envelope(id="17"))

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
            gate = GateTradFiTestnet(http, TEST, product=product, symbol=symbol)
            option = product == GateProduct.STOCK_OPTIONS
            args = {
                "size": D(-1) if option else D("0.25"),
                "price": D("2.04"),
                "max_notional": D("204"),
                "reference": "t-check",
            }
            with self.assertRaises(ValueError):
                await gate.submit_limit(**(args | {"max_notional": D("0.50")}))
            with self.assertRaises(ValueError):
                await gate.submit_limit(**(args | {"tif": "ioc"}))
            if not option:
                with self.assertRaises(ValueError):
                    await gate.submit_limit(**(args | {"size": D("0.01")}))
                with self.assertRaises(ValueError):
                    await gate.submit_limit(**(args | {"tif": "gtc"}))
            receipt = await gate.submit_limit(**args)
            expected = {
                "symbol": symbol,
                "price": "2.04",
                "side": 1 if option else 2,
                "time_in_force": "day",
                "client_order_id": "t-check",
            }
            if option:
                self.assertEqual(receipt, OrderReceipt(order_id="12"))
                expected.update(order_type="limit", quantity="1")
            else:
                self.assertEqual(receipt, OrderReceipt(task_id="12"))
                expected.update(
                    price_type="limit", trading_session="all", volume="0.25"
                )
            self.assertEqual(writes, [expected])
            await gate.cancel("17")

    async def test_cfd_trigger_uses_authenticated_lot_terms_and_task_log(self) -> None:
        requests = []

        def handle(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.url.host, "api-testnet.gateapi.io")
            self.assertIn("SIGN", request.headers)
            path = request.url.path.removeprefix("/api/v4/tradfi")
            requests.append((request.method, path))
            if path == "/symbols/detail":
                self.assertEqual(request.url.params["symbols"], "XAUUSD")
                return httpx.Response(200, json=envelope(list=[CFD_DETAIL]))
            if path == "/orders":
                self.assertEqual(
                    json.loads(request.content),
                    {
                        "price_type": "trigger",
                        "price": "3000.11",
                        "side": 2,
                        "symbol": "XAUUSD",
                        "volume": "0.01",
                    },
                )
                return httpx.Response(200, json=envelope(id="19"))
            return httpx.Response(
                200, json=envelope(log_id=19, order_id=99, symbol="XAUUSD")
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
            gate = GateTradFiTestnet(
                http, TEST, product=GateProduct.TRADFI, symbol="XAUUSD"
            )
            args = {"size": D("0.01"), "price": D("3000.11")}
            with self.assertRaises(ValueError):
                await gate.submit_trigger(**args, max_notional=D(3000))
            with self.assertRaises(ValueError):
                await gate.submit_limit(
                    **args, max_notional=D(4000), reference="t-check"
                )
            receipt = await gate.submit_trigger(**args, max_notional=D("3000.11"))
            self.assertIsNone(receipt.order_id)
            self.assertEqual((await gate.task(receipt.task_id))["order_id"], 99)
            self.assertEqual(
                requests[-2:], [("POST", "/orders"), ("GET", "/orders/log/19")]
            )

    async def test_ambiguous_stock_task_and_redirect_never_retry(self) -> None:
        for invalid in (
            httpx.Response(200, json=envelope()),
            httpx.Response(503, json={}),
            httpx.Response(
                307, headers={"Location": "https://api.gateio.ws/api/v4/stock/orders"}
            ),
        ):
            await self._check_ambiguous(invalid)

    async def _check_ambiguous(self, invalid: httpx.Response) -> None:
        hosts = []

        def handle(request: httpx.Request) -> httpx.Response:
            hosts.append(request.url.host)
            if request.method == "GET":
                return httpx.Response(200, json=envelope(list=[STOCK]))
            return invalid

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handle), follow_redirects=True
        ) as http:
            gate = GateTradFiTestnet(
                http, TEST, product=GateProduct.TRADFI_SPOT, symbol="AAPL"
            )
            with self.assertRaises(GateError) as failure:
                await gate.submit_limit(
                    size=D(1), price=D(100), reference="t-check", max_notional=D(100)
                )
            self.assertTrue(failure.exception.uncertain)
            self.assertEqual(hosts, ["api-testnet.gateapi.io"] * 2)

    async def test_options_recover_by_unique_reference_without_retrying_post(
        self,
    ) -> None:
        symbol = OPTION["name"]
        row = {"contract": symbol, "text": "t-one", "id": 99}

        def handle(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.path, "/api/v4/options/orders")
            active = request.url.params["status"] == "open"
            return httpx.Response(200, json=[row] if active else [])

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
            gate = GateTestnet(
                http, TEST, product=GateProduct.OPTIONS, symbols=(symbol,)
            )
            self.assertEqual(await gate.get_order("t-one"), row)
            with self.assertRaises(GateError):
                await gate.get_order("t-unknown")

    async def test_public_product_selection_cannot_redirect_the_testnet_worker(
        self,
    ) -> None:
        app = create_app()
        node = NodeProcess()
        test_node = NodeProcess(testnet_journal=Path("testnet.sqlite3"))
        app.state.dashboard = SimpleNamespace(
            node=node,
            test_node=test_node,
            reload_credentials=Mock(),
            gate=SimpleNamespace(instruments=AsyncMock(return_value=[STOCK_OPTION])),
        )
        params = {"product": "stock_options", "symbol": STOCK_OPTION["symbol"]}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as client:
            result = await client.get(
                "/api/instruments?product=stock_options&underlying=AAPL"
            )
            self.assertEqual(result.json()["symbols"], [STOCK_OPTION["symbol"]])
            with patch(
                "asyncio.create_subprocess_exec", new_callable=AsyncMock
            ) as launch:
                result = await client.post("/api/test-node/start", params=params)
                self.assertEqual(result.status_code, 400)
                result = await client.post(
                    "/api/node/start?product=delivery&symbol=BTC_USDT"
                )
                self.assertEqual(result.status_code, 400)
                launch.assert_not_called()
                launch.return_value.wait.return_value = 0
                result = await client.post("/api/node/start", params=params)
                self.assertEqual(result.status_code, 200)
                self.assertEqual(
                    launch.call_args.args[-4:],
                    ("--product", "stock_options", "--symbol", params["symbol"]),
                )
                self.assertFalse(
                    any(k.startswith("GATE_") for k in launch.call_args.kwargs["env"])
                )
                await node.reader


class TestProductEngine(unittest.IsolatedAsyncioTestCase):
    async def test_stock_option_quote_fills_only_in_local_sandbox(self) -> None:
        symbol = STOCK_OPTION["symbol"]
        identifier = instrument_id(GateProduct.STOCK_OPTIONS, symbol)
        received = []
        finished = asyncio.Event()

        class Buyer(Strategy):
            submitted = False

            def on_start(self) -> None:
                self.subscribe_quotes(identifier)

            def on_quote(self, tick) -> None:
                if self.submitted:
                    return
                self.submitted = True
                self.submit_order(
                    self.order_factory.limit(
                        identifier,
                        OrderSide.BUY,
                        Quantity.from_str("1"),
                        tick.ask_price,
                        TimeInForce.IOC,
                    )
                )

            def on_order_filled(self, event) -> None:
                received.append(event)
                if event.order_side == OrderSide.BUY:
                    self.submit_order(
                        self.order_factory.limit(
                            identifier,
                            OrderSide.SELL,
                            Quantity.from_str("1"),
                            self.cache.quote(identifier).bid_price,
                            TimeInForce.IOC,
                            reduce_only=True,
                        )
                    )
                else:
                    finished.set()

        async def request(rest: GateRest, method: str, path: str, **kwargs) -> dict:
            self.assertFalse(rest.testnet)
            self.assertEqual(method, "GET")
            if path == "/stock_options/contracts":
                return envelope(list=[STOCK_OPTION])
            self.assertEqual(path, f"/stock_options/market/{symbol}/orderbook")
            return {
                **envelope(
                    symbol=symbol, bids=[{"price": "1.90"}], asks=[{"price": "2.00"}]
                ),
                "timestamp": current_ms(),
            }

        with patch.object(GateRest, "_request", request):
            node = build_sandbox_node(
                GateProduct.STOCK_OPTIONS, (symbol,), simulated_quote_size=D(1)
            )
            node.add_strategy(Buyer())
            handle = node.handle()
            task = asyncio.create_task(run_node(node))
            try:
                await asyncio.wait_for(finished.wait(), 10)
                self.assertEqual(len(received), 2)
                self.assertEqual(received[0].instrument_id, identifier)
                self.assertEqual(received[0].last_px.as_decimal(), D(2))
                self.assertEqual(str(received[0].account_id), "GATE_IO-SANDBOX")
            finally:
                handle.stop()
                await asyncio.wait_for(task, 20)
                del node
                gc.collect()

    def test_option_fill_missing_authoritative_commission_fails_closed(self) -> None:
        with self.assertRaisesRegex(GateError, "fee"):
            GateExecutionClient.fill_report(
                SimpleNamespace(),
                {"contract": OPTION["name"], "size": 1, "price": "30", "role": "maker"},
            )

    async def test_native_options_orders_and_fills_use_the_options_account(
        self,
    ) -> None:
        symbol = OPTION["name"]
        identifier = instrument_id(GateProduct.OPTIONS, symbol)
        finished = asyncio.Event()
        observed = []
        submitted = []

        class Buyer(Strategy):
            def on_start(self) -> None:
                self.submit_order(
                    self.order_factory.limit(
                        identifier,
                        OrderSide.BUY,
                        Quantity.from_str("1"),
                        Price.from_str("100"),
                        TimeInForce.IOC,
                    )
                )

            def on_order_filled(self, event) -> None:
                observed.append(event)
                finished.set()

        async def request(
            rest: GateRest,
            method: str,
            path: str,
            *,
            payload: dict | None = None,
            **kwargs,
        ) -> dict | list:
            self.assertTrue(rest.testnet)
            self.assertTrue(path.startswith("/options/"))
            if path.endswith("/accounts"):
                return {
                    "currency": "USDT",
                    "margin_mode": 0,
                    "total": "500",
                    "available": "500",
                }
            if path.endswith(symbol):
                return OPTION
            if path.endswith("/order_book"):
                return {"bids": [], "asks": []}
            if method == "POST":
                self.assertEqual(path, "/options/orders")
                submitted.append(
                    {
                        **payload,
                        "id": 12,
                        "status": "finished",
                        "left": 0,
                        "finish_as": "filled",
                        "fill_price": "99",
                    }
                )
                return submitted[-1]
            if path.endswith("/orders/12"):
                return submitted[-1]
            if path.endswith("/my_trades") and submitted:
                return [
                    {
                        "id": 2,
                        "price": "99",
                        "size": 1,
                        "contract": symbol,
                        "order_id": 12,
                        "role": "taker",
                        "fee": "0.02",
                    }
                ]
            return []

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(GateRest, "_request", request),
        ):
            config = GateExecutionConfig(
                product="options",
                account_tag="TESTNET",
                max_notional=D(500),
                journal=str(Path(directory) / "orders.sqlite3"),
            )
            node = build_testnet_node(TEST, config, (symbol,))
            node.add_strategy(Buyer())
            handle = node.handle()
            task = asyncio.create_task(run_node(node))
            try:
                await asyncio.wait_for(finished.wait(), 10)
                self.assertEqual(len(submitted), 1)
                self.assertIs(type(submitted[0]["size"]), int)
                self.assertEqual(observed[0].instrument_id, identifier)
                self.assertEqual(str(observed[0].account_id), "GATE_IO-TESTNET-OPTIONS")
                self.assertEqual(observed[0].last_px.as_decimal(), D(99))
            finally:
                handle.stop()
                await asyncio.wait_for(task, 20)
                del node
                gc.collect()
