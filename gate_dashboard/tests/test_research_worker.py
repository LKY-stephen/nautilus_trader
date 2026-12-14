"""Exercise the dashboard's backtest control and native Parquet replay."""

import asyncio
import gzip
import json
import os
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, patch

from gate_dashboard.native_catalog import (
    read_catalog_inputs,
    verify_native_replay,
    write_catalog,
)
from gate_dashboard.portfolio import Contract, MarketBar, portfolio_inputs
from gate_dashboard.research_worker import BacktestBusy, ResearchWorker
from gate_dashboard.shadow import ShadowStore

D = Decimal


class ProcessFixture:
    def __init__(self, wire):
        self.wire = wire
        self.returncode = None
        self.written = asyncio.Event()

    def terminate(self):
        self.returncode = -15
        self.written.set()

    def kill(self):
        self.terminate()

    async def communicate(self):
        await self.written.wait()
        if self.returncode is None:
            self.returncode = 0
        return json.dumps(self.wire).encode(), None

    async def wait(self):
        await self.written.wait()
        return self.returncode


class TestResearchWorker(unittest.IsolatedAsyncioTestCase):
    async def test_repeated_start_shares_result_and_worker_environment_has_no_gate_secrets(
        self,
    ):
        with tempfile.TemporaryDirectory() as directory:
            store = ShadowStore(Path(directory) / "runs.sqlite3")
            worker = ResearchWorker(store)
            process = ProcessFixture({"result": {"symbol": "BTC_USDT", "net": "12"}})
            launch = AsyncMock(return_value=process)
            with (
                patch(
                    "gate_dashboard.research_worker.asyncio.create_subprocess_exec",
                    launch,
                ),
                patch.dict(os.environ, {"GATE_FEE_KEY": "fixture"}),
            ):
                first = asyncio.create_task(
                    worker.run("demo", "1y", root=Path(directory), package="example")
                )
                await asyncio.sleep(0)
                second = asyncio.create_task(
                    worker.run("demo", "1y", root=Path(directory), package="example")
                )
                await asyncio.sleep(0)
                with self.assertRaises(BacktestBusy):
                    await worker.run(
                        "demo", "2y", root=Path(directory), package="example"
                    )
                process.written.set()
                first_result, second_result = await asyncio.gather(first, second)
            self.assertEqual(first_result, second_result)
            self.assertEqual(launch.await_count, 1)
            self.assertNotIn("GATE_FEE_KEY", launch.await_args.kwargs["env"])
            self.assertEqual(store.backtest(first_result["id"]), first_result)

    async def test_stop_ends_worker_and_retains_prior_reports(self):
        with tempfile.TemporaryDirectory() as directory:
            store = ShadowStore(Path(directory) / "runs.sqlite3")
            previous = store.record_backtest({"symbol": "BTC_USDT", "net": "1"})
            worker = ResearchWorker(store)
            process = ProcessFixture({"result": {}})
            with patch(
                "gate_dashboard.research_worker.asyncio.create_subprocess_exec",
                AsyncMock(return_value=process),
            ):
                active = asyncio.create_task(
                    worker.run("demo", "1y", root=Path(directory), package="example")
                )
                await asyncio.sleep(0)
                await worker.stop()
                with self.assertRaisesRegex(BacktestBusy, "canceled"):
                    await active
            self.assertEqual(worker.status()["state"], "stopped")
            self.assertEqual(store.backtest(previous["id"]), previous)


class TestCatalog(unittest.TestCase):
    def test_native_archive_preserves_all_bar_and_settlement_packets(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            spec = Contract(D("0.0001"), D(1), D(100_000), D("0.00075"), D("0.1"))
            bar = MarketBar(D("100.1"), D("100.2"), D("100.3"), D("100.0"), D(50))
            t = 1_700_000_100
            data = {
                "BTC_USDT": (
                    spec,
                    {t: bar, t + 900: bar},
                    {
                        t + 900: (D("0.00004"), D("100.11")),
                        t + 1800: (D("0.00005"), D("100.2")),
                    },
                )
            }
            inputs, manifest = portfolio_inputs(data)
            one = write_catalog(root, data, manifest, t, t + 1800, 900, inputs=inputs)
            again = write_catalog(root, data, manifest, t, t + 1800, 900, inputs=inputs)
            self.assertEqual(one, again)
            self.assertEqual(read_catalog_inputs(root / one, ("BTC_USDT",))[1], inputs)
            self.assertEqual(
                verify_native_replay(root / one, manifest, 900),
                {"BTC_USDT": {"bars": 2, "mark": 2, "funding": 2}},
            )
            source = root / one / "inputs" / "BTC_USDT.json.gz"
            source.write_bytes(gzip.compress(b"{}"))
            with self.assertRaisesRegex(ValueError, "failed checksum for BTC_USDT"):
                read_catalog_inputs(root / one, ("BTC_USDT",))
