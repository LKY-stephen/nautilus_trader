"""Exercise local archive replays and the strategy import boundary without venue access."""

import gzip
import json
import sys
import tempfile
import unittest
from decimal import Decimal
from math import sqrt
from pathlib import Path
from statistics import mean, stdev
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from gate_dashboard.backtest_worker import _report
from gate_dashboard.gate import GateError
from gate_dashboard.performance import performance
from gate_dashboard.portfolio import (
    DAY,
    HOUR,
    STEP,
    Contract,
    MarketBar,
    Signal,
    simulate_portfolio,
)
from gate_dashboard.research_worker import ResearchWorker
from gate_dashboard.scenarios import END, MARKET, SCENARIOS, _bars, _settlements
from gate_dashboard.service import create_app
from gate_dashboard.shadow import ShadowStore
from gate_dashboard.strategy_imports import BacktestRequest

D = Decimal


class TestScenarioData(unittest.TestCase):
    def test_study_anchors_and_exclusive_end(self) -> None:
        self.assertEqual(END, 1797206400)
        self.assertEqual(
            {name: start for name, (_, start) in SCENARIOS.items()},
            {
                "1y": 1765670400,
                "2y": 1734134400,
                "record": 1759776900,
                "cycle": 1669067400,
                "crash": 1760044500,
            },
        )

    def test_aggregate_only_complete_traded_candles(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "positioning" / "gate" / "197001" / "BTC_USDT.gz"
            path.parent.mkdir(parents=True)
            with gzip.open(path, "wt", encoding="utf-8") as stream:
                for t in range(0, 4 * STEP, 300):
                    if t != 300:
                        stream.write(
                            f"{t},{0 if t == 900 else 1},1.02,1.05,0.98,1.01\n"
                        )
            bars = _bars(root, "BTC_USDT", 0, 3 * STEP, STEP)
            self.assertEqual(
                bars,
                {2 * STEP: MarketBar(D("1.01"), D("1.02"), D("1.05"), D("0.98"), D(3))},
            )
            with self.assertRaisesRegex(GateError, "final candle"):
                _bars(root, "BTC_USDT", 0, STEP, STEP)

    def test_merge_funding_once_and_require_a_mark_at_each_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            def write(folder: str, rows: list) -> None:
                path = root / folder / "BTCUSDT.json.gz"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(gzip.compress(json.dumps(rows).encode()))

            write("settlements/month", [{"t": HOUR + 3, "r": "0.0001"}])
            write("hourly_rl/funding", [[HOUR, "0.0001"], [2 * HOUR, "-0.00005"]])
            write("marks/month", [[HOUR, "100"]])
            with self.assertRaisesRegex(GateError, "Incomplete funding"):
                _settlements(root, "BTC_USDT", 0, 3 * HOUR, HOUR)
            write("hourly_rl/marks", [[2 * HOUR, "101.1"]])
            self.assertEqual(
                _settlements(root, "BTC_USDT", 0, 3 * HOUR, HOUR),
                {HOUR: (D("0.0001"), D(100)), 2 * HOUR: (D("-0.00005"), D("101.1"))},
            )
            write("hourly_rl/funding", [[HOUR, "0.0002"]])
            with self.assertRaisesRegex(GateError, "conflicting"):
                _settlements(root, "BTC_USDT", 0, 3 * HOUR, HOUR)

    def test_depleted_portfolio_stops_opening_trades(self) -> None:
        spec = Contract(D(1), D(1), D(1000), D(0))
        bars = {t: MarketBar(D(100), D(100)) for t in range(-3 * DAY, 2 * HOUR, STEP)}
        data = {s: (spec, bars.copy(), {}) for s in ("BTC_USDT", "ETH_USDT")}
        data["BTC_USDT"][1][0] = MarketBar(D(100), D(1300))
        trade = Signal({"BTC_USDT": D(-1000), "ETH_USDT": D(1000)}, "Entry")

        def signal(self, timestamp, frame, *, active, enabled):
            return trade if enabled else None

        with (
            patch("gate_dashboard.portfolio.PortfolioSignals.close", signal),
            patch("gate_dashboard.portfolio.PortfolioSignals.acknowledge_entry"),
        ):
            result = simulate_portfolio("pairs", data, 0, 2 * HOUR, D(0))
        self.assertEqual(result["depleted_at"], STEP)
        self.assertEqual(result["trade_count"], 2)
        self.assertEqual([p["c"] for p in result["curve"]], ["-2000", "-2000"])

    def test_account_statistics_use_net_equity_and_both_trade_sides(self) -> None:
        request = BacktestRequest("demo", "1y", 0, 2 * DAY, {}, MARKET)
        result = {
            "curve": [
                {"t": 0, "c": 100},
                {"t": DAY, "c": 110},
                {"t": 2 * DAY, "c": 99},
            ],
            "trades": [
                {
                    "opened": t,
                    "closed": t + HOUR,
                    "net": n,
                    "symbol": "BTC_USDT",
                    "side": "Long",
                    "fee": "0.02",
                    "funding": "-0.01",
                    "reason": "Exit",
                    "volume": "200",
                }
                for t, n in ((0, 10), (DAY, -11))
            ],
        }
        report = _report(result, request, "Example")
        metrics = performance(report)
        self.assertEqual(report["net"], D(-1))
        self.assertEqual(report["commission"], D("0.04"))
        self.assertEqual(report["funding"], D("-0.02"))
        self.assertEqual(report["drawdown"], D("0.1"))
        self.assertEqual(report["curve"][-1]["pnl"], "-1")
        self.assertEqual(metrics["sharpe"], 0)
        self.assertEqual(metrics["turnover"], 4)
        self.assertEqual(metrics["win_rate"], D("0.5"))
        self.assertEqual(metrics["avg_hold_s"], HOUR)
        for value in ("NaN", "100", 99.0):
            result["curve"][-1]["c"] = value
            with self.assertRaises((TypeError, ValueError)):
                _report(result, request, "Example")
        result["curve"].pop()
        with self.assertRaisesRegex(ValueError, "entire requested period"):
            _report(result, request, "Example")


class TestPerformance(unittest.TestCase):
    def setUp(self):
        self.report = {
            "start": 19 * HOUR,
            "end": 5 * DAY,
            "curve": [
                {"t": 19 * HOUR, "c": "100"},
                {"t": 3 * DAY, "c": "100.00"},
                {"t": 4 * DAY, "c": "110"},
                {"t": 5 * DAY, "c": "104.5"},
            ],
            "trades": [{"opened": 3 * DAY, "closed": 5 * DAY, "net": "4.5"}],
            "net": "4.5",
            "wins": 1,
        }

    def test_cash_before_first_reset_counts_partial_and_full_utc_days(self):
        metrics = performance(self.report)
        daily = [0, 0, 0, 0.1, -0.05]
        self.assertAlmostEqual(
            float(metrics["sharpe"]), mean(daily) / stdev(daily) * sqrt(365)
        )
        self.assertAlmostEqual(float(metrics["annual_vol"]), stdev(daily) * sqrt(365))
        self.assertEqual(metrics["worst_day"], D("-0.05"))
        self.assertEqual(metrics["best_day"], D("0.1"))
        self.assertIsNone(metrics["worst_hour"])
        self.assertEqual(len(self.report["curve"]), 4)

    def test_missing_marks_during_possible_exposure_are_never_filled(self):
        for change in (
            {
                "trades": [
                    *self.report["trades"],
                    {"opened": DAY, "closed": 2 * DAY, "net": 0},
                ]
            },
            {
                "position_snapshots": [
                    {"t": DAY, "positions": [{"symbol": "BTC_USDT", "quantity": 1}]}
                ]
            },
            {"allocations": [{"t": DAY, "cash": "0.2"}]},
            {
                "curve": [
                    self.report["curve"][0],
                    {"t": 3 * DAY, "c": "99"},
                    *self.report["curve"][2:],
                ]
            },
            {"curve": [*self.report["curve"][:2], self.report["curve"][-1]]},
        ):
            with self.subTest(change=change):
                metrics = performance({**self.report, **change})
                for field in ("sharpe", "annual_vol", "worst_day", "best_day"):
                    self.assertIsNone(metrics[field])
                self.assertEqual(metrics["return"], D("0.045"))

    def test_flat_cash_only_has_zero_volatility_and_undefined_sharpe(self):
        self.report.update(net=0, trades=[], wins=0, end=3 * DAY)
        self.report["curve"] = self.report["curve"][:2]
        metrics = performance(self.report)
        self.assertEqual(metrics["annual_vol"], 0)
        self.assertEqual(metrics["worst_day"], 0)
        self.assertIsNone(metrics["sharpe"])
        self.assertIsNone(metrics["win_rate"])
        self.assertIsNone(metrics["worst_hour"])

    def test_hourly_return_uses_real_marks_even_with_intermediate_points(self):
        report = {
            **self.report,
            "start": 0,
            "end": 2 * HOUR,
            "curve": [
                {"t": 0, "c": "100"},
                {"t": HOUR // 2, "c": "110"},
                {"t": HOUR, "c": "95"},
                {"t": 2 * HOUR, "c": "104.5"},
            ],
            "trades": [{"opened": 0, "closed": 2 * HOUR, "net": "4.5"}],
        }
        metrics = performance(report)
        self.assertEqual(metrics["worst_hour"], D("-0.05"))
        self.assertEqual(metrics["worst_day"], D("0.045"))
        self.assertIsNone(metrics["annual_vol"])
        self.assertIsNone(metrics["sharpe"])


class TestScenarioImport(unittest.IsolatedAsyncioTestCase):
    async def test_import_and_run_in_a_worker_with_isolated_history(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(sys, "path", sys.path.copy()))
        self.enterContext(patch.dict(sys.modules))
        for name in list(sys.modules):
            if name == "strategies" or name.startswith("strategies."):
                del sys.modules[name]
        folder = root / "strategies"
        folder.mkdir()
        (folder / "dashboard.toml").write_text("[plugins.example]\nenabled = false\n")
        (folder / "example.py").write_text(
            """from dataclasses import replace
from decimal import Decimal
from gate_dashboard.tests.test_strategy_imports import example


def replay(request):
    print("Worker diagnostics")
    if request.options != {"profile": "example"}:
        raise ValueError("Wrong profile")
    return {
        "market": str(request.data_root),
        "curve": [{"t": request.start, "c": 100}, {"t": request.end, "c": Decimal("101.2")}],
        "trades": [{"symbol": "DEMO", "side": "Long", "reason": "Exit", "opened": request.start,
                    "closed": request.end, "fee": "0.1", "funding": "-0.02", "net": "1.2"}],
    }


def build_strategy():
    return replace(example(), backtest=replay)
""",
            encoding="utf-8",
        )
        store = ShadowStore(root / "paper.sqlite3")
        app = create_app(root)
        app.state.dashboard = SimpleNamespace(
            research=ResearchWorker(store), shadow_store=store
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as client:
            path = "/api/backtest?strategy=demo&scenario=cycle"
            self.assertEqual((await client.post(path)).status_code, 400)
            loaded = await client.post("/api/strategies/example/import")
            self.assertTrue(loaded.json()[0]["backtest"])
            html = (await client.get("/")).text
            self.assertNotIn('data-view="basis"', html)
            self.assertEqual(html.count('value="demo"'), 2)
            self.assertEqual(html.count('data-start="'), 5)
            self.assertEqual(
                (
                    await client.post(path, headers={"origin": "http://outside.test"})
                ).status_code,
                403,
            )
            for params in (
                "scenario=unknown",
                "start=2023-01-01",
                "scenario=2y&days=7",
                "scenario=2y&scenario=1y",
                "option.profile=one&option.profile=two",
            ):
                bad = await client.post("/api/backtest?strategy=demo&" + params)
                self.assertEqual(bad.status_code, 400)
            self.assertEqual((await client.post(path)).status_code, 400)
            self.assertEqual(store.backtests(), [])
            response = await client.post(path + "&option.profile=example")
            self.assertEqual(response.status_code, 200, response.text)
            report = response.json()
            self.assertEqual(report["market"], str(MARKET))
            self.assertEqual(report["start"], SCENARIOS["cycle"][1])
            self.assertEqual(report["end"], END)
            self.assertEqual(report["net"], "1.2")
            self.assertEqual(report["commission"], "0.1")
            self.assertEqual(report["strategy"], "demo")
            self.assertEqual(store.runs(), [])
            saved = await client.get("/api/backtest/" + report["id"])
            self.assertEqual(saved.json(), report)
            self.assertEqual(
                (await client.get("/api/backtest")).json()[0]["scenario"], "cycle"
            )
