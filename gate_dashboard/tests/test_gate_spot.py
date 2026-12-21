"""Check exact Gate spot publication and the standalone spread reader offline."""

import hashlib
import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import duckdb

from gate_dashboard.spot_inputs import _funding
from gate_dashboard.strategy_imports import BacktestRequest, StrategyRegistry
from shared_data.gate_spot import PARTITION, STEP, SpotPage, publish_spot
from shared_data.market_db import DATABASE, connect

PRICE = "1.123456789012345678"
DOWNLOADER = """def fetch(data_root=None, *, cache_dir=None):
    raise AssertionError("Unexpected network download")"""
EXPORT = """import hashlib
from dataclasses import replace
from types import SimpleNamespace
from gate_dashboard.tests.test_strategy_imports import example

HISTORY_START = 0
END = 28800
NAMES = ["BTC"]
TERMS = {{}}
MARKET_SHA = "{market}"
SPOT_FILES = {{"BTC-0.json": "{spot}"}}

def digest(file):
    return hashlib.sha256(file.read_bytes()).hexdigest()

def panel(data):
    return SimpleNamespace(**data)

{downloader}

def replay(request):
    return fetch(request.data_root)

def build_strategy():
    return replace(example(), backtest=replay)
"""


class TestGateSpot(unittest.TestCase):
    def setUp(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = folder / "market, moved" / "normalized"
        self.root.mkdir(parents=True)
        self.manifest = self.root / "manifest.csv"

        self.rows = [
            ["0", "120", PRICE, "2", "1", "1.5", "100", "true"],
            [str(STEP), "0", "1.5", "1.6", "1.2", "1.3", "0", "true"],
        ]

        self.digest = self._store(self.rows)

        self.request = BacktestRequest(
            "demo", "test", 0, 2 * STEP, {}, self.root.parent
        )

    def _store(self, rows: list) -> str:
        data = json.dumps(rows).encode()
        digest = hashlib.sha256(data).hexdigest()
        page = SpotPage("BTC_USDT", 0, 2 * STEP, digest)
        path = page.source(self.root).path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        self.manifest.write_text(
            f"symbol,start_t,end_t,sha256\nBTC_USDT,0,{2 * STEP},{digest}\n",
            encoding="ascii",
        )
        return digest

    def _catalog(self) -> str:
        path = self.root / DATABASE
        with duckdb.connect(str(path)) as db:
            db.execute("""CREATE TABLE candles AS
                SELECT 'gate' AS venue, 'BTC_USDT' AS symbol, t, 5 AS close, 6 AS high,
                    4 AS low, 2 AS volume, 10 AS quote_volume, true AS reported, false AS synthetic
                FROM range(0,28800,300) bars(t)""")
            db.execute("""CREATE TABLE funding AS
                SELECT 'gate' AS venue, 'BTC_USDT' AS symbol, 0 AS t, 1000 AS paid_ms,
                    0.001 AS rate, 5.0 AS mark""")
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def test_spot_preserves_exact_ohlcv_without_changing_the_pinned_catalogue(
        self,
    ) -> None:
        original = self._catalog()
        self.assertEqual(publish_spot(self.root, self.manifest), 2)
        with connect(self.root) as db:
            self.assertEqual(
                db.execute("""SELECT t,close_t,open,high,low,close,volume,quote_volume
                    FROM spot_candles_4h WHERE venue='gate' AND symbol='BTC_USDT'
                    ORDER BY t""").fetchall(),
                [
                    (0, STEP, Decimal("1.5"), 2, 1, Decimal(PRICE), 100, 120),
                    (
                        STEP,
                        2 * STEP,
                        Decimal("1.3"),
                        Decimal("1.6"),
                        Decimal("1.2"),
                        Decimal("1.5"),
                        0,
                        0,
                    ),
                ],
            )
            self.assertEqual(
                db.execute("SELECT DISTINCT close FROM candles").fetchall(), [(5,)]
            )
        self.assertEqual(
            hashlib.sha256((self.root / DATABASE).read_bytes()).hexdigest(), original
        )

    def test_bad_page_never_replaces_the_published_partition(self) -> None:
        publish_spot(self.root, self.manifest)
        path = self.root / PARTITION
        original = path.read_bytes()

        for field, value in (
            (0, "0"),
            (0, "14401"),
            (1, "-1"),
            (2, "NaN"),
            (2, PRICE + "1"),
            (3, "1"),
            (6, "-1"),
            (7, "false"),
        ):
            with self.subTest(field=field, value=value):
                row = self.rows[1].copy()
                row[field] = value
                self._store([self.rows[0], row])
                with self.assertRaises(ValueError):
                    publish_spot(self.root, self.manifest)
                self.assertEqual(path.read_bytes(), original)
        self._store(self.rows[:1])
        with self.assertRaisesRegex(ValueError, "Incomplete"):
            publish_spot(self.root, self.manifest)
        self._store(self.rows)
        self.manifest.write_text(
            self.manifest.read_text().replace(self.digest, "0" * 64), encoding="ascii"
        )
        with self.assertRaisesRegex(ValueError, "Checksum"):
            publish_spot(self.root, self.manifest)
        self.assertEqual(path.read_bytes(), original)

    def test_upload_uses_matching_local_spot_and_perpetual_inputs(self) -> None:
        source = EXPORT.format(
            market=self._catalog(), spot=self.digest, downloader=DOWNLOADER
        )
        registry = StrategyRegistry()
        digest = hashlib.sha256(DOWNLOADER.encode()).hexdigest()
        with patch("gate_dashboard.spot_inputs._DOWNLOADER", digest):
            plugin = registry.validate_upload("example", source.replace("\n", "\r\n"))
            custom = registry.validate_upload(
                "example", source.replace("Unexpected", "Custom")
            )
        with self.assertRaisesRegex(AssertionError, "Custom"):
            custom.backtest(self.request)
        with self.assertRaisesRegex(ValueError, "Restore the Gate spot"):
            plugin.backtest(self.request)

        publish_spot(self.root, self.manifest)
        data = plugin.backtest(self.request)
        self.assertEqual(data.sc[:, 0].tolist(), [float(PRICE), 1.5])
        self.assertEqual(data.sv[:, 0].tolist(), [120, 0])
        self.assertEqual(data.c[:, 0].tolist(), [5, 5])
        self.assertEqual(data.v[:, 0].tolist(), [480, 480])
        self.assertEqual(data.active[:, 0].tolist(), [48, 48])
        self.assertEqual(data.cash[:, 0].tolist(), [0.005, 0])

        self.rows[0][2] = "1.4"
        self._store(self.rows)
        publish_spot(self.root, self.manifest)
        with self.assertRaisesRegex(ValueError, "snapshot changed"):
            plugin.backtest(self.request)

    def test_upload_rejects_a_different_catalogue_or_missing_perpetual(self) -> None:
        original = self._catalog()
        publish_spot(self.root, self.manifest)
        path = self.root / DATABASE
        with duckdb.connect(str(path)) as db:
            db.execute("DELETE FROM candles WHERE t=300")
        changed = hashlib.sha256(path.read_bytes()).hexdigest()

        for market, error in (
            (original, "dated NautilusTrader snapshot"),
            (changed, "Incomplete Gate perpetual"),
        ):
            source = EXPORT.format(
                market=market, spot=self.digest, downloader=DOWNLOADER
            )
            digest = hashlib.sha256(DOWNLOADER.encode()).hexdigest()
            with patch("gate_dashboard.spot_inputs._DOWNLOADER", digest):
                plugin = StrategyRegistry().validate_upload("example", source)
            with self.subTest(market=market), self.assertRaisesRegex(ValueError, error):
                plugin.backtest(self.request)

    def test_funding_uses_settlement_marks_and_rejects_gaps_and_late_payments(
        self,
    ) -> None:
        rate = Decimal("0.000123456789012345")
        payment = (0, 1000, rate, Decimal(2))
        second = (3600, 3600000, -rate, Decimal("1.5"))
        cash, rates = _funding("BTC_USDT", 0, 2 * STEP, [payment, second])
        self.assertEqual(cash, [rate / 2, 0])
        self.assertEqual(rates, [0, 0])

        for end, payments in (
            (2 * STEP, []),
            (3 * STEP, [payment]),
            (2 * STEP, [payment, payment]),
            (2 * STEP, [(0, 300000, rate, Decimal(2))]),
        ):
            with self.subTest(payments=payments), self.assertRaises(ValueError):
                _funding("BTC_USDT", 0, end, payments)
