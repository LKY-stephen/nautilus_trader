"""Test the UTC chain boundary using the same native events as the paper plugins."""

import json
import unittest
from contextlib import aclosing
from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import httpx
from nautilus_trader.model import CryptoOption, OptionGreeks, QuoteTick

from gate_dashboard.gate import GateError, option_messages
from gate_dashboard.instruments import as_price, as_quantity, make_instrument
from gate_dashboard.option_feed import (
    GateOptionWindow,
    capture_options,
    native_snapshot,
    validate_option_rows,
)
from gate_dashboard.products import GateProduct

DAY = 1782864000  # 2026-07-01
NS = 1_000_000_000


def contracts(days: int = 7) -> list[dict]:
    expiry = DAY + days * 86400 + 8 * 3600
    date = datetime.fromtimestamp(expiry, UTC).strftime("%Y%m%d")
    return [
        {
            "name": f"{asset}_USDT-{date}-{strike}-{side}",
            "underlying": f"{asset}_USDT",
            "expiration_time": expiry,
            "strike_price": strike,
            "is_call": side == "C",
            "is_active": True,
            "order_size_min": 1,
            "order_size_max": 100000,
            "order_price_round": "0.10",
            "multiplier": "0.01",
        }
        for asset, strike in (("BTC", "60000"), ("ETH", "1500"))
        for side in ("C", "P")
    ]


def observation(spec: dict, **overrides: object) -> tuple:
    instrument = make_instrument(
        spec, product=GateProduct.OPTIONS, observed_ns=(DAY - 90) * NS
    )

    quote = QuoteTick(
        instrument.id,
        as_price(Decimal(9), 1),
        as_price(Decimal("9.1"), 1),
        as_quantity(Decimal(8)),
        as_quantity(Decimal(2)),
        (DAY - 60) * NS,
        (DAY - 59) * NS,
    )

    values = {
        "instrument_id": instrument.id,
        "delta": 0.25 if spec["is_call"] else -0.25,
        "gamma": 0.03,
        "theta": -0.1,
        "vega": 2.0,
        "mark_iv": 0.5,
        "ts_event": DAY * NS,
        "ts_init": (DAY + 1) * NS,
    }

    return instrument, quote, OptionGreeks(**(values | overrides))


class TestNativeSnapshot(unittest.TestCase):
    def test_midnight_preserves_both_event_and_receipt_times(self) -> None:
        snapshot = native_snapshot(DAY, [observation(s) for s in contracts()])
        self.assertEqual(snapshot["time"], DAY)
        self.assertEqual(len(snapshot["options"]), 4)
        row = snapshot["options"][1]
        self.assertEqual(row["name"], "BTC_USDT-20260708-60000-P")
        self.assertEqual(row["asof"], DAY - 60)
        self.assertEqual((row["bid1_price"], row["ask1_price"]), ("9.0", "9.1"))
        self.assertEqual((row["bid1_size"], row["ask1_size"]), ("8", "2"))
        self.assertEqual(row["delta"], -0.25)
        self.assertEqual(row["mark_iv"], 0.5)
        self.assertEqual(row["quote_event_ns"], (DAY - 60) * NS)
        self.assertEqual(row["quote_receipt_ns"], (DAY - 59) * NS)
        self.assertEqual(row["greeks_event_ns"], DAY * NS)
        self.assertEqual(row["greeks_receipt_ns"], (DAY + 1) * NS)

    def test_both_sides_use_the_instruments_price_and_size_precision(self) -> None:
        data = [observation(s) for s in contracts()]
        instrument, _, greeks = data[0]

        for price_precision, size_precision in ((2, 0), (1, 1)):
            quote = QuoteTick(
                instrument.id,
                as_price(Decimal(9), price_precision),
                as_price(Decimal("9.1"), price_precision),
                as_quantity(Decimal(8), size_precision),
                as_quantity(Decimal(2), size_precision),
                DAY * NS,
                DAY * NS,
            )

            with self.assertRaisesRegex(ValueError, "quote"):
                native_snapshot(DAY, [(instrument, quote, greeks), *data[1:]])

    def test_saved_event_sizes_allow_native_increments_within_quantity_limits(
        self,
    ) -> None:
        data = [observation(s) for s in contracts()]
        instrument, quote, greeks = data[0]
        instrument = CryptoOption.from_dict(
            dict(instrument.to_dict(), size_increment="0.5", size_precision=1)
        )
        quote = QuoteTick.from_dict(
            dict(quote.to_dict(), bid_size="1.5", ask_size="2.5")
        )
        snapshot = native_snapshot(DAY, [(instrument, quote, greeks), *data[1:]])
        rows = snapshot["options"]
        self.assertEqual((rows[0]["bid1_size"], rows[0]["ask1_size"]), ("1.5", "2.5"))

        for field in ("bid1_size", "ask1_size"):
            for size in ("1.00000000000000001", "1e15"):
                changed = [rows[0] | {field: size}, *rows[1:]]
                with (
                    self.subTest(field=field, size=size),
                    self.assertRaises(ValueError),
                ):
                    validate_option_rows(DAY, changed, greek_clock="event")

    def test_refuses_ambiguous_instruments_and_nanosecond_boundary_violations(
        self,
    ) -> None:
        data = [observation(s) for s in contracts()]
        instrument, quote, _ = data[0]

        for items in (
            data[:2],
            data + data[:1],
            [*data[1:], (instrument, quote, data[1][2])],
            [*data[1:], observation(contracts(11)[0])],
        ):
            with self.assertRaises(ValueError):
                native_snapshot(DAY, items)

        for override in (
            {"ts_event": DAY * NS + 1},
            {"ts_event": (DAY - 60) * NS - 1},
            {"ts_init": (DAY + 300) * NS},
            {"ts_init": DAY * NS - 1},
            {"mark_iv": None},
            {"mark_iv": 10.0},
            {"mark_iv": 1e-31},
            {"delta": 1e-31},
            {"delta": -0.01},
        ):
            with self.subTest(override=override), self.assertRaises(ValueError):
                native_snapshot(
                    DAY, [observation(contracts()[0], **override), *data[1:]]
                )

    def test_native_terms_must_match_a_linear_usdt_gate_contract(self) -> None:
        data = [observation(s) for s in contracts()]
        instrument, quote, greeks = data[0]
        for key, value in (
            ("strike_currency", "USD"),
            ("settlement_currency", "BTC"),
            ("is_inverse", True),
            ("size_increment", "5"),
        ):
            changed = CryptoOption.from_dict({**instrument.to_dict(), key: value})
            with self.subTest(key=key), self.assertRaises(ValueError):
                native_snapshot(DAY, [(changed, quote, greeks), *data[1:]])

    def test_rejects_strikes_the_strategy_cannot_distinguish(self) -> None:
        data = [observation(s) for s in contracts()]
        strike = "60000.000000000001"
        spec = dict(
            contracts()[0], strike_price=strike, name=f"BTC_USDT-20260708-{strike}-C"
        )
        extra = observation(spec)
        with self.assertRaises(ValueError):
            native_snapshot(DAY, [*data, extra])

    def test_zero_and_smallest_plugin_delta_keep_their_sign(self) -> None:
        data = [
            observation(s, delta=delta, mark_iv=1e-30)
            for s, delta in zip(contracts(), (0.0, -0.0, 1e-30, -1e-30), strict=True)
        ]
        rows = native_snapshot(DAY, data)["options"]
        self.assertEqual(
            [str(r["delta"]) for r in rows], ["0.0", "-0.0", "1e-30", "-1e-30"]
        )


def messages(spec: dict) -> tuple[dict, dict]:
    book = {
        "s": spec["name"],
        "t": (DAY - 2) * 1000 + 111,
        "b": "9",
        "B": 8,
        "a": "9.1",
        "A": 2,
    }

    ticker = {
        "name": spec["name"],
        "bid1_price": "9.0",
        "ask1_price": "9.1",
        "bid1_size": 8,
        "ask1_size": 2,
        "mark_iv": "0.5",
        "delta": "0.25" if spec["is_call"] else "-0.25",
        "gamma": "0.03",
        "theta": "-0.1",
        "vega": "2.0",
    }

    return book, ticker


class TestGateCollection(unittest.TestCase):
    def test_uncertain_activity_cannot_silently_shift_the_nearest_btc_pair(
        self,
    ) -> None:
        specs = contracts()

        # Losing the ATM call would leave a complete chain at a different BTC strike
        alternate = [
            dict(s, name=s["name"].replace("60000", "61000"), strike_price="61000")
            for s in specs[:2]
        ]
        listings = [*specs, *alternate]
        self.assertEqual(len(GateOptionWindow(DAY, listings).instruments), 6)
        call = listings[0]
        call["is_active"] = False
        self.assertEqual(
            set(GateOptionWindow(DAY, listings).instruments),
            {s["name"] for s in listings[1:]},
        )
        del call["is_active"]
        with self.assertRaisesRegex(ValueError, "is_active"):
            GateOptionWindow(DAY, listings)

        for value in (None, 1, 0, "true", "false"):
            call["is_active"] = value
            with (
                self.subTest(value=value),
                self.assertRaisesRegex(ValueError, "is_active"),
            ):
                GateOptionWindow(DAY, listings)

    def test_duplicate_option_identity_is_rejected_before_activity_filtering(
        self,
    ) -> None:
        specs = contracts()

        for strike in ("60000", "60000.00"):
            inactive = dict(
                specs[0],
                name=f"BTC_USDT-20260708-{strike}-C",
                strike_price=strike,
                is_active=False,
            )

            for first in (False, True):
                listings = [inactive, *specs] if first else [*specs, inactive]
                with (
                    self.subTest(strike=strike, inactive_first=first),
                    self.assertRaisesRegex(ValueError, "Duplicate"),
                ):
                    GateOptionWindow(DAY, listings)

        inactive = dict(contracts(5)[0], is_active=False)
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            GateOptionWindow(DAY, [*specs, inactive, inactive])

    def test_unreadable_ticker_delta_is_excluded_from_an_otherwise_intact_chain(
        self,
    ) -> None:
        specs = [*contracts(), contracts(5)[0]]
        window = GateOptionWindow(DAY, specs)
        for spec in specs:
            book, ticker = messages(spec)
            if spec == specs[-1]:
                ticker["delta"] = "1e-31"
            window.observe("options.book_ticker", book, DAY - 2, (DAY - 1) * NS)
            window.observe("options.contract_tickers", ticker, DAY - 1, DAY * NS)
        self.assertEqual(window.snapshot()["rejected"], 1)

    def test_only_mark_iv_and_delta_are_needed_for_a_full_ticker_signal(self) -> None:
        specs = contracts()
        window = GateOptionWindow(DAY, specs)
        for index, spec in enumerate(specs):
            book, ticker = messages(spec)

            if index == 0:
                for field in ("gamma", "theta", "vega"):
                    del ticker[field]
            elif index == 1:
                ticker.update(gamma=None, theta="NaN", vega="unknown")
            elif index == 2:
                del ticker["vega"]
            window.observe("options.book_ticker", book, DAY - 2, (DAY - 1) * NS)
            window.observe("options.contract_tickers", ticker, DAY - 1, DAY * NS)

        result = window.snapshot()
        self.assertNotIn("depth_only", result)
        self.assertEqual(result["rejected"], 0)
        rows = result["options"]
        self.assertEqual([r["delta"] for r in rows], [0.25, -0.25, 0.25, -0.25])
        self.assertEqual(rows[0]["mark_iv"], 0.5)
        self.assertEqual(rows[0]["greeks_receipt_ns"], DAY * NS)
        _, _, greeks = window.pairs[specs[-1]["name"]]
        self.assertIsInstance(greeks, OptionGreeks)
        self.assertEqual((greeks.gamma, greeks.theta, greeks.vega), (0.03, -0.1, 2.0))

    def test_absent_delta_keeps_the_whole_chain_for_depth_only(self) -> None:
        specs = contracts()
        window = GateOptionWindow(DAY, specs)
        for index, spec in enumerate(specs):
            book, ticker = messages(spec)
            if index == 0:
                del ticker["delta"]
            window.observe("options.book_ticker", book, DAY - 2, (DAY - 1) * NS)
            window.observe("options.contract_tickers", ticker, DAY - 1, DAY * NS)

        result = json.loads(json.dumps(window.snapshot()), parse_float=str)
        self.assertIs(result["depth_only"], True)
        self.assertEqual(result["rejected"], 0)
        self.assertEqual(result["greek_clock"], "ticker_publication")
        rows = result["options"]
        self.assertEqual([r["name"] for r in rows], [s["name"] for s in specs])
        self.assertNotIn("delta", rows[0])
        self.assertEqual(rows[1]["delta"], "-0.25")
        self.assertEqual(rows[0]["mark_iv"], "0.5")
        self.assertEqual(rows[0]["quote_event_ns"], (DAY - 2) * NS + 111_000_000)
        self.assertEqual(rows[0]["quote_receipt_ns"], (DAY - 1) * NS)
        self.assertEqual(rows[0]["greeks_event_ns"], (DAY - 1) * NS)
        self.assertEqual(rows[0]["greeks_receipt_ns"], DAY * NS)
        validate_option_rows(
            DAY, rows, greek_clock="ticker_publication", require_delta=False
        )
        with self.assertRaises(ValueError):
            validate_option_rows(DAY, rows, greek_clock="ticker_publication")
        with self.assertRaises(ValueError):
            native_snapshot(DAY, window.pairs.values())

        for bad in (None, "NaN", "?", "-0.01", "1.0001", "1e-31"):
            rows[0]["delta"] = bad
            with self.subTest(delta=bad), self.assertRaises(ValueError):
                validate_option_rows(
                    DAY, rows, greek_clock="ticker_publication", require_delta=False
                )

    def test_saved_tickers_require_whole_bid_and_ask_contracts(self) -> None:
        for depth_only in (False, True):
            window = GateOptionWindow(DAY, contracts())

            for spec in contracts():
                book, ticker = messages(spec)
                if depth_only:
                    del ticker["delta"]
                window.observe("options.book_ticker", book, DAY - 2, (DAY - 1) * NS)
                window.observe("options.contract_tickers", ticker, DAY - 1, DAY * NS)

            saved = json.loads(json.dumps(window.snapshot()), parse_float=str)
            rows = saved["options"]
            rows[0].update(bid1_size="8.00", ask1_size="2.0")
            validate_option_rows(
                DAY,
                rows,
                greek_clock=saved["greek_clock"],
                require_delta=not depth_only,
            )

            for field in ("bid1_size", "ask1_size"):
                for size in ("1.5", "2.00000000000000000000000000001"):
                    changed = [rows[0] | {field: size}, *rows[1:]]
                    with (
                        self.subTest(depth_only=depth_only, field=field, size=size),
                        self.assertRaises(ValueError),
                    ):
                        validate_option_rows(
                            DAY,
                            changed,
                            greek_clock=saved["greek_clock"],
                            require_delta=not depth_only,
                        )

    def test_saved_prices_must_be_representable_for_both_clocks(self) -> None:
        window = GateOptionWindow(DAY, contracts())

        for spec in contracts():
            book, ticker = messages(spec)
            window.observe("options.book_ticker", book, DAY - 2, (DAY - 1) * NS)
            window.observe("options.contract_tickers", ticker, DAY - 1, DAY * NS)

        rows = window.snapshot()["options"]
        rows[0].update(
            bid1_price="0.00000000000000010", ask1_price="9.00000000000000010"
        )

        for clock in ("ticker_publication", "event"):
            validate_option_rows(DAY, rows, greek_clock=clock)
            for field, price in (
                ("bid1_price", "0.00000000000000001"),
                ("bid1_price", "8.00000000000000001"),
                ("ask1_price", "9.00000000000000001"),
                ("ask1_price", "1e15"),
            ):
                changed = [rows[0] | {field: price}, *rows[1:]]
                with (
                    self.subTest(clock=clock, field=field, price=price),
                    self.assertRaises(ValueError),
                ):
                    validate_option_rows(DAY, changed, greek_clock=clock)

    def test_exchange_publication_clock_requires_matching_timestamped_book(
        self,
    ) -> None:
        window = GateOptionWindow(DAY, contracts())

        for spec in contracts():
            book, ticker = messages(spec)
            window.observe(
                "options.book_ticker", book, DAY - 2, (DAY - 2) * NS + 120_000_000
            )
            window.observe(
                "options.contract_tickers", ticker, DAY - 1, (DAY - 1) * NS + 25
            )
        result = window.snapshot()
        self.assertEqual(result["greek_clock"], "ticker_publication")
        self.assertEqual(result["rejected"], 0)
        row = result["options"][0]
        self.assertEqual(row["quote_event_ns"], (DAY - 2) * NS + 111_000_000)
        self.assertEqual(row["greeks_event_ns"], (DAY - 1) * NS)
        self.assertEqual(row["bid1_size"], "8")
        self.assertEqual(row["delta"], 0.25)

    def test_missing_or_mismatched_market_evidence_is_never_a_fresh_quote(self) -> None:
        for problem in (
            "missing",
            "unknown",
            "stale",
            "future",
            "crossed",
            "size",
            "price",
            "side",
            "iv",
            "midnight",
        ):
            window = GateOptionWindow(DAY, contracts())

            for i, spec in enumerate(contracts()):
                book, ticker = messages(spec)
                stamp = DAY - 1

                if i == 0:
                    if problem == "missing":
                        continue

                    if problem == "unknown":
                        book.pop("t")

                    if problem == "stale":
                        book["t"] = (DAY - 60) * 1000 - 1

                    if problem == "future":
                        book["t"] = DAY * 1000 + 1

                    if problem == "crossed":
                        book["a"] = ticker["ask1_price"] = "8"

                    if problem == "size":
                        book["A"] += 1

                    if problem == "price":
                        ticker["bid1_price"] = "8.0"

                    if problem == "side":
                        ticker["delta"] = "-0.2"

                    if problem == "iv":
                        ticker["mark_iv"] = "NaN"

                    if problem == "midnight":
                        stamp = DAY
                window.observe("options.book_ticker", book, DAY - 2, DAY * NS)
                window.observe("options.contract_tickers", ticker, stamp, DAY * NS)
            with self.subTest(problem=problem), self.assertRaises(ValueError):
                window.snapshot()

    def test_rejects_duplicate_listing_or_wrong_expiry(self) -> None:
        items = contracts()
        with self.assertRaises(ValueError):
            GateOptionWindow(DAY, items + items[:1])
        with self.assertRaises(ValueError):
            GateOptionWindow(DAY, contracts(11))
        with self.assertRaises(ValueError):
            GateOptionWindow(DAY, [dict(s, is_active=False) for s in items])
        with self.assertRaises(ValueError):
            GateOptionWindow(
                DAY, [dict(s, expiration_time=s["expiration_time"] + 1) for s in items]
            )

    def test_disjoint_expiries_do_not_form_a_complete_pair(self) -> None:
        items = contracts(3)[:2] + contracts(4)[2:]
        with self.assertRaises(ValueError):
            native_snapshot(DAY, [observation(s) for s in items])


class TestPublicOptionFeed(unittest.IsolatedAsyncioTestCase):
    async def test_wire_subscription_carries_the_two_clocks_without_credentials(
        self,
    ) -> None:
        spec = contracts()[0]
        book, _ = messages(spec)
        socket = AsyncMock()
        update = {"event": "update", "channel": "options.book_ticker", "result": book}

        socket.recv.side_effect = [
            json.dumps({"event": "subscribe", "result": {"status": "success"}}),
            json.dumps({**update, "time": DAY - 1}),
            json.dumps(update),
        ]

        with (
            patch("gate_dashboard.gate.websockets.connect") as connect,
            patch("gate_dashboard.gate.time.time_ns", return_value=DAY * NS),
        ):
            connect.return_value.__aenter__.return_value = socket
            async with aclosing(option_messages([spec["name"]])) as stream:
                self.assertEqual(
                    await anext(stream),
                    ("options.book_ticker", book, DAY - 1, DAY * NS),
                )
                with self.assertRaises(GateError):
                    await anext(stream)
            sent = [json.loads(call.args[0]) for call in socket.send.await_args_list]
            self.assertEqual(
                [m["channel"] for m in sent],
                ["options.book_ticker", "options.contract_tickers"],
            )

            for message in sent:
                self.assertEqual(message["payload"], [spec["name"]])
                self.assertNotIn("auth", message)

    async def test_each_capture_rediscovers_eligible_strikes_and_requires_every_ticker(
        self,
    ) -> None:
        def respond(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.url.path, "/api/v4/options/contracts")
            asset = request.url.params["underlying"]

            return httpx.Response(
                200, json=[r for r in specs + contracts(2) if r["underlying"] == asset]
            )

        async def public(names: tuple[str, ...]):
            self.assertEqual(set(names), {s["name"] for s in specs})
            for spec in specs:
                if incomplete and spec == specs[0]:
                    continue
                book, ticker = messages(spec)
                yield "options.book_ticker", book, DAY - 2, (DAY - 1) * NS
                yield "options.contract_tickers", ticker, DAY - 1, DAY * NS

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
            with patch("gate_dashboard.option_feed.option_messages", public):
                incomplete = False

                for days in (3, 10):
                    specs = contracts(days)
                    result = await capture_options(http, DAY)
                    self.assertEqual(
                        [row["name"] for row in result["options"]],
                        [s["name"] for s in specs],
                    )
                incomplete = True
                with self.assertRaisesRegex(ValueError, "coverage"):
                    await capture_options(http, DAY)
