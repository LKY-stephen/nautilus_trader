"""Fixtures for the public, research, and testnet transport boundaries."""

import hashlib
import hmac
import json
import unittest
from decimal import Decimal
from unittest.mock import patch

import httpx

from gate_dashboard.basis_research import convergence_screen, currency_at, spreads
from gate_dashboard.gate import (
    Credentials,
    GateError,
    GateRest,
    GateTestnet,
    quote_update,
)
from gate_dashboard.service import basis_row

D = Decimal


class TestGateTransport(unittest.IsolatedAsyncioTestCase):
    async def test_testnet_order_signing_and_cap(self):
        calls = []
        spec = {
            "status": "trading",
            "quanto_multiplier": "0.01",
            "order_price_round": "0.1",
            "order_size_min": "1",
            "order_size_max": "100",
            "enable_decimal": False,
        }

        def handler(request):
            calls.append(request)
            if request.method == "GET":
                return httpx.Response(200, json=spec)
            expected = "\n".join(
                (
                    "POST",
                    "/api/v4/futures/usdt/orders",
                    "",
                    hashlib.sha512(request.content).hexdigest(),
                    "1700000000",
                )
            )
            self.assertEqual(
                request.headers["SIGN"],
                hmac.new(b"secret", expected.encode(), "sha512").hexdigest(),
            )
            self.assertEqual(request.url.host, "api-testnet.gateapi.io")
            self.assertEqual(json.loads(request.content)["size"], "-3")
            self.assertTrue(json.loads(request.content)["reduce_only"])
            return httpx.Response(201, json={"id": "17"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            testnet = GateTestnet(client, Credentials("example", "secret"))
            with patch("gate_dashboard.gate.time.time", return_value=1700000000):
                result = await testnet.submit_limit(
                    "ETH_USDT",
                    size=D("-3"),
                    price=D("1000"),
                    reference="t-test-7",
                    max_notional=D("50"),
                    reduce_only=True,
                )
            self.assertEqual(result, {"id": "17"})
            with self.assertRaises(ValueError):
                await testnet.submit_limit(
                    "ETH_USDT",
                    size=D("6"),
                    price=D("1000"),
                    reference="t-test-8",
                    max_notional=D("50"),
                )
            with self.assertRaises(GateError):
                await GateRest(client)._request(
                    "POST", "/futures/usdt/orders", credentials=testnet.credentials
                )
        self.assertEqual([req.method for req in calls], ["GET", "POST", "GET"])

    async def test_mutation_timeout_is_uncertain_and_never_retried(self):
        calls = []

        def handler(request):
            calls.append(request)
            raise httpx.ReadTimeout("fixture")

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            testnet = GateTestnet(client, Credentials("example", "secret"))
            with self.assertRaises(GateError) as failure:
                await testnet.cancel("17")
            self.assertTrue(failure.exception.uncertain)
        self.assertEqual(len(calls), 1)


class TestMarketResearch(unittest.TestCase):
    def test_basis_carries_conversion_forward_and_books_opposing_funding(self):
        conversion = currency_at({600: D(1), 1500: D(1)}, 0, 1500, 900)
        self.assertNotIn(300, conversion)
        self.assertEqual(conversion[900], D(1))
        usdt = {600: D(100), 1500: D(100)}
        usd1 = {600: D(104), 1500: D(101)}
        basis = spreads(usdt, usd1, conversion)
        markets = (
            (usdt, {900: D(100)}, {900: D("0.001")}),
            (usd1, {900: D(103)}, {900: D("0.002")}),
        )
        signal = [(300, D(0), D(4))]
        (trade,) = convergence_screen(markets, basis, conversion, signal, 15)["events"]
        self.assertEqual((trade["opened"], trade["closed"]), (600, 1500))
        self.assertEqual(trade["funding_bp"], D("10.6"))
        self.assertEqual(trade["fees_bp"], D("30.375"))
        self.assertEqual(trade["net_bp"], D("280.225"))
        self.assertTrue(trade["converged"])
        del conversion[900]
        self.assertEqual(
            convergence_screen(markets, basis, conversion, signal, 15)["events"], []
        )

    def test_basis_uses_directional_quotes_and_rejects_old_quotes(self):
        self.assertIsNone(quote_update("101", "100", "1", "1")["bid"])
        rows = {
            "BTC_USDT": {
                "bid": "99",
                "ask": "100",
                "last": "100",
                "quote_at": 9000,
                "stale": False,
                "quote_stale": False,
            },
            "BTC_USD1": {
                "bid": "102",
                "ask": "105",
                "last": "103",
                "quote_at": 9000,
                "stale": False,
                "quote_stale": False,
            },
        }
        fx = {"bid": "1", "ask": "1", "last": "1", "at": 9000}
        result = basis_row("BTC", rows, fx, 10000)
        self.assertEqual(D(result["sell_usd1"]), D(200))
        self.assertLess(D(result["buy_usd1"]), D(0))
        rows["BTC_USD1"]["quote_at"] = 2000
        self.assertIsNone(basis_row("BTC", rows, fx, 10000)["sell_usd1"])
