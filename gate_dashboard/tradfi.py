"""Signed Gate testnet operations for stock options, stocks, and CFDs."""

import re
from dataclasses import dataclass
from decimal import Decimal

import httpx

from .gate import Credentials, GateError, GateRest, _data, _rows
from .products import GateProduct, GateTerms


@dataclass(frozen=True)
class OrderReceipt:
    """Distinguish an accepted order from a queued Gate task."""

    order_id: str | None = None
    task_id: str | None = None


def _identifier(value: object) -> str:
    if not re.fullmatch(r"[1-9][0-9]{0,31}", str(value)):
        raise ValueError("Invalid Gate order or task ID")
    return str(value)


class GateTradFiTestnet(GateRest):
    """Access one explicitly selected market on the fixed Gate testnet origin."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        credentials: Credentials,
        *,
        product: GateProduct,
        symbol: str,
    ) -> None:
        super().__init__(client, testnet=True)
        self.credentials = credentials
        self.product = GateProduct(product)
        if not self.product.price_only:
            raise ValueError("Expected a Gate stock, stock option, or CFD")
        self.product.validate(symbol)
        self.symbol = symbol

    async def _private(
        self,
        method: str,
        path: str,
        *,
        query: dict | None = None,
        payload: dict | None = None,
    ) -> dict:
        if not self.testnet:
            raise GateError("Gate testnet required")
        result = await self._request(
            method, path, query=query, payload=payload, credentials=self.credentials
        )
        try:
            return _data(result)
        except GateError as e:
            raise GateError(
                "Unconfirmed Gate response", uncertain=method != "GET"
            ) from e

    async def account(self) -> dict:
        path = "/tradfi" if self.product == GateProduct.TRADFI else "/stock"
        return await self._private("GET", f"{path}/users/assets")

    async def positions(self) -> list[dict]:
        return await self._list("/positions")

    async def orders(self, *, finished: bool = False) -> list[dict]:
        return await self._list("/orders/history" if finished else "/orders")

    async def _list(self, path: str) -> list[dict]:
        rows = []
        query = {}
        if self.product != GateProduct.TRADFI or path == "/orders/history":
            query["symbol"] = self.symbol
        for page in range(1, 51):
            if path == "/orders/history" and self.product != GateProduct.TRADFI:
                query.update(page=page, page_size=100)
            data = await self._private("GET", self.product.path + path, query=query)
            rows.extend(
                row for row in _rows(data.get("list")) if row["symbol"] == self.symbol
            )
            if page >= data.get("total_page", 1):
                return rows
        raise GateError("Gate order history exceeds the lookup budget")

    async def submit_limit(
        self,
        *,
        size: Decimal,
        price: Decimal,
        reference: str,
        max_notional: Decimal,
        tif: str = "day",
    ) -> OrderReceipt:
        if self.product == GateProduct.TRADFI:
            raise ValueError("Gate CFDs require a trigger or market order")
        option = self.product == GateProduct.STOCK_OPTIONS
        if tif != "day" and not (option and tif == "gtc"):
            raise ValueError("Unsupported Gate stock time in force")
        if not re.fullmatch(r"t-[A-Za-z0-9_.-]{1,28}", reference):
            raise ValueError("Invalid Gate client reference")
        spec = await self.instrument(self.product, self.symbol)
        terms = GateTerms.from_spec(self.product, spec)
        terms.check_order(size, price, max_notional, cap_price=price)
        if (
            spec.get("quote_currency") != "USD"
            or str(spec.get("trade_mode")) != "4"
            or (option and spec.get("trade_status") != "open")
            or (
                not option
                and spec.get("trade_status")
                not in {"pre_market", "open", "post_market", "night_market"}
            )
        ):
            raise GateError("Gate instrument unavailable for USD stock trading")
        payload = {
            "symbol": self.symbol,
            "side": 2 if size > 0 else 1,
            "price": format(price, "f"),
            "time_in_force": tif,
            "client_order_id": reference,
        }
        if option:
            payload.update(order_type="limit", quantity=format(size.copy_abs(), "f"))
        else:
            payload.update(
                price_type="limit",
                trading_session="all",
                volume=format(size.copy_abs(), "f"),
            )
        return await self._submit(payload)

    async def submit_trigger(
        self, *, size: Decimal, price: Decimal, max_notional: Decimal
    ) -> OrderReceipt:
        """Submit a CFD trigger with a cap on trigger notional, in Gate lots."""
        if self.product != GateProduct.TRADFI:
            raise ValueError("Gate trigger orders require a CFD")
        data = await self._private(
            "GET", "/tradfi/symbols/detail", query={"symbols": self.symbol}
        )
        specs = _rows(data.get("list"))
        if (
            len(specs) != 1
            or specs[0].get("symbol") != self.symbol
            or specs[0].get("settlement_currency") != "USD"
            or str(specs[0].get("trade_mode")) != "4"
        ):
            raise GateError("Tradeable Gate USD CFD terms unavailable")
        terms = GateTerms.from_spec(self.product, specs[0])
        terms.check_order(size, price, max_notional, cap_price=price)
        return await self._submit(
            {
                "symbol": self.symbol,
                "price_type": "trigger",
                "price": format(price, "f"),
                "side": 2 if size > 0 else 1,
                "volume": format(size.copy_abs(), "f"),
            }
        )

    async def _submit(self, payload: dict) -> OrderReceipt:
        data = await self._private(
            "POST", f"{self.product.path}/orders", payload=payload
        )
        try:
            identifier = _identifier(data.get("id"))
        except ValueError as e:
            raise GateError("Missing Gate submission identity", uncertain=True) from e
        if self.product == GateProduct.STOCK_OPTIONS:
            return OrderReceipt(order_id=identifier)
        return OrderReceipt(task_id=identifier)

    async def task(self, task_id: str) -> dict:
        if self.product != GateProduct.TRADFI:
            raise ValueError("Only Gate CFDs expose an order task log")
        data = await self._private("GET", f"/tradfi/orders/log/{_identifier(task_id)}")
        if str(data.get("log_id")) != task_id or data.get("symbol") != self.symbol:
            raise GateError("Gate CFD task identity mismatch")
        return data

    async def get_order(self, order_id: str) -> dict:
        order_id = _identifier(order_id)
        if self.product == GateProduct.STOCK_OPTIONS:
            row = await self._private("GET", f"/stock_options/orders/{order_id}")
            if (
                str(row.get("order_id")) == order_id
                and row.get("symbol") == self.symbol
            ):
                return row
        else:
            for finished in (False, True):
                for row in await self.orders(finished=finished):
                    if str(row["order_id"]) == order_id:
                        return row
        raise GateError("No matching Gate order")

    async def cancel(self, order_id: str) -> dict:
        await self.get_order(order_id)
        return await self._private(
            "DELETE", f"{self.product.path}/orders/{_identifier(order_id)}"
        )
