"""Exercise Gate replay, reporting, journal and worker contracts across runtimes."""

import asyncio
import gzip
import hashlib
import inspect
import os
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from gate_dashboard import engine
from gate_dashboard.allocation_replay import backtest_plugin
from gate_dashboard.backtest_worker import _replay, _report
from gate_dashboard.execution import (
    DAY,
    HOUR,
    STEP,
    Contract,
    MarketBar,
    Signal,
    TargetStudy,
    Weights,
    replay_targets,
)
from gate_dashboard.gate import GateError
from gate_dashboard.native_catalog import (
    load_catalog,
    portfolio_inputs,
    read_catalog_inputs,
    write_catalog,
)
from gate_dashboard.nautilus_execution import GateExecutionClient
from gate_dashboard.performance import performance
from gate_dashboard.portfolio import replay_catalog
from gate_dashboard.research_worker import BacktestSpec, ResearchWorker
from gate_dashboard.scenarios import SCENARIOS
from gate_dashboard.service import create_app
from gate_dashboard.shadow import ShadowStore
from gate_dashboard.strategies.gate_portfolio import build_strategy
from gate_dashboard.strategy_imports import (
    BacktestRequest,
    StrategyParameter,
    StrategyRegistry,
)
from gate_dashboard.testnet_journal import OrderJournal
from gate_dashboard.tests.test_research_worker import ProcessFixture
from gate_dashboard.tests.test_strategy_imports import example

D = Decimal
BTC = "BTC_USDT"
ETH = "ETH_USDT"


class TestIdentity(unittest.IsolatedAsyncioTestCase):
    def test_each_order_and_fill_identifier_must_agree(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        journal = OrderJournal(root / "orders.sqlite3")
        first = journal.reserve("account", "first", BTC)
        journal.confirm("account", "first", "17")
        journal.reserve("account", "second", ETH)
        journal.confirm("account", "second", "18")
        adapter = SimpleNamespace(journal=journal, account_key="account", ready=True)
        resolve = GateExecutionClient._client_id
        self.assertEqual(str(resolve(adapter, {"id": 17, "contract": BTC})), "first")
        self.assertIsNone(resolve(adapter, {"id": 999, "contract": BTC}))

        for row in (
            {"id": 18, "text": first, "contract": ETH},
            {"id": 19, "text": first, "contract": BTC},
            {"id": 17, "contract": ETH},
            {"order_id": 18, "id": 7, "text": first, "contract": BTC},
        ):
            with self.subTest(row=row), self.assertRaises(GateError):
                resolve(adapter, row)
        self.assertFalse(adapter.ready)

    async def test_conflicting_cancel_never_reaches_the_transport(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        journal = OrderJournal(root / "orders.sqlite3")
        journal.reserve("account", "first", BTC)
        journal.confirm("account", "first", "17")
        cache = SimpleNamespace(
            order=lambda _: SimpleNamespace(instrument_id=BTC, venue_order_id="17")
        )
        adapter = SimpleNamespace(
            journal=journal,
            account_key="account",
            ready=True,
            cache=cache,
            poll_lock=asyncio.Lock(),
            _symbol=lambda s: s,
            gate=AsyncMock(),
            tracked={},
        )
        command = SimpleNamespace(
            instrument_id=BTC, client_order_id="first", venue_order_id="18"
        )
        with self.assertRaises(GateError):
            await GateExecutionClient._cancel_order(adapter, command)
        adapter.gate.cancel.assert_not_awaited()
        self.assertFalse(adapter.ready)
        self.assertEqual(adapter.tracked, {})


class ScheduledDecisions:
    def __init__(self, actions):
        self.actions = actions

    def close(self, timestamp, frame, *, active, enabled):
        return self.actions.get(timestamp)


class TestReplay(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.spec = {
            "order_size_min": "1",
            "order_size_max": "1000",
            "quanto_multiplier": "1",
            "taker_fee_rate": "0",
            "order_price_round": "0.01",
        }

    def test_fractional_depth_and_tape_sizing_match_native_execution(self) -> None:
        spec = Contract.parse(
            {**self.spec, "order_size_min": "0.1", "enable_decimal": True}
        )

        actions = {STEP: Signal({BTC: D(50)}, "Entry"), 2 * STEP: Signal({}, "Exit")}
        bars = dict.fromkeys((0, STEP, 2 * STEP), MarketBar(D(100), D(100)))
        study = TargetStudy(
            {BTC: (spec, bars, {})}, lambda: ScheduledDecisions(actions), warmup=STEP
        )
        result = replay_targets(study, STEP, 3 * STEP, D(0))
        opened, closed = result["position_snapshots"]
        self.assertEqual(D(opened["positions"][0]["quantity"]), D("0.5"))
        self.assertEqual(spec.size(D(50), D(100)), D("0.5"))
        self.assertEqual(closed, {"t": 2 * STEP, "positions": []})
        self.assertEqual(D(result["curve"][-1]["c"]), D(10000))
        self.assertEqual(spec.size(D("-59.99"), D(100), symbol="KAS_USDT"), D("-0.5"))
        self.assertEqual(spec.size(D(9), D(100)), D(0))

    def test_weighted_replay_settles_before_entry_and_books_native_costs_once(self):
        start, step = 10 * DAY, 300
        spec = Contract.parse({**self.spec, "taker_fee_rate": "0.001"})
        flat = MarketBar(D(100), D(100))
        bars = dict.fromkeys(range(start - step, start + 3 * step, step), flat)
        rates = {start: (D("0.02"), D(100)), start + step: (D("0.002"), D(100))}

        actions = {
            start: Weights({BTC: D("0.5")}, "Entry"),
            start + 2 * step: Signal({}, "Exit"),
        }
        study = TargetStudy(
            {BTC: (spec, bars, rates)},
            lambda: ScheduledDecisions(actions),
            step,
            step,
            capital=D(1000),
        )
        result = replay_targets(study, start, start + 3 * step, D(0))
        (trade,) = result["trades"]
        self.assertEqual(D(trade["contracts"]), 5)
        self.assertEqual((D(trade["fee"]), D(trade["funding"])), (1, -1))
        self.assertEqual([p["t"] for p in trade["funding_postings"]], [start + step])
        self.assertEqual(D(result["curve"][-1]["c"]), 998)
        self.assertEqual(result["position_snapshots"][-1]["positions"], [])

    def test_idle_one_tick_contract_does_not_change_weighted_replay(self) -> None:
        spec = Contract.parse(self.spec)
        traded = MarketBar(D(100), D(100), D(100), D(100), D(1))
        tick = D("0.01")
        quiet = MarketBar(tick, tick, tick, tick, D(0))
        bars = dict.fromkeys(range(0, 5 * STEP, STEP), traded)
        actions = {
            STEP: Weights({}, "Stay in cash"),
            2 * STEP: Weights({ETH: D("0.5")}, "Entry"),
            3 * STEP: Weights({}, "Exit"),
        }

        study = TargetStudy(
            {ETH: (spec, bars, {})}, lambda: ScheduledDecisions(actions), warmup=STEP
        )

        # The idle contract comes first even when the account is entirely in cash
        data = {BTC: (spec, dict.fromkeys(bars, quiet), {}), **study.data}

        for slip in (D("0.0002"), D("0.0015")):
            with self.subTest(slip=slip):
                expected = replay_targets(study, STEP, 5 * STEP, slip)
                result = replay_targets(replace(study, data=data), STEP, 5 * STEP, slip)
                self.assertEqual(len(result["trades"]), 1)
                self.assertEqual(result, expected)

    def test_zero_bid_fails_for_an_entry_or_open_position(self) -> None:
        spec = Contract.parse(self.spec)
        tick = D("0.01")
        actions = {STEP: Weights({BTC: D("0.5")}, "Entry")}

        for opening, close in ((tick, D(100)), (D(100), tick)):
            with self.subTest(opening=opening):
                bars = {
                    0: MarketBar(D(100), D(100)),
                    STEP: MarketBar(opening, close, D(100), tick, D(1)),
                }

                study = TargetStudy(
                    {BTC: (spec, bars, {})},
                    lambda: ScheduledDecisions(actions),
                    warmup=STEP,
                )

                with self.assertRaisesRegex(
                    ValueError, "Unrepresentable quote.*BTC_USDT"
                ):
                    replay_targets(study, STEP, 2 * STEP, D("0.0002"))

    def test_one_tick_marks_value_both_sides_without_a_fill(self) -> None:
        symbol = "COMP_USDT"
        spec = Contract.parse({**self.spec, "quanto_multiplier": "0.01"})
        start = 1_759_697_100
        step = 300
        tick = D("0.01")
        traded = MarketBar(D(40), D(40), D(40), D(40), D(100))
        bars = {
            start - step: traded,
            start: traded,
            start + step: MarketBar(tick, tick, tick, tick, D(1)),
            start + 2 * step: MarketBar(tick, tick, tick, tick, D(0)),
            start + 3 * step: traded,
        }

        for side, mark in ((1, tick), (-1, D("0.02"))):
            actions = {start: Signal({symbol: D(100 * side)}, "Entry")}

            study = TargetStudy(
                {symbol: (spec, bars, {})},
                lambda actions=actions: ScheduledDecisions(actions),
                step=step,
                warmup=step,
            )

            for slip in (D("0.0002"), D("0.0015")):
                with self.subTest(side=side, slip=slip):
                    result = replay_targets(study, start, start + 4 * step, slip)

                    (trade,) = result["trades"]
                    self.assertEqual(trade["closed"], start + 4 * step)
                    equity = D(10000) + side * D(trade["quantity"]) * (
                        mark - D(trade["entry"])
                    )
                    self.assertEqual(
                        [D(p["c"]) for p in result["curve"][2:4]], [equity, equity]
                    )
                    self.assertEqual(result["valuation_only_marks"], 2)
                    self.assertEqual(
                        D(result["curve"][-1]["c"]), 10000 + D(trade["net"])
                    )

    def test_fee_override_is_pinned_for_both_runs_and_preserves_signed_funding(
        self,
    ) -> None:
        spec = Contract.parse({**self.spec, "taker_fee_rate": "0.00075"})
        flat = MarketBar(D(100), D(100), D(100), D(100), D(1))
        bars = dict.fromkeys(range(0, 4 * HOUR, HOUR), flat)
        funding = {
            HOUR: (D("0.1"), D(100)),
            2 * HOUR: (D("0.002"), D(110)),
            3 * HOUR: (D("-0.001"), D(80)),
        }
        actions = {HOUR: Signal({BTC: D(520)}, "Entry"), 3 * HOUR: Signal({}, "Exit")}
        study = TargetStudy(
            {BTC: (spec, bars, funding)},
            lambda: ScheduledDecisions(actions),
            step=HOUR,
            warmup=HOUR,
        )

        catalogs = set()
        for fee_bp, fee in [(None, "0.75"), ("0", "0"), ("3.25", "0.325")]:
            with self.subTest(fee_bp=fee_bp):
                options = {"slippage_bp": "0"}
                if fee_bp is not None:
                    options["trading_fee_bp"] = fee_bp

                request = BacktestRequest(
                    "example", "cli", HOUR, 4 * HOUR, options, self.root
                )
                result = _report(
                    engine.targets(request, self.root, study), request, "Example"
                )
                catalogs.add(result["catalog_id"])
                _, data, _ = load_catalog(
                    self.root / result["catalog_id"], (BTC,), HOUR
                )
                self.assertEqual(data[BTC][0].taker, D(fee) / 1000)
                self.assertEqual(data[BTC][2], funding)
                self.assertEqual(result["commission"], D(fee))
                self.assertEqual(result["net"], D("-0.70") - D(fee))
                self.assertEqual(D(result["stress_net"]), D("-2.20") - D(fee))
                self.assertEqual(result["funding_observations"], 3)
                self.assertEqual(result["funding_postings"], 2)
                self.assertEqual(D(result["funding_paid"]), D("1.10"))
                self.assertEqual(D(result["funding_received"]), D("0.40"))
                self.assertEqual(result["funding"], D("-0.70"))
                comparison = performance(result)
                self.assertEqual(comparison["commission"], D(fee))
                self.assertEqual(comparison["funding"], D("-0.70"))
                (trade,) = result["trades"]
                self.assertEqual(
                    [
                        (p["t"], p["rate"], p["mark"], D(p["amount"]))
                        for p in trade["funding_postings"]
                    ],
                    [
                        (2 * HOUR, "0.002", "110", D("-1.10")),
                        (3 * HOUR, "-0.001", "80", D("0.40")),
                    ],
                )

        self.assertEqual(len(catalogs), 3)
        self.assertEqual(study.data[BTC][0].taker, D("0.00075"))

    def test_pair_waits_for_both_opens_and_settles_before_exit(self):
        spec = Contract.parse({**self.spec, "taker_fee_rate": "0.00075"})
        bars = dict.fromkeys(range(0, 4 * STEP, STEP), MarketBar(D(100), D(100)))
        eth_bars = bars.copy()
        del eth_bars[STEP]
        rates = {2 * STEP: (D("0.001"), D(100)), 3 * STEP: (D("0.002"), D(100))}
        data = {BTC: (spec, bars, rates), ETH: (spec, eth_bars, {})}
        entry = Signal({BTC: D(1000), ETH: D(-1000)}, "Pair entry")
        actions = {STEP: entry, 2 * STEP: entry, 3 * STEP: Signal({}, "Exit")}
        study = TargetStudy(data, lambda: ScheduledDecisions(actions), warmup=STEP)
        result = replay_targets(study, STEP, 4 * STEP, D(0))
        self.assertEqual((result["skipped"], result["missing_frames"]), (1, 1))
        opened, closed = result["position_snapshots"]
        self.assertEqual(opened["t"], 1800)
        self.assertEqual(
            {p["symbol"]: D(p["quantity"]) for p in opened["positions"]},
            {BTC: D(10), ETH: D(-10)},
        )
        self.assertEqual(closed, {"t": 2700, "positions": []})
        btc, eth = result["trades"]
        self.assertEqual((btc["opened"], eth["opened"]), (1800, 1800))
        self.assertEqual((btc["symbol"], D(btc["funding"])), (BTC, D(-2)))
        self.assertEqual((eth["symbol"], D(eth["funding"])), (ETH, D(0)))
        self.assertEqual(D(btc["fee"]) + D(eth["fee"]), D(3))
        self.assertEqual(D(btc["net"]) + D(eth["net"]), D(-5))

    def test_rebalance_cannot_spend_unrealized_profit_on_a_retained_leg(self):
        spec = Contract.parse(self.spec)
        bars = dict.fromkeys(range(0, 4 * STEP, STEP), MarketBar(D(100), D(100)))
        bars[2 * STEP] = MarketBar(D(85), D(85))
        actions = {
            STEP: Signal({BTC: D(1000), ETH: D(-1000)}, "Entry"),
            # The loss on BTC exceeds the cash balance. ETH's gain is unrealized.
            2 * STEP: Signal({BTC: D(-850), ETH: D(-850)}, "Replace"),
            3 * STEP: Signal({}, "Exit"),
        }
        study = TargetStudy(
            {BTC: (spec, bars, {}), ETH: (spec, bars, {})},
            lambda: ScheduledDecisions(actions),
            warmup=STEP,
            capital=D(100),
        )
        raw = replay_targets(study, STEP, 4 * STEP, D(0))
        self.assertEqual((raw["skipped"], raw["balance_skips"]), (1, 1))
        self.assertNotIn("size_skips", raw)
        self.assertEqual(
            [row["t"] for row in raw["position_snapshots"]], [STEP, 3 * STEP]
        )
        self.assertEqual([row["reason"] for row in raw["trades"]], ["Exit", "Exit"])
        self.assertEqual(D(raw["curve"][-1]["c"]), D(100))

    def test_entry_requires_cash_for_commissions_on_the_whole_book(self):
        spec = Contract.parse({**self.spec, "taker_fee_rate": "0.001"})
        bars = dict.fromkeys((0, STEP), MarketBar(D(100), D(100)))
        actions = {STEP: Signal({BTC: D(1000), ETH: D(-1000)}, "Entry")}
        study = TargetStudy(
            {BTC: (spec, bars, {}), ETH: (spec, bars, {})},
            lambda: ScheduledDecisions(actions),
            warmup=STEP,
            capital=D("1.50"),
        )
        raw = replay_targets(study, STEP, 2 * STEP, D(0))
        self.assertEqual(raw["balance_skips"], 1)
        self.assertEqual(raw["trades"], [])
        self.assertEqual(D(raw["curve"][-1]["c"]), D("1.50"))

    def test_depletion_blocks_every_later_entry_and_reconciles_the_report(self):
        spec = Contract.parse(self.spec)
        bars = dict.fromkeys(range(-STEP, 2 * HOUR, STEP), MarketBar(D(100), D(100)))
        data = {BTC: (spec, bars.copy(), {}), ETH: (spec, bars, {})}
        data[BTC][1][0] = MarketBar(D(100), D(1300))
        entry = Signal({BTC: D(-1000), ETH: D(1000)}, "Entry")
        actions = dict.fromkeys(range(0, 2 * HOUR, STEP), entry)
        study = TargetStudy(data, lambda: ScheduledDecisions(actions), warmup=STEP)
        raw = replay_targets(study, 0, 2 * HOUR, D(0))
        request = BacktestRequest("pairs", "fixture", 0, 2 * HOUR, {}, self.root)
        result = _report(raw, request, "Pairs")
        self.assertEqual([p["c"] for p in raw["curve"][1:]], ["-2000"] * 8)
        self.assertEqual(result["depleted_at"], STEP)
        self.assertEqual(result["trade_count"], 2)
        self.assertEqual([p["c"] for p in result["curve"]], ["10000", "-2000", "-2000"])

    def test_account_marks_confirm_only_accepted_rebalances(self) -> None:
        start, step = 10 * DAY, 30
        contract = Contract.parse({**self.spec, "taker_fee_rate": "0.001"})
        bar = MarketBar(D(100), D(100), D(100), D(100), D(10))
        bars = dict.fromkeys(range(start - step, start + 3 * step, step), bar)
        bars[start + step] = MarketBar(D(100), D(110), D(110), D(100), D(10))
        funding = {start + step: (D("0.002"), D(100))}
        observations = []

        class Decisions:
            def observe_account(
                self, t: int, equity: Decimal, accepted: Decimal | None
            ) -> None:
                observations.append((t, equity, accepted))

            def close(
                self, timestamp: int, frame: dict, *, active: bool, enabled: bool
            ) -> Weights | None:
                if timestamp == start:
                    return Weights({BTC: D("0.5")}, "Entry")
                if timestamp == start + step:
                    return Weights({BTC: D("0.001")}, "Below minimum")
                if timestamp == start + 2 * step:
                    return Weights({}, "Exit")
                return None

        study = TargetStudy(
            {BTC: (contract, bars, funding)}, Decisions, step, step, capital=D(1000)
        )
        request = BacktestRequest(
            "example", "cli", start, start + 3 * step, {"slippage_bp": "0"}, self.root
        )
        result = engine.targets(request, self.root, study)
        self.assertEqual(result["skipped"], 1)
        self.assertEqual(result["size_skips"], 1)
        self.assertEqual(
            observations[:3],
            [
                (start + step, D("999.50"), D(1000)),
                (start + 2 * step, D("1048.50"), None),
                (start + 3 * step, D("998"), D("998.50")),
            ],
        )
        self.assertEqual(len(observations), 6)
        self.assertNotEqual(observations[0][1], observations[3][1])

    def test_only_stressed_venue_breaches_and_cannot_reenter(self):
        start, step = 10 * DAY, 300
        spec = Contract.parse(
            {**self.spec, "order_size_min": "0.01", "enable_decimal": True}
        )
        flat = MarketBar(D(100), D(100), D(100), D(100), D(1))
        bars = dict.fromkeys(range(start - step, start + 3 * step, step), flat)
        instances = []

        class Decisions:
            def __init__(self):
                instances.append(self)

            def close(self, timestamp, frame, *, active, enabled):
                return Weights({BTC: D("0.5")}, "Entry") if not active else None

        study = TargetStudy(
            {BTC: (spec, bars, {})},
            Decisions,
            step,
            step,
            stop_fraction=D("0.001"),
            capital=D(1000),
        )
        request = BacktestRequest(
            "example", "cli", start, start + 3 * step, {"slippage_bp": "0"}, self.root
        )
        result = engine.targets(request, self.root, study)
        self.assertEqual(len(instances), 2)
        self.assertNotIn("drawdown_stop_at", result)
        self.assertEqual(result["stress_drawdown_stop_at"], start + step)
        self.assertEqual(D(result["stress_net"]), D("-1.497"))
        self.assertEqual(D(result["curve"][-1]["c"]), 1000)

    def test_catalog_round_trip_rejects_corruption_and_same_length_substitution(self):
        step = engine.RSI_STEP
        start = 1_700_000_100
        spec = Contract(D("0.0001"), D(1), D(100_000), D("0.00075"), D("0.1"))
        payments = {
            start: (D("0.00004"), D("100.11")),
            start + step: (D("0.00005"), D("100.2")),
        }

        def catalog(price: str) -> Path:
            bar = MarketBar(D("100.1"), D(price), D("100.3"), D(100), D(50))
            data = {
                BTC: (
                    spec,
                    {start - step: bar, start: bar, start + step: bar},
                    payments,
                )
            }
            inputs, manifest = portfolio_inputs(data)
            key = write_catalog(
                self.root, data, manifest, start, start + 2 * step, step, inputs=inputs
            )
            path = self.root / key
            self.assertEqual(read_catalog_inputs(path, (BTC,))[1], inputs)
            _, restored, native = load_catalog(path, (BTC,), step)
            self.assertEqual(restored, data)
            self.assertEqual([len(rows) for rows in native[BTC][1:]], [3, 2, 2])
            return path

        original = catalog("100.2")
        self.assertEqual(original, catalog("100.2"))
        result = engine.run_catalog(original, BTC, D(0))
        self.assertEqual(
            [p["t"] for p in result["curve"]], [start, start + step, start + 2 * step]
        )
        self.assertEqual(D(result["stress_net"]), D(0))
        changed = catalog("100.3")
        shutil.copytree(changed / "data", original / "data", dirs_exist_ok=True)
        with self.assertRaisesRegex(ValueError, "Parquet records disagree"):
            engine.run_catalog(original, BTC, D(0))
        (original / "inputs" / f"{BTC}.json.gz").write_bytes(gzip.compress(b"{}"))
        with self.assertRaisesRegex(ValueError, "failed checksum for BTC_USDT"):
            engine.run_catalog(original, BTC, D(0))

    def test_dashboard_and_saved_replays_share_window_costs_and_full_drawdown(
        self,
    ) -> None:
        for name, slip in (("1y", "2"), ("record", "2"), ("cycle", "2"), ("1y", "5")):
            with self.subTest(scenario=name):
                requested = SCENARIOS[name][1]
                first = requested + (-requested % STEP)
                end = first + HOUR
                flat = MarketBar(D(100), D(100), D(100), D(100), D(1))
                history = SimpleNamespace(
                    contract=lambda symbol: self.spec,
                    settlements=lambda symbol, start: {},
                )

                def bars(
                    symbol: str,
                    interval: str,
                    start: int,
                    first=first,
                    end=end,
                    flat=flat,
                ) -> dict:
                    self.assertEqual(start, first - 3 * DAY)
                    result = dict.fromkeys(range(start, end, STEP), flat)
                    if symbol == "XRP_USDT":
                        result[first] = MarketBar(D(100), D(90), D(100), D(90), D(1))
                        result[first + STEP] = MarketBar(
                            D(90), D(100), D(100), D(90), D(1)
                        )
                    return result

                history.bars = bars
                request = BacktestRequest(
                    "momentum",
                    name,
                    requested,
                    end,
                    {"slippage_bp": slip},
                    self.root,
                    history,
                )
                plugin = build_strategy()
                self.assertEqual(plugin.native_strategy, "targets")
                raw = engine.targets(request, self.root, plugin.study(request))
                report = _report(raw, request, "Momentum")
                saved = replay_catalog("momentum", self.root / report["catalog_id"])
                self.assertEqual(
                    report["drawdown"], D("0.009076") if slip == "2" else D("0.00919")
                )
                self.assertEqual(D(saved["slippage_rate"]), D(slip) / 10000)
                self.assertEqual(report["curve"][0]["t"], requested)
                self.assertEqual(report["curve"][-1]["t"], end)
                self.assertEqual(D(report["stress_net"]), D("-5.7"))
                for key in ("drawdown", "net", "stress_net", "stress_slippage_rate"):
                    self.assertEqual(D(saved[key]), D(report[key]))
                self.assertEqual(saved["first_eligible_open"], first)
                self.assertEqual(saved["trades"], report["trades"])


class TestTargetPlugin(unittest.TestCase):
    def test_original_target_export_keeps_desk_fee_out_of_its_strategy_settings(
        self,
    ) -> None:
        def backtest(request: BacktestRequest) -> dict:
            raise AssertionError("The original wrapper cannot handle desk fees")

        def study(request: BacktestRequest) -> TargetStudy:
            self.assertNotIn("trading_fee_bp", request.options)
            self.assertEqual(request.start, DAY)
            spec = Contract(D(1), D(1), D(100), D("0.001"), D("0.01"))
            flat = MarketBar(D(100), D(100), D(100), D(100), D(1))
            bars = dict.fromkeys(range(DAY - STEP, request.end, STEP), flat)
            actions = {DAY: Signal({BTC: D(520)}, "Entry")}
            return TargetStudy(
                {BTC: (spec, bars, {DAY + STEP: (D("-0.002"), D(100))})},
                lambda: ScheduledDecisions(actions),
                warmup=STEP,
            )

        fields = {
            key: StrategyParameter(label=key, kind="text", default=value)
            for key, value in {
                "capital_usdt": "10000",
                "backtest_window": "all",
            }.items()
        }
        fields["slippage_bp"] = build_strategy().parameters["slippage_bp"]
        original = replace(example(), backtest=backtest, parameters=fields)
        self.assertIs(backtest_plugin(original), original)
        end = DAY + 2 * STEP
        digest = hashlib.sha256(
            inspect.getsource(backtest).rstrip().encode()
        ).hexdigest()
        with (
            patch("gate_dashboard.target_export._TRADED_ONLY", digest),
            patch.dict(
                backtest.__globals__,
                backtest=backtest,
                study=study,
                FIRST=DAY,
                END=end,
                delay_for=lambda key: STEP,
                policy_for=lambda key: {},
            ),
        ):
            adapted = backtest_plugin(original)
            options = adapted.resolve_options(
                {"trading_fee_bp": "4", "slippage_bp": "0"}
            )
            request = BacktestRequest("demo", "fixture", 0, end, options, Path())
            result = _report(_replay(adapted, request, Path()), request, "Example")

        self.assertNotIn("trading_fee_bp", original.parameters)
        self.assertEqual(result["options"]["trading_fee_bp"], "4")
        self.assertEqual(result["taker_rates"], {BTC: "0.0004"})
        self.assertEqual(result["commission"], D("0.4"))
        self.assertEqual(result["funding"], D(1))
        self.assertEqual(result["net"], D("0.6"))

    def test_old_portfolio_upload_uses_the_bundled_target_study(self):
        source = """from gate_dashboard.strategy_imports import StrategyPlugin
from gate_dashboard.portfolio import LABELS

def build_strategy():
    return StrategyPlugin.native("Portfolio", "portfolio", LABELS.copy())
"""
        registry = StrategyRegistry()
        previous = registry.validate_upload("portfolio", source)
        current = build_strategy()
        self.assertEqual(previous.native_strategy, "targets")
        self.assertIs(previous.study, current.study)
        self.assertEqual(previous.variants, current.variants)
        self.assertEqual(previous.resolve_options({}), current.resolve_options({}))
        self.assertIsNone(previous.create)
        self.assertIsNone(previous.backtest)
        with self.assertRaisesRegex(ValueError, "Unknown native strategy variant"):
            registry.validate_upload(
                "bad", source.replace("LABELS.copy()", '{"unknown": "Other"}')
            )


class TestServiceIsolation(unittest.IsolatedAsyncioTestCase):
    async def test_research_never_loads_credentials_and_accounts_never_loads_uploads(
        self,
    ):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        credentials = root / ".env"
        self.enterContext(patch("gate_dashboard.service.LOCAL_SETTINGS", credentials))
        self.enterContext(
            patch.dict(os.environ, {"GATE_DASHBOARD_STATE": str(root)}, clear=True)
        )
        with patch("gate_dashboard.service.read_settings") as read:
            app = create_app(research_only=True)
            async with app.router.lifespan_context(app):
                dashboard = app.state.dashboard
                dashboard.reload_credentials()
                self.assertFalse(dashboard.snapshot()["testnet_arm_available"])
                self.assertIsNone(dashboard.testnet)
                self.assertIsNotNone(app.state.strategies.uploads)
            read.assert_not_called()
        credentials.touch()
        with self.assertRaisesRegex(ValueError, "without access"):
            create_app(research_only=True)
        with self.assertRaisesRegex(ValueError, "cannot load strategies"):
            create_app(root, accounts_only=True)
        with (
            patch(
                "gate_dashboard.service.read_settings",
                return_value={"GATE_TEST_USER_ID": ""},
            ),
            patch("gate_dashboard.service.UploadStore") as uploads,
        ):
            app = create_app(accounts_only=True)
            async with app.router.lifespan_context(app):
                self.assertIsNone(app.state.strategies.uploads)
                self.assertEqual(app.state.strategies.catalog(), [])
            uploads.assert_not_called()


class TestAtomicReports(unittest.IsolatedAsyncioTestCase):
    async def test_failure_to_save_completed_item_rolls_back_its_report(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        store = ShadowStore(root / "runs.sqlite3")
        with closing(store.connect()) as db, db:
            db.execute("""
                CREATE TRIGGER refuse_completion BEFORE UPDATE ON backtest_batches
                WHEN json_extract(NEW.summary, '$.items[0].state') = 'completed'
                BEGIN SELECT RAISE(ABORT, 'write failure'); END
            """)
        process = ProcessFixture(
            {
                "result": {
                    "strategy": "pairs",
                    "scenario": "1y",
                    "net": "1",
                    "drawdown": "0",
                    "trade_count": 1,
                    "performance": {"return": "0.01"},
                }
            }
        )
        process.written.set()
        worker = ResearchWorker(store)
        with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=process)):
            worker.start_batch(
                "1y", [(BacktestSpec("pairs", "test", None, {}), "Pairs")]
            )
            with (
                self.assertLogs("gate_dashboard.research_worker", "ERROR"),
                self.assertRaises(sqlite3.IntegrityError),
            ):
                await worker.job.task
        self.assertEqual(store.backtests(), [])
        self.assertEqual(worker.status()["state"], "failed")
        self.assertNotEqual(
            (await worker.batches("1y"))[0]["items"][0]["state"], "completed"
        )
