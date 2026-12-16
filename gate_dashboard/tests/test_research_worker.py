"""Exercise the dashboard research worker lifecycle."""

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from gate_dashboard.research_worker import BacktestBusy, ResearchWorker
from gate_dashboard.shadow import ShadowStore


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
