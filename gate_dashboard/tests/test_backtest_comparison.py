"""Test backtest comparisons, saved history and post-action holdings without venue access."""

import asyncio
import hashlib
import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from gate_dashboard.allocation_replay import backtest_plugin
from gate_dashboard.backtest_worker import _report
from gate_dashboard.basket_replay import replay_with_positions
from gate_dashboard.execution import DAY
from gate_dashboard.research_worker import BacktestSpec, ResearchWorker
from gate_dashboard.scenarios import MARKET
from gate_dashboard.service import create_app
from gate_dashboard.shadow import ShadowStore
from gate_dashboard.strategies.gate_portfolio import build_strategy
from gate_dashboard.strategy_imports import BacktestRequest, StrategyParameter
from gate_dashboard.strategy_uploads import UploadStore
from gate_dashboard.tests.test_research_worker import ProcessFixture
from gate_dashboard.tests.test_strategy_imports import example
from gate_dashboard.tests.test_strategy_uploads import SCRIPT

KEY = "bg01234_example"


class _Book:
    """Minimal version 1 basket interface with a deliberately unfilled order."""

    def rebalance(self, weights, prices, epoch):
        self.held = {
            name: (amount, prices[name])
            for name, amount in weights.items()
            if name in prices
        }


def replay():
    book, stress = _Book(), _Book()
    book.rebalance({"AAA": -2, "MISSING": 5}, {"AAA": 12}, 10)
    stress.rebalance({"STRESS": 10}, {"STRESS": 99}, 10)
    book.held.clear()
    book.rebalance({}, {}, 20)
    return {
        "curve": [{"t": 10, "c": "100"}, {"t": 20, "c": "100"}, {"t": 30, "c": "100"}],
        "trades": [],
        "drawdown_stop_at": 15,
    }


class TestPositions(unittest.TestCase):
    def setUp(self):
        self.request = BacktestRequest(KEY, "1y", 10, 30, {}, MARKET)

    def test_legacy_capture_uses_primary_book_at_fill_and_flattens_at_stop(self):
        result = replay_with_positions(lambda request: replay(), self.request)
        self.assertIsNone(sys.getprofile())
        snapshots = _report(result, self.request, KEY)["position_snapshots"]
        self.assertEqual(
            snapshots,
            [
                {
                    "t": 10,
                    "positions": [
                        {
                            "symbol": "AAA",
                            "quantity": -2,
                            "price": 12,
                            "weight": Decimal("-0.24"),
                        }
                    ],
                },
                {"t": 15, "positions": []},
            ],
        )

    def test_legacy_capture_releases_observer_on_failure(self):
        def fail(request):
            raise ValueError("unavailable")

        with self.assertRaisesRegex(ValueError, "unavailable"):
            replay_with_positions(fail, self.request)
        self.assertIsNone(sys.getprofile())

    def test_explicit_positions_win_and_require_ordered_finite_values(self):
        rows = [
            {
                "t": 10,
                "positions": [{"symbol": "Token", "quantity": "0.00000000000000001"}],
            }
        ]
        result = replay_with_positions(
            lambda request: dict(replay(), position_snapshots=rows), self.request
        )
        self.assertIs(_report(result, self.request, KEY)["position_snapshots"], rows)
        for invalid in (
            rows + rows,
            [{"t": 31, "positions": []}],
            [{"t": 16, "positions": [{"symbol": "Token", "price": "30"}]}],
            [{"t": 16, "positions": [{"symbol": "Token", "quantity": "NaN"}]}],
            [{"t": 16, "positions": [{"symbol": "Token", "weight": 0.5}]}],
            [{"t": 16, "positions": [{"symbol": "Token", "quantity": 2, "price": -1}]}],
        ):
            with (
                self.subTest(invalid=invalid),
                self.assertRaises((ValueError, TypeError)),
            ):
                _report(dict(result, position_snapshots=invalid), self.request, KEY)


class TestAllocationStop(unittest.TestCase):
    def setUp(self):
        self.variant = "altcoins_equal_weight"
        self.calls = []
        self.fields = {
            key: StrategyParameter(label=key, kind="text", default=value)
            for key, value in {
                "capital_usdt": "100",
                "switch_cost_bp": "8",
                "decision_interval": "1d",
                "downside_pct": "7",
            }.items()
        }
        self.original = replace(
            example(),
            variants={self.variant: "Allocation"},
            parameters=self.fields,
            backtest=self.replay,
        )
        self.adapted = backtest_plugin(self.original)

    def request(self, limit):
        options = self.adapted.resolve_options({"max_drawdown_pct": limit})
        return BacktestRequest(self.variant, "1y", 0, 3, options, MARKET)

    def replay(self, request):
        self.assertNotIn("max_drawdown_pct", request.options)
        self.assertEqual(request.options["downside_pct"], "7")
        self.calls.append((request.end, request.options["switch_cost_bp"]))
        equity = [100, 120, 114, 130]
        stress = [100, 117, 113, 106]
        if request.options["switch_cost_bp"] == "15":
            equity = stress
        return {
            "curve": [
                {"t": i, "c": value}
                for i, value in enumerate(equity[: request.end + 1])
            ],
            "trades": [
                {
                    "opened": 0,
                    "closed": request.end,
                    "symbol": "Allocation",
                    "side": "Portfolio",
                    "reason": "End of window",
                    "net": equity[request.end] - 100,
                    "volume": equity[request.end] + 100,
                    "fee": "0",
                    "funding": "0",
                }
            ],
            "allocations": [{"t": 0, "model": 1, "cash": 0}],
            "stress_net": stress[request.end] - 100,
            "accounting": "Free terminal redemption.",
        }

    def test_breach_at_exact_limit_redeems_once_then_holds_cash(self):
        request = self.request("5.0")
        report = _report(self.adapted.backtest(request), request, "Allocation")
        self.assertEqual(self.calls, [(3, "8"), (3, "15"), (2, "8")])
        self.assertEqual(report["drawdown_stop_at"], 2)
        self.assertEqual(report["stress_stop_at"], 3)
        self.assertEqual(report["drawdown"], Decimal("0.05"))
        self.assertEqual(report["net"], 14)
        self.assertEqual(report["stress_net"], 6)
        self.assertEqual(report["trades"][0]["reason"], "Max drawdown")
        self.assertEqual(report["trades"][0]["volume"], 214)
        self.assertEqual(report["allocations"][-1], {"t": 2, "model": 0, "cash": 1})
        self.assertEqual(report["curve"][-1], {"t": 3, "c": 114})
        self.assertEqual(request.options["max_drawdown_pct"], "5.0")

    def test_disabled_stop_preserves_original_replay_and_shadow_fields(self):
        result = self.adapted.backtest(self.request("0"))
        self.assertEqual(self.calls, [(3, "8")])
        self.assertEqual(result["curve"][-1]["c"], 130)
        self.assertNotIn("max_drawdown_pct", self.original.parameters)
        self.assertNotIn("trading_fee_bp", self.adapted.parameters)
        self.assertIs(backtest_plugin(self.adapted), self.adapted)
        other = replace(self.original, variants={"unrelated": "Other"})
        self.assertIs(backtest_plugin(other), other)

    def test_stress_can_hit_without_stopping_primary_and_rejects_invalid_limits(self):
        result = self.adapted.backtest(self.request("6"))
        self.assertEqual(result["stress_stop_at"], 3)
        self.assertIsNone(result["drawdown_stop_at"])
        self.assertEqual(result["curve"][-1]["c"], 130)
        for value in ("-1", "1.01", "100.1", "NaN"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.request(value)


class TestBacktestComparison(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = ShadowStore(state / "runs.sqlite3")
        self.worker = ResearchWorker(self.store)
        self.app = create_app()
        self.app.state.dashboard = SimpleNamespace(
            research=self.worker, shadow_store=self.store, shadows={}, shadow_tasks={}
        )
        self.registry = self.app.state.strategies
        self.uploads = UploadStore(state)
        self.client = await self.enterAsyncContext(
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.app), base_url="http://localhost"
            )
        )
        self.addAsyncCleanup(self.worker.stop)

    async def test_trading_fee_inherits_contract_or_shared_rate_and_allows_zero(
        self,
    ) -> None:
        self.registry.loaded["portfolio"] = build_strategy()
        self.registry.config["portfolio"] = {"upload": "portfolio.py"}
        url = "/api/backtest/all"
        with patch.object(self.worker, "start_batch", return_value={}) as start:
            for value in ("-1", "0.001", "100.01", "NaN", "1e-2"):
                bad = await self.client.post(
                    url, json={"pairs": {"trading_fee_bp": value}}
                )
                self.assertEqual(bad.status_code, 400, bad.text)
            start.assert_not_called()

            response = await self.client.post(url)
            self.assertEqual(response.status_code, 202, response.text)
            for plan, _ in start.call_args.args[1]:
                self.assertNotIn("trading_fee_bp", plan.options)

            response = await self.client.post(
                url + "?option.trading_fee_bp=3.25",
                json={"momentum": {"trading_fee_bp": "0"}},
            )
            self.assertEqual(response.status_code, 202, response.text)
            plans = {plan.strategy: plan.options for plan, _ in start.call_args.args[1]}
            self.assertEqual(
                plans["pairs"], {"trading_fee_bp": "3.25", "slippage_bp": "2"}
            )
            self.assertEqual(
                plans["momentum"], {"trading_fee_bp": "0", "slippage_bp": "2"}
            )

    async def test_saved_comparison_recovers_missing_risk_without_rewriting_reports(
        self,
    ):
        original = self.store.record_backtest(
            {
                "start": 0,
                "end": 3 * DAY,
                "curve": [
                    {"t": 0, "c": "100", "pnl": "0"},
                    {"t": 2 * DAY, "c": "100", "pnl": "0"},
                    {"t": 3 * DAY, "c": "105", "pnl": "5"},
                ],
                "net": "5",
                "wins": 1,
                "trades": [{"opened": 2 * DAY, "closed": 3 * DAY, "net": "5"}],
                "performance": {
                    "return": "0.0500",
                    "sharpe": None,
                    "annual_vol": None,
                    "best_day": None,
                    "worst_day": None,
                },
            }
        )
        batch = {
            "id": "previous",
            "state": "completed",
            "created": 1,
            "scenario": "1y",
            "items": [{"id": original["id"], "state": "completed", "return": "0.0500"}],
        }
        self.store.record_batch(batch)
        response = await self.client.get("/api/backtest/" + original["id"])
        self.assertEqual(response.status_code, 200)
        report = response.json()
        stats = report["performance"]
        self.assertEqual(stats["return"], "0.0500")
        self.assertGreater(Decimal(stats["sharpe"]), 0)
        self.assertGreater(Decimal(stats["annual_vol"]), 0)
        self.assertEqual(Decimal(stats["best_day"]), Decimal("0.05"))
        self.assertEqual(Decimal(stats["worst_day"]), 0)
        self.assertIsNone(stats["worst_hour"])
        self.assertEqual(report["curve"], original["curve"])
        with patch.object(self.store, "backtest", wraps=self.store.backtest) as read:
            for _ in range(2):
                history = (
                    await self.client.get("/api/backtest/all?scenario=1y")
                ).json()
                item = history[0]["items"][0]
                self.assertEqual(item["performance"], stats)
                self.assertNotIn("curve", item)
            read.assert_called_once_with(original["id"])
        with closing(self.store.connect()) as conn:
            raw = conn.execute("SELECT result FROM backtest_results").fetchone()[0]
            summary = conn.execute("SELECT summary FROM backtest_batches").fetchone()[0]
        self.assertEqual(json.loads(raw), original)
        self.assertEqual(json.loads(summary), batch)

    async def test_saved_comparison_identifies_a_shortened_zero_trade_window(self):
        original = self.store.record_backtest(
            {
                "start": 0,
                "end": 1500,
                "curve": [{"t": 0, "c": "100"}, {"t": 1500, "c": "100"}],
                "trades": [],
                "performance": {"return": "0"},
                "coverage": {
                    "requested_start": 0,
                    "requested_end": DAY,
                    "adjustments": ["Missing stored Gate 5m candle for BAND_USDT"],
                },
            }
        )
        self.store.record_batch(
            {
                "id": "short",
                "state": "completed",
                "created": 1,
                "scenario": "1y",
                "items": [
                    {
                        "id": original["id"],
                        "state": "completed",
                        "performance": original["performance"],
                    }
                ],
            }
        )
        history = (await self.client.get("/api/backtest/all?scenario=1y")).json()
        stats = history[0]["items"][0]["performance"]
        self.assertEqual(stats["return"], "0")
        self.assertEqual(
            stats["partial_window"],
            {
                "start": 0,
                "end": 1500,
                "adjustments": original["coverage"]["adjustments"],
            },
        )
        with closing(self.store.connect()) as conn:
            saved = conn.execute("SELECT result FROM backtest_results").fetchone()[0]
        self.assertEqual(json.loads(saved), original)

    async def test_comparison_passes_shared_and_individual_settings_to_workers(self):
        self.uploads.save("books", "books.py", SCRIPT, previous_enabled=None)
        self.registry.attach_uploads(self.uploads)
        self.registry.activate("books")
        response = await self.client.post(
            "/api/backtest/all?scenario=1y&option.size=1.00",
            json={"demo_two": {"size": "0.50"}},
        )
        self.assertEqual(response.status_code, 202, response.text)
        await self.worker.job.task
        batch = self.store.batches("1y")[0]
        for item, expected in zip(batch["items"], ["1.00", "0.50"], strict=True):
            self.assertEqual(item["state"], "completed")
            report = self.store.backtest(item["id"])
            self.assertEqual(report["received"], expected)
            self.assertEqual(item["options"], {"size": expected})
            self.assertEqual(report["options"], item["options"])

    async def test_comparison_filters_shared_keys_and_preserves_incompatible_defaults(
        self,
    ):
        interval = StrategyParameter(
            label="Decision interval", kind="choice", choices=("1d", "7d"), default="7d"
        )
        limit = StrategyParameter(
            label="Drawdown stop",
            kind="decimal",
            minimum="0",
            maximum="100",
            step="0.1",
            default="0",
        )
        self.registry.loaded["basket"] = replace(
            example(),
            variants={"basket": "Basket"},
            backtest=replay,
            parameters={"decision_interval": interval, "max_drawdown_pct": limit},
        )
        self.registry.loaded["daily"] = replace(
            example(),
            variants={"daily": "Daily"},
            backtest=replay,
            parameters={
                "decision_interval": replace(
                    interval, default="1d", choices=("1d", "8h")
                )
            },
        )
        self.registry.config.update(basket={"enabled": True}, daily={"enabled": True})
        with patch.object(self.worker, "start_batch", return_value={}) as start:
            response = await self.client.post(
                "/api/backtest/all?option.max_drawdown_pct=4.5",
                json={"daily": {"decision_interval": "8h"}},
            )
        self.assertEqual(response.status_code, 202, response.text)
        basket, daily = start.call_args.args[1]
        self.assertEqual(
            basket[0].options, {"max_drawdown_pct": "4.5", "decision_interval": "7d"}
        )
        self.assertEqual(daily[0].options, {"decision_interval": "8h"})

    async def test_strategy_defaults_survive_shared_and_individual_edits(self):
        fields = {
            "decision_interval": StrategyParameter(
                label="Decision interval",
                kind="choice",
                choices=("7d", "1d"),
                default="7d",
            ),
            "slippage_bp": StrategyParameter(
                label="Half-spread", kind="decimal", default="2"
            ),
        }
        defaults = {"demo_two": {"decision_interval": "1d", "slippage_bp": "1"}}
        self.registry.loaded["books"] = replace(
            example(), backtest=replay, parameters=fields, variant_defaults=defaults
        )
        self.registry.config["books"] = {"upload": "books.py"}
        catalog = (await self.client.get("/api/strategies")).json()
        self.assertEqual(catalog[0]["variant_defaults"], defaults)
        with patch.object(self.worker, "start_batch", return_value={}) as start:
            response = await self.client.post(
                "/api/backtest/all?option.slippage_bp=3",
                json={"demo": {"slippage_bp": "0"}},
            )
        self.assertEqual(response.status_code, 202, response.text)
        first, second = start.call_args.args[1]
        self.assertEqual(
            first[0].options, {"decision_interval": "7d", "slippage_bp": "0"}
        )
        self.assertEqual(
            second[0].options, {"decision_interval": "1d", "slippage_bp": "3"}
        )

    async def test_invalid_configuration_rejects_entire_batch_before_any_run(self):
        self.uploads.save("books", "books.py", SCRIPT, previous_enabled=None)
        self.registry.attach_uploads(self.uploads)
        self.registry.activate("books")
        for body in (
            {"demo_two": {"size": "0.26"}},
            {"demo_two": {"size": 1}},
            {"demo_two": {"unknown": "4"}},
            {"missing": {"size": "0.25"}},
            {"demo": []},
            [],
        ):
            with self.subTest(body=body):
                response = await self.client.post("/api/backtest/all", json=body)
                self.assertEqual(response.status_code, 400, response.text)
        for content in ('{"demo":{},"demo":{}}', '{"demo":{"size":"1","size":"2"}}'):
            response = await self.client.post("/api/backtest/all", content=content)
            self.assertEqual(response.status_code, 400)
        self.assertIsNone(self.worker.job)
        self.assertEqual(self.store.backtests(), [])

    async def test_run_all_uses_active_variants_and_defaults_and_retains_failures(self):
        self.uploads.save(
            "demo_books",
            "demo_books.py",
            SCRIPT.replace(
                "def replay(request):",
                'def replay(request):\n    if request.variant == "demo": raise ValueError("unsupported window")',
            ),
            previous_enabled=None,
        )
        self.registry.attach_uploads(self.uploads)
        self.registry.activate("demo_books")
        self.registry.loaded["shadow"] = replace(
            example(), variants={"live": "Shadow only"}
        )
        self.registry.loaded["broken"] = replace(
            example(), variants={"bad": "Invalid"}, backtest=lambda req: {}
        )
        self.registry.errors["broken"] = "Invalid"
        url = "/api/backtest/all?scenario=cycle"
        response = await self.client.post(url)
        self.assertEqual(response.status_code, 202, response.text)
        batch = response.json()
        self.assertEqual(
            [item["strategy"] for item in batch["items"]], ["demo", "demo_two"]
        )
        self.assertEqual((await self.client.post(url)).status_code, 409)
        self.assertEqual(
            (
                await self.client.post("/api/backtest?strategy=demo&scenario=cycle")
            ).status_code,
            409,
        )
        await self.worker.job.task
        history = (await self.client.get(url)).json()
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["id"], batch["id"])
        failed, ready = history[0]["items"]
        self.assertEqual(failed["state"], "failed")
        self.assertEqual(failed["error"], "unsupported window")
        self.assertEqual(ready["state"], "completed")
        self.assertNotIn("curve", ready)
        report = (await self.client.get("/api/backtest/" + ready["id"])).json()
        self.assertEqual(report["batch_id"], batch["id"])
        self.assertEqual(report["scenario"], "cycle")
        self.assertEqual(report["received"], "0.25")
        self.assertEqual(ready["return"], report["performance"]["return"])
        self.assertEqual(ready["performance"], report["performance"])
        self.assertEqual(Decimal(ready["performance"]["annual_vol"]), 0)
        self.assertEqual(await ResearchWorker(self.store).batches("cycle"), history)
        self.assertEqual(
            (await self.client.get("/api/backtest/all?scenario=1y")).json(), []
        )
        self.assertEqual(self.store.backtests("demo_two", "1y"), [])
        self.assertEqual(
            self.store.backtests("demo_two", "cycle")[0]["id"], report["id"]
        )

    async def test_reject_empty_untrusted_or_ambiguous_requests(self):
        url = "/api/backtest/all"
        response = await self.client.post(
            url, headers={"Origin": "https://external.test"}
        )
        self.assertEqual(response.status_code, 403)
        for params in (
            "",
            "scenario=invalid",
            "scenario=cycle&scenario=1y",
            "start=200",
            "strategy=demo",
            "option.size=10",
        ):
            with self.subTest(params=params):
                response = await self.client.post(url + "?" + params)
                self.assertEqual(response.status_code, 400)
        self.assertIsNone(self.worker.job)

    async def test_backtest_page_versions_the_script_with_its_contents(self):
        html = (await self.client.get("/")).text
        script = await self.client.get("/static/app.js")
        self.assertEqual(script.status_code, 200)
        version = hashlib.sha256(script.content).hexdigest()[:16]
        self.assertIn(f'src="/static/app.js?v={version}"', html)

    async def test_run_all_automatically_starts_every_variant_that_fits(self):
        variants = {"first": "First", "second": "Second", "third": "Third"}
        self.registry.loaded["books"] = replace(
            example(), variants=variants, backtest=replay
        )
        self.registry.config["books"] = {"upload": "books.py"}
        url = "/api/backtest/all"
        html = (await self.client.get("/")).text
        self.assertNotIn("research-workers", html)
        for query in ("1", "2", "0", "-1", "2.5", "2&workers=1", ""):
            response = await self.client.post(url + "?workers=" + query)
            self.assertEqual(response.status_code, 400, response.text)
        self.assertIsNone(self.worker.job)

        launch = AsyncMock(side_effect=[ProcessFixture({}) for _ in variants])
        with (
            patch("gate_dashboard.research_worker.MAX_WORKERS", 4),
            patch("asyncio.create_subprocess_exec", launch),
        ):
            response = await self.client.post(url)
            self.assertEqual(response.status_code, 202, response.text)
            self.assertEqual(response.json()["workers"], len(variants))
            async with asyncio.timeout(5):
                while launch.await_count < len(variants):
                    await asyncio.sleep(0.01)
            self.assertEqual(self.worker.status()["running"], list(variants))
            self.assertEqual(self.worker.status()["queued"], [])
            await self.worker.stop()

    async def test_parallel_completion_releases_one_slot_and_stop_drains_the_rest(self):
        plans = [
            (BacktestSpec(key, key, None, {}), key)
            for key in ("one", "two", "three", "four")
        ]
        self.registry.loaded["two"] = replace(example(), variants={"two": "Second"})
        self.registry.config["two"] = {"enabled": True}
        second = ProcessFixture(
            {
                "result": {
                    "strategy": "two",
                    "scenario": "1y",
                    "net": "12",
                    "drawdown": "0.1",
                    "trade_count": 4,
                    "performance": {"return": "0.12"},
                }
            }
        )
        first, third = ProcessFixture({}), ProcessFixture({})
        launch = AsyncMock(side_effect=[first, second, third])
        self.enterContext(patch("asyncio.create_subprocess_exec", launch))
        self.enterContext(patch("gate_dashboard.research_worker.MAX_WORKERS", 2))
        async with asyncio.timeout(5):
            self.worker.start_batch("1y", plans)
            while launch.await_count < 2:
                await asyncio.sleep(0.01)
            self.assertEqual(self.worker.status()["running"], ["one", "two"])
            response = await self.client.post("/api/strategies/two/unload")
            self.assertEqual(response.status_code, 409)
            second.written.set()
            while launch.await_count < 3:
                await asyncio.sleep(0.01)
            self.assertEqual(self.worker.status()["running"], ["one", "three"])
            self.assertEqual(self.worker.status()["queued"], ["four"])
            calls = [call.args for call in launch.await_args_list]
            folders = {args[args.index("--shared-history") + 1] for args in calls}
            (folder,) = folders
            self.assertTrue(Path(folder).is_dir())
            saved = self.store.batches("1y")[0]
            self.assertEqual(saved["items"][1]["state"], "completed")
            report = self.store.backtest(saved["items"][1]["id"])
            self.assertEqual(report["strategy"], "two")
            self.assertEqual(report["batch_id"], saved["id"])
            await self.worker.stop()
        self.assertFalse(Path(folder).exists())
        self.assertEqual(launch.await_count, 3)
        self.assertEqual((first.returncode, third.returncode), (-15, -15))
        batch = self.store.batches("1y")[0]
        self.assertEqual(batch["state"], "stopped")
        self.assertEqual(
            [item["state"] for item in batch["items"]],
            ["stopped", "completed", "stopped", "stopped"],
        )

    async def test_stop_keeps_completed_and_prevents_later_starts(self):
        plans = [
            (BacktestSpec(key, key, None, {}), key) for key in ("one", "two", "three")
        ]
        ready = ProcessFixture(
            {
                "result": {
                    "strategy": "one",
                    "scenario": "1y",
                    "net": "5",
                    "drawdown": "0.1",
                    "trade_count": 2,
                    "performance": {"return": "0.05"},
                }
            }
        )
        ready.written.set()
        pending = ProcessFixture({})
        launch = AsyncMock(side_effect=[ready, pending])
        self.registry.loaded["three"] = replace(example(), variants={"three": "Third"})
        self.registry.config["three"] = {"enabled": True}
        with (
            patch("gate_dashboard.research_worker.MAX_WORKERS", 1),
            patch("asyncio.create_subprocess_exec", launch),
        ):
            self.worker.start_batch("1y", plans)
            async with asyncio.timeout(5):
                while launch.await_count < 2:
                    await asyncio.sleep(0.01)
            self.assertEqual(self.worker.status()["queued"], ["three"])
            response = await self.client.post("/api/strategies/three/unload")
            self.assertEqual(response.status_code, 409)
            batch = (await self.client.get("/api/backtest/all")).json()[0]
            self.assertEqual(
                [item["state"] for item in batch["items"]],
                ["completed", "running", "queued"],
            )
            response = await self.client.post("/api/backtest/stop")
        self.assertEqual(response.json()["state"], "stopped")
        self.assertEqual(launch.await_count, 2)
        self.assertEqual(pending.returncode, -15)
        batch = self.store.batches("1y")[0]
        self.assertEqual(
            [item["state"] for item in batch["items"]],
            ["completed", "stopped", "stopped"],
        )
        self.assertEqual(self.store.backtest(batch["items"][0]["id"])["net"], "5")

    async def test_failed_parallel_checkpoint_reaps_other_workers(self):
        plans = [
            (BacktestSpec(key, key, None, {}), key) for key in ("one", "two", "three")
        ]
        first, second = ProcessFixture({"invalid": "missing input"}), ProcessFixture({})
        launch = AsyncMock(side_effect=[first, second])
        first.written.set()
        with (
            patch("gate_dashboard.research_worker.MAX_WORKERS", 2),
            patch("asyncio.create_subprocess_exec", launch),
            patch.object(
                self.store,
                "record_batch",
                side_effect=[None, sqlite3.OperationalError("full")],
            ),
            self.assertLogs("gate_dashboard.research_worker", "ERROR"),
        ):
            self.worker.start_batch("1y", plans)
            with self.assertRaises(sqlite3.OperationalError):
                await self.worker.job.task
        self.assertEqual(launch.await_count, 2)
        self.assertEqual(second.returncode, -15)
        self.assertEqual(self.worker.status()["state"], "failed")
        self.assertFalse(self.worker.job.processes)
        self.assertFalse(list(self.store.path.parent.glob("backtest-*")))
        self.assertEqual(
            {item["state"] for item in self.worker.job.batch["items"]}, {"stopped"}
        )
