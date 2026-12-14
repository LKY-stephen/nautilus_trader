"""Fixtures for the public, research, and testnet transport boundaries."""

import hashlib
import hmac
import json
import unittest
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import httpx

from gate_dashboard.backtest import (
    Candle,
    WilderRsi,
    run_gate_backtest,
    shock,
    simulate,
)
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


class TestScalpFunding(unittest.IsolatedAsyncioTestCase):
    async def test_gate_publication_delay_uses_scheduled_hour_mark(self):
        end = 5 * 86_400
        interval = 28_800
        delayed = end - 3 * interval
        gate = AsyncMock()
        gate.contract.return_value = {
            "quanto_multiplier": "10",
            "order_size_min": "1",
            "order_size_max": "1000",
            "taker_fee_rate": "0.00075",
            "funding_interval": interval,
        }
        gate.funding.return_value = [
            {"t": t + (t == delayed), "r": "0.001"}
            for t in range(end - 2 * 86_400, end, interval)
        ]

        async def candles(symbol, period, start, stop, *, mark=False):
            step = 3600 if mark else 300
            return [
                {"t": timestamp, **dict.fromkeys("ohlc", "100"), "v": "1"}
                for timestamp in range(start, stop, step)
            ]

        gate.historical_candles.side_effect = candles
        with (
            patch("gate_dashboard.backtest.current_ms", return_value=end * 1000),
            patch("gate_dashboard.backtest.simulate", wraps=simulate) as engine,
        ):
            await run_gate_backtest(gate, "XRP_USDT", 2)
        funding = engine.call_args.args[-1]
        self.assertEqual(funding[delayed], (D("0.001"), D(100)))
        self.assertNotIn(delayed + 1, funding)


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

    def test_closed_hour_rsi_extremes_and_shock_filter(self):
        for seq, expected in [(range(15), 100), (range(15, 0, -1), 0), ([25] * 15, 50)]:
            rsi = WilderRsi()
            outputs = [rsi.update(D(close)) for close in seq]
            self.assertEqual(outputs[:-1], [None] * 14)
            self.assertEqual(outputs[-1], expected)
        quiet = Candle(0, D("100"), D("100.1"), D("99.9"), D("100"))
        sudden = Candle(300, D("100"), D("103"), D("99"), D("102"))
        self.assertFalse(shock(quiet, [quiet] * 24))
        self.assertTrue(shock(sudden, [quiet] * 24))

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

    def test_flat_fixture_stays_flat_and_uses_no_future_prices(self):
        candles = [
            Candle(t, D("100"), D("100.01"), D("99.99"), D("100"))
            for t in range(0, 72 * 3600, 300)
        ]
        result = simulate(
            candles, "BTC_USDT", 48 * 3600, D("0.01"), D(1), D(100), D("0.00075"), {}
        )
        self.assertEqual(result["trade_count"], 0)
        self.assertEqual(D(result["net"]), 0)
        self.assertEqual(D(result["trend_rsi"]), 50)

    def test_rsi_pullback_enters_next_open_unless_signal_range_or_open_gaps(self):
        warmup = 48 * 12
        for moved in (None, "gap", "range"):
            with self.subTest(moved=moved):
                candles = []
                close = D(100)
                for index in range(warmup + 65):
                    opening = close
                    if index < warmup:
                        close += D("0.025")
                    elif index < warmup + 12:
                        close -= D("0.11")
                    else:
                        close += D("0.12")
                    if moved == "gap" and index == warmup + 17:
                        opening *= D("1.004")
                    width = (
                        D("0.45")
                        if moved == "range" and index == warmup + 16
                        else D("0.02")
                    )
                    candles.append(
                        Candle(
                            index * 300,
                            opening,
                            max(opening, close) + width,
                            min(opening, close) - width,
                            close,
                        )
                    )
                result = simulate(
                    candles,
                    "BTC_USDT",
                    warmup * 300,
                    D("0.01"),
                    D(1),
                    D(10000),
                    D("0.00075"),
                    {},
                )
                if moved:
                    self.assertEqual(result["trade_count"], 0)
                    self.assertEqual(result["shock_blocks"], 1)
                else:
                    self.assertEqual(result["trade_count"], 1)
                    self.assertEqual(result["trades"][0]["side"], "Long")
                    self.assertEqual(result["trades"][0]["opened"], (warmup + 17) * 300)
