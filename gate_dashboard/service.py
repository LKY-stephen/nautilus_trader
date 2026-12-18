"""Loopback control service for the Gate dashboard."""

import asyncio
import json
import logging
import os
import secrets
import signal
import sqlite3
import sys
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext
from dataclasses import asdict
from decimal import Decimal
from html import escape
from pathlib import Path

import httpx
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    StreamingResponse,
)
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from .allocation_replay import backtest_plugin
from .gate import (
    SYMBOLS,
    Credentials,
    GateError,
    GateRest,
    GateTestnet,
    current_ms,
    number,
    settle_for,
)
from .native import worker_environment
from .pair_feed import FEED, read_status
from .products import GateProduct
from .research_worker import MAX_WORKERS, BacktestBusy, BacktestSpec, ResearchWorker
from .scenarios import END, NATIVE_SCENARIOS, SCENARIOS
from .settings import GATE_SETTINGS, LOCAL_SETTINGS, credentials_for, read_settings
from .shadow import STOPPING, ShadowStore, dumps
from .shadow_recovery import checkpoint_for, restore_account
from .strategy_imports import (
    PaperSession,
    StrategyPlugin,
    StrategyRegistry,
    upload_name,
)
from .strategy_uploads import MAX_SCRIPT_BYTES, UploadStore, issue_upload_code
from .testnet_journal import OrderJournal, exclusive_lease

STATIC = Path(__file__).with_name("static")
LOG = logging.getLogger(__name__)


class TestNodeBusy(Exception):
    """An existing testnet worker owns the local account session."""


class NodeProcess:
    def __init__(
        self,
        *,
        testnet_journal: Path | None = None,
        credentials: Credentials | None = None,
        testnet_user_id: str | None = None,
    ) -> None:
        self.process = None
        self.reader = None
        self.lock = asyncio.Lock()
        self.info = {"state": "stopped", "quotes": 0}
        self.testnet_journal = testnet_journal
        self.credentials = credentials
        self.testnet_user_id = testnet_user_id
        self.expected_termination = False

    async def start(
        self,
        *,
        smoke_cap: Decimal | None = None,
        product: GateProduct = GateProduct.FUTURES,
        symbol: str | None = None,
    ) -> None:
        if self.testnet_journal is not None and (
            product != GateProduct.FUTURES or symbol
        ):
            raise ValueError("The testnet worker has a fixed instrument selection")
        if symbol:
            product.validate(symbol)
            if product == GateProduct.FUTURES:
                settle_for(symbol, public_history=True)
        elif product != GateProduct.FUTURES:
            raise ValueError("Select a Gate instrument")
        async with self.lock:
            if self.process and self.process.returncode is None:
                if smoke_cap is not None:
                    raise TestNodeBusy("Stop the testnet worker before arming a test")
                return
            if self.reader:
                await self.reader
            self.expected_termination = False
            self.info = {
                "state": "starting",
                "quotes": 0,
                "armed": smoke_cap is not None,
                "product": product,
                "symbols": [symbol] if symbol else [],
            }
            # Credentials belong to the API process and are never inherited by the public data worker.
            env = worker_environment()
            command = ["-m", "gate_dashboard.nautilus_node", "--product", product.value]
            if symbol:
                command.extend(("--symbol", symbol))
            if self.testnet_journal is not None:
                if self.credentials is None:
                    self.info["state"] = "stopped"
                    raise GateError(
                        "Configure Gate testnet credentials before starting the test node"
                    )
                env.update(
                    GATE_TEST_KEY=self.credentials.key,
                    GATE_TEST_SECRET=self.credentials.secret,
                )
                if self.testnet_user_id:
                    env["GATE_TEST_USER_ID"] = self.testnet_user_id
                command = [
                    "-m",
                    "gate_dashboard.testnet_node",
                    "--journal",
                    str(self.testnet_journal),
                ]
                if smoke_cap is not None:
                    command.extend(("--arm-testnet", "--max-notional", str(smoke_cap)))
            try:
                self.process = await asyncio.create_subprocess_exec(
                    sys.executable,
                    *command,
                    env=env,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=None,
                )
            except OSError as exc:
                self.info = {"state": "failed", "quotes": 0}
                raise GateError("Could not launch the Nautilus node") from exc
            self.reader = asyncio.create_task(self._read(self.process))

    async def _read(self, process) -> None:
        try:
            async for line in process.stdout:
                if line.startswith(b"GATE_NODE "):
                    self.info.update(json.loads(line[len(b"GATE_NODE ") :]))
        finally:
            code = await process.wait()
            stopped = code == 0 or (
                self.expected_termination and code == -signal.SIGTERM
            )
            self.info.update(state="stopped" if stopped else "failed", exit_code=code)

    async def stop(self) -> None:
        async with self.lock:
            if not self.process or self.process.returncode is not None:
                return
            self.expected_termination = not self.info.get("armed")
            self.info["state"] = "stopping"
            try:
                self.process.terminate()
            except ProcessLookupError:
                await self.reader
                return
            try:
                await asyncio.wait_for(
                    asyncio.shield(self.reader), 35 if self.info.get("armed") else 15
                )
            except TimeoutError:
                self.process.kill()
                await self.reader

    def status(self) -> dict:
        info = self.info.copy()
        if info.get("state") == "running":
            last = info.get("last_quote_at")
            if not last or current_ms() - last > 12_000:
                info["state"] = "degraded" if last else "connecting"
        return info


class Dashboard:
    def __init__(
        self,
        http: httpx.AsyncClient,
        state_directory: Path,
        *,
        research_only: bool = False,
    ) -> None:
        self.gate = GateRest(http)
        self.http = http
        self.research_only = research_only
        self.fee_credentials = None
        self.testnet = None
        self.node = NodeProcess()
        self.test_node = NodeProcess(
            testnet_journal=state_directory / "testnet.sqlite3",
        )
        self.reload_credentials()
        self.shadow_store = ShadowStore(state_directory / "runs.sqlite3")
        self.research = ResearchWorker(self.shadow_store)
        self.shadows = {}
        self.shadow_tasks = {}
        self.pair_feed = None

    def reload_credentials(self) -> None:
        if self.research_only:
            return
        settings = read_settings()
        self.fee_credentials = credentials_for(settings, "GATE_FEE")
        credentials = credentials_for(settings, "GATE_TEST")
        if credentials != self.test_node.credentials:
            self.testnet = GateTestnet(self.http, credentials) if credentials else None
        self.test_node.credentials = credentials
        self.test_node.testnet_user_id = settings["GATE_TEST_USER_ID"]

    def snapshot(self) -> dict:
        shadows = {
            name: json.loads(
                dumps(self.shadow_store.configured_snapshot(run.snapshot()))
            )
            for name, run in self.shadows.items()
        }
        return {
            "node": self.node.status(),
            "pair_feed": self.pair_feed,
            "backtest_worker": self.research.status(),
            "test_node": self.test_node.status(),
            "as_of": current_ms(),
            "test_configured": self.testnet is not None,
            "testnet_arm_available": not self.research_only,
            "testnet_history_available": True,
            "fees_configured": self.fee_credentials is not None,
            "shadows": shadows,
        }


def basis_row(asset: str, rows: dict, fx: dict | None, now: int) -> dict:
    usdt, usd1 = (rows[f"{asset}_{suffix}"] for suffix in ("USDT", "USD1"))
    result = {"asset": asset, "last_gap": None, "sell_usd1": None, "buy_usd1": None}
    if not fx or now - fx["at"] > 15_000:
        return result
    if not (usdt["stale"] or usd1["stale"]) and all(
        (usdt.get("last"), usd1.get("last"), fx.get("last"))
    ):
        result["last_gap"] = str(
            (Decimal(usd1["last"]) * Decimal(fx["last"]) / Decimal(usdt["last"]) - 1)
            * 10000
        )
    if (
        usdt["quote_stale"]
        or usd1["quote_stale"]
        or not all(
            market.get(side) for market in (usdt, usd1, fx) for side in ("ask", "bid")
        )
        or max(usdt["quote_at"], usd1["quote_at"], fx["at"])
        - min(usdt["quote_at"], usd1["quote_at"], fx["at"])
        > 6000
    ):
        return result
    result["sell_usd1"] = str(
        (Decimal(usd1["bid"]) * Decimal(fx["bid"]) / Decimal(usdt["ask"]) - 1) * 10000
    )
    result["buy_usd1"] = str(
        (1 - Decimal(usd1["ask"]) * Decimal(fx["ask"]) / Decimal(usdt["bid"])) * 10000
    )
    return result


async def sample_equity(dashboard: Dashboard) -> None:
    """Record minute marks for dashboards which supply portfolio statistics."""
    while True:
        await asyncio.sleep(60)
        for run in dashboard.shadows.values():
            if not run.closed:
                try:
                    snapshot = run.snapshot()
                    dashboard.shadow_store.append(
                        snapshot, "equity", {"equity": snapshot["equity"]}
                    )
                except Exception:
                    LOG.exception("Could not journal Shadow equity for %s", run.id)


async def _watch_feed(dashboard: Dashboard, folder: Path) -> None:
    while True:
        dashboard.pair_feed = await asyncio.to_thread(read_status, folder)
        await asyncio.sleep(5)


async def _restore_strategies(app, dashboard: Dashboard) -> None:
    registry = app.state.strategies
    uploads = UploadStore(dashboard.shadow_store.path.parent)
    app.state.upload_code = issue_upload_code(uploads.path.parent)
    for name in registry.attach_uploads(uploads):
        try:
            await asyncio.to_thread(registry.activate, name)
        except Exception:
            LOG.exception("Uploaded strategy %s did not pass validation", name)
            # Keep the saved source available for a corrected upload.
            uploads.set_enabled(name, False)
    for saved in dashboard.shadow_store.pending():
        strategy = saved["strategy"]
        try:
            _resume_shadow(
                dashboard,
                registry.paper(strategy),
                strategy,
                saved["id"],
                automatic=True,
            )
        except Exception as exc:
            LOG.exception("Could not resume Shadow run %s", saved["id"])
            reason = (
                str(exc)
                if isinstance(exc, ValueError)
                else "Failed to restore Shadow account"
            )
            dashboard.shadow_store.interrupt(saved, reason)


@asynccontextmanager
async def lifespan(app):
    state = Path(
        os.environ.get("GATE_DASHBOARD_STATE", Path.home() / ".gate-dashboard")
    )
    state.mkdir(parents=True, exist_ok=True)
    async with AsyncExitStack() as stack:
        stack.enter_context(
            exclusive_lease(
                state / "shadow.lease.sqlite3",
                "Another dashboard owns this Shadow journal",
            )
        )
        http = await stack.enter_async_context(
            httpx.AsyncClient(timeout=12, follow_redirects=False)
        )
        dashboard = app.state.dashboard = Dashboard(
            http, state, research_only=app.state.research_only
        )
        monitors = []
        if not app.state.accounts_only:
            await _restore_strategies(app, dashboard)
            if folder := os.environ.get(FEED):
                monitors.append(
                    asyncio.create_task(_watch_feed(dashboard, Path(folder)))
                )
        monitors.append(asyncio.create_task(sample_equity(dashboard)))
        try:
            yield
        finally:
            for task in monitors:
                task.cancel()
            for run in dashboard.shadows.values():
                if not run.closed and run.state not in STOPPING:
                    try:
                        dashboard.shadow_store.suspend(run)
                    except Exception:
                        LOG.exception(
                            "Failed to save Shadow run %s at shutdown", run.id
                        )
            for task in dashboard.shadow_tasks.values():
                task.cancel()
            await dashboard.research.stop()
            await dashboard.node.stop()
            await dashboard.test_node.stop()
            _, unfinished = await asyncio.wait(
                [*monitors, *dashboard.shadow_tasks.values()], timeout=15
            )
            if unfinished:
                LOG.warning("%d Shadow tasks did not stop in time", len(unfinished))


async def index(request: Request):
    registry = request.app.state.strategies
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    options = "".join(
        f'<option value="{key}">{escape(label)}</option>'
        for plugin in registry.loaded.values()
        if plugin.create is not None
        for key, label in plugin.variants.items()
    )
    backtests = "".join(
        f'<option value="{key}" data-package="{name}" data-version="{plugin.api_version}">{escape(label)}</option>'
        for name, plugin in registry.loaded.items()
        if plugin.supports_backtest
        for key, label in plugin.variants.items()
    )
    count = sum(
        len(plugin.variants)
        for name, plugin in registry.loaded.items()
        if plugin.supports_backtest and name not in registry.errors
    )
    workers = "".join(
        f'<option value="{n}"{" selected" if n == 2 else ""}>'
        f"{'All ' if n == count else ''}{n}</option>"
        for n in range(2, min(count, MAX_WORKERS) + 1)
    )
    scripts = "".join(
        f'<script defer src="/api/strategies/{name}/view.js"></script>'
        for name, plugin in registry.loaded.items()
        if plugin.view
    )
    native = any(plugin.native_strategy for plugin in registry.loaded.values())
    scenarios = "".join(
        f'<option value="{key}" data-start="{start}" data-end="{END}"'
        f"{' data-native-only' if key not in SCENARIOS else ''}>{escape(label)}</option>"
        for key, (label, start) in NATIVE_SCENARIOS.items()
        if native or key in SCENARIOS
    )
    # Version 1 scripts can still attach details to the former model container
    if scripts:
        html = html.replace(
            "<!-- Plugin details -->", '<div id="scalp-model" hidden></div>'
        )
    html = html.replace("<!-- Scenarios -->", scenarios)
    html = html.replace("<!-- Backtest options -->", backtests)
    html = html.replace("<!-- Backtest workers -->", workers)
    html = html.replace("<!-- Strategy options -->", options).replace(
        "</head>", scripts + "</head>"
    )
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


async def strategy_catalog(request: Request):
    registry = request.app.state.strategies
    rows = registry.catalog()
    for row in rows:
        if row["loaded"] and row["backtest"]:
            plugin = registry.loaded[row["id"]]
            replay = backtest_plugin(plugin)
            if replay is not plugin:
                row["backtest_parameters"] = {
                    key: asdict(spec) for key, spec in replay.parameters.items()
                }
    return JSONResponse(rows, headers={"Cache-Control": "no-store"})


def _strategy_busy(request: Request, name: str) -> bool:
    plugin = request.app.state.strategies.loaded.get(name)
    dashboard = getattr(request.app.state, "dashboard", None)
    if not plugin or not dashboard:
        return False
    worker = dashboard.research.status()
    for key in plugin.variants:
        session = dashboard.shadows.get(key)
        task = dashboard.shadow_tasks.get(key)
        if (
            worker["strategy"] == key
            or key in worker.get("running", ())
            or key in worker.get("queued", ())
            or (session and not session.closed)
            or (task and not task.done())
        ):
            return True
    return False


def _unload_strategy(request: Request, name: str) -> None:
    """Forget idle sessions after a successful change, keeping their journals intact."""
    registry = request.app.state.strategies
    plugin = registry.loaded.pop(name, None)
    dashboard = getattr(request.app.state, "dashboard", None)
    if plugin and dashboard:
        for key in plugin.variants:
            dashboard.shadows.pop(key, None)
            dashboard.shadow_tasks.pop(key, None)
    registry.checked.pop(name, None)
    registry.errors.pop(name, None)


async def _read_script(request: Request) -> str | JSONResponse:
    if request.headers.get("content-type") != "application/octet-stream":
        return JSONResponse({"error": "Upload one Python file."}, 415)
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_SCRIPT_BYTES:
            return JSONResponse({"error": "The script exceeds 1 MiB."}, 413)
        body.extend(chunk)
    try:
        source = body.decode("utf-8-sig")
    except UnicodeDecodeError:
        return JSONResponse({"error": "Save the Python script as UTF-8."}, 400)
    return source


async def upload_strategy(request: Request):
    """Require the current operator code for all changes to stored Python source."""
    if not request.headers.get("origin") or not verify_origin(request):
        return JSONResponse({"error": "Invalid request origin"}, 403)
    registry = request.app.state.strategies
    uploads = registry.uploads
    if uploads is None:
        return JSONResponse({"error": "Upload storage is unavailable."}, 503)
    code = request.headers.get("x-strategy-upload-code", "")
    if not code.isascii() or not secrets.compare_digest(
        code, request.app.state.upload_code
    ):
        return JSONResponse({"error": "Enter the current dashboard upload code."}, 403)

    action = request.path_params.get("action", "upload")
    filename = request.query_params.get("filename", "")
    if action == "delete":
        name = request.path_params["name"]
        source = None
    else:
        file_id = upload_name(filename)
        name = request.path_params.get("name", file_id)
        source = await _read_script(request)
        if isinstance(source, JSONResponse):
            return source

    async with request.app.state.import_lock:
        existing = registry.config.get(name)
        if action == "upload":
            replace = request.query_params.get("replace") == "true"
            if existing and existing.get("upload") != filename:
                return JSONResponse(
                    {"error": "A different package uses this name."}, 409
                )
            if name in registry.loaded or bool(existing) != replace:
                return JSONResponse(
                    {"error": "Use Replace on the saved strategy in the library."}, 409
                )
        else:
            if not existing or "upload" not in existing:
                return JSONResponse({"error": "Unknown uploaded strategy."}, 404)
            filename = existing["upload"]

        # Older upload clients could replace an unloaded script without a revision.
        revision = request.headers.get("if-match")
        if (
            existing
            and (action != "upload" or revision is not None)
            and revision != f'"{existing["revision"]}"'
        ):
            return JSONResponse(
                {"error": "The saved script changed. Refresh the library."}, 412
            )
        if _strategy_busy(request, name):
            return JSONResponse({"error": "Stop running tests first."}, 409)
        if action == "delete":
            try:
                uploads.delete(name, filename)
            except sqlite3.Error:
                LOG.exception("Failed to delete uploaded strategy %s", name)
                return JSONResponse({"error": "Could not delete the strategy."}, 503)
            _unload_strategy(request, name)
            del registry.config[name]
            return JSONResponse(registry.catalog())

        if source is None or not source.strip() or "\x00" in source:
            raise ValueError("Choose a nonempty Python source file.")
        try:
            plugin = await asyncio.to_thread(registry.validate_upload, name, source)
        except Exception as exc:
            LOG.exception("Failed to validate uploaded strategy %s", name)
            message = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
            return JSONResponse({"error": f"Validation failed · {message}"}, 422)
        # Runs may start while the candidate is validated in a worker thread.
        if _strategy_busy(request, name):
            return JSONResponse({"error": "Stop running tests first."}, 409)
        try:
            uploads.save(
                name,
                filename,
                source,
                previous_enabled=name in registry.loaded if existing else None,
            )
        except sqlite3.Error:
            LOG.exception("Failed to save uploaded strategy %s", name)
            return JSONResponse({"error": "Could not save the strategy."}, 503)
        _unload_strategy(request, name)
        registry.register_upload(name, filename)
        registry.loaded[name] = registry.checked[name] = plugin
    return JSONResponse(registry.catalog(), 200 if action == "replace" else 201)


async def manage_strategy(request: Request):
    action = request.path_params["action"]
    if action in ("replace", "delete"):
        return await upload_strategy(request)
    if not verify_origin(request):
        return JSONResponse({"error": "Invalid request origin"}, 403)
    registry = request.app.state.strategies
    name = request.path_params["name"]
    if action not in ("validate", "import", "unload"):
        return JSONResponse({"error": "Unknown strategy action"}, 404)
    async with request.app.state.import_lock:
        if name not in registry.config:
            return JSONResponse({"error": "Unknown strategy package"}, 404)
        uploads = registry.uploads if "upload" in registry.config[name] else None
        if action == "unload":
            if _strategy_busy(request, name):
                return JSONResponse(
                    {"error": "Stop running tests before unloading"}, 409
                )
            if uploads:
                uploads.set_enabled(name, False)
            _unload_strategy(request, name)
            return JSONResponse(registry.catalog())
        try:
            plugin = await asyncio.to_thread(registry.validate, name)
        except Exception as exc:
            LOG.exception("Failed to validate strategy %s", name)
            message = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
            registry.errors[name] = message
            return JSONResponse({"error": f"Validation failed · {message}"}, 422)
        # Rechecking an active package must not replace a feed used by another session
        if action == "import":
            if uploads:
                uploads.set_enabled(name, True)
            registry.loaded.setdefault(name, plugin)
        registry.checked[name] = plugin
        registry.errors.pop(name, None)
    return JSONResponse(registry.catalog())


async def strategy_asset(request: Request):
    plugin = request.app.state.strategies.loaded.get(request.path_params["name"])
    key = request.path_params["asset"]
    path = None
    if plugin:
        path = plugin.view if key == "view.js" else plugin.reports.get(key)
    if not path or not path.is_file():
        return JSONResponse({"error": "Strategy asset unavailable"}, 404)
    return FileResponse(
        path,
        filename=key if key.endswith(".csv") else None,
        headers={"Cache-Control": "no-store"},
    )


async def strategy_metrics(request: Request):
    plugin = request.app.state.strategies.loaded.get(request.path_params["name"])
    dashboard = request.app.state.dashboard
    kind = request.path_params["kind"]
    run_id = request.path_params["run_id"]
    if not plugin or not plugin.metrics or kind not in {"backtest", "shadow"}:
        return JSONResponse({"error": "Metrics unavailable"}, 404)
    live = next(
        (
            s.snapshot()
            for s in dashboard.shadows.values()
            if s.id == run_id and not s.closed
        ),
        None,
    )
    stats = await asyncio.to_thread(
        plugin.metrics, dashboard.shadow_store, kind, run_id, live
    )
    if stats is None:
        return JSONResponse({"error": "Unknown run"}, 404)
    return JSONResponse(json.loads(dumps(stats)), headers={"Cache-Control": "no-store"})


async def snapshot(request: Request):
    return JSONResponse(request.app.state.dashboard.snapshot())


async def events(request: Request):
    async def poll():
        while True:
            data = request.app.state.dashboard.snapshot()
            yield f"data: {json.dumps(data, separators=(',', ':'))}\n\n"
            await asyncio.sleep(0.5)

    return StreamingResponse(
        poll(), media_type="text/event-stream", headers={"Cache-Control": "no-store"}
    )


def verify_origin(request: Request) -> bool:
    origin = request.headers.get("origin")
    return (
        origin == str(request.base_url).rstrip("/")
        if origin
        else request.headers.get("sec-fetch-site") in (None, "same-origin")
    )


async def instruments(request: Request) -> JSONResponse:
    product = GateProduct(request.query_params.get("product", "futures"))
    rows = await request.app.state.dashboard.gate.instruments(
        product, underlying=request.query_params.get("underlying")
    )
    field = "symbol" if product.price_only else "name"
    symbols = []
    for row in rows:
        symbol = row.get(field)
        try:
            product.validate(symbol)
        except ValueError:
            continue
        symbols.append(symbol)
    return JSONResponse({"symbols": sorted(set(symbols))})


async def node_action(request: Request):
    if not verify_origin(request):
        return JSONResponse({"error": "Invalid request origin"}, 403)
    dashboard = request.app.state.dashboard
    if (
        request.url.path.startswith("/api/test-node/")
        and request.path_params["action"] == "start"
    ):
        dashboard.reload_credentials()
    node = (
        dashboard.test_node
        if request.url.path.startswith("/api/test-node/")
        else dashboard.node
    )
    action = request.path_params["action"]
    if action == "start":
        if node is dashboard.test_node:
            if request.query_params:
                raise ValueError("The testnet worker has a fixed instrument selection")
            await node.start()
        else:
            await node.start(
                product=GateProduct(request.query_params.get("product", "futures")),
                symbol=request.query_params.get("symbol") or None,
            )
    elif action == "stop":
        await node.stop()
    else:
        return JSONResponse({"error": "Unknown node action"}, 404)
    return JSONResponse(node.status())


async def run_testnet_smoke(request: Request):
    if not verify_origin(request):
        return JSONResponse({"error": "Invalid request origin"}, 403)
    dashboard = request.app.state.dashboard
    dashboard.reload_credentials()
    cap = number(request.query_params.get("max_notional"))
    if (
        cap is None
        or not 0 < cap <= 100
        or request.headers.get("X-Arm-Testnet") != "confirm-testnet"
    ):
        raise ValueError(
            "Confirm Gate testnet and select a positive limit of at most 100 USDT"
        )
    try:
        await dashboard.test_node.start(smoke_cap=cap)
    except TestNodeBusy as exc:
        return JSONResponse({"error": str(exc)}, 409)
    return JSONResponse(dashboard.test_node.status())


def requested_symbol(request: Request) -> str:
    symbol = request.query_params.get("symbol", "BTC_USDT")
    if symbol not in SYMBOLS:
        raise ValueError("Unknown contract")
    return symbol


def selected_strategy(request: Request) -> str:
    values = request.query_params.getlist("strategy")
    if len(values) != 1 or not values[0]:
        raise ValueError("Choose one imported strategy")
    return values[0]


def strategy_options(request: Request) -> dict[str, str]:
    options = {}
    for name, value in request.query_params.multi_items():
        if name.startswith("option."):
            field = name.removeprefix("option.")
            if not field or field in options:
                raise ValueError("Missing or duplicate strategy option name")
            options[field] = value
    return options


def backtest_period(request: Request, *, native: bool) -> str:
    params = request.query_params
    if (
        any(k in params for k in ("start", "end", "days", "symbol"))
        or len(params.getlist("scenario")) > 1
    ):
        raise ValueError("Choose one historical scenario")
    period = params.get("scenario", "1y")
    if period not in (NATIVE_SCENARIOS if native else SCENARIOS):
        raise ValueError("Unknown backtest scenario")
    return period


def _unique_options(pairs: list[tuple[str, object]]) -> dict:
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError("Duplicate strategy or parameter name")
    return values


async def backtest_all(request: Request):
    if request.method == "POST" and not verify_origin(request):
        return JSONResponse({"error": "Invalid request origin"}, 403)
    worker = request.app.state.dashboard.research
    if request.method != "POST":
        # Saved comparisons remain readable after an import changes the library.
        period = backtest_period(request, native=True)
        return JSONResponse(
            await worker.batches(period), headers={"Cache-Control": "no-store"}
        )
    if "strategy" in request.query_params:
        raise ValueError("Select one strategy or run the full comparison")
    workers = request.query_params.getlist("workers") or ["2"]
    if len(workers) != 1 or workers[0] not in {
        str(i) for i in range(1, MAX_WORKERS + 1)
    }:
        raise ValueError(f"Choose between 1 and {MAX_WORKERS} parallel strategies")
    shared = strategy_options(request)
    body = await request.body()
    settings = json.loads(body, object_pairs_hook=_unique_options) if body else {}
    if not isinstance(settings, dict) or not all(
        isinstance(options, dict) for options in settings.values()
    ):
        raise ValueError("Expected an object of parameter values for each strategy")
    registry = request.app.state.strategies
    native = all(
        plugin.native_strategy
        for name, plugin in registry.loaded.items()
        if plugin.supports_backtest and name not in registry.errors
    )
    period = backtest_period(request, native=native)
    plans = []
    unused = set(shared)
    for package, plugin in registry.loaded.items():
        if not plugin.supports_backtest or package in registry.errors:
            continue
        replay = backtest_plugin(plugin)
        root = None if "upload" in registry.config[package] else registry.root
        common = {k: v for k, v in shared.items() if k in (replay.parameters or {})}
        unused.difference_update(common)
        for key, label in replay.variants.items():
            overrides = settings.pop(key, {})
            try:
                options = replay.resolve_options({**common, **overrides}, variant=key)
            except ValueError as exc:
                raise ValueError(f"{label} · {exc}") from exc
            spec = BacktestSpec(key, package, root, options, plugin.source_id)
            plans.append((spec, label))
    if settings:
        raise ValueError("Unknown or inactive strategy in comparison settings")
    if unused:
        raise ValueError("No selected strategy supports " + ", ".join(sorted(unused)))
    try:
        return JSONResponse(
            worker.start_batch(period, plans, workers=int(workers[0])), 202
        )
    except BacktestBusy as exc:
        return JSONResponse({"error": str(exc)}, 409)


async def backtest(request: Request):
    if not verify_origin(request):
        return JSONResponse({"error": "Invalid request origin"}, 403)
    dashboard = request.app.state.dashboard
    strategy = selected_strategy(request)
    registry = request.app.state.strategies
    package, plugin = registry.for_run(strategy)
    if not plugin.supports_backtest:
        raise ValueError("Choose an imported strategy with backtest support")
    options = backtest_plugin(plugin).resolve_options(
        strategy_options(request), variant=strategy
    )
    period = backtest_period(request, native=plugin.native_strategy is not None)
    try:
        return JSONResponse(
            await dashboard.research.run(
                strategy,
                period,
                root=None if "upload" in registry.config[package] else registry.root,
                package=package,
                options=options,
                source_id=plugin.source_id,
            )
        )
    except BacktestBusy as exc:
        return JSONResponse({"error": str(exc)}, 409)


async def stop_backtest(request: Request):
    if not verify_origin(request):
        return JSONResponse({"error": "Invalid request origin"}, 403)
    worker = request.app.state.dashboard.research
    await worker.stop()
    return JSONResponse(worker.status())


async def backtest_history(request: Request):
    dashboard = request.app.state.dashboard
    run_id = request.path_params.get("run_id")
    if run_id:
        result = await asyncio.to_thread(dashboard.shadow_store.backtest, run_id)
        return (
            JSONResponse(result)
            if result
            else JSONResponse({"error": "Unknown backtest"}, 404)
        )
    return JSONResponse(
        await asyncio.to_thread(
            dashboard.shadow_store.backtests,
            request.query_params.get("strategy"),
            request.query_params.get("scenario"),
        )
    )


async def fees(request: Request):
    dashboard = request.app.state.dashboard
    dashboard.reload_credentials()
    if not dashboard.fee_credentials:
        return JSONResponse({"configured": False})
    rates = await dashboard.gate.fees(
        requested_symbol(request), dashboard.fee_credentials
    )
    return JSONResponse(
        {
            "configured": True,
            "rates": json.loads(dumps(rates)),
            "observed_at": current_ms(),
        }
    )


async def shadow_runs(request: Request):
    dashboard = request.app.state.dashboard
    return JSONResponse(
        await asyncio.to_thread(
            dashboard.shadow_store.runs, request.query_params.get("strategy")
        )
    )


async def shadow_events(request: Request):
    dashboard = request.app.state.dashboard
    return JSONResponse(
        dashboard.shadow_store.events(
            request.path_params["run_id"], int(request.query_params.get("after", 0))
        )
    )


async def _run_shadow(session: PaperSession, store: ShadowStore) -> None:
    try:
        await session.run()
    except Exception as e:
        LOG.exception("Shadow session %s failed", session.id)
        if not session.closed:
            session.stop()
        session.state = "failed"
        store.append(session.snapshot(), "failed", {"reason": type(e).__name__})


def _new_session(
    plugin: StrategyPlugin, strategy: str, store: ShadowStore, options: dict[str, str]
) -> PaperSession:
    if not options:
        return plugin.create(strategy, store)
    if plugin.create_configured is None:
        raise ValueError("This strategy has no configurable options")
    return plugin.create_configured(strategy, store, options.copy())


def _start_shadow(
    dashboard: Dashboard,
    plugin: StrategyPlugin,
    strategy: str,
    options: dict[str, str],
    saved: dict | None = None,
    checkpoint: str | None = None,
) -> PaperSession:
    store = dashboard.shadow_store
    with store.restoring() if saved else nullcontext():
        run = _new_session(plugin, strategy, store, options)
    try:
        if saved is not None:
            with store.restoring():
                restore_account(run, plugin, store, saved, checkpoint)
        store.record_settings(
            run.snapshot(),
            options,
            checkpoint_for(run, plugin, options),
            resumed=saved is not None,
        )
    except Exception:
        # A failed resume must never overwrite the prior account with a flat book.
        with store.restoring() if saved else nullcontext():
            run.stop()
        raise
    dashboard.shadows[strategy] = run
    dashboard.shadow_tasks[strategy] = asyncio.create_task(_run_shadow(run, store))
    return run


def _resume_shadow(
    dashboard: Dashboard,
    plugin: StrategyPlugin,
    strategy: str,
    run_id: str,
    *,
    automatic: bool = False,
) -> PaperSession:
    saved, checkpoint = dashboard.shadow_store.recovery(strategy, run_id)
    if automatic:
        if (
            saved["state"] in STOPPING
            or checkpoint is None
            or strategy in dashboard.shadows
        ):
            raise ValueError("Shadow account is unavailable for automatic recovery")
    elif saved["state"] != "interrupted":
        raise ValueError("Only interrupted Shadow runs can be resumed")
    if (
        "options" not in saved
        or plugin.resolve_options(saved["options"], variant=strategy)
        != saved["options"]
    ):
        raise ValueError("The original Shadow settings are unavailable")
    return _start_shadow(
        dashboard, plugin, strategy, saved["options"], saved, checkpoint
    )


async def shadow_control(request: Request):
    if not verify_origin(request):
        return JSONResponse({"error": "Invalid request origin"}, 403)
    dashboard = request.app.state.dashboard
    action = request.path_params["action"]
    strategy = selected_strategy(request)
    registry = request.app.state.strategies
    existing = dashboard.shadows.get(strategy)
    active = existing and existing.state not in STOPPING
    if action in {"start", "resume"}:
        plugin = registry.paper(strategy)
        prior = dashboard.shadow_tasks.get(strategy)
        if not active and prior and not prior.done():
            return JSONResponse({"error": "The previous run is still closing"}, 409)
        if action == "resume":
            if active:
                return JSONResponse({"error": "A Shadow run is already active"}, 409)
            ids = request.query_params.getlist("run_id")
            if len(ids) != 1 or not ids[0] or strategy_options(request):
                raise ValueError(
                    "Select one interrupted run and keep its recorded settings"
                )
            existing = _resume_shadow(dashboard, plugin, strategy, ids[0])
        else:
            options = plugin.resolve_options(
                strategy_options(request), variant=strategy
            )
            if active and options:
                return JSONResponse(
                    {"error": "Stop the current run before changing settings"}, 409
                )
            if not active:
                existing = _start_shadow(dashboard, plugin, strategy, options)
    elif action == "stop":
        if not registry.owner(strategy):
            raise ValueError("Choose an imported shadow strategy")
        if active:
            existing.stop()
    else:
        return JSONResponse({"error": "Unknown shadow action"}, 404)
    snapshot = (
        dashboard.shadow_store.configured_snapshot(existing.snapshot())
        if existing
        else None
    )
    return JSONResponse(json.loads(dumps(snapshot)))


async def test_account(request: Request):
    dashboard = request.app.state.dashboard
    dashboard.reload_credentials()
    if not dashboard.testnet:
        return JSONResponse({"configured": False})
    state = await dashboard.testnet.account_state()
    account = {
        field: state["account"].get(field)
        for field in ("currency", "available", "total", "unrealised_pnl")
    }
    positions = [
        {
            field: row.get(field)
            for field in (
                "contract",
                "size",
                "entry_price",
                "mark_price",
                "unrealised_pnl",
            )
        }
        for row in state["positions"]
        if Decimal(str(row.get("size", 0))) != 0
    ]
    orders = [
        {
            field: row.get(field)
            for field in ("id", "contract", "size", "price", "status")
        }
        for row in state["orders"]
    ]
    state = {
        "configured": True,
        "account": account,
        "positions": positions,
        "orders": orders,
    }
    return JSONResponse(json.loads(dumps(state)))


async def test_history(request: Request):
    path = request.app.state.dashboard.test_node.testnet_journal
    return JSONResponse(await asyncio.to_thread(OrderJournal.recent_reports, path))


async def gate_error(request: Request, error: GateError):
    return JSONResponse({"error": str(error)}, 502)


async def input_error(request: Request, error: ValueError):
    return JSONResponse({"error": str(error)}, 400)


def create_app(
    strategy_root: Path | None = None,
    *,
    validate_all: bool = False,
    research_only: bool = False,
    accounts_only: bool = False,
) -> Starlette:
    """Register trusted local strategies before accepting any user requests."""
    if accounts_only and (strategy_root or validate_all or research_only):
        raise ValueError("The accounts service cannot load strategies")
    if research_only and (
        GATE_SETTINGS.intersection(os.environ) or os.access(LOCAL_SETTINGS, os.R_OK)
    ):
        raise ValueError(
            "Use a research account without access to Gate credentials or the desk .env file"
        )
    registry = StrategyRegistry(strategy_root)
    for name, options in registry.config.items():
        if options["enabled"] or validate_all:
            try:
                registry.activate(name)
            except Exception:
                if validate_all:
                    raise
                LOG.exception("Strategy %s did not pass validation", name)
    app = Starlette(
        lifespan=lifespan,
        routes=[
            Route("/", index),
            Route("/api/snapshot", snapshot),
            Route("/api/events", events),
            Route("/api/backtest", backtest, methods=["POST"]),
            Route("/api/backtest/all", backtest_all, methods=["GET", "POST"]),
            Route("/api/backtest/stop", stop_backtest, methods=["POST"]),
            Route("/api/backtest", backtest_history),
            Route("/api/backtest/{run_id}", backtest_history),
            Route("/api/instruments", instruments),
            Route("/api/node/{action}", node_action, methods=["POST"]),
            Route("/api/test-node/smoke", run_testnet_smoke, methods=["POST"]),
            Route("/api/test-node/{action}", node_action, methods=["POST"]),
            Route("/api/fees", fees),
            Route("/api/strategies", strategy_catalog),
            Route("/api/strategies/upload", upload_strategy, methods=["POST"]),
            Route("/api/strategies/{name}/{action}", manage_strategy, methods=["POST"]),
            Route("/api/strategies/{name}/stats/{kind}/{run_id}", strategy_metrics),
            Route("/api/strategies/{name}/{asset}", strategy_asset),
            Route("/api/shadow", shadow_runs),
            Route("/api/shadow/control/{action}", shadow_control, methods=["POST"]),
            Route("/api/shadow/{run_id}/events", shadow_events),
            Route("/api/test-account", test_account),
            Route("/api/test-history", test_history),
            Mount("/static", StaticFiles(directory=STATIC)),
        ],
        middleware=[
            Middleware(
                TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "[::1]"]
            )
        ],
        exception_handlers={GateError: gate_error, ValueError: input_error},
    )
    app.state.strategies = registry
    app.state.research_only = research_only
    app.state.accounts_only = accounts_only
    app.state.import_lock = asyncio.Lock()
    return app


app = create_app()
