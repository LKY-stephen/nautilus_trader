"""Test trusted package registration and paper sessions with isolated SQLite journals."""

import importlib
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from gate_dashboard.research_worker import ResearchWorker
from gate_dashboard.service import create_app
from gate_dashboard.shadow import ShadowStore
from gate_dashboard.strategy_imports import (
    StrategyParameter,
    StrategyPlugin,
    StrategyRegistry,
    check_plugin,
)


class ExampleSession:
    """A paper session whose only side effects go to the supplied journal."""

    def __init__(self, key, store):
        self.id = "session_" + key
        self.started = 1700000000000
        self.state = "starting"
        self.closed = False
        self.strategy = key
        self.store = store
        self.store.append(self.snapshot(), "start", {})

    def snapshot(self):
        return {
            "id": self.id,
            "state": self.state,
            "started": self.started,
            "strategy": self.strategy,
            "reason": "Paper test",
            "symbols": [],
            "positions": [],
            "fees": {},
            "net": 0,
            "commission": 0,
            "funding": 0,
            "equity": 100,
            "fills": 0,
            "funding_postings": 0,
        }

    async def run(self):
        if not self.closed:
            self.state = "running"
            self.store.append(self.snapshot(), "running", {})

    def stop(self):
        self.state = "stopped"
        self.closed = True
        self.store.append(self.snapshot(), "stop", {})


def example():
    return StrategyPlugin(
        api_version=1,
        name="Example",
        variants={"demo": "Buy <A> & sell B", "demo_two": "Second book"},
        create=ExampleSession,
        validate=lambda: None,
    )


class TestContract(unittest.TestCase):
    def test_existing_journal_preserves_samples_and_records_configured_equity(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "runs.sqlite3"
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.execute("""
                    CREATE TABLE shadow_events (
                        seq INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL,
                        at INTEGER NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL
                    )
                """)
                conn.execute(
                    "INSERT INTO shadow_events(run_id,at,kind,payload) VALUES (?,?,?,?)",
                    ("previous", 1700000000000, "equity", '{"equity":"99.125"}'),
                )

            store = ShadowStore(path)
            session = ExampleSession("demo", store)
            store.record_settings(session.snapshot(), {"size": "0.20"})
            session.stop()

            reopened = ShadowStore(path)
            (previous,) = reopened.events("previous")
            self.assertEqual(previous["payload"], {"equity": "99.125"})
            self.assertIsNone(previous["equity"])
            self.assertEqual(reopened.events(session.id)[-1]["equity"], "100")
            self.assertEqual(reopened.runs("demo")[0]["options"], {"size": "0.20"})

    def test_validates_parameter_domains_and_exact_values(self) -> None:
        size = StrategyParameter(
            label="Size",
            kind="decimal",
            default="0.15",
            minimum="0.05",
            maximum="2",
            step="0.1",
        )
        plugin = replace(
            example(),
            parameters={
                "size": size,
                "limit": StrategyParameter(label="Limit", kind="integer", default="1"),
                "hedge": StrategyParameter(
                    label="Hedge", kind="boolean", default="false"
                ),
                "side": StrategyParameter(
                    label="Side",
                    kind="choice",
                    default="long",
                    choices=("long", "short"),
                ),
            },
            create_configured=lambda key, store, options: ExampleSession(key, store),
        )
        check_plugin(plugin, set())
        self.assertEqual(
            plugin.resolve_options({"side": "short", "size": "1.95"}),
            {"size": "1.95", "limit": "1", "hedge": "false", "side": "short"},
        )
        for settings in (
            {"side": "other"},
            {"size": "NaN"},
            {"size": "0.16"},
            {"size": "-0.05"},
            {"size": "2.05"},
            {"size": "1.95000000000000000000000000000001"},
            {"hedge": "0"},
            {"limit": "1.1"},
            {"extra": "1"},
        ):
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                plugin.resolve_options(settings)
        for invalid in (
            replace(plugin, create_configured=None),
            replace(plugin, parameters={"bad.key": size}),
            replace(plugin, parameters={"size": replace(size, step="0")}),
            replace(plugin, parameters={"size": replace(size, minimum="1")}),
            replace(plugin, parameters={"size": replace(size, default="0.2")}),
            replace(plugin, parameters={"size": replace(size, kind="unknown")}),
            replace(plugin, backtest=lambda first, second: {}),
        ):
            with (
                self.subTest(plugin=invalid),
                self.assertRaises((ValueError, TypeError)),
            ):
                check_plugin(invalid, set())

    def test_variant_defaults_are_validated_individually(self):
        interval = StrategyParameter(
            label="Decision interval", kind="choice", choices=("1d", "7d"), default="7d"
        )
        plugin = replace(
            example(),
            parameters={"decision_interval": interval},
            variant_defaults={"demo_two": {"decision_interval": "1d"}},
            create_configured=lambda key, store, options: ExampleSession(key, store),
        )
        check_plugin(plugin, set())
        self.assertEqual(
            plugin.resolve_options({}, variant="demo"), {"decision_interval": "7d"}
        )
        self.assertEqual(
            plugin.resolve_options({}, variant="demo_two"), {"decision_interval": "1d"}
        )
        override = {"decision_interval": "7d"}
        self.assertEqual(plugin.resolve_options(override, variant="demo_two"), override)
        for invalid in (
            {"missing": {}},
            {"demo": {"unknown": "1d"}},
            {"demo": {"decision_interval": "8h"}},
            {"demo": {"decision_interval": None}},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                check_plugin(replace(plugin, variant_defaults=invalid), set())

    def test_rejects_invalid_plugins_before_activation(self):
        for overrides in (
            {"api_version": True},
            {"api_version": 2},
            {"name": ""},
            {"variants": {}},
            {"variants": {"pairs": "Duplicate"}},
            {"variants": {"../local": "Bad path"}},
            {"variants": {"demo": ""}},
            {"validate": lambda: False},
            {"metrics": lambda: {}},
            {"create_configured": lambda: None},
            {"reports": {"../outside.json": Path(__file__)}},
            {"view": Path(__file__)},
        ):
            with (
                self.subTest(overrides=overrides),
                self.assertRaises((TypeError, ValueError)),
            ):
                check_plugin(replace(example(), **overrides), {"pairs"})

    def test_checks_every_variant_and_the_final_journal(self):
        class InvalidSnapshot(ExampleSession):
            def snapshot(self):
                snapshot = super().snapshot()
                if self.strategy == "demo_two":
                    snapshot["equity"] = float("nan")
                return snapshot

        class IncompleteStop(ExampleSession):
            def stop(self):
                self.state = "stopped"
                self.closed = True

        class InvalidRun(ExampleSession):
            def run(self):
                raise AssertionError("Validation started the strategy")

        for session in (InvalidSnapshot, IncompleteStop, InvalidRun):
            with self.subTest(session=session), self.assertRaises(ValueError):
                check_plugin(replace(example(), create=session), set())

        with self.assertRaisesRegex(ValueError, "did not stop"):
            check_plugin(
                replace(
                    example(),
                    create_configured=lambda key, store, options: IncompleteStop(
                        key, store
                    ),
                ),
                set(),
            )

    def test_no_external_imports_by_default(self):
        registry = create_app().state.strategies
        self.assertEqual(registry.catalog(), [])
        with self.assertRaises(ValueError):
            registry.validate("example")


class TestLocalImport(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(sys, "path", sys.path.copy()))
        self.enterContext(patch.dict(sys.modules))
        for name in list(sys.modules):
            if name == "strategies" or name.startswith("strategies."):
                del sys.modules[name]
        self.folder = self.root / "strategies" / "example"
        self.folder.mkdir(parents=True)
        (self.folder.parent / "__init__.py").touch()
        (self.folder / "__init__.py").touch()
        self.manifest = self.folder.parent / "dashboard.toml"
        self.manifest.write_text(
            "[plugins.example]\nenabled = false\n", encoding="utf-8"
        )
        (self.folder / "plugin.py").write_text(
            f"from {__name__} import example as build_strategy\n", encoding="utf-8"
        )

    def test_rejects_invalid_configuration(self):
        for text in (
            '[plugins."../name"]\nenabled = true',
            '[plugins.a]\nenabled = "true"',
        ):
            self.manifest.write_text(text, encoding="utf-8")
            with self.assertRaises(ValueError):
                StrategyRegistry(self.root)

    async def test_dashboard_requires_imported_variants_and_has_no_market_panel(
        self,
    ) -> None:
        app = create_app()
        store = ShadowStore(self.root / "empty.sqlite3")
        app.state.dashboard = SimpleNamespace(
            shadow_store=store,
            shadows={},
            shadow_tasks={},
            research=ResearchWorker(store),
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as client:
            html = (await client.get("/")).text
            self.assertIn('data-view="strategies"', html)
            self.assertNotIn('data-view="markets"', html)
            self.assertEqual((await client.get("/api/history")).status_code, 404)
            for key in ("", "scalp", "pairs", "momentum"):
                if key:
                    self.assertNotIn(f'<option value="{key}"', html)
                for endpoint in ("/api/backtest", "/api/shadow/control/start"):
                    path = f"{endpoint}?strategy={key}" if key else endpoint
                    self.assertEqual((await client.post(path)).status_code, 400)
        self.assertEqual(store.runs(), [])
        self.assertEqual(store.backtests(), [])

    async def test_failed_shadow_session_is_closed_and_recorded(self) -> None:
        class BrokenSession(ExampleSession):
            async def run(self) -> None:
                raise RuntimeError("Feed failed")

        app = create_app(self.root)
        store = ShadowStore(self.root / "failed.sqlite3")
        dashboard = app.state.dashboard = SimpleNamespace(
            shadow_store=store, shadows={}, shadow_tasks={}
        )
        sys.path.insert(0, str(self.root))
        with patch(
            "strategies.example.plugin.build_strategy",
            return_value=replace(example(), create=BrokenSession),
        ):
            app.state.strategies.activate("example")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as client:
            with self.assertLogs("gate_dashboard.service", "ERROR"):
                response = await client.post("/api/shadow/control/start?strategy=demo")
                await dashboard.shadow_tasks["demo"]
        self.assertTrue(dashboard.shadows["demo"].closed)
        self.assertEqual(store.runs()[0]["state"], "failed")
        self.assertEqual(store.events(response.json()["id"])[-1]["kind"], "failed")

    async def test_validate_import_configure_run_and_unload(self) -> None:
        (self.folder / "plugin.py").write_text(
            """from dataclasses import replace
from gate_dashboard.tests.test_strategy_imports import ExampleSession, example
from gate_dashboard.strategy_imports import StrategyParameter


def replay(request):
    return {
        "curve": [{"t": request.start, "c": 100}, {"t": request.end, "c": 100}],
        "trades": [], "received": request.options,
    }


def configured(key, store, options):
    if options["limit"] not in ("1", "2"):
        raise ValueError("Invalid limit")
    return ExampleSession(key, store)


def build_strategy():
    return replace(
        example(), backtest=replay, create_configured=configured,
        parameters={"limit": StrategyParameter(
            label="Position limit", kind="integer", minimum="1", maximum="2", default="1"
        )},
    )
""",
            encoding="utf-8",
        )
        app = create_app(self.root)
        store = ShadowStore(self.root / "runs.sqlite3")
        dashboard = app.state.dashboard = SimpleNamespace(
            shadow_store=store,
            shadows={},
            shadow_tasks={},
            research=ResearchWorker(store),
        )
        api = "/api/strategies/example/"
        start = "/api/shadow/control/start?strategy=demo"
        backtest = "/api/backtest?strategy=demo&scenario=1y"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as client:
            for action in ("validate", "import", "unload"):
                response = await client.post(
                    api + action, headers={"origin": "http://other.test"}
                )
                self.assertEqual(response.status_code, 403)
            checked = (await client.post(api + "validate")).json()[0]
            self.assertTrue(checked["validated"])
            self.assertFalse(checked["loaded"])
            self.assertTrue(checked["backtest"])
            self.assertEqual(checked["parameters"]["limit"]["maximum"], "2")
            self.assertEqual((await client.post(start)).status_code, 400)
            self.assertTrue((await client.post(api + "import")).json()[0]["loaded"])
            for endpoint in (start, backtest):
                for query in (
                    "&option.limit=3",
                    "&option.unknown=x",
                    "&strategy=demo_two",
                ):
                    self.assertEqual(
                        (await client.post(endpoint + query)).status_code, 400
                    )
            self.assertEqual(store.runs(), [])
            self.assertIsNone(dashboard.research.job)

            report = (await client.post(backtest)).json()
            self.assertEqual(report["received"], {"limit": "1"})
            self.assertEqual(report["options"], report["received"])
            self.assertFalse((self.root / "history.sqlite3").exists())
            response = await client.post(start + "&option.limit=2")
            await dashboard.shadow_tasks["demo"]
            self.assertEqual(response.json()["options"], {"limit": "2"})
            self.assertEqual((await client.post(api + "unload")).status_code, 409)
            self.assertEqual(
                (await client.get("/api/shadow?strategy=demo_two")).json(), []
            )
            self.assertEqual(
                (await client.get("/api/backtest?strategy=demo_two")).json(), []
            )
            await client.post("/api/shadow/control/stop?strategy=demo")
            self.assertFalse((await client.post(api + "unload")).json()[0]["loaded"])
            self.assertEqual((await client.post(start)).status_code, 400)
            saved = ShadowStore(store.path)
            self.assertEqual(saved.runs()[0]["options"], {"limit": "2"})
            self.assertEqual(saved.events(response.json()["id"])[0]["equity"], "100")
            self.assertEqual(saved.backtest(report["id"]), report)

    async def test_import_single_file_without_package_initializers(self):
        (self.folder.parent / "__init__.py").unlink()
        path = self.folder.parent / "simple.py"
        path.write_bytes((self.folder / "plugin.py").read_bytes())
        sys.path[:0] = [str(self.root), str(self.root)]
        self.manifest.write_text(
            "[plugins.simple]\nenabled = false\n", encoding="utf-8"
        )
        app = create_app(self.root)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as client:
            catalog = (await client.get("/api/strategies")).json()
            self.assertEqual(catalog[0]["source"], "simple.py")
            self.assertNotIn("strategies.simple", sys.modules)
            self.assertEqual(
                (await client.post("/api/strategies/example/import")).status_code, 404
            )
            result = await client.post("/api/strategies/simple/import")
            self.assertTrue(result.json()[0]["loaded"])
            self.assertIn("demo_two", (await client.get("/")).text)
            self.assertEqual(Path(sys.modules["strategies.simple"].__file__), path)
            self.assertEqual(
                (await client.get("/api/strategies/simple/simple.py")).status_code, 404
            )

    def test_ambiguous_file_and_package_are_rejected(self):
        (self.folder.parent / "example.py").touch()
        with self.assertRaisesRegex(ValueError, "exactly one"):
            create_app(self.root, validate_all=True)
        self.assertNotIn("strategies.example", sys.modules)

    def test_namespace_does_not_execute_a_shadowing_file(self):
        (self.folder.parent / "__init__.py").unlink()
        other = self.root / "other"
        (other / "strategies").mkdir(parents=True)
        (other / "strategies" / "simple.py").write_text(
            'raise AssertionError("Unexpected import")', encoding="utf-8"
        )
        (self.folder.parent / "simple.py").touch()
        self.manifest.write_text("[plugins.simple]\nenabled = true\n", encoding="utf-8")
        sys.path[:0] = [str(other), str(self.root)]
        with self.assertRaisesRegex(ValueError, "outside"):
            create_app(self.root, validate_all=True)
        self.assertNotIn("strategies.simple", sys.modules)

    def test_cached_parent_package_from_a_different_root_is_rejected(self):
        other = self.root / "other"
        folder = other / "strategies"
        folder.mkdir(parents=True)
        (folder / "__init__.py").touch()
        sys.path.insert(0, str(other))
        importlib.import_module("strategies")
        registry = StrategyRegistry(self.root)
        with self.assertRaisesRegex(ValueError, "outside"):
            registry.activate("example")
        self.assertNotIn("strategies.example.plugin", sys.modules)
        self.assertIsNone(registry.owner("demo"))

    def test_duplicate_variant_keeps_first_package(self):
        self.manifest.write_text(
            "[plugins.example]\nenabled = true\n[plugins.another]\nenabled = false\n",
            encoding="utf-8",
        )
        second = self.folder.parent / "another"
        second.mkdir()
        (second / "__init__.py").touch()
        (second / "plugin.py").write_bytes((self.folder / "plugin.py").read_bytes())
        registry = create_app(self.root).state.strategies
        first = registry.owner("demo")
        with self.assertRaisesRegex(ValueError, "duplicate"):
            registry.activate("another")
        self.assertIs(registry.owner("demo"), first)
        self.assertNotIn("another", registry.loaded)

    def test_startup_and_offline_validation(self):
        self.assertIsNotNone(
            create_app(self.root, validate_all=True).state.strategies.owner("demo")
        )
        self.manifest.write_text(
            "[plugins.example]\nenabled = true\n", encoding="utf-8"
        )
        self.assertIsNotNone(create_app(self.root).state.strategies.owner("demo"))
        with patch(
            "strategies.example.plugin.build_strategy",
            side_effect=ValueError("Bad model"),
        ):
            with self.assertLogs("gate_dashboard.service", "ERROR"):
                registry = create_app(self.root).state.strategies
            self.assertIsNone(registry.owner("demo"))
            self.assertEqual(registry.catalog()[0]["error"], "Bad model")
            with self.assertRaisesRegex(ValueError, "Bad model"):
                create_app(self.root, validate_all=True)

    async def test_on_demand_lifecycle_and_revalidation(self):
        app = create_app(self.root)
        store = ShadowStore(self.root / "paper.sqlite3")
        dashboard = app.state.dashboard = SimpleNamespace(
            shadow_store=store, shadows={}, shadow_tasks={}
        )
        endpoint = "/api/strategies/example/import"
        start = "/api/shadow/control/start?strategy=demo"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as client:
            self.assertFalse((await client.get("/api/strategies")).json()[0]["loaded"])
            self.assertEqual((await client.post(start)).status_code, 400)
            self.assertEqual(
                (await client.post("/api/strategies/unknown/import")).status_code, 404
            )
            response = await client.post(
                endpoint, headers={"origin": "http://outside.test"}
            )
            self.assertEqual(response.status_code, 403)
            self.assertNotIn("strategies.example.plugin", sys.modules)
            self.assertTrue((await client.post(endpoint)).json()[0]["loaded"])
            self.assertIn("Buy &lt;A&gt; &amp; sell B", (await client.get("/")).text)
            self.assertEqual(store.runs(), [])
            self.assertEqual(
                (await client.get("/api/strategies/example/plugin.py")).status_code, 404
            )
            session = (await client.post(start)).json()
            await dashboard.shadow_tasks["demo"]
            self.assertEqual((await client.post(start)).json()["id"], session["id"])
            owner = app.state.strategies.owner("demo")
            with (
                patch(
                    "strategies.example.plugin.build_strategy",
                    return_value=replace(example(), api_version=2),
                ),
                self.assertLogs("gate_dashboard.service", "ERROR"),
            ):
                self.assertEqual((await client.post(endpoint)).status_code, 422)
            other = await client.post("/api/shadow/control/start?strategy=demo_two")
            self.assertEqual(other.status_code, 400)
            self.assertFalse(dashboard.shadows["demo"].closed)
            self.assertIs(app.state.strategies.owner("demo"), owner)
            self.assertIsNone((await client.post(endpoint)).json()[0]["error"])
            self.assertIs(app.state.strategies.owner("demo"), owner)
            self.assertEqual(len(store.runs()), 1)
            ended = await client.post(start.replace("/start", "/stop"))
            self.assertEqual(ended.json()["state"], "stopped")
            self.assertEqual(store.runs()[0]["state"], "stopped")

    async def test_configured_shadow_validates_options_before_start(self):
        app = create_app(self.root)
        store = ShadowStore(self.root / "configured.sqlite3")
        dashboard = app.state.dashboard = SimpleNamespace(
            shadow_store=store, shadows={}, shadow_tasks={}
        )
        received = []

        def configured(key, journal, options):
            if options and options != {"limit": "2"}:
                raise ValueError("Invalid limit")
            received.append((key, options))
            return ExampleSession(key, journal)

        registry = app.state.strategies
        sys.path.insert(0, str(self.root))
        with patch(
            "strategies.example.plugin.build_strategy",
            return_value=replace(example(), create_configured=configured),
        ):
            registry.activate("example")
        self.assertEqual(received, [("demo", {}), ("demo_two", {})])
        start = "/api/shadow/control/start?strategy="
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as client:
            for query in (
                "pairs&option.limit=2",
                "demo&option.limit=3",
                "demo&option.limit=2&option.limit=2",
                "demo&option.=2",
            ):
                self.assertEqual((await client.post(start + query)).status_code, 400)
            self.assertEqual(store.runs(), [])
            request = start + "demo&option.limit=2"
            self.assertEqual((await client.post(request)).status_code, 200)
            await dashboard.shadow_tasks["demo"]
            self.assertEqual(received[-1], ("demo", {"limit": "2"}))
            self.assertEqual((await client.post(request)).status_code, 409)
            self.assertEqual(len(store.runs()), 1)
            dashboard.shadows["demo"].stop()
