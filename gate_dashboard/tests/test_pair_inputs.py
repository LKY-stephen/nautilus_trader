"""Exercise the feed actually consumed by the version 1 Shadow sessions."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gate_dashboard.option_feed import GateOptionWindow, native_snapshot
from gate_dashboard.shadow import ShadowStore
from gate_dashboard.strategy_imports import StrategyRegistry
from gate_dashboard.tests.test_option_feed import (
    DAY,
    NS,
    contracts,
    messages,
    observation,
)

CURVATURE = "btc_eth_option_curvature"
DEPTH = "btc_eth_option_depth"
FUNDING = "btc_eth_funding_differential"
PRICES = {"BTCUSDT": "60000", "ETHUSDT": "1500"}

# Older standalone files checked only the UTC date in the shared file reader.
EXPORT = """
import json
import os
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from gate_dashboard.tests.test_strategy_imports import ExampleSession, example

KEY = {key!r}
FEED = {kind!r}
SYMBOLS = ("BTCUSDT", "ETHUSDT")

def _read_feed(day, kind):
    date = datetime.fromtimestamp(day, UTC).date()
    folder = Path(os.environ["TESTSTRATEGY_BTC_ETH_FEED"])
    row = json.loads((folder / f"{{date}}.{{kind}}.json").read_bytes())
    if row["time"] != day:
        raise ValueError("File date and observation day disagree")
    return row

class PaperSession(ExampleSession):
    pending = None

    def _poll(self, day):
        self.pending = _read_feed(day, FEED)

    def settle(self, day):
        return _read_feed(day, "settlement")

def build_strategy():
    return replace(example(), variants={{KEY: KEY}}, create=PaperSession)
"""


class TestPairInputs(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(
            patch.dict(os.environ, TESTSTRATEGY_BTC_ETH_FEED=str(self.folder))
        )
        self.enterContext(patch("time.time_ns", return_value=(DAY + 3) * NS))
        self.store = ShadowStore(self.folder / "runs.sqlite3")
        self.options = self.folder / "2026-07-01.options.json"
        self.data = native_snapshot(DAY, [observation(s) for s in contracts()])
        self.data.update(reference=PRICES, gate_reference=PRICES)

    def session(self, key):
        source = EXPORT.format(key=key, kind="funding" if key == FUNDING else "options")
        plugin = StrategyRegistry().validate_upload("local_copy", source)
        return plugin.create(key, self.store)

    def test_bad_event_with_plausible_asof_cannot_lock_an_uploaded_signal(self) -> None:
        for key in (DEPTH, CURVATURE):
            with self.subTest(key=key):
                run = self.session(key)
                self.data["options"][0]["greeks_event_ns"] = DAY * NS + 1
                self.options.write_text(json.dumps(self.data))
                with self.assertRaises(ValueError):
                    run._poll(DAY)
                self.assertIsNone(run.pending)
                self.data["options"][0]["greeks_event_ns"] = DAY * NS
                self.options.write_text(json.dumps(self.data))
                run._poll(DAY)
                self.assertEqual(run.pending["options"][0]["greeks_event_ns"], DAY * NS)

    def test_funding_cannot_size_from_conflicting_prices_but_ignores_invalid_options(
        self,
    ) -> None:
        run = self.session(FUNDING)
        funding = self.folder / "2026-07-01.funding.json"
        rates = [
            {"time": DAY - i * 28800, "BTCUSDT": "0.01", "ETHUSDT": "0"}
            for i in range(21, 0, -1)
        ]
        self.options.write_text(json.dumps(self.data))

        signal = {
            "time": DAY,
            "reference": dict(PRICES, BTCUSDT="61000"),
            "rates": rates,
        }

        funding.write_text(json.dumps(signal))
        with self.assertRaisesRegex(ValueError, "disagree"):
            run._poll(DAY)
        self.assertIsNone(run.pending)
        self.options.write_text("broken")
        run._poll(DAY)
        self.assertEqual(run.pending, signal)

    def test_funding_and_settlement_use_the_same_checks_as_the_publisher(self) -> None:
        run = self.session(FUNDING)
        funding = self.folder / "2026-07-01.funding.json"
        funding.write_text(json.dumps({"time": DAY, "reference": PRICES, "rates": []}))
        with self.assertRaises(ValueError):
            run._poll(DAY)
        self.assertIsNone(run.pending)
        settlement = self.folder / "2026-07-01.settlement.json"

        for key in (FUNDING, CURVATURE, DEPTH):
            book = self.session(key)
            cash = {"BTCUSDT": "-0.01", "ETHUSDT": "0"}
            invalid = dict(cash, SOLUSDT="3")
            settlement.write_text(
                json.dumps({"time": DAY, "fill": PRICES, "cash": invalid})
            )
            with self.assertRaises(ValueError):
                book.settle(DAY)
            settlement.write_text(
                json.dumps({"time": DAY, "fill": PRICES, "cash": cash})
            )
            self.assertEqual(book.settle(DAY)["cash"], cash)

    def test_depth_only_signal_cannot_lock_a_flat_curvature_target(self) -> None:
        window = GateOptionWindow(DAY, contracts())

        for spec in contracts():
            book, ticker = messages(spec)
            del ticker["delta"]
            window.observe("options.book_ticker", book, DAY - 2, (DAY - 1) * NS)
            window.observe("options.contract_tickers", ticker, DAY - 1, DAY * NS)
        signal = dict(window.snapshot(), reference=PRICES, gate_reference=PRICES)
        self.options.write_text(json.dumps(signal))
        depth = self.session(DEPTH)
        depth._poll(DAY)
        self.assertTrue(depth.pending["depth_only"])
        self.assertNotIn("delta", depth.pending["options"][0])
        curvature = self.session(CURVATURE)
        with self.assertRaisesRegex(ValueError, "delta"):
            curvature._poll(DAY)
        self.assertIsNone(curvature.pending)

        for flag in (False, "true", 1, None):
            self.options.write_text(json.dumps(dict(signal, depth_only=flag)))
            with self.subTest(flag=flag), self.assertRaises(ValueError):
                self.session(DEPTH)._poll(DAY)

    def test_unrelated_upload_keeps_its_own_reader(self) -> None:
        self.options.write_text(json.dumps({"time": DAY, "custom": "yes"}))
        other = self.session("different_strategy")
        other._poll(DAY)
        self.assertEqual(other.pending["custom"], "yes")
