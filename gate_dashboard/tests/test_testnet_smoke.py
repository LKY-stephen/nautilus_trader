"""Run the armed two-contract workflow against an in-memory Gate response fixture."""

import asyncio
import gc
import tempfile
import unittest
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from gate_dashboard.gate import Credentials, current_ms
from gate_dashboard.testnet_node import SYMBOLS, start_worker


class TestTestnetRun(unittest.IsolatedAsyncioTestCase):
    async def test_two_contract_rest_cancel_fill_and_reduce_over_native_node(self):
        orders, trades = {}, []
        positions = defaultdict(Decimal)
        calls = []

        async def exchange(
            rest,
            method,
            path,
            *,
            query=None,
            payload=None,
            credentials=None,
            decimal_sizes=False,
        ):
            self.assertTrue(rest.testnet)
            if "/contracts/" in path:
                return {
                    "name": path.rsplit("/", 1)[-1],
                    "status": "trading",
                    "quanto_multiplier": "0.1",
                    "order_price_round": "0.1",
                    "order_size_min": "1",
                    "order_size_max": "100",
                    "enable_decimal": False,
                    "funding_interval": 28800,
                }
            if path.endswith("/accounts"):
                return {
                    "currency": "USDT",
                    "position_mode": "single",
                    "total": "10000",
                    "available": "10000",
                }
            if path.endswith("/positions"):
                return [
                    {
                        "contract": symbol,
                        "size": str(size),
                        "entry_price": "100",
                        "mode": "single",
                    }
                    for symbol, size in positions.items()
                ]
            if path.endswith("/orders"):
                if method == "GET":
                    return [
                        row
                        for row in orders.values()
                        if row["status"] == query["status"]
                    ]
                order_id = str(len(orders) + 1)
                row = {
                    **payload,
                    "id": order_id,
                    "left": str(abs(Decimal(payload["size"]))),
                    "status": "open",
                    "create_time": current_ms() / 1000,
                }
                orders[order_id] = row
                operation = (
                    "rest"
                    if payload["tif"] == "poc"
                    else "reduce"
                    if payload["reduce_only"]
                    else "open"
                )
                calls.append((payload["contract"], operation))
                if operation == "rest":
                    return row
                size = Decimal(payload["size"])
                positions[payload["contract"]] += size
                row.update(
                    left="0",
                    status="finished",
                    fill_price=payload["price"],
                    finish_as="filled",
                )
                trades.append(
                    {
                        "id": len(trades) + 5,
                        "contract": payload["contract"],
                        "order_id": order_id,
                        "size": str(size),
                        "price": payload["price"],
                        "fee": "0.001",
                        "role": "taker",
                        "text": payload["text"],
                        "create_time_ms": current_ms(),
                    }
                )
                return row
            if path.endswith("/my_trades"):
                return [
                    row
                    for row in trades
                    if not (query or {}).get("order")
                    or row["order_id"] == query["order"]
                ]
            order = orders[path.rsplit("/", 1)[-1]]
            if method == "DELETE":
                calls.append((order["contract"], "cancel"))
                order.update(status="finished", finish_as="cancelled")
            return order

        async def feed(settle, symbols, **kwargs):
            trade_id = 0
            while True:
                for symbol in symbols:
                    now = current_ms()
                    yield (
                        "futures.book_ticker",
                        {
                            "s": symbol,
                            "b": "99.9",
                            "a": "100.0",
                            "B": "4",
                            "A": "4",
                            "t": now,
                        },
                        now,
                    )
                    trade_id += 1
                    yield (
                        "futures.trades",
                        {
                            "contract": symbol,
                            "id": trade_id,
                            "size": "1",
                            "price": "100.0",
                            "create_time_ms": now,
                        },
                        now,
                    )
                await asyncio.sleep(0.05)

        with (
            tempfile.TemporaryDirectory() as directory,
            patch("gate_dashboard.gate.GateRest._request", exchange),
            patch("gate_dashboard.nautilus_node.market_messages", feed),
        ):
            await asyncio.wait_for(
                start_worker(
                    Credentials("fixture", "fixture"),
                    Path(directory) / "orders.sqlite3",
                    Decimal(100),
                    arm=True,
                ),
                30,
            )
            gc.collect()
            self.assertEqual(
                calls,
                [
                    (symbol, stage)
                    for symbol in SYMBOLS
                    for stage in ("rest", "cancel", "open", "reduce")
                ],
            )
            self.assertFalse(any(positions.values()))
            self.assertTrue(
                all(order["status"] == "finished" for order in orders.values())
            )
