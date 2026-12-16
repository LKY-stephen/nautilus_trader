"""Verify paper account continuity across shutdown, crashes and script changes."""

import asyncio
import os
import sqlite3
import tempfile
import unittest
from contextlib import asynccontextmanager, closing
from pathlib import Path
from unittest.mock import patch

import httpx

from gate_dashboard.service import create_app
from gate_dashboard.shadow import ShadowStore
from gate_dashboard.strategy_uploads import UploadStore
from gate_dashboard.testnet_journal import JournalConflict

SCRIPT = """
import asyncio
import uuid
from dataclasses import replace
from decimal import Decimal

from gate_dashboard.gate import current_ms
from gate_dashboard.strategy_imports import StrategyParameter
from gate_dashboard.tests.test_strategy_imports import ExampleSession, example


class Account(ExampleSession):
    def __init__(self, key, store, options=None):
        self.id = uuid.uuid4().hex
        self.started = current_ms()
        self.state, self.closed = "starting", False
        self.strategy, self.store = key, store
        self.qty = Decimal(0)
        self.next_due = 100
        self.size = Decimal((options or {}).get("size", "1"))
        store.append(self.snapshot(), "created", {})

    def snapshot(self):
        s = super().snapshot()
        if self.qty:
            s.update(fills=1, equity=Decimal("101.125"), net=Decimal("1.125"),
                     commission=Decimal("0.125"), funding=Decimal("0.25"),
                     funding_postings=1,
                     positions=[{"symbol": "ABC", "quantity": self.qty}])
        return s

    def checkpoint(self):
        return {"qty": self.qty, "next_due": self.next_due}

    def restore(self, state):
        self.qty = Decimal(state["qty"])
        self.next_due = state["next_due"]

    async def run(self):
        try:
            self.state = "running"
            if self.next_due == 100:
                self.next_due += 1
                self.qty = self.size
                self.store.append(self.snapshot(), "fill", {"qty": self.qty})
            await asyncio.Event().wait()
        finally:
            self.stop()

    def stop(self):
        self.qty = Decimal(0)
        super().stop()


def build_strategy():
    return replace(example(), create=Account, create_configured=Account,
                   parameters={"size": StrategyParameter(label="Size", kind="decimal", default="1")})
"""
START = "/api/shadow/control/start?strategy=demo&option.size=0.125"
STOP = "/api/shadow/control/stop?strategy=demo"
RESUME = "/api/shadow/control/resume?strategy=demo&run_id="


class TestShadowRecovery(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.scripts = UploadStore(self.root)
        self.scripts.save("paper", "paper.py", SCRIPT, previous_enabled=None)
        self.enterContext(patch("gate_dashboard.service.Dashboard.reload_credentials"))

    @asynccontextmanager
    async def desk(self, state=None):
        directory = state or self.root
        with patch.dict(os.environ, {"GATE_DASHBOARD_STATE": str(directory)}):
            app = create_app()
            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://localhost"
                ) as client,
            ):
                await asyncio.sleep(0)
                yield client, app.state.dashboard

    async def test_shutdown_restores_positions_settings_and_cursor_until_operator_stop(
        self,
    ):
        async with self.desk() as (client, dashboard):
            self.assertIn('id="shadow-resume"', (await client.get("/")).text)
            started = (await client.post(START)).json()
            await asyncio.sleep(0)
            held = dashboard.snapshot()["shadows"]["demo"]
            self.assertEqual(
                held["positions"], [{"symbol": "ABC", "quantity": "0.125"}]
            )
            self.assertEqual(held["options"], {"size": "0.125"})
            with self.assertRaises(JournalConflict):
                async with self.desk():
                    self.fail("Two managers claimed one journal")
        async with self.desk() as (client, dashboard):
            self.assertEqual(dashboard.snapshot()["shadows"]["demo"], held)
            self.assertEqual(dashboard.shadows["demo"].next_due, 101)
            self.assertEqual(len(dashboard.shadow_store.runs()), 1)
            url = RESUME + started["id"]
            self.assertEqual((await client.post(url)).status_code, 409)
            self.assertEqual((await client.post(START)).status_code, 409)
            events = dashboard.shadow_store.events(started["id"])
            self.assertEqual(
                [r["kind"] for r in events],
                ["created", "configuration", "fill", "suspended", "resumed"],
            )
            self.assertEqual((await client.post(STOP)).json()["state"], "stopped")
        async with self.desk() as (client, dashboard):
            self.assertFalse(dashboard.shadows)
            self.assertFalse(dashboard.shadow_store.pending())
            self.assertEqual((await client.post(url)).status_code, 400)
            self.assertEqual(dashboard.shadow_store.runs()[0]["positions"], [])

    async def test_crash_restores_last_transaction_without_shutdown_or_new_fill(self):
        crash = self.root / "crash"
        async with self.desk() as (client, dashboard):
            ids = []
            for variant in ("demo", "demo_two"):
                ids.append(
                    (await client.post(START.replace("demo", variant))).json()["id"]
                )
            await asyncio.sleep(0)
            # Copy the committed database before either shutdown hook can run.
            for original in (dashboard.shadow_store.path, self.scripts.path):
                path = crash / original.relative_to(self.root)
                path.parent.mkdir(exist_ok=True, parents=True)
                with (
                    closing(sqlite3.connect(original)) as src,
                    closing(sqlite3.connect(path)) as dest,
                ):
                    src.backup(dest)
        async with self.desk(crash) as (_, dashboard):
            self.assertEqual({r.id for r in dashboard.shadows.values()}, set(ids))
            for run_id in ids:
                events = dashboard.shadow_store.events(run_id)
                self.assertEqual(
                    [e["kind"] for e in events],
                    ["created", "configuration", "fill", "resumed"],
                )
                self.assertEqual(events[-1]["equity"], "101.125")

    async def test_changed_code_is_blocked_and_unchanged_source_can_resume_manually(
        self,
    ):
        async with self.desk() as (client, _):
            run_id = (await client.post(START)).json()["id"]
            await asyncio.sleep(0)
        self.scripts.save(
            "paper", "paper.py", SCRIPT + "\n# new revision", previous_enabled=True
        )
        with self.assertLogs("gate_dashboard.service", "ERROR"):
            async with self.desk() as (client, dashboard):
                self.assertFalse(dashboard.shadows)
                (run,) = dashboard.shadow_store.runs()
                self.assertEqual(run["state"], "interrupted")
                self.assertEqual(run["fills"], 1)
                self.assertEqual((await client.post(RESUME + run_id)).status_code, 400)
        self.scripts.save("paper", "paper.py", SCRIPT, previous_enabled=True)
        async with self.desk() as (client, dashboard):
            self.assertFalse(dashboard.shadows)
            for url in (
                RESUME,
                RESUME + "missing",
                RESUME + run_id + "&option.size=1",
                RESUME + run_id + "&run_id=x",
            ):
                self.assertEqual((await client.post(url)).status_code, 400)
            url = RESUME + run_id
            self.assertEqual(
                (
                    await client.post(url, headers={"origin": "http://other.test"})
                ).status_code,
                403,
            )
            result = await client.post(url)
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(result.json()["id"], run_id)
            self.assertEqual(result.json()["fills"], 1)
            self.assertEqual(len(dashboard.shadow_store.runs()), 1)

    async def test_corruption_is_isolated_and_cannot_restart_with_a_flat_account(self):
        async with self.desk() as (client, _):
            run_id = (await client.post(START)).json()["id"]
            await client.post(START.replace("demo", "demo_two"))
            await asyncio.sleep(0)
        with closing(sqlite3.connect(self.root / "runs.sqlite3")) as db, db:
            db.execute(
                "UPDATE shadow_checkpoints SET data='broken' WHERE run_id=?", (run_id,)
            )
        with self.assertLogs("gate_dashboard.service", "ERROR"):
            async with self.desk() as (client, dashboard):
                self.assertEqual(set(dashboard.shadows), {"demo_two"})
                self.assertEqual((await client.post(RESUME + run_id)).status_code, 400)
                (record,) = dashboard.shadow_store.runs("demo")
                self.assertEqual(record["positions"][0]["quantity"], "0.125")
                self.assertEqual(record["state"], "interrupted")
                self.assertEqual(len(dashboard.shadow_store.runs()), 2)

    async def test_older_run_cannot_supersede_a_more_recent_account(self):
        async with self.desk() as (client, dashboard):
            saved = (await client.post(START)).json()
            await asyncio.sleep(0)
            await client.post(STOP)
        store = ShadowStore(self.root / "runs.sqlite3")
        store.interrupt(
            {**saved, "started": saved["started"] - 1, "id": "older"}, "Old record"
        )
        async with self.desk() as (client, dashboard):
            self.assertEqual((await client.post(RESUME + "older")).status_code, 400)
            self.assertFalse(dashboard.shadows)

    async def test_checkpoint_failure_rolls_back_the_event_and_display_snapshot(self):
        async with self.desk() as (client, dashboard):
            run_id = (await client.post(START)).json()["id"]
            await asyncio.sleep(0)
            store = dashboard.shadow_store
            prior = store.recovery("demo", run_id)
            events = store.events(run_id)
            with closing(store.connect()) as db, db:
                db.execute("""
                    CREATE TRIGGER refuse_update BEFORE UPDATE ON shadow_checkpoints
                    BEGIN SELECT RAISE(ABORT,'simulated write failure'); END
                """)
            run = dashboard.shadows["demo"]
            run.next_due += 1
            with self.assertRaises(sqlite3.IntegrityError):
                store.append(
                    {**run.snapshot(), "reason": "new observation"}, "mark", {}
                )
            self.assertEqual(store.recovery("demo", run_id), prior)
            self.assertEqual(store.events(run_id), events)
            with closing(store.connect()) as db, db:
                db.execute("DROP TRIGGER refuse_update")

    async def test_run_without_private_state_cannot_silently_reset_exposure(self):
        source = SCRIPT.replace("def checkpoint(", "def export_state(").replace(
            "def restore(", "def import_state("
        )
        self.scripts.save("paper", "paper.py", source, previous_enabled=True)
        async with self.desk() as (client, _):
            run_id = (await client.post(START)).json()["id"]
            await asyncio.sleep(0)
        async with self.desk() as (client, dashboard):
            self.assertFalse(dashboard.shadows)
            self.assertEqual((await client.post(RESUME + run_id)).status_code, 400)
            (record,) = dashboard.shadow_store.runs()
            self.assertEqual(record["state"], "interrupted")
            self.assertEqual(record["positions"][0]["quantity"], "0.125")
