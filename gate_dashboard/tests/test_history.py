"""Exercise persistent market inputs with no network access."""

import gzip
import json
import tempfile
import unittest
from argparse import Namespace
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from gate_dashboard import backtest_worker
from gate_dashboard.execution import HOUR
from gate_dashboard.gate import GateError, GateRest
from gate_dashboard.history import open_history
from gate_dashboard.strategy_uploads import UploadStore

SYMBOL = "BTC_USDT"
PRICE = "1234.000000000000000001"


def candles(start: int, end: int) -> list[dict]:
    return [
        {"t": t, "o": PRICE, "h": "1240", "l": "1230", "c": PRICE, "v": "2.3"}
        for t in range(start, end, 300)
    ]


class TestMarketHistory(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.database = root / "state" / "history.sqlite3"
        self.archive = root / "market"
        self.archive.mkdir()
        self.request = self.enterContext(patch.object(GateRest, "_request"))

    def test_uploaded_backtest_reports_the_first_local_gap_and_retries_from_disk(
        self,
    ) -> None:
        source = """from dataclasses import replace
from gate_dashboard.tests.test_strategy_imports import example

def replay(request):
    bars = request.history.bars("0G_USDT", end=request.start + 900)
    return {
        "closes": [str(bar.close) for bar in bars.values()],
        "curve": [{"t": request.start, "c": 100}, {"t": request.end, "c": 100}],
        "trades": [],
    }

def build_strategy():
    return replace(example(), backtest=replay)
"""
        UploadStore(self.database.parent).save(
            "book", "book.py", source, previous_enabled=None
        )
        args = Namespace(
            strategy_root=None,
            uploaded=True,
            history_db=self.database,
            package="book",
            source_id=None,
            strategy="demo",
            period="crash",
            options="{}",
        )
        self.enterContext(patch.object(backtest_worker, "MARKET", self.archive))
        path = self.archive / "positioning" / "gate" / "202510" / "0G_USDT.gz"
        path.parent.mkdir(parents=True)
        with gzip.open(path, "wt", encoding="utf-8") as stream:
            for t in (1760044500, 1760045100):
                stream.write(f"{t},2,{PRICE},1240,1230,{PRICE}\n")
        self.request.side_effect = AssertionError("Backtest contacted Gate")

        with self.assertRaisesRegex(
            ValueError, "5m candle for 0G_USDT at 2025-10-09 21:20 UTC"
        ):
            backtest_worker._imported(args)

        with gzip.open(path, "wt", encoding="utf-8") as stream:
            stream.write("1760044800,2,1235,1240,1230,1235\n")
        report = backtest_worker._imported(args)
        self.assertEqual(report["closes"], [PRICE, "1235", PRICE])
        self.assertEqual(report["history"], {"requests": 0, "inserted": 1})
        self.request.assert_not_awaited()

    def test_local_history_requires_stored_terms_rates_and_marks(self) -> None:
        spec = {
            "name": SYMBOL,
            "order_size_min": "1",
            "order_size_max": "1000",
            "quanto_multiplier": "0.001",
            "taker_fee_rate": "0.00075",
            "funding_interval": HOUR,
        }
        with open_history(
            self.database, self.archive, HOUR, 2 * HOUR, local_only=True
        ) as history:
            with self.assertRaisesRegex(ValueError, "contract.*BTC_USDT"):
                history.contract(SYMBOL)
            (self.archive / "gate.json").write_text(
                json.dumps([spec]), encoding="utf-8"
            )
            with self.assertRaisesRegex(
                ValueError, "funding.*BTC_USDT.*1970-01-01 01:00 UTC"
            ):
                history.settlements(SYMBOL)

            rates = self.archive / "settlements" / "month" / "BTCUSDT.json.gz"
            rates.parent.mkdir(parents=True)
            rates.write_bytes(gzip.compress(json.dumps([[HOUR, "0.001"]]).encode()))
            with self.assertRaisesRegex(
                ValueError, "mark.*BTC_USDT.*1970-01-01 01:00 UTC"
            ):
                history.settlements(SYMBOL)

            marks = self.archive / "marks" / "month" / "BTCUSDT.json.gz"
            marks.parent.mkdir(parents=True)
            marks.write_bytes(gzip.compress(json.dumps([[HOUR, PRICE]]).encode()))
            self.assertEqual(
                history.settlements(SYMBOL), {HOUR: (Decimal("0.001"), Decimal(PRICE))}
            )
            self.assertEqual(history.requests, 0)
        self.request.assert_not_awaited()

    def test_only_fetches_holes_and_reuses_candles_across_intervals_and_workers(
        self,
    ) -> None:
        path = self.archive / "positioning" / "gate" / "197001" / f"{SYMBOL}.gz"
        path.parent.mkdir(parents=True)
        with gzip.open(path, "wt", encoding="utf-8") as stream:
            for t in (300, 900, 1200):
                stream.write(f"{t},2.3,{PRICE},1240,1230,{PRICE}\n")

        self.request.side_effect = [
            candles(600, 900),
            candles(0, 300),
            candles(1500, 1800),
        ]

        with open_history(self.database, self.archive, 300, 1500) as history:
            result = history.bars(SYMBOL)
            self.assertEqual(list(result), [300, 600, 900, 1200])
            self.assertEqual(result[600].close, Decimal(PRICE))
            self.assertEqual(history.requests, 1)
            self.assertEqual(history.inserted, 4)

        path.unlink()
        with open_history(self.database, self.archive, 0, 1800) as history:
            result = history.bars(SYMBOL, "15m")
            self.assertEqual(list(result), [0, 900])
            self.assertEqual(result[0].volume, Decimal("6.9"))
            self.assertEqual(result[900].open, Decimal(PRICE))
            self.assertEqual(history.inserted, 2)

        with open_history(self.database, self.archive, 0, 1800) as history:
            self.assertEqual(history.bars(SYMBOL, "15m"), result)
            self.assertEqual(len(history.bars(SYMBOL)), 6)
            self.assertEqual((history.requests, history.inserted), (0, 0))

        queries = [call.kwargs["query"] for call in self.request.await_args_list]
        self.assertEqual(
            [(q["from"], q["to"]) for q in queries],
            [(600, 899), (0, 299), (1500, 1799)],
        )

    def test_failed_and_partial_pages_never_turn_missing_data_into_cache_hits(
        self,
    ) -> None:
        self.request.side_effect = [
            GateError("Unavailable"),
            candles(300, 600),
            candles(0, 300),
            candles(600, 900),
        ]

        with open_history(self.database, self.archive, 0, 900) as history:
            with self.assertRaisesRegex(GateError, "Unavailable"):
                history.bars(SYMBOL)
            with self.assertRaisesRegex(GateError, "Incomplete"):
                history.bars(SYMBOL)
        with open_history(self.database, self.archive, 0, 900) as history:
            self.assertEqual(len(history.bars(SYMBOL)), 3)
            self.assertEqual(history.inserted, 2)
        self.assertEqual(self.request.await_count, 4)

    def test_invalid_prices_times_and_duplicates_are_rejected_before_writing(
        self,
    ) -> None:
        row = candles(0, 300)[0]
        with open_history(self.database, self.archive, 0, 300) as history:
            for page in (
                [row, row],
                [{**row, "t": 1}],
                [{**row, "c": "NaN"}],
                [{**row, "h": "1"}],
            ):
                self.request.return_value = page
                with self.subTest(page=page), self.assertRaises(GateError):
                    history.bars(SYMBOL)
            self.assertEqual(history.inserted, 0)
            with self.assertRaises(ValueError):
                history.bars(SYMBOL, end=600)
            with self.assertRaises(ValueError):
                history.bars("../BTC_USDT")
            self.assertEqual(self.request.await_count, 4)

    def test_paging_symbol_isolation_and_empty_trading_intervals(self) -> None:
        end = 2001 * 300
        blank = {**candles(0, 300)[0], "v": "0"}

        self.request.side_effect = [
            candles(0, 2000 * 300),
            candles(2000 * 300, end),
            [blank],
        ]

        with open_history(self.database, self.archive, 0, end) as history:
            self.assertEqual(len(history.bars(SYMBOL)), 2001)
            self.assertEqual(history.bars("ETH_USDT", end=300), {})
            self.assertEqual(history.bars("ETH_USDT", end=300), {})
            self.assertEqual(history.requests, 3)

    def test_settlements_fill_only_missing_rates_and_marks_and_pin_contract(
        self,
    ) -> None:
        spec = {
            "name": SYMBOL,
            "order_size_min": "1",
            "order_size_max": "1000",
            "quanto_multiplier": "0.001",
            "taker_fee_rate": "0.00075",
            "funding_interval": HOUR,
        }

        (self.archive / "gate.json").write_text(json.dumps([spec]), encoding="utf-8")
        for field, rows in (
            ("settlements", [[HOUR, "0.001"], [3 * HOUR, "0.003"]]),
            ("marks", [[HOUR, PRICE], [2 * HOUR, PRICE]]),
        ):
            path = self.archive / field / "month" / "BTCUSDT.json.gz"
            path.parent.mkdir(parents=True)
            path.write_bytes(gzip.compress(json.dumps(rows).encode()))

        self.request.side_effect = [
            [{"t": 2 * HOUR + 3, "r": "-0.00012"}],
            [{"t": 3 * HOUR - 900, "c": "1240"}],
        ]

        with open_history(self.database, self.archive, HOUR, 4 * HOUR) as history:
            result = history.settlements(SYMBOL)
            self.assertEqual(result[2 * HOUR], (Decimal("-0.00012"), Decimal(PRICE)))
            self.assertEqual(result[3 * HOUR], (Decimal("0.003"), Decimal(1240)))
        self.archive.rename(self.archive.with_name("removed"))
        with open_history(self.database, self.archive, HOUR, 4 * HOUR) as history:
            self.assertEqual(history.contract(SYMBOL), spec)
            self.assertEqual(history.settlements(SYMBOL), result)
            self.assertEqual(history.requests, 0)
        rate, mark = [call.kwargs["query"] for call in self.request.await_args_list]
        self.assertEqual((rate["from"], rate["to"]), (2 * HOUR, 3 * HOUR - 1))
        self.assertEqual(mark["contract"], "mark_BTC_USDT")

    def test_mark_retry_reuses_rates_even_when_the_schedule_changes(self) -> None:
        self.request.side_effect = [
            {
                "name": SYMBOL,
                "order_size_min": "1",
                "order_size_max": "1000",
                "quanto_multiplier": "0.001",
                "taker_fee_rate": "0.00075",
                "funding_interval": 8 * HOUR,
            },
            [{"t": 8 * HOUR + 1, "r": "0.001"}, {"t": 12 * HOUR, "r": "0.002"}],
            [{"t": 8 * HOUR - 900, "c": "100"}],
            GateError("Unavailable"),
            [{"t": 12 * HOUR - 900, "c": "101"}],
        ]

        with (
            open_history(self.database, self.archive, 8 * HOUR, 16 * HOUR) as history,
            self.assertRaisesRegex(GateError, "Unavailable"),
        ):
            history.settlements(SYMBOL)
        with open_history(self.database, self.archive, 8 * HOUR, 16 * HOUR) as history:
            result = history.settlements(SYMBOL)
            self.assertEqual(history.requests, 1)
            self.assertEqual(result[8 * HOUR], (Decimal("0.001"), Decimal(100)))
            self.assertNotIn(8 * HOUR + 1, result)
            self.assertEqual(result[12 * HOUR], (Decimal("0.002"), Decimal(101)))
            self.assertEqual(
                history.settlements(SYMBOL, start=11 * HOUR, end=13 * HOUR),
                {12 * HOUR: result[12 * HOUR]},
            )
            self.assertEqual(history.requests, 1)


class TestHistoricalTransport(unittest.IsolatedAsyncioTestCase):
    async def test_public_history_preserves_unquoted_decimals_without_expanding_testnet(
        self,
    ) -> None:
        import httpx

        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.params["contract"], "ADA_USDT")
            self.assertNotIn("KEY", request.headers)

            return httpx.Response(
                200, content=b'[{"t":300,"c":1234.000000000000000001}]'
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            rows = await GateRest(client).historical_candles("ADA_USDT", "5m", 300, 600)
            self.assertEqual(rows[0]["c"], Decimal(PRICE))
            with self.assertRaises(ValueError):
                await GateRest(client, testnet=True).historical_candles(
                    "ADA_USDT", "5m", 300, 600
                )
