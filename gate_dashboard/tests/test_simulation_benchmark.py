"""Exercise the offline benchmark with local ledgers and controlled market observations."""

import json
import tempfile
import unittest
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from gate_dashboard.execution import DAY, MarketBar
from gate_dashboard.performance import report
from gate_dashboard.simulation_benchmark import candle_statistics, evaluate
from gate_dashboard.strategy_imports import BacktestRequest

START = int(datetime(2026, 1, 1, tzinfo=UTC).timestamp())
END = START + 347 * DAY


def _account(volume: int, seed: int | None = None) -> dict:
    request = BacktestRequest("example", "reference", START, END, {}, Path("."))
    trades = []
    if volume:
        trades.append(
            {
                "symbol": "BTC_USDT",
                "side": "Long",
                "opened": START,
                "closed": START + DAY,
                "reason": "Exit",
                "volume": str(volume),
                "fee": "0.25",
                "funding": "-0.50",
                "net": "-0.75",
            }
        )
    curve = [{"t": START, "c": "1000"}, {"t": END, "c": "999.25" if volume else "1000"}]
    result = report({"curve": curve, "trades": trades}, request, "Example")

    return {
        **result,
        "source_id": "fixed",
        "seed": seed,
        "slippage_rate": "0.0002",
        "taker_rate": "0.0005",
        "engine_version": "example",
    }


class BenchmarkCase(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def write(self, name: str, obj: dict) -> None:
        (self.root / f"{name}.json").write_text(
            json.dumps(obj, default=str), encoding="utf-8"
        )


class TestReference(BenchmarkCase):
    def setUp(self) -> None:
        super().setUp()
        self.plan = {"phase": "reference", "seeds": list(range(100))}
        self.write("benchmark", self.plan)
        self.write("historical", _account(34700))

    def test_project_example_keeps_cash_days_and_ties(self) -> None:
        daily = [0] * 6 + [60] * 40 + [80] * 20 + [90] * 18 + [100] * 4 + [140] * 12
        for seed, average in enumerate(daily):
            self.write(f"seed-{seed}", _account(average * 347, seed))

        result = evaluate(self.root)
        volume = result["daily_volume_usdt"]
        self.assertEqual(
            (volume["historical"], volume["p50"], volume["p95"]), (100, 80, 140)
        )
        self.assertEqual(
            (volume["below"], volume["equal"], volume["above"]), (84, 4, 12)
        )
        self.assertEqual((volume["percentile"], volume["difference_pct"]), (86, 25))
        self.assertEqual((result["zero_volume_runs"], result["losses"]), (6, 94))
        self.assertEqual(result["accounts"][90]["funding"], Decimal("-0.50"))
        self.assertEqual(result["accounts"][90]["net_return"], Decimal("-0.00075"))
        self.assertTrue(result["audit"]["exploratory_only"])

    def test_all_cash_is_visible_without_division_by_zero(self) -> None:
        self.write("historical", _account(0))

        for seed in range(100):
            self.write(f"seed-{seed}", _account(0, seed))
        result = evaluate(self.root)
        self.assertTrue(result["no_trading_activity"])
        self.assertEqual(result["daily_volume_usdt"]["equal"], 100)
        self.assertNotIn("difference_pct", result["daily_volume_usdt"])

    def test_rejections_and_stops_stay_in_the_reference_sample(self) -> None:
        for seed in range(100):
            self.write(f"seed-{seed}", _account(0, seed))
        rejected = _account(0, 0)
        rejected.update(decisions=[{"t": START}], skipped=1, quiet_skips=1)
        self.write("seed-0", rejected)
        self.write("seed-1", {**_account(347, 1), "drawdown_stop_at": START + DAY})

        result = evaluate(self.root)
        self.assertEqual((result["stops"], result["zero_volume_runs"]), (1, 99))
        self.assertEqual(result["accounts"][1]["daily_volume_usdt"], 1)
        self.assertEqual(result["accounts"][0]["recorded_decisions"], 1)
        self.assertEqual(result["accounts"][0]["quiet_skips"], 1)
        self.assertIsNone(result["accounts"][2]["recorded_decisions"])

    def test_incomplete_or_duplicate_seed_cannot_produce_a_rank(self) -> None:
        for seed in range(99):
            self.write(f"seed-{seed}", _account(0, seed))
        result = evaluate(self.root)
        self.assertEqual(result["missing_seeds"], [99])
        self.assertNotIn("daily_volume_usdt", result)
        self.write("benchmark", {**self.plan, "seeds": [*range(99), 0]})
        with self.assertRaisesRegex(ValueError, "distinct"):
            evaluate(self.root)

    def test_bad_source_window_costs_or_ledger_fail_closed(self) -> None:
        for key, value in (
            ("source_id", "later"),
            ("slippage_rate", "0"),
            ("options", {"delay": 1}),
            ("end", END - DAY),
            ("commission", "0"),
            ("net", "NaN"),
            ("seed", 1),
            ("trade_count", 0),
            ("missing_frames", 1),
            ("engine_version", "new"),
            ("taker_rate", "0.01"),
            ("fill_model", "different"),
            ("depleted_at", END + 1),
        ):
            with self.subTest(key=key):
                self.write("seed-0", {**_account(34700, 0), key: value})
                with self.assertRaises(ValueError):
                    evaluate(self.root)

        trade = _account(34700, 0)
        del trade["trades"][0]["volume"]
        self.write("seed-0", trade)
        with self.assertRaisesRegex(ValueError, "direct executed volume"):
            evaluate(self.root)

    def test_bias_findings_need_evidence_and_missing_checks_stay_unknown(self) -> None:
        checks = {"membership": {"status": "fail", "evidence": "Present-day listings"}}
        self.write("benchmark", {**self.plan, "checks": checks})
        audit = evaluate(self.root)["audit"]
        self.assertTrue(audit["exploratory_only"])
        self.assertEqual(audit["checks"]["membership"]["status"], "fail")
        self.assertEqual(audit["checks"]["latency"]["status"], "unverified")
        checks["membership"] = {"status": "pass"}
        self.write("benchmark", {**self.plan, "checks": checks})
        with self.assertRaisesRegex(ValueError, "evidence"):
            evaluate(self.root)


COUNTS = {"valuation": 365, "signal": 13, "execution": 13, "settlement": 1095}


def _target(matches: int = 13) -> dict:
    return {
        "statistics": {
            "return_p5": "-0.02",
            "return_p50": "0",
            "return_p95": "0.02",
            "volatility_p50": "0.01",
            "return_acf_30m": "0",
            "squared_acf_30m": "0.2",
            "volume_volatility": "0.5",
            **{f"hour_{i:02}_share": Decimal(1) / 24 for i in range(24)},
            "turnover_p50": 100,
            "turnover_p95": 200,
            "active_intervals_p50": 288,
            "buy_share_p50": "0.5",
            "basis_p50": "0",
            "basis_p95": "0.01",
            "funding_p50": "0",
            "funding_p95": "0.0001",
        },
        "final_price": "100",
        "drawdown": "0.10",
        "matches": {**COUNTS, "execution": matches},
    }


def _market(seed: int | None = None) -> dict:
    btc = _target(11 if seed is None or seed < 11 else 10)
    btc["statistics"].update(correlation_ETH="0.7", joint_loss_ETH="0.04")
    eth = _target(11 if seed is None or 1 <= seed <= 11 else 10)

    return {
        "start": START - 365 * DAY,
        "end": START,
        "seed": seed,
        "targets": {"BTC": btc, "ETH": eth},
    }


class TestCalibration(BenchmarkCase):
    def setUp(self) -> None:
        super().setUp()

        self.plan = {
            "phase": "calibration",
            "seeds": list(range(100)),
            "targets": {
                s: {"book": False, "checkpoints": COUNTS} for s in ("BTC", "ETH")
            },
        }

        self.write("benchmark", self.plan)
        self.write("historical", _market())

        for seed in range(100):
            self.write(f"seed-{seed}", _market(seed))

    def test_ten_joint_matches_pass_but_nine_fail_even_with_ten_per_leg(self) -> None:
        result = evaluate(self.root)
        self.assertTrue(result["batch_passed"])
        self.assertEqual(result["joint_matching_seeds"], list(range(1, 11)))
        path = _market(1)
        path["targets"]["ETH"]["final_price"] = "105.00000001"
        self.write("seed-1", path)
        result = evaluate(self.root)
        self.assertFalse(result["batch_passed"])
        self.assertEqual(len(result["targets"]["ETH"]["matching_seeds"]), 10)
        self.assertEqual(len(result["joint_matching_seeds"]), 9)

    def test_distribution_failure_cannot_be_offset_by_matched_paths(self) -> None:
        for seed in range(51):
            path = _market(seed)
            path["targets"]["BTC"]["statistics"]["volume_volatility"] = "0.2"
            self.write(f"seed-{seed}", path)
        result = evaluate(self.root)
        self.assertFalse(result["batch_passed"])
        self.assertEqual(
            result["targets"]["BTC"]["failed_metrics"], ["volume_volatility"]
        )

    def test_audit_and_market_evidence_are_independent(self) -> None:
        self.plan["checks"] = {
            "membership": {"status": "fail", "evidence": "Present-day listings"}
        }

        self.write("benchmark", self.plan)
        result = evaluate(self.root)
        self.assertTrue(result["batch_passed"])
        self.assertTrue(result["audit"]["exploratory_only"])
        self.plan["targets"]["ETH"]["relative"] = {"turnover_p50": "0.26"}
        self.write("benchmark", self.plan)
        with self.assertRaisesRegex(ValueError, "relaxed limit"):
            evaluate(self.root)

    def test_required_book_data_cannot_be_replaced_by_candles(self) -> None:
        self.plan["targets"]["BTC"]["book"] = True
        self.write("benchmark", self.plan)
        with self.assertRaisesRegex(ValueError, "missing statistics"):
            evaluate(self.root)

    def test_book_probe_outcomes_and_price_slippage_are_separate_checks(self) -> None:
        self.plan["targets"]["BTC"]["book"] = True
        self.write("benchmark", self.plan)
        book = {"spread_ticks_p50": 1, "spread_ticks_p95": 2}

        for side in ("bid", "ask"):
            for level in (1, 5, 10):
                for p in (50, 95):
                    book[f"{side}_depth_{level}_p{p}"] = level * p

        for side in ("buy", "sell"):
            for size in ("small", "typical", "maximum"):
                for field, value in (
                    ("full", "0.7"),
                    ("partial", "0.2"),
                    ("unavailable", "0.1"),
                    ("fraction_p50", 1),
                    ("slippage_ticks_p95", 2),
                ):
                    book[f"{side}_{size}_{field}"] = value

        for seed in [None, *range(100)]:
            path = _market(seed)
            path["targets"]["BTC"]["statistics"].update(book)
            self.write("historical" if seed is None else f"seed-{seed}", path)
        self.assertTrue(evaluate(self.root)["batch_passed"])

        path = _market(1)
        stats = path["targets"]["BTC"]["statistics"]
        stats.update(book, sell_maximum_slippage_ticks_p95=5)
        self.write("seed-1", path)
        result = evaluate(self.root)
        self.assertEqual(result["targets"]["BTC"]["failed_metrics"], [])
        self.assertFalse(result["batch_passed"])
        stats["buy_small_full"] = "0.8"
        self.write("seed-1", path)
        with self.assertRaisesRegex(ValueError, "fill outcomes"):
            evaluate(self.root)

    def test_control_preserves_hourly_shares_but_changes_volume_correlation(
        self,
    ) -> None:
        bars = {}

        for day in range(5):
            for t in range(day * DAY, (day + 1) * DAY, 300):
                price = Decimal(100 + (day + 1) * ((t // 300) % 2))
                bars[t] = MarketBar(Decimal(100), price, volume=Decimal(day + 1))
        control = {t: replace(b, volume=6 - b.volume) for t, b in bars.items()}
        real = candle_statistics(bars, 0, 5 * DAY, Decimal(100))
        moved = candle_statistics(control, 0, 5 * DAY, Decimal(100))
        self.assertGreater(real.pop("volume_volatility"), Decimal("0.99"))
        self.assertLess(moved.pop("volume_volatility"), Decimal("-0.99"))
        self.assertEqual(real, moved)
        del bars[DAY]
        with self.assertRaisesRegex(ValueError, "Missing"):
            candle_statistics(bars, 0, 5 * DAY, Decimal(100))
