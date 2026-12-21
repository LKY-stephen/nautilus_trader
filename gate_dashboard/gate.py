"""Gate REST transport, market normalization, and public streaming."""

import asyncio
import hashlib
import hmac
import json
import logging
import re
import time
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode

import httpx
import websockets

from .products import GateProduct, GateTerms, positive

PUBLIC_REST = "https://api.gateio.ws"
TEST_REST = "https://api-testnet.gateapi.io"
PUBLIC_WS = "wss://fx-ws.gateio.ws/v4/ws"
OPTION_WS = "wss://op-ws.gateio.live/v4/ws/usdt"
TEST_WS = "wss://ws-testnet.gate.com/v4/ws/futures"
UNIVERSE = {
    "usdt": ("BTC_USDT", "ETH_USDT", "SOL_USDT", "XRP_USDT"),
    "usd1": ("BTC_USD1", "ETH_USD1", "SOL_USD1"),
}
SYMBOLS = frozenset(symbol for symbols in UNIVERSE.values() for symbol in symbols)
FX_SYMBOL = "USD1_USDT"
FUNDING_CLOCK_SKEW = 15
CHANNELS = ("futures.tickers", "futures.book_ticker", "futures.trades")
INTERVALS = {"5m": 300, "15m": 900, "1h": 3600, "4h": 14400}
LOG = logging.getLogger(__name__)


class GateError(Exception):
    """A transport failure or rejected API response."""

    def __init__(self, message: str, *, uncertain: bool = False) -> None:
        super().__init__(message)
        self.uncertain = uncertain


class GateRateLimit(GateError):
    """Gate refused a request because its request budget was exhausted."""


class GateInvalidParameter(GateError):
    """Gate rejected a request parameter, including unsupported historical ranges."""


def number(value: object) -> Decimal | None:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return result if result.is_finite() else None


def timestamp_ms(value: object) -> int:
    timestamp = number(value)
    if timestamp is None or timestamp <= 0:
        return 0
    return int(timestamp * 1000 if timestamp < 10_000_000_000 else timestamp)


def current_ms() -> int:
    return time.time_ns() // 1_000_000


def price_text(value: object, *, positive: bool = False) -> str | None:
    parsed = number(value)
    return None if parsed is None or (positive and parsed <= 0) else format(parsed, "f")


def settle_for(symbol: str, *, public_history: bool = False) -> str:
    # Imported strategies can research other USDT contracts without expanding trading access
    if public_history and symbol.endswith("_USDT"):
        GateProduct.FUTURES.validate(symbol)
        return "usdt"
    if symbol not in SYMBOLS:
        raise ValueError("Unknown Gate contract")
    return symbol.rsplit("_", 1)[1].lower()


@dataclass(frozen=True)
class Credentials:
    key: str
    secret: str

    def __repr__(self) -> str:
        return "Credentials(<redacted>)"

    def headers(
        self, method: str, path: str, query: str, body: bytes
    ) -> dict[str, str]:
        timestamp = str(int(time.time()))
        digest = hashlib.sha512(body).hexdigest()
        message = f"{method}\n{path}\n{query}\n{digest}\n{timestamp}"
        signature = hmac.new(
            self.secret.encode(), message.encode(), hashlib.sha512
        ).hexdigest()
        return {"KEY": self.key, "Timestamp": timestamp, "SIGN": signature}


def _data(result: object) -> dict:
    if (
        not isinstance(result, dict)
        or result.get("label")
        or not isinstance(result.get("data"), dict)
    ):
        raise GateError("Invalid Gate response envelope")
    return result["data"]


def _rows(rows: object) -> list[dict]:
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise GateError("Invalid Gate list response")
    return rows


def _price_pair(bid: object, ask: object, result: dict) -> dict | None:
    bid, ask = number(bid), number(ask)
    if bid is None or ask is None or not 0 < bid < ask:
        return None
    return {
        "bid": format(bid, "f"),
        "ask": format(ask, "f"),
        "bid_size": None,
        "ask_size": None,
        "timestamp": timestamp_ms(result.get("timestamp")),
    }


class GateRest:
    def __init__(self, client: httpx.AsyncClient, *, testnet: bool = False) -> None:
        self.client = client
        self.testnet = testnet

    async def _request(
        self,
        method: str,
        path: str,
        *,
        query: dict | None = None,
        payload: dict | None = None,
        credentials: Credentials | None = None,
        decimal_sizes: bool = False,
    ):
        if method != "GET" and (not self.testnet or credentials is None):
            raise GateError("Order writes require a signed request to Gate testnet")
        path = f"/api/v4{path}"
        query_string = urlencode(query or {})
        body = (
            json.dumps(payload, separators=(",", ":")).encode()
            if payload is not None
            else b""
        )
        headers = {"Accept": "application/json"}
        if payload is not None:
            headers["Content-Type"] = "application/json"
        if decimal_sizes:
            headers["X-Gate-Size-Decimal"] = "1"
        if credentials is not None:
            headers.update(credentials.headers(method, path, query_string, body))
        origin = TEST_REST if self.testnet else PUBLIC_REST
        url = origin + path + (f"?{query_string}" if query_string else "")
        try:
            response = await self.client.request(
                method, url, headers=headers, content=body, follow_redirects=False
            )
        except httpx.TransportError as exc:
            raise GateError(
                "Gate transport unavailable", uncertain=method != "GET"
            ) from exc
        error = GateRateLimit if response.status_code == 429 else GateError
        try:
            result = response.json(parse_float=Decimal)
        except ValueError as exc:
            raise error(
                f"Invalid Gate response (HTTP {response.status_code})",
                uncertain=method != "GET",
            ) from exc
        if not response.is_success:
            label = result.get("label") if isinstance(result, dict) else None
            if response.status_code == 400 and label == "INVALID_PARAM_VALUE":
                error = GateInvalidParameter
            raise error(
                f"Gate HTTP {response.status_code}" + (f" ({label})" if label else ""),
                uncertain=method != "GET"
                and (response.status_code in (408, 429) or response.status_code >= 500),
            )
        return result

    async def contract(self, symbol: str) -> dict:
        settle = settle_for(symbol, public_history=not self.testnet)
        return await self._request(
            "GET",
            f"/futures/{settle}/contracts/{symbol}",
            decimal_sizes=True,
        )

    async def instruments(
        self,
        product: GateProduct,
        *,
        underlying: str | None = None,
        symbol: str | None = None,
    ) -> list[dict]:
        """List market definitions, optionally selecting a specific instrument."""
        product = GateProduct(product)
        if symbol is not None:
            product.validate(symbol)
        if product == GateProduct.FUTURES:
            if symbol is not None:
                return _rows([await self.contract(symbol)])
            contracts = _rows(
                await self._request(
                    "GET", "/futures/usdt/contracts", decimal_sizes=True
                )
            )
            if self.testnet:
                return [row for row in contracts if row.get("name") in UNIVERSE["usdt"]]
            usd1 = _rows(
                await self._request(
                    "GET", "/futures/usd1/contracts", decimal_sizes=True
                )
            )
            return contracts + [
                row for row in usd1 if row.get("name") in UNIVERSE["usd1"]
            ]

        path = product.path
        if product in (GateProduct.OPTIONS, GateProduct.DELIVERY):
            if symbol is not None:
                rows = [await self._request("GET", f"{path}/contracts/{symbol}")]
            else:
                query = {}
                if product == GateProduct.OPTIONS:
                    if not underlying or not re.fullmatch(
                        r"[A-Z0-9]{1,64}_USDT", underlying
                    ):
                        raise ValueError(
                            "Enter a Gate options underlying such as BTC_USDT"
                        )
                    query["underlying"] = underlying
                rows = await self._request("GET", f"{path}/contracts", query=query)
            return _rows(rows)

        query = {}
        if product == GateProduct.STOCK_OPTIONS:
            if symbol is not None:
                underlying = product.underlying(symbol)
            if not underlying:
                raise ValueError("Enter an underlying stock symbol such as AAPL")
            GateProduct.TRADFI_SPOT.validate(underlying)
            path += "/contracts"
            query = {"underlying": underlying, "page_size": 1000}
        elif product == GateProduct.TRADFI_SPOT:
            path += "/symbols/detail" if symbol is not None else "/symbols"
            query = {"symbols": symbol} if symbol is not None else {"page_size": 500}
        else:
            path += "/symbols"

        rows = []
        for page in range(1, 51):
            if "page_size" in query:
                query["page"] = page
            data = _data(await self._request("GET", path, query=query))
            rows.extend(_rows(data.get("list")))
            pages = data.get("total_page", 1)
            if type(pages) is not int or pages < 0:
                raise GateError("Invalid Gate instrument page count")
            if page >= pages:
                return rows
            if product == GateProduct.TRADFI_SPOT:
                await asyncio.sleep(0.2)
        raise GateError("Gate instrument list exceeds the lookup budget")

    async def instrument(self, product: GateProduct, symbol: str) -> dict:
        product = GateProduct(product)
        rows = await self.instruments(product, symbol=symbol)
        field = "symbol" if product.price_only else "name"
        matches = [row for row in rows if row.get(field) == symbol]
        if len(matches) != 1:
            raise GateError(f"Expected a single Gate {product} instrument for {symbol}")
        return matches[0]

    async def best_quote(self, product: GateProduct, symbol: str) -> dict | None:
        """Return a two-sided snapshot, leaving unreported quantities unset."""
        product = GateProduct(product)
        product.validate(symbol)
        path = product.path
        if product == GateProduct.TRADFI:
            result = await self._request("GET", f"{path}/symbols/{symbol}/tickers")
            ticker = _data(result)
            if ticker.get("status") != "open":
                return None
            return _price_pair(ticker.get("bid_price"), ticker.get("ask_price"), result)
        if product.price_only:
            result = await self._request("GET", f"{path}/market/{symbol}/orderbook")
            book = _data(result)
            if book.get("symbol") != symbol:
                raise GateError("Gate order book symbol mismatch")
        else:
            if product == GateProduct.FUTURES:
                path = f"/futures/{settle_for(symbol, public_history=not self.testnet)}"
            book = await self._request(
                "GET",
                f"{path}/order_book",
                query={"contract": symbol, "limit": 1},
                decimal_sizes=product == GateProduct.FUTURES,
            )
            if not isinstance(book, dict):
                raise GateError("Invalid Gate order book")

        bids, asks = _rows(book.get("bids")), _rows(book.get("asks"))
        if not bids or not asks:
            return None
        bid, ask = bids[0], asks[0]
        if product.price_only:
            field = "price" if product == GateProduct.STOCK_OPTIONS else "p"
            return _price_pair(bid.get(field), ask.get(field), result)
        quote = quote_update(bid.get("p"), ask.get("p"), bid.get("s"), ask.get("s"))
        if not quote["bid"]:
            return None
        return {
            **quote,
            "timestamp": timestamp_ms(book.get("update") or book.get("current")),
        }

    async def recent_trades(self, product: GateProduct, symbol: str) -> list[dict]:
        product = GateProduct(product)
        product.validate(symbol)
        if product not in (GateProduct.DELIVERY, GateProduct.OPTIONS):
            raise ValueError(
                "REST trade sampling requires a dated future or crypto option"
            )
        rows = await self._request(
            "GET", f"{product.path}/trades", query={"contract": symbol, "limit": 100}
        )
        if any(row.get("contract") != symbol for row in _rows(rows)):
            raise GateError("Gate trade symbol mismatch")
        return rows

    async def historical_candles(
        self,
        symbol: str,
        interval: str,
        start: int,
        end: int,
        *,
        mark: bool = False,
    ) -> list[dict]:
        if (
            interval not in INTERVALS
            or not 0 < end - start <= 2000 * INTERVALS[interval]
        ):
            raise ValueError("Invalid Gate historical candle range")
        settle = settle_for(symbol, public_history=not self.testnet)
        return await self._request(
            "GET",
            f"/futures/{settle}/candlesticks",
            decimal_sizes=True,
            query={
                "contract": f"mark_{symbol}" if mark else symbol,
                "interval": interval,
                "from": start,
                "to": end - 1,
            },
        )

    async def funding(
        self, symbol: str, start: int | None = None, end: int | None = None
    ) -> list[dict]:
        params = {"contract": symbol, "limit": 12}
        if start is not None and end is not None:
            params.update({"from": start, "to": end - 1, "limit": 100})
        elif end is not None:
            params.update({"to": end - 1, "limit": 100})
        settle = settle_for(symbol, public_history=not self.testnet)
        rows = await self._request(
            "GET",
            f"/futures/{settle}/funding_rate",
            query=params,
        )
        if not isinstance(rows, list) or any(
            not isinstance(row, dict) or type(row.get("t")) is not int for row in rows
        ):
            raise GateError(f"Invalid funding data for {symbol}")
        return sorted(rows, key=lambda row: row["t"], reverse=True)

    async def historical_spot(
        self, symbol: str, start: int, end: int, *, interval: str = "5m"
    ) -> list:
        """Request public spot candles for the basis study or a USDT paper portfolio."""
        pairs = {FX_SYMBOL, "USDC_USDT", "BTC_USDC", "ETH_USDC", "SOL_USDC"}
        if (
            self.testnet
            or interval not in ("5m", "4h")
            or not isinstance(symbol, str)
            or (
                symbol not in pairs and not re.fullmatch(r"[A-Z0-9]{1,64}_USDT", symbol)
            )
            or not 0 < end - start <= 900 * INTERVALS[interval]
        ):
            raise ValueError("Invalid public Gate spot candle request")
        return await self._request(
            "GET",
            "/spot/candlesticks",
            query={
                "currency_pair": symbol,
                "interval": interval,
                "from": start,
                "to": end - 1,
            },
        )

    async def fees(self, symbol: str, credentials: Credentials) -> dict:
        rows = await self._request(
            "GET",
            f"/futures/{settle_for(symbol)}/fee",
            query={"contract": symbol},
            credentials=credentials,
        )
        return rows[symbol]


class GateTestnet(GateRest):
    """Private testnet operations with no configurable execution origin or automatic retry."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        credentials: Credentials,
        *,
        product: GateProduct = GateProduct.FUTURES,
        symbols: tuple[str, ...] | None = None,
    ) -> None:
        super().__init__(client, testnet=True)
        self.credentials = credentials
        self.product = GateProduct(product)
        if self.product.price_only:
            raise ValueError("Gate derivative execution requires a crypto product")
        if self.product == GateProduct.FUTURES:
            if symbols is None:
                symbols = UNIVERSE["usdt"]
            if not set(symbols) <= set(UNIVERSE["usdt"]):
                raise ValueError("Test execution supports allowlisted USDT perpetuals")
        if not symbols:
            raise ValueError("Specify the Gate testnet contracts to trade")
        for symbol in symbols:
            self.product.validate(symbol)
        self.symbols = frozenset(symbols)

    async def account_state(self) -> dict:
        account, positions, orders = await asyncio.gather(
            self.account(),
            self.positions(),
            self.orders("open"),
        )
        return {"account": account, "positions": positions, "orders": orders}

    async def account(self) -> dict:
        return await self._private("GET", "/accounts")

    async def positions(self) -> list[dict]:
        if self.product != GateProduct.FUTURES:
            return _rows(await self._private("GET", "/positions"))
        return await self._pages("/positions")

    async def orders(self, status: str, symbol: str | None = None) -> list[dict]:
        if status not in {"open", "finished"}:
            raise ValueError("Invalid Gate order status query")
        filters = {"status": status}
        if symbol:
            self._test_symbol(symbol)
            filters["contract"] = symbol
        return await self._pages("/orders", filters)

    async def fill_history(self, symbol: str | None = None) -> list[dict]:
        if symbol:
            self._test_symbol(symbol)
        if self.product == GateProduct.OPTIONS:
            results = []
            underlyings = {self.product.underlying(item) for item in self.symbols}
            if symbol:
                underlyings = {self.product.underlying(symbol)}
            for underlying in sorted(underlyings):
                query = {"underlying": underlying}
                if symbol:
                    query["contract"] = symbol
                results.extend(await self._pages("/my_trades", query))
            return results
        return await self._pages("/my_trades", {"contract": symbol} if symbol else None)

    async def _pages(self, path: str, query: dict | None = None) -> list[dict]:
        results = []
        for offset in range(0, 1000, 100):
            rows = await self._private(
                "GET",
                path,
                query={**(query or {}), "limit": 100, "offset": offset},
                decimal_sizes=True,
            )
            if not isinstance(rows, list):
                raise GateError(f"Invalid Gate list for {path}")
            results.extend(rows)
            if len(rows) < 100:
                return results
        raise GateError(f"Gate result for {path} exceeds the reconciliation budget")

    async def get_order(self, order_id: str) -> dict:
        if self.product != GateProduct.FUTURES and order_id.startswith("t-"):
            # Only the futures endpoint supports lookup by a custom reference
            matches = [
                row
                for status in ("open", "finished")
                for row in await self.orders(status)
                if row.get("text") == order_id
            ]
            if len(matches) != 1:
                raise GateError("Cannot uniquely resolve the Gate order reference")
            return matches[0]
        return await self._private(
            "GET", f"/orders/{self._order_id(order_id)}", decimal_sizes=True
        )

    async def fills(self, symbol: str, order_id: str) -> list[dict]:
        self._test_symbol(symbol)
        if self.product == GateProduct.OPTIONS:
            order_id = self._order_id(order_id)
            return [
                row
                for row in await self.fill_history(symbol)
                if str(row["order_id"]) == order_id
            ]
        return await self._pages(
            "/my_trades", {"contract": symbol, "order": self._order_id(order_id)}
        )

    async def submit_limit(
        self,
        symbol: str,
        *,
        size: Decimal,
        price: Decimal,
        reference: str,
        max_notional: Decimal,
        tif: str = "gtc",
        reduce_only: bool = False,
    ) -> dict:
        self._test_symbol(symbol)
        if not re.fullmatch(r"t-[A-Za-z0-9_.-]{1,28}", reference):
            raise ValueError("Invalid Gate client reference")
        if (
            tif not in {"gtc", "poc", "ioc"}
            or not all(value.is_finite() for value in (size, price, max_notional))
            or size == 0
            or min(price, max_notional) <= 0
        ):
            raise ValueError("Invalid size, price, notional cap, or time in force")
        if self.product == GateProduct.FUTURES:
            spec = await self.contract(symbol)
            if spec.get("status") != "trading" or spec.get("name", symbol) != symbol:
                raise GateError("Tradeable testnet contract constraints unavailable")
        else:
            spec = await self.instrument(self.product, symbol)
            expiry = (
                "expire_time"
                if self.product == GateProduct.DELIVERY
                else "expiration_time"
            )
            if (
                spec.get("in_delisting")
                or timestamp_ms(spec.get(expiry)) <= current_ms()
                or spec.get("underlying") != self.product.underlying(symbol)
                or (
                    self.product == GateProduct.OPTIONS
                    and spec.get("is_active") is not True
                )
            ):
                raise GateError("Inactive or mismatched Gate testnet contract")

        terms = GateTerms.from_spec(self.product, spec)
        cap_price = price
        if self.product == GateProduct.OPTIONS:
            if size < 0 and not reduce_only:
                raise ValueError("Gate testnet option sales must be reduce-only")
            cap_price = max(price, positive(spec, "underlying_price"))
        terms.check_order(size, price, max_notional, cap_price=cap_price)
        return await self._private(
            "POST",
            "/orders",
            decimal_sizes=True,
            payload={
                "contract": symbol,
                "size": format(size, "f")
                if self.product == GateProduct.FUTURES
                else int(size),
                "price": format(price, "f"),
                "text": reference,
                "tif": tif,
                "reduce_only": reduce_only,
            },
        )

    async def cancel(self, order_id: str) -> dict:
        return await self._private(
            "DELETE", f"/orders/{self._order_id(order_id)}", decimal_sizes=True
        )

    async def _private(self, method: str, path: str, **kwargs):
        if not self.testnet:
            raise GateError("Test execution requires the Gate testnet")
        if self.product != GateProduct.FUTURES:
            kwargs.pop("decimal_sizes", None)
        result = await self._request(
            method, f"{self.product.path}{path}", credentials=self.credentials, **kwargs
        )
        if path.startswith("/orders/"):
            expected = path.removeprefix("/orders/")
            field = "text" if expected.startswith("t-") else "id"
            if not isinstance(result, dict) or str(result.get(field)) != expected:
                raise GateError(
                    "Gate order identity mismatch", uncertain=method != "GET"
                )
        if method == "POST" and (
            not isinstance(result, dict) or result.get("id") is None
        ):
            raise GateError("Unconfirmed Gate order submission", uncertain=True)
        if path != "/accounts":
            rows = result if isinstance(result, list) else [result]
            for row in rows:
                if not isinstance(row, dict):
                    raise GateError(
                        "Malformed Gate testnet response", uncertain=method != "GET"
                    )
                if path == "/positions" and number(row.get("size")) == 0:
                    continue
                if "contract" in row and row["contract"] not in self.symbols:
                    raise GateError(
                        "Unexpected Gate testnet contract", uncertain=method != "GET"
                    )
        return result

    def _order_id(self, order_id: str) -> str:
        pattern = r"[0-9]{1,32}"
        if self.product == GateProduct.FUTURES:
            pattern += r"|t-[A-Za-z0-9_.-]{1,28}"
        if not re.fullmatch(pattern, order_id):
            raise ValueError("Invalid Gate order ID")
        return order_id

    def _test_symbol(self, symbol: str) -> None:
        if symbol not in self.symbols:
            raise ValueError("Gate testnet contract outside the selected market")


def quote_update(bid: object, ask: object, bid_size: object, ask_size: object) -> dict:
    values = {
        "bid": price_text(bid, positive=True),
        "ask": price_text(ask, positive=True),
        "bid_size": price_text(bid_size, positive=True),
        "ask_size": price_text(ask_size, positive=True),
    }
    if not all(values.values()) or Decimal(values["bid"]) >= Decimal(values["ask"]):
        return dict.fromkeys(values)
    return values


async def option_messages(
    names: Sequence[str],
) -> AsyncIterator[tuple[str, dict, int, int]]:
    """Stream a single subscription generation with the publication and receipt clocks."""
    channels = ("options.book_ticker", "options.contract_tickers")
    if not names or len(set(names)) != len(names):
        raise ValueError("Expected distinct Gate option contracts")
    for name in names:
        GateProduct.OPTIONS.validate(name)
    async with websockets.connect(
        OPTION_WS, open_timeout=8, close_timeout=2, max_queue=1024
    ) as socket:
        for channel in channels:
            await socket.send(
                json.dumps(
                    {
                        "time": int(time.time()),
                        "channel": channel,
                        "event": "subscribe",
                        "payload": list(names),
                    }
                )
            )
        while True:
            raw = await asyncio.wait_for(socket.recv(), timeout=10)
            receipt = time.time_ns()
            message = json.loads(raw, parse_float=Decimal)
            if not isinstance(message, dict) or message.get("error"):
                raise GateError("Gate option subscription failed")
            channel = message.get("channel")
            if message.get("event") != "update" or channel not in channels:
                continue
            published = message.get("time")
            if type(published) is not int:
                raise GateError("Gate option publication time missing")
            rows = message.get("result")
            for row in _rows(rows if isinstance(rows, list) else [rows]):
                yield channel, row, published, receipt


async def market_messages(
    settle: str,
    symbols: Sequence[str],
    *,
    testnet: bool = False,
    channels: Sequence[str] = CHANNELS,
) -> AsyncIterator[tuple[str, dict, int]]:
    if not symbols or any(
        settle_for(symbol, public_history=not testnet) != settle for symbol in symbols
    ):
        raise ValueError("Symbols do not match settlement currency")
    origin = TEST_WS if testnet else PUBLIC_WS
    delay = 1
    while True:
        try:
            async with websockets.connect(
                f"{origin}/{settle}",
                additional_headers={"X-Gate-Size-Decimal": "1"},
                open_timeout=8,
                close_timeout=2,
                ping_interval=20,
                max_queue=64,
            ) as socket:
                for channel in channels:
                    await socket.send(
                        json.dumps(
                            {
                                "time": int(time.time()),
                                "channel": channel,
                                "event": "subscribe",
                                "payload": list(symbols),
                            }
                        )
                    )
                while True:
                    raw = await asyncio.wait_for(socket.recv(), timeout=35)
                    message = json.loads(raw, parse_float=Decimal)
                    if message.get("error"):
                        raise GateError(
                            f"Gate subscription rejected for {message.get('channel')}"
                        )
                    if (
                        message.get("event") != "update"
                        or message.get("channel") not in channels
                    ):
                        continue
                    delay = 1
                    rows = message.get("result")
                    for row in rows if isinstance(rows, list) else [rows]:
                        if isinstance(row, dict):
                            yield (
                                message["channel"],
                                row,
                                timestamp_ms(
                                    message.get("time_ms") or message.get("time")
                                ),
                            )
        except (
            OSError,
            TimeoutError,
            websockets.WebSocketException,
            ValueError,
            GateError,
        ) as exc:
            LOG.warning(
                "Gate %s websocket reconnecting (%s)", settle, type(exc).__name__
            )
        await asyncio.sleep(delay)
        delay = min(delay * 2, 20)


async def testnet_notifications(
    credentials: Credentials, user_id: str
) -> AsyncIterator[str]:
    """Yield authenticated notifications that prompt authoritative REST reconciliation."""
    if not re.fullmatch(r"[0-9]{1,30}", user_id):
        raise ValueError("Invalid Gate testnet user ID")
    channels = {
        "futures.orders": [user_id, "!all"],
        "futures.usertrades": [user_id, "!all"],
        "futures.positions": [user_id, "!all"],
        "futures.balances": [user_id],
    }
    delay = 1
    while True:
        try:
            async with websockets.connect(
                f"{TEST_WS}/usdt",
                additional_headers={"X-Gate-Size-Decimal": "1"},
                open_timeout=8,
                close_timeout=2,
                ping_interval=20,
                max_queue=64,
            ) as socket:
                for channel, payload in channels.items():
                    now = int(time.time())
                    text = f"channel={channel}&event=subscribe&time={now}"
                    signature = hmac.new(
                        credentials.secret.encode(), text.encode(), hashlib.sha512
                    ).hexdigest()
                    await socket.send(
                        json.dumps(
                            {
                                "time": now,
                                "channel": channel,
                                "event": "subscribe",
                                "payload": payload,
                                "auth": {
                                    "method": "api_key",
                                    "KEY": credentials.key,
                                    "SIGN": signature,
                                },
                            }
                        )
                    )
                accepted = set()
                while True:
                    raw = await socket.recv()
                    message = json.loads(raw)
                    channel = message.get("channel")
                    if channel not in channels:
                        continue
                    if message.get("error"):
                        raise GateError("Gate rejected a private testnet subscription")
                    result = message.get("result")
                    if (
                        message.get("event") == "subscribe"
                        and isinstance(result, dict)
                        and result.get("status") == "success"
                    ):
                        accepted.add(channel)
                        if len(accepted) == len(channels):
                            delay = 1
                            yield "ready"
                    elif message.get("event") == "update":
                        yield channel
        except (OSError, websockets.WebSocketException, ValueError, GateError) as exc:
            LOG.warning(
                "Gate private testnet stream reconnecting (%s)", type(exc).__name__
            )
        yield "disconnected"
        await asyncio.sleep(delay)
        delay = min(delay * 2, 20)
