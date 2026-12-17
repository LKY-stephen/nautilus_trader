"""Drive the shared feed with a controlled clock and public venue fixtures."""

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from gate_dashboard.option_feed import GateOptionWindow
from gate_dashboard.pair_feed import PairPublisher, read_status, serve
from gate_dashboard.service import Dashboard, create_app
from gate_dashboard.testnet_journal import JournalConflict, exclusive_lease
from gate_dashboard.tests.test_option_feed import (
    DAY,
    NS,
    contracts,
    messages,
    observation,
)


def venue(request: httpx.Request) -> httpx.Response:
    params = request.url.params
    if request.url.path.endswith("/candlesticks"):
        close = "59999.9" if params["contract"] == "BTC_USDT" else "1500.10"
        row = {"t": int(params["from"]), **dict.fromkeys("ohlc", close), "v": 10}
        return httpx.Response(200, json=[row])
    symbol = params["symbol"]
    start = int(params["startTime"])

    if request.url.path.endswith("/klines"):
        close = "60000" if symbol == "BTCUSDT" else "1501"
        if start % 86400000 == 0:
            close = "60100" if symbol == "BTCUSDT" else "1502"
        return httpx.Response(200, json=[[start, *([close] * 4), 20, start + 299999]])

    if request.url.path.endswith("/fundingRate"):
        times = range(start + 10000, int(params["endTime"]), 28800000)

        return httpx.Response(
            200,
            json=[
                {
                    "symbol": symbol,
                    "fundingTime": t + 1,
                    "markPrice": "1.23",
                    "fundingRate": "-0.0001" if symbol == "ETHUSDT" else "0.0001",
                }
                for t in times
            ],
        )
    raise AssertionError(request.url)


class TestPairFeed(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.clock = self.enterContext(patch("gate_dashboard.pair_feed.time"))
        self.clock.time.return_value = DAY + 3
        self.clock.time_ns.side_effect = lambda: self.clock.time() * NS
        self.enterContext(
            patch(
                "gate_dashboard.pair_markets.current_ms",
                side_effect=lambda: self.clock.time() * 1000,
            )
        )
        self.client = await self.enterAsyncContext(
            httpx.AsyncClient(transport=httpx.MockTransport(venue))
        )

    async def test_single_writer_starts_capture_before_midnight_and_publishes_after(
        self,
    ) -> None:
        with (
            exclusive_lease(self.folder / "publisher.sqlite3", "busy"),
            self.assertRaises(JournalConflict),
        ):
            await serve(self.folder, accept_ticker_time=True)
        self.clock.time.return_value = DAY - 90
        done = asyncio.Event()
        options = self.folder / "2026-07-01.options.json"

        async def capture(client, day):
            self.assertEqual(day, DAY)
            self.assertEqual(client, self.client)
            self.assertLess(self.clock.time(), DAY)
            self.assertFalse(options.exists())
            window = GateOptionWindow(day, contracts())

            for spec in contracts():
                book, ticker = messages(spec)
                window.observe("options.book_ticker", book, DAY - 2, (DAY - 1) * NS)
                window.observe("options.contract_tickers", ticker, DAY - 1, DAY * NS)
            self.clock.time.return_value = DAY + 3
            return window.snapshot()

        async def sleep(seconds):
            if options.exists():
                done.set()
            await asyncio.sleep(0)

        publisher = PairPublisher(self.client, self.folder, accept_ticker_time=True)
        with (
            patch(
                "gate_dashboard.pair_feed.capture_options", side_effect=capture
            ) as collect,
            patch("gate_dashboard.pair_feed.asyncio", wraps=asyncio) as scheduler,
        ):
            scheduler.sleep.side_effect = sleep
            task = asyncio.create_task(publisher.run())
            try:
                await asyncio.wait_for(done.wait(), timeout=2)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            collect.assert_awaited_once()
        self.assertEqual(
            json.loads(options.read_bytes())["greek_clock"], "ticker_publication"
        )
        self.assertEqual(read_status(self.folder)["next_settlement"], DAY + 300)
        await PairPublisher(self.client, self.folder).tick()
        self.assertEqual(read_status(self.folder)["greek_clock"], "ticker_publication")

    async def test_future_receipt_cannot_publish_a_signal_before_it_arrives(
        self,
    ) -> None:
        publisher = PairPublisher(self.client, self.folder)
        publisher.stage_native(
            DAY, [observation(s, ts_init=(DAY + 10) * NS) for s in contracts()]
        )
        with self.assertLogs("gate_dashboard.pair_feed", "WARNING"):
            await publisher.tick()
        options = self.folder / "2026-07-01.options.json"
        self.assertFalse(options.exists())
        self.clock.time.return_value = DAY + 10
        await publisher.tick()
        self.assertTrue(options.is_file())

    async def test_partial_or_wrong_day_settlement_blocks_the_cursor(self) -> None:
        self.clock.time.return_value = DAY + 310
        path = self.folder / "2026-07-01.settlement.json"
        prices = {"BTCUSDT": "60000", "ETHUSDT": "1501"}

        for row in (
            {"time": DAY, "fill": prices, "cash": {"BTCUSDT": "0"}},
            {"time": DAY, "fill": prices, "cash": {**prices, "ETHUSDT": "NaN"}},
            {"time": DAY - 86400, "fill": prices, "cash": prices},
        ):
            path.write_text(json.dumps(row))
            with self.assertLogs("gate_dashboard.pair_feed", "WARNING"):
                await PairPublisher(self.client, self.folder).tick()
            status = read_status(self.folder)
            self.assertIn("settlement", status["errors"])
            self.assertEqual(status["next_settlement"], DAY + 300)
            self.assertEqual(json.loads(path.read_bytes()), row)

    async def test_first_interrupted_request_preserves_its_settlement_day(self) -> None:
        self.clock.time.return_value = DAY + 330
        with (
            patch(
                "gate_dashboard.pair_feed.settlement",
                side_effect=asyncio.CancelledError,
            ),
            self.assertRaises(asyncio.CancelledError),
        ):
            await PairPublisher(self.client, self.folder).tick()
        self.clock.time.return_value += 86400
        await PairPublisher(self.client, self.folder).tick()
        self.assertTrue((self.folder / "2026-07-01.settlement.json").is_file())

    async def test_restart_after_gate_outage_reuses_the_captured_chain(self) -> None:
        def outage(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/candlesticks"):
                return httpx.Response(503)
            return venue(request)

        async with httpx.AsyncClient(transport=httpx.MockTransport(outage)) as http:
            publisher = PairPublisher(http, self.folder)
            publisher.stage_native(DAY, [observation(s) for s in contracts()])
            with self.assertLogs("gate_dashboard.pair_feed", "WARNING"):
                await publisher.tick()
        path = self.folder / "2026-07-01.options.json"
        self.assertFalse(path.exists())
        funding = self.folder / "2026-07-01.funding.json"
        original = funding.read_bytes()
        self.clock.time.return_value = DAY + 8
        await PairPublisher(self.client, self.folder).tick()
        self.assertTrue(path.exists())
        signal = json.loads(path.read_bytes())
        self.assertEqual(signal["reference"], json.loads(original)["reference"])
        self.assertEqual(signal["options"][0]["greeks_receipt_ns"], (DAY + 1) * NS)
        self.assertEqual(funding.read_bytes(), original)
        self.assertFalse(read_status(self.folder)["errors"])
        self.assertFalse(list(self.folder.glob("*pending*")))

    async def test_signal_timeout_cannot_block_the_other_venue(self) -> None:
        for endpoint, delayed, ready, error in (
            ("/candlesticks", "options", "funding", "Gate transport unavailable"),
            ("/fundingRate", "funding", "options", "Venue timed out"),
        ):
            with self.subTest(endpoint=endpoint), tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp)
                self.clock.time.return_value = DAY + 296

                async def timeout(request, endpoint=endpoint):
                    if (
                        request.url.path.endswith(endpoint)
                        and self.clock.time() < DAY + 300
                    ):
                        await asyncio.sleep(0)
                        self.clock.time.return_value += 6
                        raise httpx.ReadTimeout("Venue timed out")
                    return venue(request)

                transport = httpx.MockTransport(timeout)
                async with httpx.AsyncClient(transport=transport) as client:
                    publisher = PairPublisher(client, folder)
                    publisher.stage_native(DAY, [observation(s) for s in contracts()])
                    with self.assertLogs("gate_dashboard.pair_feed", "WARNING"):
                        await publisher.tick()

                status = read_status(folder)
                self.assertEqual(status["last"], {ready: DAY, "settlement": DAY})
                self.assertEqual(status["errors"], {delayed: error})
                self.assertTrue((folder / f"2026-07-01.{ready}.json").is_file())
                self.assertFalse((folder / f"2026-07-01.{delayed}.json").exists())

    async def test_first_binance_request_waits_for_the_midnight_capture(self) -> None:
        self.clock.time.return_value = DAY - 90
        observed, close = asyncio.Event(), asyncio.Event()
        overdue = self.folder / "2026-06-30.settlement.json"

        async def stream(names):
            for spec in contracts():
                book, ticker = messages(spec)
                yield "options.book_ticker", book, DAY - 2, (DAY - 1) * NS
                yield "options.contract_tickers", ticker, DAY - 1, DAY * NS
            observed.set()
            await close.wait()

        async def advance(seconds):
            await observed.wait()

            if self.clock.time() < DAY:
                self.clock.time.return_value = DAY
            else:
                # The stream is still open on the first tick after midnight.
                self.assertTrue(overdue.is_file())
                self.clock.time.return_value = DAY + 3
                close.set()
            await asyncio.sleep(0)

        def interrupt(request):
            if request.url.path.endswith("/options/contracts"):
                asset = request.url.params["underlying"]
                specs = [s for s in contracts() if s["underlying"] == asset]
                return httpx.Response(200, json=specs)

            if request.url.path.endswith("/klines"):
                if self.clock.time() < DAY:
                    return httpx.Response(503)

                if int(request.url.params["startTime"]) == (DAY - 300) * 1000:
                    raise asyncio.CancelledError
            return venue(request)

        async with httpx.AsyncClient(transport=httpx.MockTransport(interrupt)) as http:
            publisher = PairPublisher(http, self.folder, accept_ticker_time=True)
            with (
                patch("gate_dashboard.option_feed.option_messages", stream),
                patch("gate_dashboard.option_feed.time", self.clock),
                patch("gate_dashboard.pair_feed.asyncio", wraps=asyncio) as scheduler,
                self.assertLogs("gate_dashboard.pair_feed", "WARNING"),
                self.assertRaises(asyncio.CancelledError),
            ):
                scheduler.sleep.side_effect = advance
                await asyncio.wait_for(publisher.run(), timeout=2)

        self.assertTrue((self.folder / "2026-07-01.options.pending.json").is_file())
        self.clock.time.return_value = DAY + 4
        await PairPublisher(self.client, self.folder, accept_ticker_time=True).tick()
        self.assertTrue((self.folder / "2026-07-01.options.json").is_file())
        self.assertTrue((self.folder / "2026-07-01.funding.json").is_file())
        self.assertFalse(read_status(self.folder)["errors"])

    async def test_cancelled_public_capture_requires_opt_in_after_restart(self) -> None:
        self.clock.time.return_value = DAY - 90
        window = GateOptionWindow(DAY, contracts())

        for spec in contracts():
            book, ticker = messages(spec)
            del ticker["delta"]
            window.observe("options.book_ticker", book, DAY - 2, (DAY - 1) * NS)
            window.observe("options.contract_tickers", ticker, DAY - 1, DAY * NS)

        async def captured(client, day):
            if self.clock.time() == DAY - 90:
                self.clock.time.return_value += 3
                raise ValueError("Temporary listing failure")
            self.clock.time.return_value = DAY + 3
            return window.snapshot()

        def interrupt(request):
            if request.url.path.endswith("/candlesticks"):
                raise asyncio.CancelledError
            return venue(request)

        async def yield_once(seconds):
            await asyncio.sleep(0)

        async with httpx.AsyncClient(transport=httpx.MockTransport(interrupt)) as http:
            publisher = PairPublisher(http, self.folder, accept_ticker_time=True)
            with (
                patch("gate_dashboard.pair_feed.capture_options", captured),
                patch("gate_dashboard.pair_feed.asyncio", wraps=asyncio) as scheduler,
                self.assertLogs("gate_dashboard.pair_feed", "WARNING"),
                self.assertRaises(asyncio.CancelledError),
            ):
                scheduler.sleep.side_effect = yield_once
                await asyncio.wait_for(publisher.run(), timeout=2)
        path = self.folder / "2026-07-01.options.json"
        self.assertEqual(
            read_status(self.folder)["errors"]["capture"], "Temporary listing failure"
        )
        self.clock.time.return_value = DAY + 6
        with self.assertLogs("gate_dashboard.pair_feed", "WARNING"):
            await PairPublisher(self.client, self.folder).tick()
        self.assertFalse(path.exists())
        self.assertIn(
            "--accept-ticker-time", read_status(self.folder)["errors"]["options"]
        )
        self.assertTrue((self.folder / "2026-07-01.funding.json").is_file())
        await PairPublisher(self.client, self.folder, accept_ticker_time=True).tick()
        self.assertFalse(read_status(self.folder)["errors"])
        signal = json.loads(path.read_bytes())
        self.assertEqual(signal["options"], window.snapshot()["options"])
        self.assertTrue(signal["depth_only"])
        await PairPublisher(self.client, self.folder).tick()
        self.assertTrue(read_status(self.folder)["depth_only"])
        self.assertEqual(read_status(self.folder)["greek_clock"], "ticker_publication")
        self.assertFalse(list(self.folder.glob("*pending*")))

    async def test_failed_midnight_capture_releases_funding(self) -> None:
        self.clock.time.return_value = DAY - 90
        funding = self.folder / "2026-07-01.funding.json"

        async def fail(client, day):
            self.clock.time.return_value = DAY + 2
            raise ValueError("Incomplete Gate ticker coverage")

        async def advance(seconds):
            if funding.exists():
                raise asyncio.CancelledError
            await asyncio.sleep(0)

        publisher = PairPublisher(self.client, self.folder, accept_ticker_time=True)
        with (
            patch("gate_dashboard.pair_feed.capture_options", fail),
            patch("gate_dashboard.pair_feed.asyncio", wraps=asyncio) as scheduler,
            self.assertLogs("gate_dashboard.pair_feed", "WARNING"),
            self.assertRaises(asyncio.CancelledError),
        ):
            scheduler.sleep.side_effect = advance
            await asyncio.wait_for(publisher.run(), timeout=2)

        self.assertTrue(funding.is_file())
        self.assertFalse((self.folder / "2026-07-01.options.json").exists())
        self.assertIn("coverage", read_status(self.folder)["errors"]["capture"])

    async def test_pending_cleanup_error_does_not_block_settlement(self) -> None:
        self.clock.time.return_value = DAY + 301
        pending = self.folder / "2026-07-01.options.pending.json"
        pending.mkdir()
        publisher = PairPublisher(self.client, self.folder)
        with self.assertLogs("gate_dashboard.pair_feed", "WARNING"):
            await publisher.tick()
        self.assertTrue((self.folder / "2026-07-01.settlement.json").is_file())
        self.assertIn("cleanup", read_status(self.folder)["errors"])
        pending.rmdir()
        await publisher.tick()
        self.assertNotIn("cleanup", read_status(self.folder)["errors"])

    async def test_damaged_pending_capture_expires_without_blocking_settlement(
        self,
    ) -> None:
        publisher = PairPublisher(self.client, self.folder)
        publisher.stage_native(DAY, [observation(s) for s in contracts()])
        pending = self.folder / "2026-07-01.options.pending.json"
        pending.write_bytes(
            pending.read_bytes().replace(b'"ask1_size":"2"', b'"ask1_size":"3"')
        )
        with self.assertLogs("gate_dashboard.pair_feed", "WARNING"):
            await PairPublisher(self.client, self.folder).tick()
        self.assertIn("checksum", read_status(self.folder)["errors"]["options"])
        self.assertTrue((self.folder / "2026-07-01.funding.json").is_file())
        self.clock.time.return_value = DAY + 300
        await PairPublisher(self.client, self.folder).tick()
        self.assertFalse(pending.exists())
        self.assertFalse((self.folder / "2026-07-01.options.json").exists())
        self.assertTrue((self.folder / "2026-07-01.settlement.json").is_file())

    async def test_publish_once_before_and_after_the_utc_print(self) -> None:
        publisher = PairPublisher(self.client, self.folder)
        publisher.stage_native(DAY, [observation(s) for s in contracts()])
        await publisher.tick()
        options = self.folder / "2026-07-01.options.json"
        signal = json.loads(options.read_bytes())
        self.assertEqual(signal["reference"], {"BTCUSDT": "60000", "ETHUSDT": "1501"})
        self.assertEqual(signal["gate_reference"]["BTCUSDT"], "59999.9")
        self.assertEqual(signal["options"][3]["name"], "ETH_USDT-20260708-1500-P")
        funding = json.loads((self.folder / "2026-07-01.funding.json").read_bytes())
        self.assertEqual(funding["reference"], signal["reference"])
        self.assertEqual(len(funding["rates"]), 21)
        settlement = self.folder / "2026-07-01.settlement.json"
        self.assertFalse(settlement.exists())
        self.clock.time.return_value = DAY + 301
        await publisher.tick()
        data = json.loads(settlement.read_bytes())
        self.assertEqual(data["fill"], {"BTCUSDT": "60100", "ETHUSDT": "1502"})
        self.assertEqual(data["cash"], {"BTCUSDT": "0.000369", "ETHUSDT": "-0.000369"})
        dates = [p.stat().st_mtime_ns for p in (options, settlement)]
        await PairPublisher(self.client, self.folder).tick()
        self.assertEqual([p.stat().st_mtime_ns for p in (options, settlement)], dates)

    async def test_incomplete_chain_cannot_lock_flat_or_delay_funding(self) -> None:
        publisher = PairPublisher(self.client, self.folder)
        with self.assertRaises(ValueError):
            publisher.stage_native(DAY, [observation(s) for s in contracts()[:2]])
        with self.assertLogs("gate_dashboard.pair_feed", "WARNING"):
            await publisher.tick()
        self.assertFalse((self.folder / "2026-07-01.options.json").exists())
        self.assertTrue((self.folder / "2026-07-01.funding.json").is_file())
        publisher.stage_native(DAY, [observation(s) for s in contracts()])
        self.clock.time.return_value = DAY + 300
        await publisher.tick()
        self.assertFalse((self.folder / "2026-07-01.options.json").exists())
        self.assertTrue((self.folder / "2026-07-01.settlement.json").is_file())

    async def test_settlement_backlog_survives_restart_without_replaying_entries(
        self,
    ) -> None:
        def outage(request: httpx.Request) -> httpx.Response:
            if request.url.params["symbol"] == "ETHUSDT":
                return httpx.Response(503)
            return venue(request)

        self.clock.time.return_value = DAY + 301
        async with httpx.AsyncClient(transport=httpx.MockTransport(outage)) as client:
            with self.assertLogs("gate_dashboard.pair_feed", "WARNING"):
                await PairPublisher(client, self.folder).tick()
        self.assertFalse(list(self.folder.glob("*.settlement.json")))
        self.clock.time.return_value = DAY + 2 * 86400 + 400
        publisher = PairPublisher(self.client, self.folder)
        for i in (1, 2, 3):
            await publisher.tick()
            self.assertEqual(
                sorted(p.name for p in self.folder.glob("*.settlement.json")),
                [f"2026-07-0{d}.settlement.json" for d in range(1, i + 1)],
            )
        self.assertFalse(list(self.folder.glob("*.funding.json")))
        status = json.loads((self.folder / "pair-status.json").read_bytes())
        self.assertEqual(status["next_settlement"], DAY + 3 * 86400 + 300)
        self.assertFalse(status["errors"])

    async def test_signal_finishing_at_cutoff_is_removed_before_rename(self) -> None:
        def late(request: httpx.Request) -> httpx.Response:
            self.clock.time.return_value = DAY + 300
            return venue(request)

        async with httpx.AsyncClient(transport=httpx.MockTransport(late)) as client:
            publisher = PairPublisher(client, self.folder)
            publisher.stage_native(DAY, [observation(s) for s in contracts()])
            with self.assertLogs("gate_dashboard.pair_feed", "WARNING"):
                await publisher.tick()
        self.assertEqual(
            sorted(p.name for p in self.folder.iterdir()),
            ["2026-07-01.settlement.json", "pair-status.json"],
        )

    async def test_both_signals_keep_the_same_sizing_reference_across_a_restart(
        self,
    ) -> None:
        with self.assertLogs("gate_dashboard.pair_feed", "WARNING"):
            await PairPublisher(self.client, self.folder).tick()

        def changed_prices(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/klines"):
                start = int(request.url.params["startTime"])

                return httpx.Response(
                    200, json=[[start, *["1"] * 4, 1, start + 299999]]
                )
            return venue(request)

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(changed_prices)
        ) as client:
            publisher = PairPublisher(client, self.folder)
            publisher.stage_native(DAY, [observation(s) for s in contracts()])
            await publisher.tick()
        options, funding = [
            json.loads((self.folder / f"2026-07-01.{kind}.json").read_bytes())
            for kind in ("options", "funding")
        ]
        self.assertEqual(options["reference"], funding["reference"])

    async def test_bad_existing_options_do_not_block_funding_or_count_as_published(
        self,
    ) -> None:
        reference = {"BTCUSDT": "60000", "ETHUSDT": "1501"}
        incomplete = {"time": DAY, "gate_reference": reference, "reference": reference}

        for raw in (
            "{",
            json.dumps(incomplete),
            json.dumps(dict(incomplete, options=[{}])),
        ):
            with self.subTest(raw=raw), tempfile.TemporaryDirectory() as folder:
                options = Path(folder) / "2026-07-01.options.json"
                options.write_text(raw)
                await PairPublisher(self.client, Path(folder)).tick()
                status = read_status(Path(folder))
                self.assertEqual(status["last"], {"funding": DAY})
                self.assertIn("options", status["errors"])
                self.assertEqual(options.read_text(), raw)
                self.assertTrue((Path(folder) / "2026-07-01.funding.json").is_file())

    async def test_recheck_existing_files_even_when_both_were_previously_published(
        self,
    ) -> None:
        publisher = PairPublisher(self.client, self.folder)
        publisher.stage_native(DAY, [observation(s) for s in contracts()])
        await publisher.tick()

        for kind, rows in (("funding", "rates"), ("options", "options")):
            path = self.folder / f"2026-07-01.{kind}.json"
            signal = json.loads(path.read_bytes())
            signal[rows].pop()
            path.write_text(json.dumps(signal))
        await PairPublisher(self.client, self.folder).tick()
        status = read_status(self.folder)
        self.assertFalse(status["last"])
        self.assertEqual(set(status["errors"]), {"options", "funding"})

    async def test_overdue_signals_are_reported_without_replaying_yesterday(
        self,
    ) -> None:
        publisher = PairPublisher(self.client, self.folder)
        publisher.stage_native(DAY, [observation(s) for s in contracts()])
        await publisher.tick()
        self.clock.time.return_value = DAY + 86400 + 305
        await PairPublisher(self.client, self.folder).tick()
        status = read_status(self.folder)
        for kind in ("options", "funding"):
            self.assertEqual(status["last"][kind], DAY)
            self.assertIn("00:05", status["errors"][kind])
            self.assertFalse((self.folder / f"2026-07-02.{kind}.json").exists())

    async def test_restored_tickers_require_the_same_book_and_publication_clocks(
        self,
    ) -> None:
        window = GateOptionWindow(DAY, contracts())

        for spec in contracts():
            book, ticker = messages(spec)
            window.observe("options.book_ticker", book, DAY - 2, (DAY - 1) * NS)
            window.observe("options.contract_tickers", ticker, DAY - 1, DAY * NS)
        signal = window.snapshot()
        prices = {"BTCUSDT": "60000", "ETHUSDT": "1501"}
        signal.update(reference=prices, gate_reference=prices)
        path = self.folder / "2026-07-01.options.json"
        original = signal["options"][0]

        for changes in (
            {"greeks_event_ns": DAY * NS},
            {"greeks_event_ns": (DAY - 1) * NS + 1},
            {"quote_receipt_ns": DAY * NS + 1},
            {"quote_event_ns": (DAY - 2) * NS + 1},
            {"quote_event_ns": DAY * NS, "quote_receipt_ns": DAY * NS, "asof": DAY - 1},
            {"delta": "1e-31"},
        ):
            with self.subTest(changes=changes):
                signal["options"][0] = original | changes
                path.write_text(json.dumps(signal))
                await PairPublisher(self.client, self.folder).tick()
                status = read_status(self.folder)
                self.assertIn("options", status["errors"])
                self.assertEqual(status["last"], {"funding": DAY})

    async def test_desk_distinguishes_healthy_stale_and_invalid_publication(
        self,
    ) -> None:
        publisher = PairPublisher(self.client, self.folder)
        publisher.stage_native(DAY, [observation(s) for s in contracts()])
        await publisher.tick()
        status = read_status(self.folder)
        self.assertEqual(status["state"], "running")
        self.assertEqual(status["last"]["options"], DAY)
        self.assertEqual(status["next_settlement"], DAY + 300)
        self.clock.time.return_value += 120
        self.assertEqual(read_status(self.folder)["state"], "stale")
        for raw in ("{broken", "{}", "null", '{"last":{"funding":"bad"}}'):
            (self.folder / "pair-status.json").write_text(raw)
            self.assertEqual(read_status(self.folder)["state"], "unavailable")

    async def test_shadow_api_only_monitors_the_configured_research_feed(self) -> None:
        publisher = PairPublisher(self.client, self.folder)
        publisher.stage_native(DAY, [observation(s) for s in contracts()])
        await publisher.tick()
        with (
            patch.dict(
                os.environ,
                TESTSTRATEGY_BTC_ETH_FEED=str(self.folder),
                GATE_DASHBOARD_STATE=str(self.folder / "state"),
            ),
            patch.object(Dashboard, "reload_credentials"),
        ):
            for accounts_only in (False, True):
                app = create_app(accounts_only=accounts_only)
                async with (
                    app.router.lifespan_context(app),
                    httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app),
                        base_url="http://localhost",
                    ) as browser,
                ):
                    if not accounts_only:
                        async with asyncio.timeout(3):
                            while app.state.dashboard.pair_feed is None:
                                await asyncio.sleep(0.01)
                        self.assertIn('id="pair-feed"', (await browser.get("/")).text)
                    status = (await browser.get("/api/snapshot")).json()["pair_feed"]
                    self.assertEqual(
                        status, None if accounts_only else read_status(self.folder)
                    )
