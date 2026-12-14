"""Loopback control service for the Gate dashboard."""

import asyncio
import json
import logging
import os
import signal
import sys
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path

import httpx
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, StreamingResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from .backtest import WilderRsi
from .gate import (
    SYMBOLS,
    UNIVERSE,
    Credentials,
    GateError,
    GateRest,
    GateTestnet,
    current_ms,
    market_messages,
    number,
    quote_update,
    ticker_update,
    timestamp_ms,
)
from .portfolio import UNIVERSES
from .research_worker import BacktestBusy, ResearchWorker
from .settings import credentials_for, read_settings
from .shadow import STOPPING, ShadowRun, ShadowStore, dumps
from .testnet_journal import OrderJournal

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

    async def start(self, *, smoke_cap: Decimal | None = None) -> None:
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
            }
            # Credentials belong to the API process and are never inherited by the public data worker.
            env = {
                key: value
                for key, value in os.environ.items()
                if not key.startswith("GATE_")
            }
            command = ["-m", "gate_dashboard.nautilus_node"]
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
    def __init__(self, http: httpx.AsyncClient) -> None:
        self.gate = GateRest(http)
        self.http = http
        self.fee_credentials = None
        self.testnet = None
        self.rows = {
            symbol: {"symbol": symbol, "settle": settle.upper()}
            for settle, symbols in UNIVERSE.items()
            for symbol in symbols
        }
        self.fx = None
        self.node = NodeProcess()
        self.health = {}
        state_directory = Path(
            os.environ.get("GATE_DASHBOARD_STATE", Path.home() / ".gate-dashboard")
        )
        self.test_node = NodeProcess(
            testnet_journal=state_directory / "testnet.sqlite3",
        )
        self.reload_credentials()
        self.shadow_store = ShadowStore(state_directory / "runs.sqlite3")
        self.research = ResearchWorker(self.shadow_store)
        self.shadows = {}
        self.shadow_tasks = {}

    def reload_credentials(self) -> None:
        settings = read_settings()
        self.fee_credentials = credentials_for(settings, "GATE_FEE")
        credentials = credentials_for(settings, "GATE_TEST")
        if credentials != self.test_node.credentials:
            self.testnet = GateTestnet(self.http, credentials) if credentials else None
        self.test_node.credentials = credentials
        self.test_node.testnet_user_id = settings["GATE_TEST_USER_ID"]

    async def _poll_futures(self, settle: str) -> None:
        try:
            tickers = await self.gate.tickers(settle)
            for row in tickers:
                symbol = row.get("contract")
                if symbol not in UNIVERSE[settle]:
                    continue
                market = self.rows[symbol]
                ts = timestamp_ms(row.get("cur_time"))
                if not ts:
                    continue
                self._update_if_current(market, ticker_update(row), "ticker_at", ts)
                if current_ms() - market.get("ws_quote_at", 0) > 8000:
                    quote = quote_update(
                        *(
                            row.get(key)
                            for key in (
                                "highest_bid",
                                "lowest_ask",
                                "highest_size",
                                "lowest_size",
                            )
                        )
                    )
                    self._update_if_current(
                        market, {**quote, "quote_source": "REST ticker"}, "quote_at", ts
                    )
            self.health[settle] = "connected"
        except (GateError, TypeError, ValueError) as exc:
            self.health[settle] = "unavailable"
            LOG.warning("Gate %s snapshot unavailable (%s)", settle, exc)

    async def _poll_fx(self) -> None:
        try:
            result = await self.gate.conversion()
            if result:
                self.fx = {**result, "at": current_ms()}
        except (GateError, TypeError, ValueError):
            LOG.warning("Gate USD1 conversion snapshot unavailable")

    async def poll(self) -> None:
        while True:
            try:
                self.reload_credentials()
            except (OSError, ValueError):
                LOG.warning("Local Gate credentials could not be reloaded")
            await asyncio.gather(
                *(self._poll_futures(settle) for settle in UNIVERSE), self._poll_fx()
            )
            await asyncio.sleep(5)

    async def stream_market(self, settle: str, symbols: tuple[str, ...]) -> None:
        async for channel, row, ts in market_messages(
            settle,
            symbols,
            channels=("futures.book_ticker", "futures.tickers", "futures.trades")
            if settle == "usdt"
            else ("futures.book_ticker", "futures.tickers"),
        ):
            symbol = row.get("s") or row.get("contract")
            if symbol not in symbols or not ts:
                continue
            market = self.rows[symbol]
            if channel == "futures.trades":
                for shadow in self.shadows.values():
                    if symbol in shadow.signals.symbols and not shadow.closed:
                        shadow.capture("trade", row)
                        shadow.on_trade(row)
            elif channel == "futures.book_ticker":
                observed = timestamp_ms(row.get("t")) or ts
                quote = quote_update(*(row.get(key) for key in ("b", "a", "B", "A")))
                self._update_if_current(
                    market,
                    {**quote, "quote_source": "WebSocket", "ws_quote_at": observed},
                    "quote_at",
                    observed,
                )
            else:
                self._update_if_current(market, ticker_update(row), "ticker_at", ts)

    def _update_if_current(
        self, market: dict, values: dict, timestamp_key: str, observed: int
    ) -> None:
        if observed >= market.get(timestamp_key, 0):
            market.update(values, **{timestamp_key: observed})
            if timestamp_key == "ticker_at":
                market["received_at"] = current_ms()
            for shadow in self.shadows.values():
                if market["symbol"] in shadow.signals.symbols and not shadow.closed:
                    shadow.capture("market", market.copy())

    def snapshot(self) -> dict:
        now = current_ms()
        markets = [
            {
                **row,
                "stale": now - row.get("ticker_at", 0) > 15_000,
                "quote_stale": now - row.get("quote_at", 0) > 15_000,
            }
            for row in self.rows.values()
        ]
        rows = {row["symbol"]: row for row in markets}
        shadows = {
            name: json.loads(dumps(run.snapshot()))
            for name, run in self.shadows.items()
        }
        return {
            "markets": markets,
            "node": self.node.status(),
            "backtest_worker": self.research.status(),
            "test_node": self.test_node.status(),
            "as_of": now,
            "fx": self.fx,
            "basis": [
                basis_row(asset, rows, self.fx, now) for asset in ("BTC", "ETH", "SOL")
            ],
            "test_configured": self.testnet is not None,
            "testnet_arm_available": True,
            "testnet_history_available": True,
            "fees_configured": self.fee_credentials is not None,
            "shadows": shadows,
            "shadow": max(
                shadows.values(), key=lambda run: run["started"], default=None
            ),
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


@asynccontextmanager
async def lifespan(app):
    async with httpx.AsyncClient(timeout=12, follow_redirects=False) as http:
        dashboard = app.state.dashboard = Dashboard(http)
        tasks = [asyncio.create_task(dashboard.poll())]
        tasks.extend(
            asyncio.create_task(dashboard.stream_market(settle, symbols))
            for settle, symbols in UNIVERSE.items()
        )
        try:
            yield
        finally:
            await dashboard.research.stop()
            await dashboard.node.stop()
            await dashboard.test_node.stop()
            for run in dashboard.shadows.values():
                if not run.closed:
                    run.stop()
            if dashboard.shadow_tasks:
                await asyncio.wait(dashboard.shadow_tasks.values(), timeout=15)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


async def index(request: Request):
    return FileResponse(STATIC / "index.html")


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
        await node.start()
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


async def history(request: Request):
    dashboard = request.app.state.dashboard
    symbol = requested_symbol(request)
    interval = request.query_params.get("interval", "15m")
    candles, funding, hourly = await asyncio.gather(
        dashboard.gate.candles(symbol, interval),
        dashboard.gate.funding(symbol),
        dashboard.gate.candles(symbol, "1h")
        if interval != "1h"
        else asyncio.sleep(0, result=None),
    )
    rsi = WilderRsi()
    trend = None
    last = None
    for bar in candles if hourly is None else hourly:
        if last is not None and bar["t"] != last + 3600:
            rsi = WilderRsi()
        last = bar["t"]
        if not bar["volume"] or Decimal(bar["volume"]) <= 0:
            trend = None
            rsi = WilderRsi()
        else:
            trend = rsi.update(Decimal(bar["c"]))
    return JSONResponse(
        {
            "candles": candles,
            "funding": funding,
            "trend_rsi": str(trend) if trend is not None else None,
        }
    )


async def backtest(request: Request):
    if not verify_origin(request):
        return JSONResponse({"error": "Invalid request origin"}, 403)
    dashboard = request.app.state.dashboard
    strategy = request.query_params.get("strategy", "scalp")
    days = int(request.query_params.get("days", "7"))
    allowed = {2, 7, 14} if strategy == "scalp" else {2, 7, 14, 90}
    if strategy not in {"scalp", *UNIVERSES} or days not in allowed:
        raise ValueError("Choose a supported strategy and date window")
    try:
        return JSONResponse(
            await dashboard.research.run(strategy, requested_symbol(request), days)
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
    return JSONResponse(await asyncio.to_thread(dashboard.shadow_store.backtests))


async def fees(request: Request):
    dashboard = request.app.state.dashboard
    dashboard.reload_credentials()
    if not dashboard.fee_credentials:
        return JSONResponse({"configured": False})
    rates = await dashboard.gate.fees(
        requested_symbol(request), dashboard.fee_credentials
    )
    return JSONResponse(
        {"configured": True, "rates": rates, "observed_at": current_ms()}
    )


async def shadow_runs(request: Request):
    dashboard = request.app.state.dashboard
    return JSONResponse(dashboard.shadow_store.runs())


async def shadow_events(request: Request):
    dashboard = request.app.state.dashboard
    return JSONResponse(
        dashboard.shadow_store.events(
            request.path_params["run_id"], int(request.query_params.get("after", 0))
        )
    )


async def shadow_control(request: Request):
    if not verify_origin(request):
        return JSONResponse({"error": "Invalid request origin"}, 403)
    dashboard = request.app.state.dashboard
    action = request.path_params["action"]
    strategy = request.query_params.get("strategy", "pairs")
    if strategy not in UNIVERSES:
        raise ValueError("Unknown shadow strategy")
    existing = dashboard.shadows.get(strategy)
    if action == "start":
        dashboard.reload_credentials()
        if not existing or existing.state in STOPPING:
            prior = dashboard.shadow_tasks.get(strategy)
            if prior and not prior.done():
                return JSONResponse(
                    {"error": "The previous capture is still closing"}, 409
                )
            existing = dashboard.shadows[strategy] = ShadowRun(
                strategy,
                dashboard.rows,
                dashboard.shadow_store,
                capture=True,
            )
            dashboard.shadow_tasks[strategy] = asyncio.create_task(
                existing.run(dashboard.gate, dashboard.fee_credentials),
            )
    elif action == "stop":
        if existing and existing.state not in STOPPING:
            existing.stop()
    else:
        return JSONResponse({"error": "Unknown shadow action"}, 404)
    return JSONResponse(json.loads(dumps(existing.snapshot())) if existing else None)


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
    return JSONResponse(
        {
            "configured": True,
            "account": account,
            "positions": positions,
            "orders": orders,
        }
    )


async def test_history(request: Request):
    path = request.app.state.dashboard.test_node.testnet_journal
    return JSONResponse(await asyncio.to_thread(OrderJournal.recent_reports, path))


async def gate_error(request: Request, error: GateError):
    return JSONResponse({"error": str(error)}, 502)


async def input_error(request: Request, error: ValueError):
    return JSONResponse({"error": str(error)}, 400)


app = Starlette(
    lifespan=lifespan,
    routes=[
        Route("/", index),
        Route("/api/snapshot", snapshot),
        Route("/api/events", events),
        Route("/api/history", history),
        Route("/api/backtest", backtest, methods=["POST"]),
        Route("/api/backtest/stop", stop_backtest, methods=["POST"]),
        Route("/api/backtest", backtest_history),
        Route("/api/backtest/{run_id}", backtest_history),
        Route("/api/node/{action}", node_action, methods=["POST"]),
        Route("/api/test-node/smoke", run_testnet_smoke, methods=["POST"]),
        Route("/api/test-node/{action}", node_action, methods=["POST"]),
        Route("/api/fees", fees),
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
