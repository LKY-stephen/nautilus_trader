"""Verify browser uploads with isolated state and the existing paper strategy fixture."""

import asyncio
import os
import sqlite3
import tempfile
import threading
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch

import httpx

from gate_dashboard.service import create_app
from gate_dashboard.strategy_uploads import MAX_SCRIPT_BYTES

SCRIPT = """from __future__ import annotations
from dataclasses import dataclass, replace
from gate_dashboard.tests.test_strategy_imports import ExampleSession, example
from gate_dashboard.strategy_imports import StrategyParameter

@dataclass
class Settings:
    size: str

def replay(request):
    return {
        "curve": [{"t": request.start, "c": 100}, {"t": request.end, "c": 100}],
        "trades": [],
        "received": Settings(**request.options).size,
    }

def build_strategy():
    return replace(
        example(), name="Uploaded example", backtest=replay,
        create_configured=lambda key, store, options: ExampleSession(key, store),
        parameters={"size": StrategyParameter(
            label="Size", kind="decimal", default="0.25", minimum="0.25", step="0.25"
        )},
    )
"""
UPLOAD = "/api/strategies/upload?filename=My-Book.py"
PACKAGE = "/api/strategies/my_book/"
REPLACE = PACKAGE + "replace?filename=Revised.py"
DELETE = PACKAGE + "delete"
CODE_HEADER = "X-Strategy-Upload-Code"

CAPITAL_SCRIPT = """from dataclasses import replace
from gate_dashboard.tests.test_strategy_imports import ExampleSession, example
from gate_dashboard.strategy_imports import StrategyParameter

class Account(ExampleSession):
    def __init__(self, key, store, options):
        self.capital = options["capital_usdt"]
        super().__init__(key, store)

    def snapshot(self):
        return {**super().snapshot(), "equity": self.capital}

def replay(request):
    equity = request.options["capital_usdt"]
    return {
        "curve": [{"t": t, "c": equity} for t in (request.start, request.end)],
        "trades": [],
    }

def build_strategy():
    capital = StrategyParameter(
        label="Starting equity (USDT)", kind="decimal", default="1000",
        minimum="1", maximum="100000", step="0.01",
    )
    return replace(
        example(), backtest=replay, create_configured=Account,
        parameters={"capital_usdt": capital},
    )
"""


def revision(entry: dict) -> dict:
    return {"If-Match": f'"{entry["revision"]}"'}


class TestStrategyUploads(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(
            patch.dict(os.environ, {"GATE_DASHBOARD_STATE": str(self.state)})
        )
        self.enterContext(
            patch(
                "gate_dashboard.service.read_settings",
                return_value={
                    "GATE_FEE_KEY": "",
                    "GATE_FEE_SECRET": "",
                    "GATE_TEST_KEY": "",
                    "GATE_TEST_SECRET": "",
                    "GATE_TEST_USER_ID": "",
                },
            )
        )

    @asynccontextmanager
    async def dashboard(self, root: Path | None = None):
        self.app = app = create_app(root)
        async with app.router.lifespan_context(app):
            key = self.state / "strategy-imports" / "upload.key"
            if os.name != "nt":
                self.assertFalse(key.stat().st_mode & 0o077)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://localhost",
                headers={
                    "origin": "http://localhost",
                    "content-type": "application/octet-stream",
                    CODE_HEADER: key.read_text(encoding="ascii").strip(),
                },
            ) as client:
                yield client

    async def test_authorization_and_filename_checks_precede_execution(self) -> None:
        async with self.dashboard() as client:
            page = (await client.get("/")).text
            self.assertIn('type="file"', page)
            self.assertNotIn(client.headers[CODE_HEADER], page)
            with patch("gate_dashboard.strategy_imports._uploaded_plugin") as load:
                for headers, status in (
                    ({"origin": "https://other.test"}, 403),
                    ({"origin": ""}, 403),
                    ({CODE_HEADER: ""}, 403),
                    ({CODE_HEADER: "incorrect"}, 403),
                    ({"content-type": "text/plain"}, 415),
                ):
                    with self.subTest(headers=headers):
                        result = await client.post(
                            UPLOAD, headers=headers, content=SCRIPT
                        )
                        self.assertEqual(result.status_code, status)
                for filename in (
                    "",
                    "../name.py",
                    r"..\name.py",
                    "a.zip",
                    "a.py.txt",
                    "__init__.py",
                ):
                    with self.subTest(filename=filename):
                        result = await client.post(
                            "/api/strategies/upload",
                            params={"filename": filename},
                            content=SCRIPT,
                        )
                        self.assertEqual(result.status_code, 400)
                for data in (b"", b"\xff", b"\x00"):
                    self.assertEqual(
                        (await client.post(UPLOAD, content=data)).status_code, 400
                    )

                async def chunks():
                    yield b"a" * MAX_SCRIPT_BYTES
                    yield b"b"

                result = await client.post(UPLOAD, content=chunks())
                self.assertEqual(result.status_code, 413)
                load.assert_not_called()
            self.assertEqual((await client.get("/api/strategies")).json(), [])

    async def test_upload_without_repository_restarts_and_runs_both_modes(self) -> None:
        async with self.dashboard() as client:
            original_code = client.headers[CODE_HEADER]
            result = await client.post(UPLOAD, content=SCRIPT)
            self.assertEqual(result.status_code, 201, result.text)
            (entry,) = result.json()
            self.assertEqual(entry["source"], "My-Book.py")
            self.assertTrue(entry["uploaded"] and entry["loaded"] and entry["backtest"])
            self.assertEqual(entry["parameters"]["size"]["default"], "0.25")
            self.assertNotIn("def build_strategy", result.text)
            self.assertEqual(
                (await client.get(PACKAGE + "My-Book.py")).status_code, 404
            )
            self.assertEqual((await client.get("/api/shadow")).json(), [])

        async with self.dashboard() as client:
            self.assertNotEqual(client.headers[CODE_HEADER], original_code)
            self.assertIn('value="demo"', (await client.get("/")).text)
            replay = await client.post("/api/backtest?strategy=demo&option.size=0.50")
            self.assertEqual(replay.status_code, 200, replay.text)
            self.assertEqual(replay.json()["received"], "0.50")
            start = "/api/shadow/control/start?strategy=demo&option.size="
            self.assertEqual((await client.post(start + "0.30")).status_code, 400)
            session = await client.post(start + "0.75")
            self.assertEqual(session.json()["options"], {"size": "0.75"})
            await self.app.state.dashboard.shadow_tasks["demo"]
            self.assertEqual(self.app.state.dashboard.shadows["demo"].state, "running")
            self.assertEqual((await client.post(PACKAGE + "unload")).status_code, 409)
            stopped = await client.post("/api/shadow/control/stop?strategy=demo")
            self.assertEqual(stopped.json()["state"], "stopped")
            self.assertEqual((await client.post(PACKAGE + "unload")).status_code, 200)

        async with self.dashboard() as client:
            (entry,) = (await client.get("/api/strategies")).json()
            self.assertFalse(entry["loaded"])
            self.assertTrue(
                (await client.post(PACKAGE + "validate")).json()[0]["validated"]
            )
            self.assertTrue((await client.post(PACKAGE + "import")).json()[0]["loaded"])

    async def test_backtest_and_shadow_default_to_desk_capital(self) -> None:
        async with self.dashboard() as client:
            response = await client.post(UPLOAD, content=CAPITAL_SCRIPT)
            self.assertEqual(response.status_code, 201, response.text)
            (entry,) = response.json()
            self.assertEqual(entry["parameters"]["capital_usdt"]["default"], "10000")

            worker = self.app.state.dashboard.research
            with patch.object(worker, "start_batch", return_value={}) as start:
                response = await client.post("/api/backtest/all")
                self.assertEqual(response.status_code, 202, response.text)
                _, plans = start.call_args.args
                self.assertEqual(
                    [spec.options["capital_usdt"] for spec, _ in plans],
                    ["10000", "10000"],
                )

            for variant, query, amount in (
                ("demo", "", "10000"),
                ("demo_two", "&option.capital_usdt=1250.75", "1250.75"),
            ):
                params = f"?strategy={variant}{query}"
                replay = await client.post("/api/backtest" + params)
                self.assertEqual(replay.status_code, 200, replay.text)
                self.assertEqual(replay.json()["performance"]["starting_usdt"], amount)
                shadow = await client.post("/api/shadow/control/start" + params)
                self.assertEqual(shadow.status_code, 200, shadow.text)
                self.assertEqual(shadow.json()["equity"], amount)
                self.assertEqual(shadow.json()["options"]["capital_usdt"], amount)
                await self.app.state.dashboard.shadow_tasks[variant]
                await client.post(f"/api/shadow/control/stop?strategy={variant}")

    async def test_starting_equity_respects_the_strategy_limit(self) -> None:
        script = CAPITAL_SCRIPT.replace('maximum="100000"', 'maximum="5000"')
        async with self.dashboard() as client:
            response = await client.post(UPLOAD, content=script)
            self.assertEqual(response.status_code, 201, response.text)
            (entry,) = response.json()
            self.assertEqual(entry["parameters"]["capital_usdt"]["default"], "1000")
            for path in ("/api/backtest", "/api/shadow/control/start"):
                response = await client.post(
                    f"{path}?strategy=demo&option.capital_usdt=10000"
                )
                self.assertEqual(response.status_code, 400, response.text)

    async def test_batch_keeps_valid_scripts_on_both_sides_of_a_conflict(self) -> None:
        second = SCRIPT.replace(
            "example(),", 'example(), variants={"second": "Second"},'
        )
        async with self.dashboard() as client:
            page = (await client.get("/")).text
            self.assertRegex(page, r'<input\s+id="strategy-file"[^>]*\bmultiple\b')
            first = await client.post(UPLOAD, content=SCRIPT)
            self.assertEqual(first.status_code, 201)
            with self.assertLogs("gate_dashboard.service", level="ERROR"):
                conflict = await client.post(
                    "/api/strategies/upload?filename=Conflict.py", content=SCRIPT
                )
            self.assertEqual(conflict.status_code, 422)
            last = await client.post(
                "/api/strategies/upload?filename=Second.py", content=second
            )
            self.assertEqual(last.status_code, 201, last.text)
            self.assertEqual(last.json()[0], first.json()[0])

        async with self.dashboard() as client:
            entries = (await client.get("/api/strategies")).json()
            self.assertEqual([entry["id"] for entry in entries], ["my_book", "second"])
            self.assertTrue(all(entry["loaded"] for entry in entries))
            page = (await client.get("/")).text
            for variant in ("demo", "second"):
                self.assertEqual(page.count(f'value="{variant}"'), 2)

    async def test_replacement_is_explicit_and_only_persists_after_validation(
        self,
    ) -> None:
        replace = UPLOAD + "&replace=true"
        async with self.dashboard() as client:
            self.assertEqual(
                (await client.post(UPLOAD, content=SCRIPT)).status_code, 201
            )
            self.assertEqual(
                (await client.post(replace, content=SCRIPT)).status_code, 409
            )
            with self.assertLogs("gate_dashboard.service", level="ERROR"):
                duplicate = await client.post(
                    "/api/strategies/upload?filename=another.py", content=SCRIPT
                )
            self.assertEqual(duplicate.status_code, 422)
            await client.post(PACKAGE + "unload")
            self.assertEqual(
                (await client.post(UPLOAD, content=SCRIPT)).status_code, 409
            )
            for bad in (
                "def syntax(",
                "x = 1",
                "raise SystemExit()",
                "def build_strategy(): return None",
            ):
                with (
                    self.subTest(source=bad),
                    self.assertLogs("gate_dashboard.service", level="ERROR"),
                ):
                    result = await client.post(replace, content=bad)
                    self.assertEqual(result.status_code, 422)

        async with self.dashboard() as client:
            old = await client.post(PACKAGE + "import")
            self.assertEqual(old.json()[0]["name"], "Uploaded example")
            await client.post(PACKAGE + "unload")
            saved = await client.post(
                replace, content=SCRIPT.replace("Uploaded example", "Revised")
            )
            self.assertEqual(saved.status_code, 201)
        async with self.dashboard() as client:
            (item,) = (await client.get("/api/strategies")).json()
            self.assertEqual(item["name"], "Revised")

    async def test_failed_startup_validation_allows_a_corrected_upload(self) -> None:
        async with self.dashboard() as client:
            self.assertEqual(
                (await client.post(UPLOAD, content=SCRIPT)).status_code, 201
            )
        with (
            patch(
                "gate_dashboard.strategy_imports._uploaded_plugin",
                side_effect=ValueError("Missing model"),
            ),
            self.assertLogs("gate_dashboard.service", level="ERROR"),
        ):
            async with self.dashboard() as client:
                (entry,) = (await client.get("/api/strategies")).json()
                self.assertFalse(entry["loaded"])
                self.assertEqual(entry["error"], "Missing model")
        async with self.dashboard() as client:
            (entry,) = (await client.get("/api/strategies")).json()
            self.assertFalse(entry["loaded"])
            result = await client.post(UPLOAD + "&replace=true", content=SCRIPT)
            self.assertEqual(result.status_code, 201)

    async def test_replace_idle_upload_atomically_and_reject_stale_dialogs(
        self,
    ) -> None:
        async with self.dashboard() as client:
            (old,) = (await client.post(UPLOAD, content=SCRIPT)).json()
            headers = revision(old)
            with self.assertLogs("gate_dashboard.service", level="ERROR"):
                invalid = await client.post(
                    REPLACE, headers=headers, content="invalid ="
                )
            self.assertEqual(invalid.status_code, 422)
            self.assertEqual((await client.get("/api/strategies")).json(), [old])
            registry = self.app.state.strategies
            self.assertEqual(registry.uploads.source("my_book"), SCRIPT)
            self.assertEqual(registry.for_run("demo")[1].name, old["name"])
            updated = SCRIPT.replace("Uploaded example", "Revised").replace(
                'default="0.25"', 'default="0.75"'
            )
            response = await client.post(REPLACE, headers=headers, content=updated)
            self.assertEqual(response.status_code, 200, response.text)
            (current,) = response.json()
            self.assertNotEqual(current["revision"], old["revision"])
            self.assertEqual(current["source"], old["source"])
            self.assertEqual(current["name"], "Revised")
            self.assertTrue(current["loaded"])
            for url in (REPLACE, DELETE):
                stale = await client.post(url, headers=headers, content=SCRIPT)
                self.assertEqual(stale.status_code, 412)
                missing = await client.post(url, content=SCRIPT)
                self.assertEqual(missing.status_code, 412)
            self.assertEqual(registry.uploads.source("my_book"), updated)

        async with self.dashboard() as client:
            (current,) = (await client.get("/api/strategies")).json()
            self.assertEqual(current["name"], "Revised")
            replay = await client.post("/api/backtest?strategy=demo")
            self.assertEqual(replay.json()["received"], "0.75")

    async def test_delete_idle_upload_preserves_history_and_removes_saved_code(
        self,
    ) -> None:
        async with self.dashboard() as client:
            (old,) = (await client.post(UPLOAD, content=SCRIPT)).json()
            headers = revision(old)
            replay = (await client.post("/api/backtest?strategy=demo")).json()
            start = "/api/shadow/control/start?strategy=demo"
            session = (await client.post(start)).json()
            dashboard = self.app.state.dashboard
            await dashboard.shadow_tasks["demo"]
            for url in (REPLACE, DELETE):
                busy = await client.post(url, headers=headers, content=SCRIPT)
                self.assertEqual(busy.status_code, 409)
            await client.post("/api/shadow/control/stop?strategy=demo")
            result = await client.post(DELETE, headers=headers)
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.json(), [])
            self.assertNotIn("demo", dashboard.shadows)
            self.assertNotIn("demo", dashboard.shadow_tasks)
            self.assertEqual((await client.post(start)).status_code, 400)
            self.assertEqual((await client.post(PACKAGE + "import")).status_code, 404)
            self.assertEqual(
                (await client.post(DELETE, headers=headers)).status_code, 404
            )
            self.assertEqual(self.app.state.strategies.uploads.catalog(), [])

        async with self.dashboard() as client:
            self.assertEqual((await client.get("/api/strategies")).json(), [])
            store = self.app.state.dashboard.shadow_store
            self.assertEqual(store.backtest(replay["id"]), replay)
            self.assertEqual(store.events(session["id"])[-1]["kind"], "stop")
            (new,) = (await client.post(UPLOAD, content=SCRIPT)).json()
            await client.post(PACKAGE + "unload")
            self.assertEqual(
                (await client.post(DELETE, headers=revision(new))).json(), []
            )

    async def test_modify_requires_operator_and_rejects_backtests_in_any_variant(
        self,
    ) -> None:
        async with self.dashboard() as client:
            (old,) = (await client.post(UPLOAD, content=SCRIPT)).json()
            registry = self.app.state.strategies
            worker = self.app.state.dashboard.research
            with patch.object(registry, "validate_upload") as validate:
                for url in (REPLACE, DELETE):
                    for bad in (
                        {"origin": "https://other.test"},
                        {"origin": ""},
                        {CODE_HEADER: "invalid"},
                    ):
                        denied = await client.post(
                            url, headers=revision(old) | bad, content=SCRIPT
                        )
                        self.assertEqual(denied.status_code, 403)
                    with patch.object(
                        worker, "status", return_value={"strategy": "demo_two"}
                    ):
                        busy = await client.post(
                            url, headers=revision(old), content=SCRIPT
                        )
                        self.assertEqual(busy.status_code, 409)
                validate.assert_not_called()
            self.assertEqual((await client.get("/api/strategies")).json(), [old])
            self.assertEqual(registry.uploads.source("my_book"), SCRIPT)

    async def test_run_started_during_validation_prevents_replacement(self) -> None:
        async with self.dashboard() as client:
            (old,) = (await client.post(UPLOAD, content=SCRIPT)).json()
            registry = self.app.state.strategies
            validate = registry.validate_upload
            started = asyncio.Event()
            release = threading.Event()
            loop = asyncio.get_running_loop()

            def validate_after_start(name, source):
                loop.call_soon_threadsafe(started.set)
                if not release.wait(timeout=5):
                    raise AssertionError("Test did not release validation")
                return validate(name, source)

            with patch.object(registry, "validate_upload", validate_after_start):
                change = asyncio.create_task(
                    client.post(
                        REPLACE,
                        headers=revision(old),
                        content=SCRIPT.replace("Uploaded example", "New"),
                    )
                )
                try:
                    await asyncio.wait_for(started.wait(), timeout=5)
                    session = await client.post(
                        "/api/shadow/control/start?strategy=demo"
                    )
                    self.assertEqual(session.status_code, 200)
                finally:
                    release.set()
                self.assertEqual((await change).status_code, 409)
            self.assertEqual((await client.get("/api/strategies")).json(), [old])
            self.assertEqual(registry.uploads.source("my_book"), SCRIPT)

    async def test_storage_failure_preserves_loaded_strategy(self) -> None:
        async with self.dashboard() as client:
            (old,) = (await client.post(UPLOAD, content=SCRIPT)).json()
            registry = self.app.state.strategies
            for url, method in ((REPLACE, "save"), (DELETE, "delete")):
                with (
                    patch.object(
                        registry.uploads, method, side_effect=sqlite3.OperationalError
                    ),
                    self.assertLogs("gate_dashboard.service", level="ERROR"),
                ):
                    result = await client.post(
                        url, headers=revision(old), content=SCRIPT
                    )
                self.assertEqual(result.status_code, 503)
                self.assertEqual((await client.get("/api/strategies")).json(), [old])
                self.assertEqual(registry.uploads.source("my_book"), SCRIPT)

    async def test_upload_cannot_replace_repository_package_or_edit_manifest(
        self,
    ) -> None:
        root = self.state / "trusted"
        folder = root / "strategies"
        folder.mkdir(parents=True)
        manifest = folder / "dashboard.toml"
        config = "[plugins.my_book]\nenabled = false\n"
        manifest.write_text(config, encoding="utf-8")
        async with self.dashboard(root) as client:
            for url in (REPLACE, DELETE):
                response = await client.post(url, content=SCRIPT)
                self.assertEqual(response.status_code, 404)
            for url in (UPLOAD, UPLOAD + "&replace=true"):
                self.assertEqual(
                    (await client.post(url, content=SCRIPT)).status_code, 409
                )
            response = await client.post(
                "/api/strategies/upload?filename=second.py", content=SCRIPT
            )
            self.assertEqual(response.status_code, 201, response.text)
            self.assertEqual(len(response.json()), 2)
            result = await client.post("/api/backtest?strategy=demo")
            self.assertEqual(result.json()["received"], "0.25")
        self.assertEqual(manifest.read_text(encoding="utf-8"), config)
        self.assertEqual(list(folder.iterdir()), [manifest])
