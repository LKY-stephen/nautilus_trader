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

PUBLIC_REST = "https://api.gateio.ws"
TEST_REST = "https://api-testnet.gateapi.io"
PUBLIC_WS = "wss://fx-ws.gateio.ws/v4/ws"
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
    if public_history and re.fullmatch(r"[A-Z0-9]{1,64}_USDT", symbol):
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
                method, url, headers=headers, content=body
            )
        except httpx.TransportError as exc:
            raise GateError(
                "Gate transport unavailable", uncertain=method != "GET"
            ) from exc
        try:
            # Preserve unquoted market prices and rates before writing historical inputs
            if not self.testnet and credentials is None:
                result = response.json(parse_float=Decimal)
            else:
                result = response.json()
        except ValueError as exc:
            raise GateError(
                f"Invalid Gate response (HTTP {response.status_code})",
                uncertain=method != "GET",
            ) from exc
        if not response.is_success:
            label = result.get("label") if isinstance(result, dict) else None
            raise GateError(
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

    async def tickers(self, settle: str) -> list[dict]:
        if settle not in UNIVERSE or (self.testnet and settle != "usdt"):
            raise ValueError("Invalid settlement currency")
        return await self._request(
            "GET", f"/futures/{settle}/tickers", decimal_sizes=True
        )

    async def candles(self, symbol: str, interval: str, limit: int = 120) -> list[dict]:
        if interval not in INTERVALS or not 1 <= limit <= 500:
            raise ValueError("Invalid candle interval or limit")
        rows = await self._request(
            "GET",
            f"/futures/{settle_for(symbol)}/candlesticks",
            query={"contract": symbol, "interval": interval, "limit": limit},
            decimal_sizes=True,
        )
        result = []
        for row in rows:
            start = int(row["t"])
            if (start + INTERVALS[interval]) * 1000 > current_ms():
                continue
            fields = {key: price_text(row.get(key), positive=True) for key in "ohlc"}
            if all(fields.values()):
                result.append(
                    {"t": start, **fields, "volume": price_text(row.get("v"))}
                )
        return sorted(result, key=lambda row: row["t"])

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

    async def historical_spot(self, symbol: str, start: int, end: int) -> list:
        pairs = {FX_SYMBOL, "USDC_USDT", "BTC_USDC", "ETH_USDC", "SOL_USDC"}
        if self.testnet or symbol not in pairs or not 0 < end - start <= 900 * 300:
            raise ValueError("Invalid public Gate spot candle request")
        return await self._request(
            "GET",
            "/spot/candlesticks",
            query={
                "currency_pair": symbol,
                "interval": "5m",
                "from": start,
                "to": end - 1,
            },
        )

    async def conversion(self) -> dict | None:
        if self.testnet:
            raise ValueError("The spot conversion feed uses the public production API")
        rows = await self._request(
            "GET", "/spot/tickers", query={"currency_pair": FX_SYMBOL}
        )
        if not rows:
            return None
        row = rows[0]
        return {
            key: price_text(row.get(source), positive=True)
            for key, source in {
                "bid": "highest_bid",
                "ask": "lowest_ask",
                "last": "last",
            }.items()
        }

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

    def __init__(self, client: httpx.AsyncClient, credentials: Credentials) -> None:
        super().__init__(client, testnet=True)
        self.credentials = credentials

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
        return await self._private(
            "GET", f"/orders/{self._order_id(order_id)}", decimal_sizes=True
        )

    async def fills(self, symbol: str, order_id: str) -> list[dict]:
        self._test_symbol(symbol)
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
        spec = await self.contract(symbol)
        multiplier = number(spec.get("quanto_multiplier"))
        tick = number(spec.get("order_price_round"))
        minimum = number(spec.get("order_size_min"))
        maximum = number(spec.get("order_size_max"))
        if spec.get("status") != "trading" or None in (
            multiplier,
            tick,
            minimum,
            maximum,
        ):
            raise GateError("Tradeable testnet contract constraints unavailable")
        if (
            multiplier <= 0
            or tick <= 0
            or minimum <= 0
            or not minimum <= abs(size) <= maximum
            or price % tick
            or (spec.get("enable_decimal") is not True and size % 1)
            or abs(size) * multiplier * price > max_notional
        ):
            raise ValueError(
                "Order exceeds testnet contract constraints or its notional cap"
            )
        return await self._private(
            "POST",
            "/orders",
            decimal_sizes=True,
            payload={
                "contract": symbol,
                "size": format(size, "f"),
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
        return await self._request(
            method, f"/futures/usdt{path}", credentials=self.credentials, **kwargs
        )

    @staticmethod
    def _order_id(order_id: str) -> str:
        if not re.fullmatch(r"[0-9]{1,32}|t-[A-Za-z0-9_.-]{1,28}", order_id):
            raise ValueError("Invalid Gate order ID")
        return order_id

    @staticmethod
    def _test_symbol(symbol: str) -> None:
        if symbol not in UNIVERSE["usdt"]:
            raise ValueError("Test execution supports allowlisted USDT contracts")


def ticker_update(row: dict) -> dict:
    result = {}
    for key, field in {
        "last": "last",
        "mark": "mark_price",
        "index": "index_price",
        "change": "change_percentage",
        "funding": "funding_rate",
        "volume": "volume_24h_quote",
    }.items():
        value = price_text(row.get(field), positive=key in {"last", "mark", "index"})
        if value is not None:
            result[key] = value
    return result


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


async def market_messages(
    settle: str,
    symbols: Sequence[str],
    *,
    testnet: bool = False,
    channels: Sequence[str] = CHANNELS,
) -> AsyncIterator[tuple[str, dict, int]]:
    if not symbols or any(settle_for(symbol) != settle for symbol in symbols):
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
