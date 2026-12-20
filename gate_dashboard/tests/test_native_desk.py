"""Offline execution checks for the desk's downstream Nautilus worker."""

import json
import tempfile
import unittest
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import duckdb
import httpx

from gate_dashboard.comparison_data import share_history
from gate_dashboard.engine import RSI_STEP as STEP
from gate_dashboard.engine import run_catalog
from gate_dashboard.execution import (
    DAY,
    HOUR,
    SLIPPAGE,
    Contract,
    MarketBar,
    market_data,
)
from gate_dashboard.gate import GateError
from gate_dashboard.history import open_history
from gate_dashboard.native import manager
from gate_dashboard.native_catalog import portfolio_inputs, write_catalog
from gate_dashboard.performance import report
from gate_dashboard.research_worker import BacktestSpec, ResearchWorker
from gate_dashboard.scenarios import END
from gate_dashboard.service import create_app
from gate_dashboard.shadow import ShadowStore
from gate_dashboard.strategies.gate_rsi import build_strategy
from gate_dashboard.strategy_imports import BacktestRequest, StrategyRegistry
from gate_dashboard.tests.test_strategy_imports import example
from shared_data.market_db import DATABASE

D = Decimal
SYMBOL = "BTC_USDT"


def replay_pullback(
    bars: list[MarketBar],
    contract: Contract,
    funding: dict,
    *,
    slippage: Decimal = SLIPPAGE,
    start: int = 48 * HOUR,
) -> dict:
    """Exercise the same catalog, native strategy and report as the worker."""
    data = {SYMBOL: (contract, {i * STEP: b for i, b in enumerate(bars)}, funding)}
    inputs, manifest = portfolio_inputs(data)
    end = len(bars) * STEP
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        key = write_catalog(
            root, data, manifest, start, end, STEP, inputs=inputs, slippage=slippage
        )
        raw = run_catalog(root / key, SYMBOL, slippage)
        request = BacktestRequest("rsi_pullback", "fixture", start, end, {}, root)
        return report(raw, request, SYMBOL)


def pullback(direction: int) -> list[MarketBar]:
    """Warm up both RSIs, pull back and then cross the entry threshold."""
    bars = []
    close = D(80 if direction > 0 else 100)
    for i in range(48 * 12 + 28):
        opening = close
        move = "0.025" if i < 576 else "-0.11" if i < 588 else "0.12"
        close += direction * D(move)
        bars.append(
            MarketBar(
                opening,
                close,
                max(opening, close) + D("0.02"),
                min(opening, close) - D("0.02"),
                D(1),
            )
        )
    return bars


class TestNativeDesk(unittest.TestCase):
    def test_trend_rsi_uses_only_closed_hours(self):
        spec = Contract(D(1), D(1), D(10), D(0), D("0.01"))
        for direction, expected in [(1, 100), (-1, 0), (0, 50)]:
            with self.subTest(direction=direction):
                bars = []
                for t in range(STEP, 15 * HOUR + 1, STEP):
                    price = D(100 + direction * (t // HOUR) if t % HOUR == 0 else 150)
                    bars.append(MarketBar(price, price, price, price, D(1)))
                result = replay_pullback(bars, spec, {}, start=HOUR)
                self.assertEqual([p["rsi"] for p in result["curve"][:-1]], [None] * 14)
                self.assertEqual(D(result["trend_rsi"]), expected)

    def test_entry_uses_next_open_unless_range_or_gap_blocks_it(self):
        entry = 576 + 17
        spec = Contract(D(1), D(1), D(10), D(0), D("0.001"))
        for gap, wide, blocked in [
            (D(0), False, False),
            (D("0.05"), False, False),
            (D(1), False, True),
            (D(0), True, True),
        ]:
            with self.subTest(gap=gap, wide=wide):
                bars = pullback(1)
                signal = bars[entry - 1]
                if wide:
                    bars[entry - 1] = replace(
                        signal,
                        high=signal.close + D("0.45"),
                        low=signal.open - D("0.45"),
                    )
                price = signal.close + gap
                bars[entry] = replace(
                    bars[entry], open=price, high=max(price, bars[entry].high)
                )
                result = replay_pullback(bars, spec, {}, slippage=D(0))
                if blocked:
                    self.assertEqual(result["trades"], [])
                    self.assertEqual(result["shock_blocks"], 1)
                else:
                    (trade,) = result["trades"]
                    self.assertEqual(trade["side"], "Long")
                    self.assertEqual(trade["opened"], entry * STEP)
                    self.assertEqual(D(trade["entry"]), price)

    def test_quiet_rsi_bar_never_fills_a_pending_entry(self):
        entry = 576 + 17
        spec = Contract(D(1), D(1), D(10), D(0), D("0.001"))
        bars = pullback(1)
        price = bars[entry - 1].close
        bars[entry] = MarketBar(price, price, price, price, D(0))
        for end in (entry + 1, len(bars)):
            with self.subTest(end=end):
                result = replay_pullback(bars[:end], spec, {}, slippage=D(0))
                self.assertEqual(result["trades"], [])
                self.assertEqual(result["curve"][-1]["t"], end * STEP)
        bars[entry] = replace(bars[entry], high=price + D("0.01"))
        with self.assertRaisesRegex(ValueError, "invalid candle"):
            replay_pullback(bars, spec, {})

    def test_quiet_terminal_rsi_bar_keeps_funding_and_liquidates_the_open_book(self):
        entry = 576 + 17
        spec = Contract(D(1), D(1), D(10), D(0), D("0.001"))
        bars = pullback(1)[: entry + 1]
        price = bars[-1].close
        bars.extend([MarketBar(price, price, price, price, D(0))] * 2)
        rates = {(entry + 1) * STEP: (D("0.002"), D(100))}
        result = replay_pullback(bars, spec, rates, slippage=D(0))
        (trade,) = result["trades"]
        self.assertEqual(trade["reason"], "End of data")
        self.assertEqual(D(trade["funding"]), -2)
        self.assertEqual(D(trade["exit"]), price)

    def test_funding_uses_preexisting_exposure_and_actual_account_cash(self):
        opened = (576 + 17) * STEP
        for direction in (1, -1):
            with self.subTest(direction=direction):
                bars = pullback(direction)
                # The first settlement is just before entry. Only the next one posts.
                payments = {t: (D("0.002"), D(100)) for t in (opened, opened + STEP)}
                spec = Contract(D(1), D(1), D(10), D("0.00075"), D("0.001"))
                report = replay_pullback(bars, spec, payments, slippage=D(0))
                (trade,) = report["trades"]
                self.assertEqual(trade["opened"], opened)
                self.assertEqual(D(trade["entry"]), bars[opened // STEP].open)
                self.assertEqual(D(trade["contracts"]), 10)
                self.assertEqual(D(trade["funding"]), -direction * 2)
                (posting,) = trade["funding_postings"]
                self.assertEqual(posting["t"], opened + STEP)
                self.assertEqual((posting["rate"], posting["mark"]), ("0.002", "100"))
                self.assertEqual(D(posting["amount"]), -direction * 2)
                self.assertEqual(report["funding_observations"], 2)
                self.assertEqual(report["funding_postings"], 1)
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


class TestNativeWorker(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = ShadowStore(self.root / "runs.sqlite3")
        self.worker = ResearchWorker(self.store)
        self.start = END - 14 * DAY
        self.enterContext(patch("gate_dashboard.research_worker.MARKET", self.root))

    def seed_history(self, symbols, *, fee, rate):
        market = self.root / "normalized"
        market.mkdir()
        first = self.start - 3 * DAY
        with duckdb.connect(str(market / DATABASE)) as db:
            db.execute(
                "CREATE TABLE snapshot AS SELECT ? AS start_t, ? AS end_t", [first, END]
            )
            db.execute(
                "CREATE TABLE contracts (venue VARCHAR, symbol VARCHAR, spec VARCHAR)"
            )
            db.execute("""CREATE TABLE checked_funding_gaps
                (venue VARCHAR, symbol VARCHAR, previous_t BIGINT, next_t BIGINT)""")
            db.execute("""CREATE TABLE funding
                (venue VARCHAR, symbol VARCHAR, t BIGINT, paid_ms BIGINT,
                 rate DECIMAL(18,8), mark DECIMAL(18,8))""")
            db.execute(
                """CREATE TABLE candles AS
                SELECT 'gate' AS venue, symbol, t, price AS open, price AS high, price AS low,
                       price AS close, 1::DECIMAL(18,8) AS volume, false AS synthetic
                FROM unnest(?) AS names(symbol), range(?,?,300) AS times(t),
                     (SELECT 100::DECIMAL(18,8) AS price)""",
                [list(symbols), first, END],
            )
            self._seed_contracts(db, symbols, fee, rate)

    def _seed_contracts(self, db, symbols, fee, rate):
        for symbol in symbols:
            spec = {
                "name": symbol,
                "quanto_multiplier": "1",
                "order_size_min": "0.01",
                "order_size_max": "1000",
                "enable_decimal": True,
                "taker_fee_rate": fee,
                "order_price_round": "0.001",
                "funding_interval": 8 * HOUR,
            }
            db.execute(
                "INSERT INTO contracts VALUES ('gate',?,?)", [symbol, json.dumps(spec)]
            )
            db.execute(
                """INSERT INTO funding SELECT 'gate', ?, t, t*1000, ?, 100
                   FROM range(?,?,?) AS times(t)""",
                [symbol, rate, self.start, END, 8 * HOUR],
            )

    async def test_flat_rsi_worker_repeats_and_persists_the_same_report(self):
        self.seed_history((SYMBOL,), fee="0.00075", rate="0.002")
        root = Path(__file__).resolve().parents[1]
        first = await self.worker.run(
            "rsi_pullback", "14d", root=root, package="gate_rsi"
        )
        second = await self.worker.run(
            "rsi_pullback", "14d", root=root, package="gate_rsi"
        )
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(first, {**second, "id": first["id"]})
        self.assertEqual(ShadowStore(self.store.path).backtest(first["id"]), first)
        self.assertEqual(first["report_version"], 2)
        self.assertEqual(first["history"], {"requests": 0, "inserted": 0})
        self.assertEqual(first["missing_frames"], 0)
        self.assertEqual(first["taker_rate"], "0.00075")
        self.assertEqual(len(first["curve"]), 14 * 24 + 1)
        self.assertEqual(first["trade_count"], 0)
        self.assertEqual(D(first["net"]), 0)
        self.assertEqual(D(first["trend_rsi"]), 50)
        self.assertIsNone(first["performance"]["sharpe"])
        self.assertEqual(D(first["performance"]["annual_vol"]), 0)
        self.assertTrue(
            (self.root / "catalogs" / first["catalog_id"] / "manifest.json").is_file()
        )

    async def test_parallel_targets_share_series_and_keep_independent_fees(self):
        self.seed_history((SYMBOL, "ETH_USDT"), fee="0.00075", rate="-0.002")
        folder = self.root / "strategies"
        folder.mkdir()
        (folder / "dashboard.toml").write_text("[plugins.books]\nenabled = true\n")
        (folder / "books.py").write_text(
            """from gate_dashboard.examples.target_weights import study
from gate_dashboard.strategy_imports import StrategyPlugin

def build_strategy():
    return StrategyPlugin.targets("Books", {"free": "Free", "paid": "Paid"}, study)
"""
        )
        plans = [
            (BacktestSpec(key, "books", self.root, {"trading_fee_bp": fee}), key)
            for key, fee in (("free", "0"), ("paid", "7.5"))
        ]

        self.worker.start_batch("14d", plans)
        await self.worker.job.task
        batch = self.worker.job.batch
        self.assertEqual(batch["workers"], 2)
        self.assertEqual(
            [item["state"] for item in batch["items"]],
            ["completed", "completed"],
            batch["items"],
        )
        parallel = [self.store.backtest(row["id"]) for row in batch["items"]]
        self.assertEqual(sum(r["history"]["series_loaded"] for r in parallel), 2)
        self.assertEqual(sum(r["history"]["series_reused"] for r in parallel), 2)
        self.assertEqual(D(parallel[0]["commission"]), 0)
        self.assertGreater(D(parallel[1]["commission"]), 0)
        for actual, (spec, _) in zip(parallel, plans, strict=True):
            single = await self.worker.run(
                spec.strategy,
                "14d",
                root=spec.root,
                package=spec.package,
                options=spec.options,
            )
            expected = self.store.backtest(single["id"])
            self.assertEqual(actual.pop("batch_id"), batch["id"])
            for key in ("id", "history"):
                actual.pop(key)
                expected.pop(key)
            self.assertEqual(actual, expected)
        self.assertFalse(list(self.root.glob("backtest-*")))

    def test_shared_history_preserves_quiet_counts_and_separates_time_windows(self):
        self.seed_history((SYMBOL,), fee="0", rate="-0.00001234")
        with duckdb.connect(str(self.root / "normalized" / DATABASE)) as db:
            db.execute(
                "UPDATE candles SET volume=0, synthetic=true WHERE t=?", [self.start]
            )
            db.execute(
                "UPDATE funding SET paid_ms=paid_ms+22000 WHERE t=?", [self.start]
            )
        directory = self.root / "shared"
        directory.mkdir()

        def read(warmup, step=STEP):
            with (
                open_history(
                    self.root / "history.sqlite3",
                    self.root,
                    self.start,
                    END,
                    local_only=True,
                ) as history,
                share_history(directory) as shared,
            ):
                request = BacktestRequest(
                    "demo", "14d", self.start, END, {}, self.root, history
                )
                _, bars, funding = market_data(request, (SYMBOL,), step, warmup=warmup)[
                    SYMBOL
                ]
                self.assertEqual(history.flat_bars, 1)
                self.assertEqual(min(bars), self.start - warmup)
                self.assertNotIn(END, bars)
                self.assertEqual(funding[self.start + 22], (D("-0.00001234"), D("100")))
                return (shared.loaded, shared.reused), dict(bars), funding

        counts, bars, funding = read(STEP)
        self.assertEqual(counts, (1, 0))
        self.assertEqual(str(bars[self.start].close), "100.00000000")
        self.assertEqual(bars[self.start].volume, 0)
        funding.clear()
        with (
            patch(
                "gate_dashboard.history.MarketHistory.bars", side_effect=AssertionError
            ),
            patch(
                "gate_dashboard.history.MarketHistory.settlements",
                side_effect=AssertionError,
            ),
        ):
            counts, again, _ = read(STEP)
        self.assertEqual(counts, (0, 1))
        self.assertEqual(again, bars)
        self.assertEqual(read(3 * STEP)[0], (1, 0))
        self.assertEqual(read(3 * STEP, 3 * STEP)[0], (1, 0))

    async def test_target_worker_runs_the_registered_source_only(self):
        self.seed_history((SYMBOL, "ETH_USDT"), fee="0", rate="0")
        source = Path(__file__).resolve().parents[1] / "examples" / "target_weights.py"
        folder = self.root / "strategies"
        folder.mkdir()
        (folder / "dashboard.toml").write_text("[plugins.example]\nenabled = true\n")
        (folder / "example.py").write_bytes(source.read_bytes())
        plugin = StrategyRegistry().validate_upload("example", source.read_text())
        self.assertIsNone(plugin.create)
        self.assertIsNone(plugin.backtest)
        self.assertTrue(plugin.supports_backtest)

        async def run(source_id):
            return await self.worker.run(
                "delayed_weights",
                "14d",
                root=self.root,
                package="example",
                source_id=source_id,
                options={"slippage_bp": "0"},
            )

        result = await run(plugin.source_id)
        self.assertEqual(result["report_version"], 2)
        self.assertEqual(D(result["performance"]["starting_usdt"]), 10_000)
        self.assertEqual(result["history"], {"requests": 0, "inserted": 0})
        self.assertEqual(result["trade_count"], 2)
        self.assertEqual({t["opened"] for t in result["trades"]}, {self.start + STEP})
        self.assertEqual({t["closed"] for t in result["trades"]}, {END})
        self.assertEqual(D(result["net"]), 0)
        self.assertEqual(result["position_snapshots"][-1]["positions"], [])
        with self.assertRaisesRegex(ValueError, "source changed"):
            await run("example/old")
        self.assertEqual(len(self.store.backtests()), 1)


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
