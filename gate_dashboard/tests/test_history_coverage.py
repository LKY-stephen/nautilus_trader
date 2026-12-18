"""Exercise offline coverage, public repairs and the execution boundary."""

import gzip
import json
import tempfile
import unittest
from argparse import Namespace
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import httpx

from gate_dashboard import backtest_worker
from gate_dashboard.execution import (
    Contract,
    MarketBar,
    Signal,
    TargetStudy,
    market_data,
    replay_targets,
)
from gate_dashboard.gate import GateError, GateRateLimit, GateRest
from gate_dashboard.history import MissingHistory, WindowChange, open_history
from gate_dashboard.repair_history import (
    BLOCK,
    PAGE,
    repair_candles,
    repair_contract_size,
    repair_funding,
)
from gate_dashboard.strategy_imports import BacktestRequest
from gate_dashboard.strategy_uploads import UploadStore

SYMBOL = "BTC_USDT"
PRICE = Decimal("100.000000000000000001")
SPEC = {
    "name": SYMBOL,
    "order_size_min": "1",
    "order_size_max": "1000",
    "quanto_multiplier": "1",
    "order_price_round": "0.01",
    "taker_fee_rate": "0",
    "funding_interval": 3600,
}


class TestCoverage(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "history.sqlite3"
        self.archive = self.root / "market"
        self.archive.mkdir()
        (self.archive / "gate.json").write_text(json.dumps([SPEC]), encoding="utf-8")
        self.file = self.archive / "positioning/gate/197001/BTC_USDT.gz"
        self.file.parent.mkdir(parents=True)

    def write_bars(self, times, quiet=()) -> None:
        with gzip.open(self.file, "wt", encoding="utf-8") as stream:
            for t in times:
                if t in quiet:
                    stream.write(f"{t},0,200,203,198,199\n")
                else:
                    stream.write(f"{t},1,{PRICE},101,90,99\n")

    def test_decimal_repair_requires_matching_configuration_and_keeps_pinned_fees(self):
        pinned = {
            **SPEC,
            "order_size_min": 0,
            "enable_decimal": True,
            "create_time": 300,
            "config_change_time": 600,
        }
        (self.archive / "gate.json").write_text(json.dumps([pinned]))
        public = {**pinned, "order_size_min": "0.1", "taker_fee_rate": "0.0007"}
        with (
            patch.object(GateRest, "contract") as fetch,
            open_history(self.path, self.archive, 900, 7200) as history,
        ):
            for field, replacement in (
                ("config_change_time", 601),
                ("quanto_multiplier", "2"),
                ("name", "ETH_USDT"),
                ("order_price_round", "0.1"),
            ):
                fetch.return_value = {**public, field: replacement}
                with self.assertRaisesRegex(GateError, "configuration changed"):
                    repair_contract_size(history, SYMBOL)
                self.assertEqual(history.contract(SYMBOL), pinned)
            fetch.return_value = public
            self.assertTrue(repair_contract_size(history, SYMBOL))
        with open_history(
            self.path, self.archive, 900, 7200, local_only=True
        ) as history:
            self.assertFalse(repair_contract_size(history, SYMBOL))
            spec = history.contract(SYMBOL)
            self.assertEqual(spec, {**pinned, "order_size_min": "0.1"})
            self.assertEqual(Contract.historical(spec).minimum, Decimal("0.1"))
            self.assertEqual(history.requests, 0)

    def test_zero_volume_uses_only_a_contiguous_previous_close(self) -> None:
        self.write_bars(range(0, 1800, 300), {600, 900, 1200, 1500})
        flat = MarketBar(PRICE, PRICE, PRICE, PRICE, Decimal(0))
        with open_history(
            self.path, self.archive, 900, 1800, local_only=True
        ) as history:
            self.assertEqual(history.bars(SYMBOL, "15m"), {900: flat})
            self.assertEqual(history.flat_bars, 3)
            prior = history.bars(SYMBOL, "15m", start=0, end=900)[0]
            self.assertEqual((prior.open, prior.close, prior.volume), (99, PRICE, 2))
            self.assertEqual(history.requests, 0)

    def test_no_future_seed_and_no_inference_across_unknown_gap(self) -> None:
        self.write_bars([0, 300, 900], {0, 900})
        with open_history(self.path, self.archive, 0, 1200, local_only=True) as history:
            with self.assertRaisesRegex(MissingHistory, "prior close"):
                history.bars(SYMBOL, end=600)
            with self.assertRaisesRegex(MissingHistory, "prior close"):
                history.bars(SYMBOL, start=900)
            with self.assertRaisesRegex(MissingHistory, "00:10 UTC"):
                history.bars(SYMBOL, start=300)

    def test_sparse_archive_requires_an_independent_matching_total(self) -> None:
        self.write_bars([0, 300, BLOCK])
        path = self.archive / "gate/BTCUSDT.json.gz"
        path.parent.mkdir()
        with gzip.open(path, "wt", encoding="utf-8") as stream:
            json.dump([{"t": 0, "v": 2}, {"t": BLOCK, "v": 2}], stream)
        with open_history(
            self.path, self.archive, 0, 2 * BLOCK, local_only=True
        ) as history:
            self.assertEqual(
                repair_candles(history, SYMBOL, 0, 2 * BLOCK),
                [(BLOCK + 300, 2 * BLOCK)],
            )
        with open_history(
            self.path, self.archive, 0, 2 * BLOCK, local_only=True
        ) as history:
            bars = history.bars(SYMBOL, end=BLOCK)
            self.assertEqual((bars[600].open, bars[600].volume), (PRICE, 0))
            with self.assertRaisesRegex(MissingHistory, "08:05 UTC"):
                history.bars(SYMBOL)

    def test_quiet_start_can_use_the_exact_previous_block_close(self) -> None:
        self.write_bars([BLOCK, BLOCK + 600], {BLOCK, BLOCK + 600})
        path = self.archive / "gate/BTCUSDT.json.gz"
        path.parent.mkdir()
        previous = {"t": 0, "o": "98", "h": "101", "l": "97", "c": "99", "v": 3}
        with gzip.open(path, "wt", encoding="utf-8") as stream:
            json.dump([previous, {**previous, "t": BLOCK, "c": "101"}], stream)

        with open_history(
            self.path, self.archive, BLOCK, BLOCK + 900, local_only=True
        ) as history:
            first = history.bars(SYMBOL, end=BLOCK + 300)[BLOCK]
            self.assertEqual((first.close, first.volume), (Decimal(99), Decimal(0)))
            with self.assertRaisesRegex(MissingHistory, "prior close"):
                history.bars(SYMBOL, start=BLOCK + 600)

    def test_offline_warmup_verifies_the_full_block_before_carrying_a_close(self):
        # The backtest starts at midnight and needs the last two bars of the day.
        midnight = 3 * BLOCK
        start = midnight - 600
        self.write_bars([midnight - BLOCK, start, midnight])
        path = self.archive / "gate/BTCUSDT.json.gz"
        path.parent.mkdir()
        with gzip.open(path, "wt", encoding="utf-8") as stream:
            json.dump(
                [{"t": midnight - BLOCK, "v": "2"}, {"t": midnight, "v": "1"}], stream
            )

        with open_history(
            self.path, self.archive, midnight, midnight + 600, local_only=True
        ) as history:
            bars = history.bars(SYMBOL, start=start, end=midnight + 300)
            self.assertEqual(
                bars[midnight - 300], MarketBar(PRICE, PRICE, PRICE, PRICE, Decimal(0))
            )
            self.assertEqual(history.requests, 0)
            self.assertEqual(history.flat_bars, 1)
            # The second block is incomplete. Its eventual total cannot fill this gap.
            with self.assertRaisesRegex(MissingHistory, "00:05 UTC"):
                history.bars(SYMBOL)
            self.assertIsNone(
                history._db.execute(
                    "SELECT 1 FROM candles WHERE symbol=? AND t=?",
                    (SYMBOL, midnight - 300),
                ).fetchone()
            )

    def test_offline_volume_mismatch_does_not_certify_a_gap(self):
        self.write_bars([0, 600])
        path = self.archive / "gate/BTCUSDT.json.gz"
        path.parent.mkdir()
        with gzip.open(path, "wt", encoding="utf-8") as stream:
            json.dump([{"t": 0, "v": "2.000000000000000001"}], stream)
        with open_history(
            self.path, self.archive, 0, BLOCK, local_only=True
        ) as history:
            with self.assertRaisesRegex(MissingHistory, "00:05 UTC"):
                history.bars(SYMBOL)
            self.assertEqual(history.requests, 0)

    def test_rate_limited_repair_preserves_the_prefix_and_retries_only_the_gap(
        self,
    ) -> None:
        end = PAGE + 300
        calls = []

        def respond(request):
            left, last = (int(request.url.params[k]) for k in ("from", "to"))
            calls.append((left, last))
            if len(calls) == 2:
                return httpx.Response(429, text="Try later")
            return httpx.Response(
                200,
                json=[
                    {"t": t, "o": "99", "h": "101", "l": "90", "c": str(PRICE), "v": 1}
                    for t in range(left, last + 1, 300)
                ],
            )

        client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        self.enterContext(
            patch("gate_dashboard.history.httpx.AsyncClient", return_value=client)
        )
        self.enterContext(
            patch("gate_dashboard.repair_history.current_ms", return_value=end * 1000)
        )
        with open_history(self.path, self.archive, 0, end) as history:
            with self.assertRaises(GateRateLimit):
                repair_candles(history, SYMBOL, 0, end)
            self.assertEqual(len(history.bars(SYMBOL, end=PAGE)), 2000)
            self.assertEqual(repair_candles(history, SYMBOL, 0, end), [])
            self.assertEqual(history.bars(SYMBOL)[PAGE].close, PRICE)
        self.assertEqual(calls, [(0, PAGE - 1), (PAGE, end - 1), (PAGE, end - 1)])

    def test_uploaded_study_restarts_after_launch_and_stops_at_first_unknown_bar(
        self,
    ) -> None:
        source = """from dataclasses import replace
from gate_dashboard.execution import market_data
from gate_dashboard.tests.test_strategy_imports import example

def replay(request):
    _, bars, _ = market_data(request, ("BTC_USDT",), 300, warmup=300)["BTC_USDT"]
    return {
        "times": list(bars),
        "curve": [{"t": request.start, "c": 100}, {"t": request.end, "c": 100}],
        "trades": [],
    }

def build_strategy():
    return replace(example(), backtest=replay)
"""
        UploadStore(self.root).save("book", "book.py", source, previous_enabled=None)
        (self.archive / "gate.json").write_text(
            json.dumps([{**SPEC, "launch_time": 1}]), encoding="utf-8"
        )
        self.write_bars([300, 600, 900, 1200, 1800, 2100], {900})
        args = Namespace(
            strategy_root=None,
            uploaded=True,
            history_db=self.path,
            package="book",
            source_id=None,
            strategy="demo",
            period="crash",
            options="{}",
        )
        self.enterContext(patch.object(backtest_worker, "MARKET", self.archive))
        self.enterContext(patch.object(backtest_worker, "END", 2400))
        self.enterContext(
            patch.object(backtest_worker, "SCENARIOS", {"crash": ("Fixture", 0)})
        )
        gate = self.enterContext(
            patch.object(GateRest, "_request", side_effect=AssertionError)
        )
        report = backtest_worker._imported(args)
        self.assertEqual((report["start"], report["end"]), (600, 1500))
        self.assertEqual(report["times"], [300, 600, 900, 1200])
        self.assertEqual(report["coverage"]["requested_end"], 2400)
        self.assertEqual(report["coverage"]["flat_5m_bars"], 1)
        partial = report["performance"]["partial_window"]
        self.assertEqual((partial["start"], partial["end"]), (600, 1500))
        self.assertIn("00:25 UTC", partial["adjustments"][-1])
        self.assertIn("00:25 UTC", report["accounting"])
        self.write_bars([1500])
        restored = backtest_worker._imported(args)
        self.assertEqual((restored["start"], restored["end"]), (600, 2400))
        self.assertEqual(
            len(restored["performance"]["partial_window"]["adjustments"]), 1
        )
        gate.assert_not_called()

    def test_quiet_contract_blocks_only_rebalances_that_need_it(self) -> None:
        class Orders:
            def close(self, t, frame, *, active, enabled):
                if t in (300, 600):
                    return Signal({SYMBOL: Decimal(100)}, "Entry")
                if t in (900, 1200):
                    return Signal({}, "Exit")

        price = Decimal(100)
        trade = MarketBar(price, price, price, price, Decimal(1))
        quiet = MarketBar(price, price, price, price, Decimal(0))
        contract = Contract.historical(SPEC)
        bars = {t: quiet if t in (300, 900) else trade for t in range(0, 1500, 300)}
        study = TargetStudy(
            {
                SYMBOL: (contract, bars, {}),
                "ETH_USDT": (contract, dict.fromkeys(bars, quiet), {}),
            },
            Orders,
            step=300,
            warmup=300,
        )
        result = replay_targets(study, 300, 1500, Decimal(0))
        self.assertEqual([s["t"] for s in result["position_snapshots"]], [600, 1200])
        self.assertEqual((result["quiet_skips"], result["missing_frames"]), (2, 0))

    def test_funding_gaps_and_delays_never_become_zero_rates(self) -> None:
        self.write_bars(range(900, 7200, 300))
        rates = self.archive / "settlements/month/BTCUSDT.json.gz"
        rates.parent.mkdir(parents=True)
        for rows in ([], [[3600, "0.005"]], [[3840, "0.005"]]):
            with (
                self.subTest(rows=rows),
                open_history(
                    self.path, self.archive, 900, 7200, local_only=True
                ) as history,
            ):
                with gzip.open(rates, "wt", encoding="utf-8") as stream:
                    json.dump(rows, stream)
                request = BacktestRequest(
                    "demo", "fixture", 900, 7200, {}, self.archive, history
                )
                with self.assertRaises(WindowChange) as caught:
                    market_data(request, (SYMBOL,), 900, warmup=0)
                self.assertEqual(caught.exception.end, 3600)

    def test_verified_late_funding_posts_after_the_open_and_replays_offline(self):
        for folder, rows in (
            ("settlements", [[3840, "0.01"]]),
            ("marks", [[3600, "105"]]),
        ):
            path = self.archive / folder / "month/BTCUSDT.json.gz"
            path.parent.mkdir(parents=True)
            with gzip.open(path, "wt", encoding="utf-8") as stream:
                json.dump(rows, stream)
        with (
            patch.object(GateRest, "funding") as fetch,
            open_history(self.path, self.archive, 3600, 7200) as history,
        ):
            for page in ([], [{"t": 3840, "r": "0.02"}], [{"t": 3600, "r": "0.01"}]):
                fetch.return_value = page
                with self.assertRaisesRegex(GateError, "Unconfirmed delayed funding"):
                    repair_funding(history, SYMBOL, 3600, 7200)
                self.assertIsNone(
                    history._db.execute("SELECT t FROM settlements").fetchone()
                )
            fetch.return_value = [{"t": 3840, "r": "0.01"}]
            self.assertEqual(repair_funding(history, SYMBOL, 3600, 7200), 1)
            fetch.assert_awaited_with(SYMBOL, None, 3841)

        with open_history(
            self.path, self.archive, 3600, 7200, local_only=True
        ) as history:
            funding = history.settlements(SYMBOL)
            self.assertEqual(funding, {3840: (Decimal("0.01"), Decimal(105))})
            self.assertEqual((history.requests, history.inserted), (0, 0))

        class Orders:
            def close(self, t, frame, *, active, enabled):
                if t == 3600:
                    return Signal({SYMBOL: Decimal(100)}, "Entry")

        price = Decimal(100)
        bar = MarketBar(price, price, price, price, Decimal(1))
        bars = dict.fromkeys(range(3300, 4200, 300), bar)
        study = TargetStudy(
            {SYMBOL: (Contract.historical(SPEC), bars, funding)},
            Orders,
            step=300,
            warmup=300,
        )
        result = replay_targets(study, 3600, 4200, Decimal(0))
        self.assertEqual(Decimal(result["trades"][0]["funding"]), Decimal("-1.05"))
        self.assertEqual(result["trades"][0]["funding_postings"][0]["t"], 3840)

    def test_funding_repair_after_launch_persists_rates_and_marks_for_offline_replay(
        self,
    ) -> None:
        (self.archive / "gate.json").write_text(
            json.dumps([{**SPEC, "launch_time": 1200}]), encoding="utf-8"
        )
        with (
            patch.object(GateRest, "_request") as fetch,
            open_history(self.path, self.archive, 0, 7200) as history,
        ):
            fetch.side_effect = [
                [{"t": 3601, "r": "-0.0000123"}],
                [{"t": 2700, "c": str(PRICE)}],
            ]
            self.assertEqual(repair_funding(history, SYMBOL, 0, 7200), 1)
            self.assertEqual(fetch.await_count, 2)
            self.assertEqual(fetch.await_args_list[0].kwargs["query"]["from"], 3600)
            self.assertEqual(
                history._db.execute("SELECT count(*) FROM candles").fetchone(), (0,)
            )

        with open_history(
            self.path, self.archive, 1200, 7200, local_only=True
        ) as history:
            self.assertEqual(
                history.settlements(SYMBOL), {3600: (Decimal("-0.0000123"), PRICE)}
            )
            self.assertEqual(history.requests, 0)
            for rate, mark in (("NaN", "100"), ("0", "0"), ("0", "Infinity")):
                history._db.execute(
                    "UPDATE settlements SET rate=?, mark=?", (rate, mark)
                )
                with self.assertRaisesRegex(GateError, "Invalid stored funding"):
                    history.settlements(SYMBOL)

    def test_public_repair_checks_historical_schedule_and_older_mark_boundary(self):
        hour = 3600
        (self.archive / "gate.json").write_text(
            json.dumps([{**SPEC, "funding_interval": 4 * hour}]), encoding="utf-8"
        )
        requests = []

        def respond(request):
            query = request.url.params
            requests.append(query)
            if "from" in query and query.get("interval") != "1h":
                return httpx.Response(400, json={"label": "INVALID_PARAM_VALUE"})
            if query["contract"] == SYMBOL:
                # Historical eight-hour settlements bracket the uncharged fourth hour.
                return httpx.Response(
                    200,
                    json=[
                        {"t": 16 * hour + 1, "r": "-0.012"},
                        {"t": 8 * hour + 1, "r": "0.000123456789012345"},
                    ],
                )
            self.assertEqual(query["contract"], "mark_BTC_USDT")
            self.assertEqual(
                (int(query["from"]), int(query["to"])), (7 * hour, 8 * hour - 1)
            )
            return httpx.Response(200, json=[{"t": 7 * hour, "c": str(PRICE)}])

        client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        with (
            patch("gate_dashboard.history.httpx.AsyncClient", return_value=client),
            open_history(self.path, self.archive, 8 * hour, 16 * hour) as history,
        ):
            self.assertEqual(repair_funding(history, SYMBOL, 8 * hour, 16 * hour), 1)
            self.assertEqual(history.requests, 4)
            self.assertNotIn("from", requests[1])
            self.assertEqual(requests[1]["limit"], "100")
        with open_history(
            self.path, self.archive, 8 * hour, 16 * hour, local_only=True
        ) as history:
            self.assertEqual(
                history.settlements(SYMBOL),
                {8 * hour: (Decimal("0.000123456789012345"), PRICE)},
            )
            self.assertEqual(history.requests, 0)

    def test_unconfirmed_funding_gap_is_never_cached_as_a_non_settlement(self):
        for page in ([], [{"t": 3600, "r": "0.0001"}]):
            with (
                self.subTest(page=page),
                patch.object(GateRest, "funding", side_effect=[[], page]),
                open_history(self.path, self.archive, 3600, 10800) as history,
            ):
                with self.assertRaisesRegex(GateError, "Incomplete funding history"):
                    history.settlements(SYMBOL)
                self.assertEqual(
                    history._db.execute("SELECT count(*) FROM settlements").fetchone(),
                    (0,),
                )

    def test_drawdown_stop_cancels_the_order_before_a_quiet_open(self) -> None:
        class Orders:
            def close(self, t, frame, *, active, enabled):
                if t in (300, 600):
                    return Signal({SYMBOL: Decimal(100)}, "Entry")

        high, low = Decimal(100), Decimal(80)
        bars = {
            0: MarketBar(high, high, high, high, Decimal(1)),
            300: MarketBar(high, low, high, low, Decimal(1)),
            600: MarketBar(low, low, low, low, Decimal(0)),
        }
        study = TargetStudy(
            {SYMBOL: (Contract.historical(SPEC), bars, {})},
            Orders,
            step=300,
            warmup=300,
            capital=high,
            stop_fraction=Decimal("0.01"),
        )
        result = replay_targets(study, 300, 900, Decimal(0))
        self.assertEqual(result["drawdown_stop_at"], 600)
        self.assertEqual(result["skipped"], 0)
        self.assertEqual(result.get("quiet_skips", 0), 0)
        self.assertEqual(result["missing_frames"], 0)

    def test_prior_delayed_settlement_only_establishes_the_four_hour_schedule(
        self,
    ) -> None:
        hour = 3600
        (self.archive / "gate.json").write_text(
            json.dumps([{**SPEC, "funding_interval": 4 * hour}]), encoding="utf-8"
        )
        for folder, rows in (
            ("settlements", [[4 * hour + 180, "0.01"], [8 * hour, "0.002"]]),
            ("marks", [[8 * hour, "100"]]),
        ):
            path = self.archive / folder / "month/BTCUSDT.json.gz"
            path.parent.mkdir(parents=True)
            with gzip.open(path, "wt", encoding="utf-8") as stream:
                json.dump(rows, stream)
        with open_history(
            self.path, self.archive, 6 * hour, 9 * hour, local_only=True
        ) as history:
            self.assertEqual(history.settlements(SYMBOL, end=8 * hour), {})
        with open_history(
            self.path, self.archive, 6 * hour, 9 * hour, local_only=True
        ) as history:
            self.assertEqual(
                history.settlements(SYMBOL),
                {8 * hour: (Decimal("0.002"), Decimal(100))},
            )

    def test_launch_requires_full_warmup_before_the_end(self) -> None:
        (self.archive / "gate.json").write_text(
            json.dumps([{**SPEC, "launch_time": 899}]), encoding="utf-8"
        )
        with open_history(
            self.path, self.archive, 300, 1200, local_only=True
        ) as history:
            request = BacktestRequest(
                "demo", "fixture", 300, 1200, {}, self.archive, history
            )
            with self.assertRaisesRegex(ValueError, "No complete window after launch"):
                market_data(request, (SYMBOL,), 300, warmup=300)

    def test_earlier_delayed_funding_does_not_block_a_new_settlement_window(
        self,
    ) -> None:
        for folder, rows in (
            ("settlements", [[3840, "0.001"], [7200, "0.002"]]),
            ("marks", [[7200, "100"]]),
        ):
            path = self.archive / folder / "month/BTCUSDT.json.gz"
            path.parent.mkdir(parents=True)
            with gzip.open(path, "wt", encoding="utf-8") as stream:
                json.dump(rows, stream)
        with open_history(
            self.path, self.archive, 7200, 10800, local_only=True
        ) as history:
            self.assertEqual(
                history.settlements(SYMBOL), {7200: (Decimal("0.002"), Decimal(100))}
            )
