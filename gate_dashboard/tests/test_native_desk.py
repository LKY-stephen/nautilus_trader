"""Offline execution checks for the desk's downstream Nautilus worker."""

import json
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx

from gate_dashboard.backtest import STEP, Candle, simulate
from gate_dashboard.gate import GateError
from gate_dashboard.history import open_history
from gate_dashboard.native import embedded, manager, worker_environment
from gate_dashboard.portfolio import DAY, HOUR, Contract, MarketBar
from gate_dashboard.research_worker import ResearchWorker
from gate_dashboard.scenarios import END
from gate_dashboard.service import create_app
from gate_dashboard.shadow import ShadowStore
from gate_dashboard.strategies.gate_rsi import build_strategy
from gate_dashboard.tests.test_strategy_imports import example

D = Decimal
SYMBOL = "BTC_USDT"


def pullback(direction: int) -> list[Candle]:
    """Warm up both RSIs, pull back and then cross the entry threshold."""
    bars = []
    close = D(80 if direction > 0 else 100)
    for i in range(48 * 12 + 28):
        opening = close
        move = "0.025" if i < 576 else "-0.11" if i < 588 else "0.12"
        close += direction * D(move)
        bars.append(
            Candle(
                i * STEP,
                opening,
                max(opening, close) + D("0.02"),
                min(opening, close) - D("0.02"),
                close,
            )
        )
    return bars


class TestNativeDesk(unittest.TestCase):
    def test_entry_uses_next_open_and_rejects_a_large_gap(self):
        entry = 576 + 17
        for gap in (D("0.05"), D(1)):
            with self.subTest(gap=gap):
                bars = pullback(1)
                price = bars[entry - 1].close + gap
                bars[entry] = replace(
                    bars[entry], open=price, high=max(price, bars[entry].high)
                )
                result = simulate(
                    bars, SYMBOL, 48 * HOUR, D(1), D(1), D(10), D(0), {}, slippage=D(0)
                )
                if gap == 1:
                    self.assertEqual(result["trades"], [])
                    self.assertEqual(result["shock_blocks"], 1)
                else:
                    (trade,) = result["trades"]
                    self.assertEqual(trade["opened"], entry * STEP)
                    self.assertEqual(D(trade["entry"]), price)

    def test_funding_uses_preexisting_exposure_and_actual_account_cash(self):
        opened = (576 + 17) * STEP
        for direction in (1, -1):
            with self.subTest(direction=direction):
                bars = pullback(direction)
                # The first settlement is just before entry. Only the next one posts.
                payments = {t: (D("0.002"), D(100)) for t in (opened, opened + STEP)}
                report = simulate(
                    bars,
                    SYMBOL,
                    48 * HOUR,
                    D(1),
                    D(1),
                    D(10),
                    D("0.00075"),
                    payments,
                    slippage=D(0),
                )
                (trade,) = report["trades"]
                self.assertEqual(trade["opened"], opened)
                self.assertEqual(D(trade["entry"]), bars[opened // STEP].open)
                self.assertEqual(D(trade["contracts"]), 10)
                self.assertEqual(D(trade["funding"]), -direction * 2)
                (posting,) = trade["funding_postings"]
                self.assertEqual(posting["t"], opened + STEP)
                self.assertEqual(D(posting["amount"]), -direction * 2)
                self.assertEqual(D(trade["fee"]), D(trade["volume"]) * D("0.00075"))
                self.assertEqual(D(report["curve"][-1]["c"]), 10000 + D(trade["net"]))
                self.assertEqual(report["position_snapshots"][-1]["positions"], [])
                self.assertEqual(report["engine"], "NautilusTrader BacktestEngine")

    def test_compatibility_queue_freezes_settings_and_rejects_duplicates(self):
        options = {"size": "10"}
        plan = (("btc", "1y"), "BTC", options)
        with self.assertRaises(ValueError):
            manager().Comparison("id", 10, "1y", [plan, plan])
        queue = manager().Comparison("id", 10, "1y", [plan])
        options["size"] = "99"
        self.assertEqual(queue.snapshot()["items"][0]["options"], {"size": "10"})
        queue.stop()
        self.assertIsNone(queue.next_run())
        self.assertEqual(queue.snapshot()["state"], "stopped")

    def test_historical_decimal_minimum_does_not_relax_live_terms(self):
        spec = {
            "quanto_multiplier": "0.01",
            "order_size_min": 0,
            "order_size_max": 100,
            "taker_fee_rate": "0.001",
            "order_price_round": "0.1",
            "enable_decimal": True,
        }
        with self.assertRaises(GateError):
            Contract.parse(spec)
        self.assertEqual(Contract.historical(spec).minimum, 1)
        self.assertEqual(spec["order_size_min"], 0)

    def test_isolated_worker_reads_a_complete_archive_and_reopens_the_same_report(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = root / "history.sqlite3"
        start = END - 14 * DAY
        spec = {
            "name": SYMBOL,
            "quanto_multiplier": "1",
            "order_size_min": "1",
            "order_size_max": "10",
            "taker_fee_rate": "0.00075",
            "order_price_round": "0.001",
            "funding_interval": 8 * HOUR,
        }
        with open_history(path, root, start, END) as history:
            with history._db as db:
                db.execute(
                    "INSERT INTO contracts VALUES (?,?)", (SYMBOL, json.dumps(spec))
                )
                db.executemany(
                    "INSERT INTO settlements VALUES (?,?,?,?)",
                    (
                        (SYMBOL, t, "0.002", "100")
                        if t % (8 * HOUR) == 0
                        else (SYMBOL, t, None, None)
                        for t in range(start, END, HOUR)
                    ),
                )
            flat = MarketBar(D(100), D(100), D(100), D(100), D(20))
            history._save_bars(
                SYMBOL, ((t, flat) for t in range(start - 3 * DAY, END, STEP))
            )
        command = [sys.executable]
        if not embedded():
            command.extend(("-m", "gate_dashboard.native"))
        command.extend(
            (
                "-m",
                "gate_dashboard.backtest_worker",
                "rsi_pullback",
                "14d",
                "--history-db",
                str(path),
                "--strategy-root",
                str(Path(__file__).resolve().parents[1]),
                "--package",
                "gate_rsi",
            )
        )

        def run():
            output = subprocess.check_output(
                command, env=worker_environment(), timeout=60
            )
            return json.loads(output)["result"]

        first = run()
        self.assertEqual(first, run())
        self.assertEqual(first["report_version"], 2)
        self.assertEqual(first["history"], {"requests": 0, "inserted": 0})
        self.assertEqual(first["missing_frames"], 0)
        self.assertEqual(first["taker_rate"], spec["taker_fee_rate"])
        self.assertEqual(len(first["curve"]), 14 * 24 + 1)
        self.assertEqual(first["trade_count"], 0)
        self.assertIsNone(first["performance"]["sharpe"])
        self.assertEqual(D(first["performance"]["annual_vol"]), 0)
        self.assertTrue(
            (root / "catalogs" / first["catalog_id"] / "manifest.json").is_file()
        )
        store = ShadowStore(root / "runs.sqlite3")
        saved = store.record_backtest(first)
        self.assertEqual(ShadowStore(store.path).backtest(saved["id"]), saved)


class TestComparisonRecovery(unittest.IsolatedAsyncioTestCase):
    async def test_mixed_library_limits_short_window_to_native_and_refuses_shadow(self):
        app = create_app()
        registry = app.state.strategies
        registry.config.update(gate_rsi={}, example={})
        registry.loaded.update(
            gate_rsi=build_strategy(),
            example=replace(example(), backtest=lambda request: {}),
        )
        worker = AsyncMock(spec=ResearchWorker)
        worker.run.return_value = {"ok": True}
        app.state.dashboard = SimpleNamespace(
            research=worker, shadows={}, shadow_store=None
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as client:
            self.assertIn('value="14d"', (await client.get("/")).text)
            for path in (
                "/api/backtest/all?scenario=14d",
                "/api/backtest?strategy=demo&scenario=14d",
                "/api/shadow/control/start?strategy=rsi_pullback",
            ):
                self.assertEqual((await client.post(path)).status_code, 400)
            worker.start_batch.assert_not_called()
            worker.run.assert_not_awaited()
            self.assertFalse(app.state.dashboard.shadows)
            result = await client.post(
                "/api/backtest?strategy=rsi_pullback&scenario=14d"
            )
            self.assertEqual(result.status_code, 200, result.text)
            worker.run.assert_awaited_once()

    async def test_reopen_keeps_completed_results_and_never_restarts_pending_work(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        store = ShadowStore(root / "runs.sqlite3")
        saved = store.record_backtest({"net": "3", "strategy": "done"})
        batch = {
            "id": "id",
            "created": 1,
            "scenario": "14d",
            "state": "running",
            "items": [
                {"state": "completed", "id": saved["id"]},
                {"state": "running"},
                {"state": "queued"},
            ],
        }
        store.record_batch(batch)
        worker = ResearchWorker(ShadowStore(store.path))
        (recovered,) = await worker.batches("14d")
        self.assertEqual(recovered["state"], "interrupted")
        self.assertEqual(
            [item["state"] for item in recovered["items"]],
            ["completed", "interrupted", "interrupted"],
        )
        self.assertEqual(store.backtest(recovered["items"][0]["id"]), saved)
        self.assertIsNone(worker.job)
