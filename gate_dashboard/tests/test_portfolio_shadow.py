"""Exercise aligned decisions, two-leg candle fills, and durable shadow accounting."""

import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, patch

from gate_dashboard.portfolio import (
    STEP,
    UNIVERSES,
    CandlePortfolio,
    Contract,
    MarketBar,
    PortfolioSignals,
    Signal,
    load_history,
    simulate_portfolio,
)
from gate_dashboard.shadow import (
    FeeSnapshot,
    Fill,
    Ledger,
    Resting,
    ShadowRun,
    ShadowStore,
)

D = Decimal


def bar(close):
    return MarketBar(D(100), D(close))


class TestPortfolio(unittest.TestCase):
    def test_momentum_alignment_tie_break_and_no_late_or_missing_substitute(self):
        symbols = UNIVERSES["momentum"]
        signals = PortfolioSignals("momentum")
        for index in range(1, 20):
            frame = {symbol: bar(100) for symbol in symbols}
            self.assertIsNone(
                signals.close(index * STEP, frame, active=False, enabled=True)
            )
        frame = {symbol: bar(100) for symbol in symbols}
        frame["SOL_USDT"] = bar(102)
        decision = signals.close(20 * STEP, frame, active=False, enabled=True)
        self.assertEqual(
            decision.notionals, {"SOL_USDT": D(1000), "BTC_USDT": D(-1000)}
        )
        self.assertIsNone(signals.close(19 * STEP, frame, active=False, enabled=True))
        frame.pop("ETH_USDT")
        self.assertIsNone(signals.close(21 * STEP, frame, active=True, enabled=True))
        frame["ETH_USDT"] = bar(100)
        self.assertIsNone(signals.close(24 * STEP, frame, active=True, enabled=True))

    def test_pair_fill_preflight_and_cutoff(self):
        symbols = UNIVERSES["pairs"]
        contracts = {
            symbol: Contract(D(1), D(1), D(1000), D("0.00075")) for symbol in symbols
        }
        portfolio = CandlePortfolio(contracts, D(0))
        signal = Signal(
            dict(zip(symbols, (D(1000), D(-1000)), strict=True)), "Pair entry"
        )
        self.assertFalse(portfolio.apply(900, {symbols[0]: bar(100)}, signal))
        self.assertEqual(portfolio.open, {})
        self.assertTrue(
            portfolio.apply(1800, {symbol: bar(100) for symbol in symbols}, signal)
        )
        self.assertEqual(
            [position.opened for position in portfolio.open.values()], [1800, 1800]
        )
        portfolio.apply(
            2700, {symbol: bar(100) for symbol in symbols}, Signal({}, "Exit")
        )
        self.assertEqual(sum(D(row["net"]) for row in portfolio.trades), D(-3))


class TestPortfolioFunding(unittest.IsolatedAsyncioTestCase):
    async def test_late_publication_does_not_charge_position_opened_at_boundary(self):
        start = 864_000
        due = start + STEP
        end = start + 4 * STEP
        gate = AsyncMock()
        gate.contract.return_value = {
            "quanto_multiplier": "1",
            "order_size_min": "1",
            "order_size_max": "1000",
            "taker_fee_rate": "0",
            "order_price_round": "1",
            "funding_interval": 28_800,
        }
        gate.funding.return_value = [
            {"t": due + 4, "r": "0.001"},
            {"t": due + STEP + 3, "r": "0.002"},
        ]
        gate.historical_candles.return_value = [
            {"t": timestamp, "v": "1", **dict.fromkeys("ohlc", "100")}
            for timestamp in range(start, end, STEP)
        ]
        contract, bars, settlements = await load_history(gate, "BTC_USDT", start, end)
        self.assertEqual(
            settlements, {due: (D("0.001"), D(100)), due + STEP: (D("0.002"), D(100))}
        )

        entry = Signal({"BTC_USDT": D(1000), "ETH_USDT": D(-1000)}, "Pair entry")
        data = {
            "BTC_USDT": (contract, bars, settlements),
            "ETH_USDT": (contract, bars, {}),
        }
        with patch.object(
            PortfolioSignals,
            "close",
            side_effect=lambda t, *args, **kwargs: entry if t == due else None,
        ):
            result = simulate_portfolio("pairs", data, start, end, D(0))
        btc, eth = result["trades"]
        self.assertEqual((btc["symbol"], D(btc["funding"])), ("BTC_USDT", D(-2)))
        self.assertEqual((eth["symbol"], D(eth["funding"])), ("ETH_USDT", D(0)))


class TestShadowLedger(unittest.TestCase):
    def test_momentum_preserves_hedge_when_replacement_has_insufficient_depth(self):
        now = 2_000_000
        book = {
            symbol: {
                "bid": "100",
                "ask": "100",
                "bid_size": "50",
                "ask_size": "50",
                "quote_at": now,
                "quote_source": "WebSocket",
                "ticker_at": now,
                "mark": "100",
            }
            for symbol in UNIVERSES["momentum"]
        }
        with tempfile.TemporaryDirectory() as directory:
            store = ShadowStore(Path(directory) / "state.sqlite3")
            run = ShadowRun("momentum", book, store, clock=lambda: now)
            run.specs = {symbol: Contract(D(1), D(1), D(1000), D(0)) for symbol in book}
            run.fees = {symbol: FeeSnapshot(D(0), D(0), now) for symbol in book}
            run.fill("BTC_USDT", D(-10), D(100), now, "opening")
            run.fill("ETH_USDT", D(10), D(100), now, "opening")
            move = Signal({"SOL_USDT": D(1000), "BTC_USDT": D(-1000)}, "Rebalance")
            book["SOL_USDT"]["ask_size"] = "2"
            run.execute(move, now)
            self.assertEqual(len(run.ledger.fills), 2)
            self.assertEqual(
                run.ledger.quantity, {"BTC_USDT": D(-10), "ETH_USDT": D(10)}
            )

            book["SOL_USDT"]["ask_size"] = "50"
            run.execute(move, now)
            self.assertEqual(
                run.ledger.quantity,
                {"BTC_USDT": D(-10), "ETH_USDT": D(0), "SOL_USDT": D(10)},
            )
            self.assertEqual(run.ledger.fills[-2].symbol, "ETH_USDT")
            self.assertEqual(run.ledger.fills[-1].symbol, "SOL_USDT")

            reverse = Signal({"SOL_USDT": D(-1000), "BTC_USDT": D(1000)}, "Reverse")
            book["SOL_USDT"]["bid_size"] = "19"
            run.execute(reverse, now)
            self.assertEqual(len(run.ledger.fills), 4)

            book["BTC_USDT"]["ask_size"] = "1"
            run.execute(Signal({}, "Exit"), now)
            self.assertTrue(run.flatten_unhedged)
            run.manage_unhedged(now)
            self.assertEqual(run.hedge_remaining, ("BTC_USDT", D(9)))
            self.assertFalse(run.ledger.quantity["SOL_USDT"])
            book["BTC_USDT"].update(ask_size="50", quote_at=now + 1)
            run.manage_unhedged(now + 1)
            self.assertFalse(any(run.ledger.quantity.values()))
            self.assertIsNone(run.hedge_remaining)

    def test_costs_at_original_boundary_and_rebuild_journal_after_restart(self):
        ledger = Ledger()
        ledger.fill(
            Fill("BTC_USDT", 1000, D(2), D(100), D("-0.0001"), 900, "maker", "pair")
        )
        ledger.fill(
            Fill("ETH_USDT", 1200, D(-4), D(50), D("0.0005"), 900, "taker", "pair")
        )
        ledger.fill(
            Fill("BTC_USDT", 2001, D(-2), D(110), D("0.0005"), 900, "taker", "pair")
        )
        self.assertEqual(ledger.settle("BTC_USDT", 2, D("0.001"), D(105)), D("-0.210"))
        self.assertEqual(ledger.settle("ETH_USDT", 2, D("0.002"), D(51)), D("0.408"))
        self.assertIsNone(ledger.settle("ETH_USDT", 2, D("0.002"), D(51)))
        totals = ledger.totals({"ETH_USDT": D(50)})
        self.assertEqual(totals["commission"], D("0.19"))
        self.assertEqual(totals["funding"], D("0.198"))
        self.assertEqual(totals["net"], D("20.008"))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.sqlite3"
            store = ShadowStore(path)
            store.append(
                {
                    "id": "abc",
                    "started": 100,
                    "state": "running",
                    "positions": [{"quantity": D("2.5")}],
                },
                "fill",
                ledger.fills[0].wire(),
            )
            reopened = ShadowStore(path)
            snapshot = reopened.runs()[0]
            self.assertEqual(snapshot["state"], "interrupted")
            self.assertEqual(snapshot["positions"][0]["quantity"], "2.5")
            events = reopened.events("abc")
            self.assertEqual(
                [event["kind"] for event in events], ["fill", "interrupted"]
            )
            self.assertEqual(reopened.events("abc", events[0]["seq"]), [events[1]])

    def test_missing_fee_pauses_and_partial_hedge_cannot_reuse_visible_depth(self):
        now = 2_000_000
        with (
            tempfile.TemporaryDirectory() as directory,
            patch("gate_dashboard.shadow.current_ms", return_value=now),
        ):
            store = ShadowStore(Path(directory) / "state.sqlite3")
            book = {
                "BTC_USDT": {
                    "bid": "100",
                    "ask": "101",
                    "bid_size": "10",
                    "ask_size": "10",
                    "quote_at": now,
                    "quote_source": "WebSocket",
                    "ticker_at": now,
                    "mark": "100",
                },
                "ETH_USDT": {
                    "bid": "50",
                    "ask": "51",
                    "bid_size": "1",
                    "ask_size": "10",
                    "quote_at": now,
                    "quote_source": "WebSocket",
                    "ticker_at": now,
                    "mark": "50",
                },
            }
            run = ShadowRun("pairs", book, store)
            for symbol in book:
                run.specs[symbol] = Contract(D(1), D(1), D(1000), D("0.00075"))
                run.funding_next[symbol] = 3600
            self.assertIn("Missing fresh account fee rate", run.coverage(now))
            run.fees = {
                symbol: FeeSnapshot(D("-0.0001"), D("0.00075"), now) for symbol in book
            }
            run.resting = Resting(
                "BTC_USDT",
                D(2),
                D(100),
                now - 2000,
                now + 60_000,
                "pair",
                "ETH_USDT",
                D(2),
            )
            run.on_trade(
                {
                    "contract": "BTC_USDT",
                    "id": 7,
                    "create_time_ms": now - 100,
                    "price": "99",
                    "size": "-2",
                }
            )
            self.assertEqual(run.ledger.quantity, {"BTC_USDT": D(2), "ETH_USDT": D(-1)})
            self.assertEqual(run.hedge_remaining, ("ETH_USDT", D(-3)))
            self.assertEqual(run.state, "degraded")
            run.manage_unhedged(now + 100)
            self.assertEqual(len(run.ledger.fills), 2)
            run.manage_unhedged(now + 6000)
            self.assertIn("unconfirmed simulated exposure", run.reason)
            self.assertTrue(json.dumps(store.events(run.id)))


class TestShadowFunding(unittest.IsolatedAsyncioTestCase):
    async def test_refreshes_schedule_and_detects_settlement_earlier_than_forecast(
        self,
    ):
        due = 3600
        now = (due - STEP) * 1000
        with tempfile.TemporaryDirectory() as directory:
            store = ShadowStore(Path(directory) / "state.sqlite3")
            book = {
                symbol: {"mark": "100", "ticker_at": now}
                for symbol in UNIVERSES["pairs"]
            }
            run = ShadowRun("pairs", book, store, clock=lambda: now)
            run.funding_next = dict.fromkeys(run.signals.symbols, 2 * due)
            run.funding_interval = dict.fromkeys(run.signals.symbols, 28_800)
            run.fees = {
                symbol: FeeSnapshot(D(0), D(0), now) for symbol in run.signals.symbols
            }
            for symbol, size in (("BTC_USDT", D(2)), ("ETH_USDT", D(-2))):
                run.fill(symbol, size, D(100), now, "pair")

            gate = AsyncMock()
            gate.contract.side_effect = [
                {"funding_next_apply": due, "funding_interval": 3600},
                {"funding_next_apply": 2 * due, "funding_interval": 28_800},
            ]
            await run.refresh_funding_schedule(gate)
            self.assertEqual(run.funding_next, {"BTC_USDT": due, "ETH_USDT": 2 * due})
            self.assertEqual(run.funding_interval["BTC_USDT"], 3600)
            self.assertIsNone(run.coverage(now))

            now = (due + 10) * 1000
            gate.funding.return_value = [{"t": due + 4, "r": "0.001"}]
            gate.historical_candles.side_effect = [
                [{"t": due - STEP, "c": "105"}],
                [],
            ]
            await run.sync_funding(gate)
            self.assertEqual(run.snapshot()["funding_due"], ["ETH_USDT"])
            self.assertIsNone(run.snapshot()["funding"])
            self.assertEqual(run.ledger.funding, {("BTC_USDT", due): D("-0.210")})

            gate.historical_candles.side_effect = None
            gate.historical_candles.return_value = [{"t": due - STEP, "c": "104"}]
            await run.sync_funding(gate)
            await run.sync_funding(gate)
            self.assertEqual(run.snapshot()["funding"], D("-0.002"))
            self.assertEqual(len(run.ledger.funding), 2)
            self.assertEqual(run.snapshot()["funding_due"], [])

    async def test_pending_mark_blocks_entries_and_recovers_original_exposure(self):
        due = 3600
        now = (due + 20) * 1000
        with tempfile.TemporaryDirectory() as directory:
            store = ShadowStore(Path(directory) / "state.sqlite3")
            run = ShadowRun("pairs", {}, store, clock=lambda: now)
            run.fees = {
                symbol: FeeSnapshot(D("-0.0001"), D("0.0005"), now)
                for symbol in run.signals.symbols
            }
            run.funding_next = {"BTC_USDT": due, "ETH_USDT": due}
            run.funding_interval = {"BTC_USDT": 28_800, "ETH_USDT": 28_800}
            for symbol, opened, closed in (
                ("BTC_USDT", due - 3, due + 1),
                ("ETH_USDT", due - 3, due - 1),
            ):
                for timestamp, quantity in ((opened, D(2)), (closed, D(-2))):
                    run.fill(symbol, quantity, D(100), timestamp * 1000, "pair")
            gate = AsyncMock()
            gate.funding.return_value = [{"t": due + 5, "r": "0.001"}]
            gate.historical_candles.return_value = []

            await run.sync_funding(gate)
            snapshot = run.snapshot()
            self.assertEqual(snapshot["funding_due"], ["BTC_USDT"])
            self.assertEqual(run.coverage(now), "Awaiting settled funding for BTC_USDT")
            self.assertIsNone(snapshot["net"])
            self.assertIsNone(snapshot["equity"])
            legs = {row["symbol"]: row for row in snapshot["positions"]}
            self.assertIsNone(legs["BTC_USDT"]["funding"])
            self.assertEqual(legs["ETH_USDT"]["funding"], D(0))

            gate.historical_candles.return_value = [{"t": due - STEP, "c": "105"}]
            await run.sync_funding(gate)
            await run.sync_funding(gate)
            self.assertIsNone(run.coverage(now))
            self.assertEqual(run.snapshot()["funding"], D("-0.210"))
            entries = [
                event["payload"]
                for event in store.events(run.id)
                if event["kind"] == "funding"
                and event["payload"]["symbol"] == "BTC_USDT"
            ]
            (entry,) = entries
            self.assertEqual((entry["due"], entry["settled"]), (due, due + 5))


class TestMarketTape(unittest.IsolatedAsyncioTestCase):
    async def test_recorded_maker_fill_and_taker_hedge_replay_costs(self):
        import asyncio

        from gate_dashboard.shadow_replay import replay
        from gate_dashboard.tape import MarketTape

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            tape = MarketTape(path)
            tape.closing = True
            self.assertFalse(tape.info()["complete"])
            tape.closing = False
            running = asyncio.create_task(tape.capture())
            seen = 2_000_000

            def push(kind, **fields):
                tape.record({"kind": kind, "seen": seen, "payload": fields})

            push("start", strategy="pairs")
            for symbol, bid, ask in (
                ("BTC_USDT", "100", "101"),
                ("ETH_USDT", "50", "51"),
            ):
                push(
                    "setup",
                    symbol=symbol,
                    contract={
                        "funding_next_apply": 3600,
                        "quanto_multiplier": "1",
                        "order_size_min": "1",
                        "order_size_max": "1000",
                        "taker_fee_rate": "0.00075",
                    },
                )
                push(
                    "fees",
                    symbol=symbol,
                    maker="-0.0001",
                    taker="0.00075",
                    observed=seen,
                )
                push(
                    "market",
                    symbol=symbol,
                    bid=bid,
                    ask=ask,
                    bid_size="100",
                    ask_size="100",
                    quote_at=seen,
                    quote_source="WebSocket",
                    ticker_at=seen,
                    mark=bid,
                )
            push(
                "signal",
                group="97e233c452bd",
                targets={"BTC_USDT": "205", "ETH_USDT": "-200"},
                score=-2.5,
                reason="Pair entry",
            )
            seen += 1000
            push(
                "trade",
                contract="BTC_USDT",
                id=7,
                create_time_ms=seen,
                size="-2",
                price="99",
            )
            seen = 3_600_012
            push("funding_schedule", symbol="ETH_USDT", next=7200, interval=3600)
            push("funding_unpriced", symbol="ETH_USDT", due=3600)
            push(
                "funding",
                symbol="ETH_USDT",
                due=3600,
                settled=3600,
                rate="0.002",
                mark="50",
                next=7200,
            )
            push(
                "funding",
                symbol="BTC_USDT",
                due=3600,
                settled=3600,
                rate="0.001",
                mark="100",
                next=7200,
            )
            push("stop")
            tape.closing = True
            await running
            self.assertTrue(tape.info()["complete"])
            result = replay(path)
            self.assertTrue(result["stopped_on_tape"])
            self.assertEqual(
                [fill["side"] for fill in result["fills"]], ["maker", "taker"]
            )
            self.assertEqual(
                [fill["quantity"] for fill in result["fills"]], [D(2), D(-4)]
            )
            self.assertEqual(
                {fill["group"] for fill in result["fills"]}, {"97e233c452bd"}
            )
            self.assertEqual(result["snapshot"]["commission"], D("0.13"))
            self.assertEqual(result["snapshot"]["funding"], D("0.2"))
            self.assertEqual(result["snapshot"]["funding_due"], [])
