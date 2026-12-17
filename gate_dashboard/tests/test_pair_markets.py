"""Check the public BTC/ETH feed at the HTTP and strategy message boundaries."""

import unittest
from decimal import localcontext
from unittest.mock import patch

import httpx

from gate_dashboard.pair_markets import (
    binance_reference,
    funding_signal,
    gate_reference,
    settlement,
)

DAY = 1782864000  # 2026-07-01 00:00 UTC
REFERENCE = {"BTCUSDT": "58605.400000000000000001", "ETHUSDT": "1571.47"}


def kline(start: int, close: str) -> list:
    return [
        start,
        close,
        close,
        close,
        close,
        "1.5",
        start + 299999,
        "1",
        1,
        "1",
        "1",
        "0",
    ]


def funding_history(symbol: str) -> list[dict]:
    return [
        {
            "symbol": symbol,
            "fundingTime": (DAY - i * 28_800) * 1000 + 1,
            "fundingRate": "0.00010001" if symbol == "BTCUSDT" else "-0.00000001",
        }
        for i in range(1, 22)
    ]


class TestPairMarkets(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.clock = self.enterContext(
            patch(
                "gate_dashboard.pair_markets.current_ms",
                return_value=(DAY + 300) * 1000,
            )
        )

    async def test_midnight_references_use_each_venues_completed_trade_candle(
        self,
    ) -> None:
        gate_prices = {"BTC_USDT": "58602.0", "ETH_USDT": "1571.33"}

        def respond(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.method, "GET")
            self.assertNotIn("KEY", request.headers)
            self.assertNotIn("X-MBX-APIKEY", request.headers)
            params = request.url.params
            self.assertEqual(params["interval"], "5m")

            if request.url.host == "api.gateio.ws":
                self.assertEqual(request.url.path, "/api/v4/futures/usdt/candlesticks")
                self.assertEqual(int(params["from"]), DAY - 300)
                self.assertEqual(int(params["to"]), DAY - 1)
                close = gate_prices[params["contract"]]
                row = dict.fromkeys("ohlc", close)
                return httpx.Response(200, json=[{**row, "t": DAY - 300, "v": 10}])
            self.assertEqual(request.url.host, "fapi.binance.com")
            self.assertEqual(request.url.path, "/fapi/v1/klines")
            self.assertEqual(int(params["startTime"]), (DAY - 300) * 1000)
            self.assertEqual(int(params["endTime"]), DAY * 1000 - 1)
            row = kline((DAY - 300) * 1000, REFERENCE[params["symbol"]])
            return httpx.Response(200, json=[row])

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            self.assertEqual(await binance_reference(client, DAY), REFERENCE)
            self.assertEqual(
                await gate_reference(client, DAY),
                {"BTCUSDT": "58602.0", "ETHUSDT": "1571.33"},
            )

    async def test_prior_funding_rates_exclude_midnight_and_use_scheduled_seconds(
        self,
    ) -> None:
        def respond(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.url.path, "/fapi/v1/fundingRate")
            params = request.url.params
            self.assertEqual(int(params["startTime"]), (DAY - 604800) * 1000 - 10000)
            self.assertEqual(int(params["endTime"]), (DAY - 28800) * 1000 + 10000)
            rows = funding_history(params["symbol"])
            rows[-1]["fundingTime"] -= 10001
            rows[-1]["fundingRate"] = "0"
            return httpx.Response(200, json=rows)

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            result = await funding_signal(client, DAY, REFERENCE)
        self.assertEqual(result["time"], DAY)
        self.assertEqual(result["reference"], REFERENCE)
        rows = result["rates"]
        self.assertEqual(
            [r["time"] for r in rows], list(range(DAY - 604800, DAY, 28800))
        )
        self.assertEqual(rows[0]["BTCUSDT"], "0")
        self.assertEqual(
            rows[-1],
            {"time": DAY - 28800, "BTCUSDT": "0.00010001", "ETHUSDT": "-0.00000001"},
        )

    async def test_settlement_uses_0005_trade_closes_and_three_signed_actual_marks(
        self,
    ) -> None:
        fills = {"BTCUSDT": "61000.01", "ETHUSDT": "1985.16"}

        payments = {
            "BTCUSDT": [
                ("0.0001", "60000.123456789012345678"),
                ("-0.00025", "62000"),
                ("0.0002", "61000"),
            ],
            "ETHUSDT": [("-0.0001", "2100"), ("0", "2000"), ("-0.0002", "1900")],
        }

        def respond(request: httpx.Request) -> httpx.Response:
            params = request.url.params
            symbol = params["symbol"]
            if request.url.path == "/fapi/v1/klines":
                self.assertEqual(int(params["startTime"]), DAY * 1000)
                self.assertEqual(int(params["endTime"]), DAY * 1000 + 299999)
                return httpx.Response(200, json=[kline(DAY * 1000, fills[symbol])])
            self.assertEqual(request.url.path, "/fapi/v1/fundingRate")
            self.assertEqual(int(params["startTime"]), (DAY - 57600) * 1000 - 10000)
            self.assertEqual(int(params["endTime"]), DAY * 1000 + 10000)
            rows = [
                {
                    "symbol": symbol,
                    "fundingTime": (DAY - (2 - i) * 28800) * 1000 + 1,
                    "fundingRate": rate,
                    "markPrice": mark,
                }
                for i, (rate, mark) in enumerate(payments[symbol])
            ]
            return httpx.Response(200, json=rows)

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            with localcontext() as context:
                context.prec = 8
                result = await settlement(client, DAY)
        self.assertEqual(result["time"], DAY)
        self.assertEqual(result["fill"], fills)
        self.assertEqual(
            result["cash"],
            {"BTCUSDT": "2.7000123456789012345678", "ETHUSDT": "-0.5900"},
        )

    async def test_open_and_misaligned_periods_make_no_market_request(self) -> None:
        def unexpected(request: httpx.Request) -> httpx.Response:
            self.fail(f"Requested an open candle from {request.url}")

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(unexpected)
        ) as client:
            self.clock.return_value = DAY * 1000 - 1

            for reader in (gate_reference, binance_reference):
                for day in (DAY, DAY - 1):
                    with (
                        self.subTest(reader=reader, day=day),
                        self.assertRaises(ValueError),
                    ):
                        await reader(client, day)
            self.clock.return_value = (DAY + 300) * 1000 - 1
            with self.assertRaises(ValueError):
                await settlement(client, DAY)

    async def test_funding_requires_exactly_two_positive_references(self) -> None:
        def respond(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200, json=funding_history(request.url.params["symbol"])
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            for prices in (
                {"BTCUSDT": "1"},
                {**REFERENCE, "ETHUSDT": "0"},
                {**REFERENCE, "SOLUSDT": "1"},
            ):
                with self.subTest(prices=prices), self.assertRaises(ValueError):
                    await funding_signal(client, DAY, prices)

    async def test_unexpected_candles_on_one_leg_reject_the_pair(self) -> None:
        opening = DAY - 300
        gate = {"t": opening, "o": "1", "l": "1", "h": "2", "c": "1.5", "v": "3"}
        binance = kline(opening * 1000, "1.5")

        def respond(request: httpx.Request) -> httpx.Response:
            params = request.url.params
            if params.get("symbol") == "BTCUSDT":
                return httpx.Response(200, json=[binance])

            if params.get("contract") == "BTC_USDT":
                return httpx.Response(200, json=[gate])
            return httpx.Response(200, json=rows)

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            for rows in (
                [],
                [gate, gate],
                [{**gate, "t": DAY}],
                [{**gate, "contract": "BTC_USDT"}],
                [{**gate, "v": 0}],
                [{**gate, "h": "1.2"}],
                [{**gate, "c": "NaN"}],
            ):
                with self.subTest(rows=rows), self.assertRaises(ValueError):
                    await gate_reference(client, DAY)

            for rows in (
                [],
                [binance, binance],
                [binance[:6]],
                [kline(DAY * 1000, "1.5")],
                [[*binance[:6], DAY * 1000]],
                [[*binance[:5], "0", *binance[6:]]],
                [kline(opening * 1000, "-1")],
            ):
                with self.subTest(rows=rows), self.assertRaises(ValueError):
                    await binance_reference(client, DAY)

    async def test_signal_rejects_invalid_or_incomplete_funding_history(self) -> None:
        valid = funding_history("BTCUSDT")
        newest = valid[0]

        def respond(request: httpx.Request) -> httpx.Response:
            if request.url.params["symbol"] == "ETHUSDT":
                return httpx.Response(200, json=funding_history("ETHUSDT"))
            return httpx.Response(200, json=rows)

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            for replacement in (
                {},
                valid[1],
                {**newest, "symbol": "ETHUSDT"},
                {**newest, "fundingRate": "Infinity"},
                {**newest, "fundingRate": "1"},
                {**newest, "fundingRate": "0.99999999999999999"},
                {**newest, "fundingRate": "-0.99999999999999999"},
                {**newest, "fundingTime": DAY * 1000},
                {**newest, "fundingTime": (DAY - 28800) * 1000 + 10001},
                {**newest, "fundingTime": (DAY - 28800) * 1000 - 10001},
            ):
                rows = [replacement, *valid[1:]] if replacement else valid[1:]
                with (
                    self.subTest(replacement=replacement),
                    self.assertRaises(ValueError),
                ):
                    await funding_signal(client, DAY, REFERENCE)

    async def test_settlement_fails_without_an_actual_mark_on_either_leg(self) -> None:
        def respond(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/fapi/v1/klines":
                return httpx.Response(200, json=[kline(DAY * 1000, "2")])
            symbol = request.url.params["symbol"]
            rows = [
                {
                    "symbol": symbol,
                    "fundingTime": (DAY - i * 28800) * 1000,
                    "fundingRate": "0.0002",
                    "markPrice": "2.50",
                }
                for i in range(3)
            ]

            if symbol == "ETHUSDT":
                rows[0]["markPrice"] = bad_mark
            return httpx.Response(200, json=rows)

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            for bad_mark in (None, "", "0", "-1", "NaN"):
                with self.subTest(mark=bad_mark), self.assertRaises(ValueError):
                    await settlement(client, DAY)

    async def test_binance_http_failure_cannot_supply_a_price(self) -> None:
        def respond(request: httpx.Request) -> httpx.Response:
            return httpx.Response(429, json=[kline((DAY - 300) * 1000, "2")])

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            with self.assertRaises(httpx.HTTPStatusError):
                await binance_reference(client, DAY)
