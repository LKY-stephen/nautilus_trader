"""Exercise public Gate candle reads and both paper books without an exchange account."""

import asyncio
import json
import tempfile
import unittest
from decimal import Decimal as D
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import numpy as np

from gate_dashboard.execution import DAY, HOUR
from gate_dashboard.gate import GateError, GateRest
from gate_dashboard.shadow import ShadowStore, dumps
from gate_dashboard.shadow_recovery import checkpoint_for, restore_account
from gate_dashboard.spot_account import SpotAccount
from gate_dashboard.spot_feed import LOOKBACK, STEP, Observation, SpotFeed, SpotHistory
from gate_dashboard.spot_shadow import SpotSession
from gate_dashboard.strategy_imports import StrategyPlugin, check_plugin

MIDNIGHT = 20000 * DAY
END = MIDNIGHT + STEP
BAR = Observation(D(100), D(1000000), D(100), D(105), D(95), D(1000000), 48, ())

SIGNALS = (
    {
        "carry21": [1],
        "steady21": [1],
        "spot_vol": [90000],
        "activity": [1],
        "volume": [90000],
    },
    [0],
    [D("0.08")],
)


def study() -> SimpleNamespace:
    return SimpleNamespace(
        STRATEGY_ID="DEMO",
        CAPITAL=10000,
        HEDGE_CAPITAL=7500,
        RISK_CAPITAL=2500,
        HEDGE_RULE={"slots": 4, "budget": "0.6", "interval": 7},
        INTERVAL=21,
        Test=lambda: SimpleNamespace(slip_bp=2, spot_bp=20, cap="0.01"),
        END=MIDNIGHT,
        NAMES=["BTC"],
        TERMS={
            "lot": ["0.1"],
            "step": ["0.001"],
            "fee": ["0.00075"],
            "spot_tick": ["0.01"],
            "tick": ["0.01"],
            "minval": [3],
            "maxval": [500000],
            "minq": ["0.1"],
            "maxq": [10000],
        },
    )


class TestSpotFeed(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.rows = [
            {
                "t": t,
                "o": "99",
                "h": "105",
                "l": "98",
                "c": "101",
                "v": "1",
                "sum": "100.7",
            }
            for t in range(MIDNIGHT, END, 300)
        ]

        self.spot = [
            [str(MIDNIGHT), "60001.12345678", "100.8", "102", "98", "99", "600", "true"]
        ]

        self.payments = [{"t": MIDNIGHT + 3, "r": "-0.001"}]
        self.marks = [{"t": MIDNIGHT - HOUR, "c": "101.99"}]
        self.requests = []

        def respond(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.host, "api.gateio.ws")
            self.assertFalse({"key", "sign"} & set(request.headers))
            self.requests.append(request.url.path)
            params = request.url.params
            self.assertEqual(params["to"], str(END - 1))
            if request.url.path == "/api/v4/spot/candlesticks":
                self.assertEqual(params["interval"], "4h")
                self.assertEqual(params["currency_pair"], "BTC_USDT")
                self.assertEqual(params["from"], str(MIDNIGHT))
                return httpx.Response(200, json=self.spot)

            if request.url.path.endswith("funding_rate"):
                return httpx.Response(200, json=self.payments)

            if params["contract"] == "mark_BTC_USDT":
                self.assertEqual(params["interval"], "1h")
                return httpx.Response(200, json=self.marks)
            self.assertEqual(params["interval"], "5m")
            return httpx.Response(200, json=self.rows)

        self.http = await self.enterAsyncContext(
            httpx.AsyncClient(transport=httpx.MockTransport(respond))
        )
        self.feed = SpotFeed(GateRest(self.http))
        self.feed.seed = SimpleNamespace()

    async def test_same_public_inputs_for_concurrent_accounts(self) -> None:
        first, other = await asyncio.gather(
            *(self.feed.history(study(), END, 0) for _ in range(2))
        )
        self.assertEqual(first.frames, other.frames)
        self.assertEqual(len(self.requests), 4)
        bar = first.frames[END]["BTC"]
        self.assertEqual((bar.spot, bar.spot_volume), (D("100.8"), D("60001.12345678")))
        self.assertEqual((bar.close, bar.volume, bar.active), (101, D("4833.6"), 48))
        self.assertEqual(bar.payments, ((MIDNIGHT, D("-0.001"), D("101.99")),))

    async def test_public_spot_access_never_expands_testnet_permissions(self) -> None:
        with self.assertRaises(ValueError):
            await GateRest(self.http, testnet=True).historical_spot(
                "BTC_USDT", MIDNIGHT, END, interval="4h"
            )
        with self.assertRaises(ValueError):
            await self.feed.gate.historical_spot(
                "../BTC_USDT", MIDNIGHT, END, interval="4h"
            )
        with (
            patch("gate_dashboard.spot_feed.current_ms", return_value=END * 1000 - 1),
            self.assertRaises(ValueError),
        ):
            await self.feed.history(study(), END, 0)
        self.assertFalse(self.requests)

    async def test_no_partial_publication_on_bad_or_incomplete_pages(self) -> None:
        for field, invalid in (
            ("spot", [[*self.spot[0][:-1], "false"]]),
            ("rows", self.rows[:-1]),
            ("rows", [self.rows[0], *self.rows[:-1]]),
            ("payments", []),
            ("payments", self.payments * 2),
            ("marks", []),
            ("marks", [{"t": MIDNIGHT, "c": "102"}]),
        ):
            with self.subTest(field=field), patch.object(self, field, invalid):
                with self.assertRaises((ValueError, GateError)):
                    await self.feed.history(study(), END, 0)
                self.assertFalse(self.feed.recent["BTC"])
        self.assertIn(END, (await self.feed.history(study(), END, 0)).frames)

    def test_signal_uses_only_84_days_through_the_reset_midnight(self) -> None:
        module = study()
        first = MIDNIGHT - LOOKBACK
        seed = SimpleNamespace(start=first, end=MIDNIGHT - STEP)
        for key in ("c", "rate", "active", "sc", "sv", "v"):
            setattr(seed, key, np.ones((LOOKBACK // STEP - 1, 1)))

        history = SpotHistory(
            seed, {MIDNIGHT: {"BTC": BAR}, END: {"BTC": BAR._replace(spot=D(200))}}
        )

        def inputs(values: SimpleNamespace) -> tuple:
            self.assertEqual(values.sc.shape, (504, 1))
            self.assertEqual(values.sc[-1, 0], 100)
            self.assertEqual(values.sc[:-1].sum(), 503)
            return {"carry21": values.rate}, values.sc

        module.inputs = inputs
        module.ranked = lambda features, rule: [[0]]
        self.assertEqual(history.signals(module, MIDNIGHT)[2], [100])


class TestSpotAccount(unittest.TestCase):
    def setUp(self) -> None:
        self.book = SpotAccount(study())
        self.book.advance(MIDNIGHT, {"BTC": BAR}, SIGNALS, trade=False)

    def test_one_bar_delay_spot_fee_rounding_and_perpetual_settlements(self) -> None:
        self.assertEqual(self.book.fills, 0)
        payment = (MIDNIGHT, D("0.001"), D(110))
        traded = BAR._replace(payments=(payment,))
        event = self.book.advance(END, {"BTC": traded}, None, trade=True)
        self.assertEqual(event["settlements"], [])
        spot, short, spread = event["fills"]
        self.assertEqual(
            (spot["quantity"], short["quantity"], spread["quantity"]),
            (D("11.2"), D("-11.2"), D(2)),
        )
        self.assertEqual(spot["order_quantity"], D("11.223"))
        self.assertEqual(spot["fee"], D("0.023") * D("100.02"))
        self.assertEqual(
            (spot["price"], short["price"], spread["price"]),
            (D("100.02"), D("99.98"), D("100.02")),
        )
        before = self.book.snapshot()
        self.assertEqual(before["net"], -D("0.488") - before["commission"])
        second = BAR._replace(
            spot=D(101), close=D(102), payments=((END, *payment[1:]),)
        )
        self.book.advance(END + STEP, {"BTC": second}, None, trade=True)
        after = self.book.snapshot()
        self.assertEqual(after["funding_postings"], 2)
        self.assertEqual(after["funding"], D("9.2") * D("0.11"))
        self.assertEqual(after["net"], before["net"] - D("11.2") + 4 + after["funding"])
        self.assertEqual(self.book.legs["BTC_USDT spot"].funding, 0)
        with self.assertRaises(ValueError):
            self.book.advance(END + STEP, {"BTC": second}, None, trade=True)
        self.assertEqual(after, self.book.snapshot())

    def test_zero_turnover_blocks_both_legs_and_partial_fill_retries(self) -> None:
        self.book.advance(
            END, {"BTC": BAR._replace(spot_volume=D(0))}, None, trade=True
        )
        self.assertEqual(list(self.book.legs), ["BTC_USDT spread perp"])
        self.book.advance(
            END + STEP, {"BTC": BAR._replace(spot_volume=D(20100))}, None, trade=True
        )
        self.assertEqual(self.book.legs["BTC_USDT spot"].quantity, 2)
        self.assertEqual(self.book.legs["BTC_USDT hedge perp"].quantity, -2)
        self.book.advance(END + 2 * STEP, {"BTC": BAR}, None, trade=True)
        self.assertEqual(self.book.legs["BTC_USDT spot"].quantity, D("11.2"))
        self.assertEqual(self.book.legs["BTC_USDT hedge perp"].quantity, D("-11.2"))

    def test_exact_fifteen_percent_change_is_a_new_spread_target(self) -> None:
        self.book.spread["BTC"] = D("1.7")
        self.book.advance(END, {"BTC": BAR}, None, trade=True)
        self.book.next_spread = MIDNIGHT
        signal = (*SIGNALS[:2], [D("0.081")])
        self.book.advance(END + STEP, {"BTC": BAR}, signal, trade=True)
        self.assertEqual(self.book.spread["BTC"], 2)

    def test_checkpoint_rejects_an_unpaired_spot_holding(self) -> None:
        self.book.advance(END, {"BTC": BAR}, None, trade=True)
        state = json.loads(dumps(self.book.checkpoint()))
        del state["legs"]["BTC_USDT hedge perp"]
        with self.assertRaisesRegex(ValueError, "Unmatched"):
            SpotAccount(study()).restore(state)

    def test_exit_uses_next_bar_and_charges_both_sides_of_the_pair(self) -> None:
        self.book.advance(END, {"BTC": BAR}, None, trade=True)
        self.book.next_hedge = self.book.next_spread = MIDNIGHT
        features = {**SIGNALS[0], "carry21": [-2]}
        self.book.advance(END + STEP, {"BTC": BAR}, (features, [0], [0]), trade=True)
        self.assertEqual(self.book.fills, 3)
        event = self.book.advance(END + 2 * STEP, {"BTC": BAR}, None, trade=True)
        spot, short, spread = event["fills"]
        self.assertEqual(spot["fee"], D("11.2") * D("99.98") * D("0.002"))
        self.assertEqual(short["fee"], D("11.2") * D("100.02") * D("0.00075"))
        self.assertEqual(spread["side"], "sell")
        self.assertFalse(any(leg.quantity for leg in self.book.legs.values()))


class TestSpotSession(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = ShadowStore(path / "runs.sqlite3")

        self.plugin = StrategyPlugin(
            api_version=1,
            name="Gate spread",
            variants={"demo": "Demo"},
            create=partial(SpotSession, study()),
            validate=lambda: None,
            source_id="demo/fixture",
        )

        self.clock = self.enterContext(
            patch(
                "gate_dashboard.spot_shadow.current_ms",
                return_value=MIDNIGHT * 1000 + 2000,
            )
        )
        self.feed = AsyncMock()

        self.feed.history.return_value = SimpleNamespace(
            frames={t: {"BTC": BAR} for t in range(MIDNIGHT, END + 4 * STEP, STEP)},
            signals=lambda module, day: SIGNALS,
        )

    async def test_validation_is_offline_and_start_stays_active_until_stopped(
        self,
    ) -> None:
        with patch.object(GateRest, "_request", side_effect=AssertionError("network")):
            check_plugin(self.plugin, set())
        run = self.plugin.create("demo", self.store)
        run.feed = self.feed
        task = asyncio.create_task(run.run())
        async with asyncio.timeout(5):
            while run.state == "starting":
                await asyncio.sleep(0.01)
        self.assertEqual(run.state, "running")
        self.assertFalse(task.done())
        self.assertEqual(run.snapshot()["spot_market"]["BTC_USDT"]["spot"], "100")
        run.stop()
        await asyncio.wait_for(task, timeout=2)
        self.assertEqual(self.store.runs()[0]["state"], "stopped")

    async def test_resume_reconciles_the_account_and_skips_fills_during_downtime(
        self,
    ) -> None:
        run = self.plugin.create("demo", self.store)
        self.store.record_settings(
            run.snapshot(), {}, checkpoint_for(run, self.plugin, {})
        )
        await run._update(self.feed, MIDNIGHT)
        self.clock.return_value = END * 1000 + 2000

        self.feed.history.return_value.frames[END] = {
            "BTC": BAR._replace(spot_volume=D(0))
        }

        await run._update(self.feed, END)
        self.assertEqual(run.book.fills, 1)
        self.store.suspend(run)
        saved, state = self.store.recovery("demo", run.id)
        self.clock.return_value = (END + STEP) * 1000 + 2000
        with self.store.restoring():
            restored = self.plugin.create("demo", self.store)
            restore_account(restored, self.plugin, self.store, saved, state)
        self.store.record_settings(
            restored.snapshot(),
            {},
            checkpoint_for(restored, self.plugin, {}),
            resumed=True,
        )
        await restored._update(self.feed, END + STEP)
        self.assertEqual(restored.book.fills, 1)
        self.clock.return_value = (END + 2 * STEP) * 1000 + 2000
        await restored._update(self.feed, END + 2 * STEP)
        self.assertEqual(restored.book.fills, 3)
        self.assertEqual(len(self.store.runs()), 1)
        restored.stop()

    async def test_stale_bar_never_fills_pending_targets(self) -> None:
        run = self.plugin.create("demo", self.store)
        await run._update(self.feed, MIDNIGHT)
        self.clock.return_value = (END + 300) * 1000
        await run._update(self.feed, END)
        self.assertEqual(run.book.last, END)
        self.assertEqual(run.book.fills, 0)
        self.clock.return_value = (END + STEP) * 1000 + 2000
        await run._update(self.feed, END + STEP)
        self.assertEqual(run.book.fills, 3)
        run.stop()

    async def test_stop_during_pending_read_cannot_reopen_account(self) -> None:
        started = asyncio.Event()

        async def delayed(*args: object) -> None:
            started.set()
            await asyncio.Event().wait()

        self.feed.history.side_effect = delayed
        run = self.plugin.create("demo", self.store)
        run.feed = self.feed
        task = asyncio.create_task(run.run())
        await asyncio.wait_for(started.wait(), timeout=2)
        run.stop()
        await asyncio.wait_for(task, timeout=2)
        self.assertEqual(
            [e["kind"] for e in self.store.events(run.id)], ["start", "stop"]
        )
