"""Exercise Gate funding archive fallbacks without contacting an exchange."""

import gzip
import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from gate_dashboard.execution import HOUR
from gate_dashboard.gate import FUNDING_CLOCK_SKEW, GateError
from gate_dashboard.scenarios import archived_funding


class TestFundingArchive(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def write(self, folder: str, stem: str, rows: list) -> None:
        path = self.root / folder / f"{stem}USDT.json.gz"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(gzip.compress(json.dumps(rows).encode()))

    def test_prefixed_files_retain_gate_units_and_exact_settlement_times(self) -> None:
        price = "0.00000156289000000000001"
        rate = "-0.000010000000000000001"
        self.write("settlements/month", "1000PEPE", [{"t": HOUR + 3, "r": rate}])
        self.write("hourly_rl/funding", "1000PEPE", [[HOUR, rate], [3 * HOUR, "0"]])
        self.write("hourly_rl/risk/cycle/marks", "1000PEPE", [[HOUR, price]])

        rates, marks = archived_funding(self.root, "PEPE_USDT", HOUR, 3 * HOUR)

        self.assertEqual(rates, {HOUR: Decimal(rate)})
        self.assertEqual(marks, {HOUR: Decimal(price)})

    def test_direct_files_do_not_mix_with_aliases_or_unverified_prefixes(self) -> None:
        self.write("marks/month", "PEPE", [[HOUR, "1"]])
        self.write("marks/month", "1000PEPE", [[HOUR, "2"]])
        self.write("settlements/month", "1000PEPE", [[HOUR, "0.0001"]])
        self.write("marks/month", "1000BTC", [[HOUR, "10"]])

        self.assertEqual(
            archived_funding(self.root, "PEPE_USDT", 0, 2 * HOUR),
            ({}, {HOUR: Decimal(1)}),
        )
        self.assertEqual(archived_funding(self.root, "BTC_USDT", 0, 2 * HOUR), ({}, {}))

    def test_alias_cannot_borrow_a_different_gate_contract(self) -> None:
        contracts = [{"name": "SHIB_USDT"}, {"name": "1000SHIB_USDT"}]
        (self.root / "gate.json").write_text(json.dumps(contracts), encoding="utf-8")
        self.write("hourly_rl/marks", "1000SHIB", [[HOUR, "2"]])

        with self.assertRaisesRegex(GateError, "Ambiguous.*SHIB_USDT"):
            archived_funding(self.root, "SHIB_USDT", 0, 2 * HOUR)

    def test_alias_conflicts_and_skew_report_original_gate_contract(self) -> None:
        self.write("hourly_rl/funding", "1000000MOG", [[HOUR, "0.0001"]])
        self.write("settlements/month", "1000000MOG", [[HOUR, "0.0002"]])
        with self.assertRaisesRegex(GateError, "conflicting settlements for MOG_USDT"):
            archived_funding(self.root, "MOG_USDT", 0, 2 * HOUR)

        late = HOUR + FUNDING_CLOCK_SKEW + 1
        self.write("settlements/month", "1000000MOG", [[late, "0.0001"]])
        with self.assertRaisesRegex(GateError, "timestamp for MOG_USDT"):
            archived_funding(self.root, "MOG_USDT", 0, 2 * HOUR)

    def test_supplement_only_fills_missing_marks_and_never_adds_a_rate(self) -> None:
        self.write("hourly_rl/marks", "API3", [[HOUR, "1"]])
        self.write(
            "hourly_rl/supplement/1970-01",
            "API3",
            [[0, "5"], [HOUR, "2"], [2 * HOUR, "0.8066"], [3 * HOUR, "4"]],
        )

        rates, marks = archived_funding(self.root, "API3_USDT", HOUR, 3 * HOUR)

        self.assertEqual(rates, {})
        self.assertEqual(marks, {HOUR: Decimal(1), 2 * HOUR: Decimal("0.8066")})

    def test_invalid_or_conflicting_supplements_are_rejected(self) -> None:
        for rows in (
            [{"t": HOUR, "r": "0.0001"}],
            [[HOUR]],
            [[HOUR + 1, "0.8066"]],
            [[HOUR, "Infinity"]],
            [[HOUR, "0"]],
            [[HOUR, "-1"]],
            [[HOUR, "1"], [HOUR, "2"]],
        ):
            with self.subTest(rows=rows):
                self.write("hourly_rl/supplement/1970-01", "API3", rows)
                with self.assertRaisesRegex(GateError, "API3_USDT"):
                    archived_funding(self.root, "API3_USDT", 0, 2 * HOUR)
