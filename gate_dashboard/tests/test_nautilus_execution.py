"""Test durable submission recovery and native Nautilus report mappings offline."""

import asyncio
import gc
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from nautilus_trader.model import (
    AccountId,
    LiquiditySide,
    OrderSide,
    OrderStatus,
    OrderType,
    PositionSide,
    Price,
    Quantity,
    TimeInForce,
)
from nautilus_trader.trading import Strategy

from gate_dashboard.gate import Credentials, GateError
from gate_dashboard.nautilus_execution import (
    GateExecutionClient,
    GateExecutionConfig,
    build_testnet_node,
    profile_balance,
)
from gate_dashboard.nautilus_node import BY_SYMBOL, run_node
from gate_dashboard.testnet_journal import (
    JournalConflict,
    OrderJournal,
    claim_testnet_account,
)

D = Decimal


class TestOrderJournal(unittest.TestCase):
    def test_restored_reports_keep_terminal_orders_and_deduplicate_fills(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "orders.sqlite3"
            account = "GATE_IO-TESTNET"
            journal = OrderJournal(path)
            journal.reserve(account, "sample", "BTC_USDT")
            journal.confirm(account, "sample", "17")
            self.assertEqual(journal.outstanding_reports(account), {"17": "BTC_USDT"})
            working = {"id": "17", "open": True, "filled": "0", "at": 100}
            terminal = {"id": "17", "open": False, "filled": "1", "at": 110}
            fill = {"id": "9", "order_id": "17", "fee": "0.001", "at": 108}
            journal.record_report(account, working, [])
            self.assertEqual(journal.outstanding_reports(account), {"17": "BTC_USDT"})
            journal.record_report(account, terminal, [fill])
            journal = OrderJournal(path)
            journal.record_report(account, terminal, [fill])
            journal.record_report(account, {**working, "at": 111}, [])
            with self.assertRaises(JournalConflict):
                journal.record_report(account, terminal, [{**fill, "fee": "0.0011"}])
            self.assertEqual(journal.outstanding_reports(account), {})
            self.assertEqual(
                OrderJournal.recent_reports(path),
                {"orders": [terminal], "fills": [fill]},
            )

    def test_same_account_cannot_change_journals_while_active_or_pending(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            registry = root / "registry"
            first, second = (root / name / "orders.sqlite3" for name in ("a", "b"))
            with claim_testnet_account(first, "100", registry):
                OrderJournal(first).reserve("GATE_IO-TESTNET", "fixture", "BTC_USDT")
                with (
                    self.assertRaisesRegex(
                        JournalConflict, "already owns this Gate account"
                    ),
                    claim_testnet_account(second, "100", registry),
                ):
                    self.fail("A second worker acquired the same account")
            with (
                self.assertRaisesRegex(
                    JournalConflict, "earlier testnet account journal"
                ),
                claim_testnet_account(second, "100", registry),
            ):
                self.fail("A pending order was stranded in the first journal")
            with claim_testnet_account(first, "100", registry):
                OrderJournal(first).reject("GATE_IO-TESTNET", "fixture")
            with claim_testnet_account(second, "100", registry):
                self.assertFalse(OrderJournal(second).has_pending())
            with (
                self.assertRaisesRegex(JournalConflict, "different Gate account"),
                claim_testnet_account(second, "200", registry),
            ):
                self.fail("A different account acquired the first account's journal")

    def test_persistent_reservation_blocks_duplicates_and_later_orders_until_resolved(
        self,
    ):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "orders.sqlite3"
            orders = OrderJournal(path)
            key = orders.reserve("A", "client-1", "BTC_USDT")
            self.assertRegex(key, r"^t-[a-f0-9]{28}$")
            orders = OrderJournal(path)
            self.assertEqual(orders.unresolved("A")[0]["reference"], key)
            with self.assertRaises(JournalConflict):
                orders.reserve("A", "client-2", "ETH_USDT")
            other = orders.reserve("B", "client-2", "ETH_USDT")
            self.assertNotEqual(other, key)
            orders.confirm("A", "client-1", "17")
            self.assertEqual(orders.find("A", venue_id="17")["client_id"], "client-1")
            self.assertEqual(orders.unresolved("A"), [])
            with self.assertRaises(JournalConflict):
                orders.reserve("A", "client-1", "BTC_USDT")
            with self.assertRaises(JournalConflict):
                orders.confirm("A", "client-1", "18")
            orders.reserve("A", "client-2", "ETH_USDT")


class TestReportMapping(unittest.IsolatedAsyncioTestCase):
    async def test_restart_reconciles_multiple_working_contracts_and_journals_cancel(
        self,
    ):
        account = "GATE_IO-TESTNET"
        now = 1_800_000_000
        orders = [
            {
                "id": venue_id,
                "contract": symbol,
                "size": quantity,
                "left": quantity,
                "price": "100",
                "status": "open",
                "tif": "poc",
                "create_time": now - 10,
            }
            for venue_id, symbol, quantity in (
                ("17", "BTC_USDT", "1.5"),
                ("18", "ETH_USDT", "-2.25"),
            )
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "orders.sqlite3"
            before = OrderJournal(path)
            for row in orders:
                before.reserve(account, f"client-{row['id']}", row["contract"])
                before.confirm(account, f"client-{row['id']}", row["id"])
            after = OrderJournal(path)
            self.assertEqual(
                after.outstanding_reports(account),
                {"17": "BTC_USDT", "18": "ETH_USDT"},
            )
            adapter = SimpleNamespace(
                account_id=AccountId(account),
                account_key=account,
                journal=after,
                clock=Mock(timestamp_ns=Mock(return_value=now * 1_000_000_000)),
                last_report={},
                tracked={},
                gate=SimpleNamespace(orders=AsyncMock(return_value=orders)),
                _handle_report=Mock(),
            )
            adapter.order_report = lambda row: GateExecutionClient.order_report(
                adapter, row
            )
            adapter._client_id = lambda row: GateExecutionClient._client_id(
                adapter, row
            )
            reports = await GateExecutionClient._generate_order_status_reports(
                adapter,
                SimpleNamespace(instrument_id=None, open_only=True),
            )
            self.assertEqual(
                [str(report.client_order_id) for report in reports],
                ["client-17", "client-18"],
            )
            self.assertEqual(
                [report.quantity.as_decimal() for report in reports],
                [D("1.5"), D("2.25")],
            )
            self.assertEqual(adapter.tracked, {"17": "BTC_USDT", "18": "ETH_USDT"})
            for row in orders:
                await GateExecutionClient._report_row(
                    adapter,
                    {
                        **row,
                        "status": "finished",
                        "finish_as": "cancelled",
                        "finish_time": now,
                    },
                )
            restored = OrderJournal.recent_reports(path)
            self.assertEqual(
                {row["symbol"]: row["status"] for row in restored["orders"]},
                {"BTC_USDT": "CANCELED", "ETH_USDT": "CANCELED"},
            )
            self.assertEqual(restored["fills"], [])
            self.assertEqual(adapter.tracked, {})
            self.assertEqual(after.outstanding_reports(account), {})

    async def test_snapshot_filters_duplicate_fills_and_older_order_updates(self):
        clock = Mock()
        clock.timestamp_ns.return_value = 1_800_000_000_000_000_000
        row = {
            "id": "177",
            "contract": "BTC_USDT",
            "size": "2",
            "left": "1",
            "price": "100.0",
            "status": "open",
            "tif": "gtc",
            "update_time": 1_800_000_000,
        }
        fill = {
            "id": 7,
            "contract": "BTC_USDT",
            "order_id": "177",
            "size": "1",
            "price": "100.0",
            "fee": "0.01",
            "role": "taker",
            "create_time": 1_800_000_000,
        }
        adapter = SimpleNamespace(
            account_id=AccountId("GATE_IO-TESTNET"),
            clock=clock,
            _client_id=lambda _: None,
            last_report={},
            tracked={},
            gate=SimpleNamespace(fills=AsyncMock(return_value=[fill, fill.copy()])),
            _handle_report=Mock(),
        )
        adapter.order_report = lambda item: GateExecutionClient.order_report(
            adapter, item
        )
        adapter.fill_report = lambda item: GateExecutionClient.fill_report(
            adapter, item
        )
        await GateExecutionClient._report_row(adapter, row)
        await GateExecutionClient._report_row(adapter, row)
        await GateExecutionClient._report_row(
            adapter, {**row, "left": "2", "update_time": 1_799_999_000}
        )
        self.assertEqual(adapter._handle_report.call_count, 1)
        report, reports = adapter._handle_report.call_args.args
        self.assertEqual(report.order_status, OrderStatus.PARTIALLY_FILLED)
        self.assertEqual(len(reports), 1)

    async def test_native_strategy_receives_gate_fill_over_mock_transport(self):
        finished = asyncio.Event()
        observed = []
        wire = []
        latest = None

        class TestStrategy(Strategy):
            def on_start(self):
                order = self.order_factory.limit(
                    BY_SYMBOL["BTC_USDT"],
                    OrderSide.BUY,
                    Quantity.from_str("1"),
                    Price.from_str("100.0"),
                    TimeInForce.IOC,
                )
                self.submit_order(order)

            def on_order_filled(self, event):
                observed.append(event)
                finished.set()

        async def gate_request(
            rest,
            method,
            path,
            *,
            query=None,
            payload=None,
            credentials=None,
            decimal_sizes=False,
        ):
            nonlocal latest
            wire.append((rest.testnet, method, path))
            if "/contracts/" in path:
                return {
                    "name": path.rsplit("/", 1)[-1],
                    "status": "trading",
                    "quanto_multiplier": "0.1",
                    "order_price_round": "0.1",
                    "order_size_min": "1",
                    "order_size_max": "100",
                    "enable_decimal": False,
                    "funding_interval": 28800,
                }
            if path.endswith("/accounts"):
                return {
                    "currency": "USDT",
                    "position_mode": "single",
                    "total": "10000",
                    "available": "10000",
                }
            if path.endswith("/positions"):
                return []
            if path.endswith("/orders") and method == "POST":
                latest = {
                    **payload,
                    "left": "0",
                    "status": "finished",
                    "id": 177,
                    "fill_price": "99.9",
                    "finish_as": "filled",
                }
                return latest
            if path.endswith("/orders/177"):
                return latest
            if path.endswith("/my_trades") and latest:
                return [
                    {
                        "id": 10,
                        "contract": latest["contract"],
                        "order_id": "177",
                        "size": "1",
                        "price": "99.9",
                        "fee": "0.01",
                        "role": "taker",
                        "create_time": 1_800_000_000,
                        "text": latest["text"],
                    }
                ]
            return []

        async def idle_market(*args, **kwargs):
            await asyncio.sleep(30)
            yield None

        with (
            tempfile.TemporaryDirectory() as directory,
            patch("gate_dashboard.gate.GateRest._request", gate_request),
            patch("gate_dashboard.nautilus_node.market_messages", idle_market),
        ):
            cfg = GateExecutionConfig(
                account_tag="TESTNET",
                journal=f"{directory}/orders.sqlite3",
                max_notional=D(100),
            )
            node = build_testnet_node(
                Credentials("a", "b"), cfg, ("BTC_USDT", "ETH_USDT")
            )
            node.add_strategy(TestStrategy())
            handle = node.handle()
            task = asyncio.create_task(run_node(node))
            try:
                await asyncio.wait_for(finished.wait(), 8)
                self.assertEqual(observed[0].last_qty.as_decimal(), D(1))
                self.assertEqual(str(observed[0].commission), "0.01000000 USDT")
                self.assertTrue(all(testnet for testnet, _, _ in wire))
                history = OrderJournal.recent_reports(Path(cfg.journal))
                self.assertEqual(history["orders"][0]["status"], "FILLED")
                self.assertEqual(history["fills"][0]["order_id"], "177")
                self.assertEqual(D(history["fills"][0]["fee"]), D("0.01"))
            finally:
                handle.stop()
                await asyncio.wait_for(task, 20)
                del node
                gc.collect()

    def test_native_node_registers_both_testnet_factories(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = GateExecutionConfig(
                account_tag="TESTNET",
                journal=f"{directory}/orders.sqlite3",
                max_notional=D(100),
            )
            node = build_testnet_node(
                Credentials("test", "secret"), cfg, ("BTC_USDT", "ETH_USDT")
            )
            self.assertFalse(node.is_running)
            node.dispose()
            del node
            gc.collect()

    def test_account_mode_and_native_report_types(self):
        clocks = Mock()
        clocks.timestamp_ns.return_value = 1_800_000_000_000_000_000
        adapter = SimpleNamespace(
            account_id=AccountId("GATE_IO-TESTNET"),
            clock=clocks,
            _client_id=lambda row: None,
        )
        balance = profile_balance(
            {
                "currency": "usdt",
                "position_mode": "single",
                "total": "100",
                "available": "75.25",
            }
        )
        self.assertEqual(str(balance.locked), "24.75000000 USDT")
        rounded = profile_balance(
            {
                "currency": "usdt",
                "position_mode": "single",
                "total": "999.967172444",
                "available": "999.837655196",
            }
        )
        self.assertEqual(rounded.total.raw - rounded.free.raw, rounded.locked.raw)
        self.assertEqual(str(rounded.free), "999.83765520 USDT")
        with self.assertRaises(GateError):
            profile_balance(
                {
                    "currency": "USDT",
                    "position_mode": "dual",
                    "total": "100",
                    "available": "50",
                }
            )
        order = GateExecutionClient.order_report(
            adapter,
            {
                "id": 42,
                "contract": "BTC_USDT",
                "size": "-4.1",
                "left": "-1.2",
                "status": "open",
                "price": "48350.2",
                "tif": "poc",
                "fill_price": "48351",
            },
        )
        self.assertEqual(order.order_status, OrderStatus.PARTIALLY_FILLED)
        self.assertEqual(order.filled_qty.as_decimal(), D("2.9"))
        self.assertEqual(order.order_side, OrderSide.SELL)
        self.assertTrue(order.post_only)
        fill = GateExecutionClient.fill_report(
            adapter,
            {
                "id": 7,
                "contract": "BTC_USDT",
                "size": "-2.9",
                "price": "48351",
                "fee": "-0.0012",
                "role": "maker",
                "order_id": "42",
            },
        )
        self.assertEqual(fill.liquidity_side, LiquiditySide.MAKER)
        self.assertEqual(str(fill.commission), "-0.00120000 USDT")
        position = GateExecutionClient.position_report(
            adapter,
            {
                "contract": "BTC_USDT",
                "size": "-2.9",
                "entry_price": "48351",
                "mode": "single",
            },
        )
        self.assertEqual(position.position_side, PositionSide.SHORT)
        self.assertEqual(position.quantity.as_decimal(), D("2.9"))

    async def test_timeout_remains_unresolved_without_retry_and_matching_reference_recovers(
        self,
    ):
        with tempfile.TemporaryDirectory() as directory:
            journal = OrderJournal(Path(directory) / "orders.sqlite3")
            gateway = SimpleNamespace(
                submit_limit=AsyncMock(
                    side_effect=GateError("read timeout", uncertain=True)
                ),
                get_order=AsyncMock(),
            )
            adapter = SimpleNamespace(
                ready=True,
                poll_lock=asyncio.Lock(),
                gate=gateway,
                journal=journal,
                account_key="A",
                config=SimpleNamespace(max_notional=D(100)),
                _symbol=lambda _: "BTC_USDT",
                tracked={},
                generate_order_submitted=Mock(),
                generate_order_denied=Mock(),
                generate_order_rejected=Mock(),
                _report_row=AsyncMock(),
            )
            order = SimpleNamespace(
                instrument_id=BY_SYMBOL["BTC_USDT"],
                order_type=OrderType.LIMIT,
                is_quote_quantity=False,
                time_in_force=TimeInForce.IOC,
                is_post_only=False,
                is_reduce_only=False,
                client_order_id="local",
                side=OrderSide.BUY,
                quantity=SimpleNamespace(as_decimal=lambda: D(1)),
                price=SimpleNamespace(as_decimal=lambda: D(48000)),
            )
            cmd = SimpleNamespace(order=order)
            await GateExecutionClient._submit_order(adapter, cmd)
            self.assertFalse(adapter.ready)
            self.assertEqual(gateway.submit_limit.await_count, 1)
            self.assertEqual(adapter.generate_order_rejected.call_count, 0)
            await GateExecutionClient._submit_order(adapter, cmd)
            self.assertEqual(gateway.submit_limit.await_count, 1)
            reference = journal.unresolved("A")[0]["reference"]
            gateway.get_order.return_value = {
                "id": 123,
                "text": reference,
                "contract": "BTC_USDT",
            }
            self.assertTrue(await GateExecutionClient._recover(adapter))
            self.assertEqual(journal.find("A", venue_id="123")["client_id"], "local")
            self.assertEqual(adapter.tracked, {"123": "BTC_USDT"})
