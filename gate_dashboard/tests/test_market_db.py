"""Offline exchange fixtures for the normalized research data and dashboard reader."""

import asyncio
import gzip
import io
import json
import sqlite3
import tempfile
import unittest
import zipfile
from argparse import Namespace
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, call, patch

import duckdb

from gate_dashboard.history import MissingHistory, WindowChange, open_history
from shared_data.archives import (
    START,
    aggregate_trades,
    archive,
    atomic,
    binance_depth,
    gate_depth,
    listings,
    mark_closes,
    monthly_jobs,
    receipt_path,
)
from shared_data.compact import compact
from shared_data.gate_bars import trade_closes
from shared_data.gate_options import save_rows
from shared_data.gate_trades import destinations, summarize
from shared_data.market_db import DATABASE, connect, publish_catalog
from shared_data.normalize import build_candles, build_financing, partition
from shared_data.recent_trades import _trade_slice, publish_trades, trade_page
from shared_data.short_bars import build_short

END = START + 4 * 3600
PRICE = "0.175500000000000001"


def zipped(data: str) -> bytes:
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w") as file:
        file.writestr("rows.csv", data)
    return raw.getvalue()


def kline(t: int, price: str):
    return f"{t * 1000},{price},{price},{price},{price},4,{(t + 300) * 1000 - 1},40,3,1.2,12,0\n"


class TestMarketDatabase(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = folder / "normalized"
        self.src = self.root / "sources"
        spec = {
            "name": "1INCH_USDT",
            "launch_time": START - 3600,
            "status": "trading",
            "quanto_multiplier": "0.1",
            "order_size_min": "1",
            "order_size_max": "10000",
            "order_price_round": "0.00001",
            "taker_fee_rate": "0.0005",
            "funding_interval": 3600,
        }
        atomic(self.src / "gate.json", json.dumps([spec]).encode())
        symbols = [
            {
                "symbol": name,
                "onboardDate": (START - 3600) * 1000,
                "quoteAsset": "USDT",
                "contractType": "PERPETUAL",
                "status": status,
                "deliveryDate": START * 1000,
            }
            for name, status in [
                ("1INCHUSDT", "TRADING"),
                ("待定USDT", "PENDING_TRADING"),
                ("OLDUSDT", "SETTLING"),
            ]
        ]
        atomic(self.src / "binance.json", json.dumps({"symbols": symbols}).encode())
        self.gate, self.binance, *_ = listings(self.root)
        self.raw = archive(self.root, self.gate, "candles", "2023-01").path
        self.binraw = archive(self.root, self.binance, "candles", "2023-01").path
        atomic(
            self.raw,
            gzip.compress(
                (
                    f"{START},1.5,{PRICE},0.18,0.17,0.18\n"
                    f"{START + 600},0,0.19,0.19,0.19,0.19\n"
                    f"{START + 900},4,0.20,0.21,0.19,0.19\n"
                ).encode()
            ),
        )
        atomic(self.binraw, zipped(kline(START + 300, "10") + kline(START + 900, "11")))
        self.funding = self.src / "gate" / "funding" / self.gate.symbol / "1.json"
        payment = [
            {"t": START + i * 3600 + (22 if i == 1 else 0), "r": "-0.000105"}
            for i in range(4)
        ]
        atomic(self.funding, json.dumps(payment).encode())
        atomic(self.funding.with_name("2.json"), json.dumps(payment[1:]).encode())
        marks = [
            {
                "t": START + i * 3600 - 300,
                "o": PRICE,
                "v": "0",
                "c": PRICE,
                "h": PRICE,
                "l": PRICE,
            }
            for i in (0, 1, 2)
        ]
        atomic(
            self.src
            / "gate"
            / "marks"
            / self.gate.symbol
            / f"{START - 300}-{END}.json",
            json.dumps(marks).encode(),
        )
        atomic(
            self.src
            / "binance"
            / "funding"
            / self.binance.symbol
            / f"{START}-{END}.json",
            json.dumps(
                [
                    {
                        "fundingTime": START * 1000 + 1,
                        "fundingRate": "0.0004",
                        "markPrice": "10.1",
                        "rateType": "Regular",
                    },
                    {
                        "fundingTime": START * 1000 + 10,
                        "fundingRate": "-0.001",
                        "markPrice": "10.2",
                        "rateType": "Special",
                    },
                ]
            ).encode(),
        )

    def build(self):
        for item in (self.gate, self.binance):
            for operation in (build_candles, build_financing):
                with duckdb.connect() as db:
                    operation(db, self.root, item, START, END)
        publish_catalog(self.root, START, END)

    def test_snapshot_reads_only_the_checked_out_catalogue_and_tables(self) -> None:
        save_rows(
            self.root / "tables" / "option_windows" / "2023-01.parquet",
            "option_windows",
            [("BTC_USDT", START, END)],
        )
        self.build()

        # DuckDB treats commas as separators between search directories
        checkout = self.root.parent / "another checkout, with comma"
        checkout.mkdir()

        for name in (DATABASE, "tables"):
            (self.root / name).rename(checkout / name)

        with connect(checkout) as db:
            self.assertEqual(
                db.execute(
                    "SELECT close FROM candles WHERE venue='gate' AND t=?", [START]
                ).fetchone(),
                (Decimal(PRICE),),
            )
            self.assertEqual(db.execute("SELECT count(*) FROM marks").fetchone(), (3,))
            self.assertEqual(
                db.execute("SELECT count(*) FROM funding").fetchone(), (6,)
            )
            self.assertEqual(
                db.execute("SELECT * FROM option_windows").fetchall(),
                [("BTC_USDT", START, END)],
            )

    def test_archive_compaction_refresh_preserves_prices_payments_and_options(self):
        until = START + 31 * 86400
        other = self.root / "sources" / "options" / "expired.json"
        atomic(other, b"historical contracts")
        for s in (self.gate, self.binance):
            for build in (build_candles, build_financing):
                with duckdb.connect() as db:
                    build(db, self.root, s, START, until)
        publish_catalog(self.root, START, until)
        queries = [
            f"SELECT * FROM {name} ORDER BY ALL"
            for name in ("candles", "marks", "funding", "absent_archives")
        ]
        with connect(self.root) as db:
            original = [db.execute(q).fetchall() for q in queries]
        for s in (self.gate, self.binance):
            root = self.root.resolve()
            self.assertGreater(compact(root, s, START, until, False)[2], 0)
            compact(root, s, START, until, True)
            with duckdb.connect() as db, self.assertRaises(ValueError):
                build_candles(db, root, s, START, END)
            for build in (build_candles, build_financing):
                with duckdb.connect() as db:
                    build(db, root, s, START, until)
        self.assertFalse(self.binraw.exists())
        self.assertFalse(self.raw.exists())
        self.assertEqual(other.read_bytes(), b"historical contracts")
        publish_catalog(self.root, START, until)
        with connect(self.root) as db:
            for query, rows in zip(queries, original, strict=True):
                self.assertEqual(rows, db.execute(query).fetchall())

    def test_refresh_does_not_download_compacted_prices_or_funding_again(self) -> None:
        until = START + 31 * 86400
        for listing in (self.gate, self.binance):
            atomic(
                receipt_path(self.root, listing),
                json.dumps({"start": START, "end": until, "archives": {}}).encode(),
            )
            args = Namespace(
                venue=listing.venue,
                symbol=[listing.symbol],
                root=self.root,
                start=START,
                end=until,
                verify=None,
                verify_gaps=False,
                unpriced=False,
                kind=["candles", "marks", "funding"],
                recent=False,
                recover=False,
            )
            self.assertEqual(list(monthly_jobs(args, [])), [])
            args.recent = True
            self.assertEqual(list(monthly_jobs(args, [])), [])
            args.end += 300
            jobs = list(monthly_jobs(args, []))
            self.assertTrue(
                any(j.path.name == f"{until}-{args.end}.json" for j in jobs)
            )

    def test_financing_receipt_keeps_a_pending_listing_open_for_price_history(
        self,
    ) -> None:
        pending = next(s for s in listings(self.root) if s.status == "PENDING_TRADING")
        mark = archive(self.root, pending, "marks", "2023-01").path
        atomic(mark, zipped(kline(START, "10.5")))
        with duckdb.connect() as db:
            build_financing(db, self.root, pending, START, END)
        atomic(
            receipt_path(self.root, pending),
            json.dumps({"start": START, "end": 0, "financing_end": END}).encode(),
        )
        mark.unlink()
        with duckdb.connect() as db:
            self.assertEqual(build_candles(db, self.root, pending, START, END), 0)
        with duckdb.connect() as db:
            build_financing(db, self.root, pending, START, END)
            self.assertEqual(
                db.execute(
                    "SELECT t,mark FROM read_parquet(?)",
                    [str(partition(self.root, pending, "marks"))],
                ).fetchall(),
                [(START + 300, Decimal("10.5"))],
            )
        atomic(
            archive(self.root, pending, "candles", "2023-01").path,
            zipped(kline(START, "10")),
        )
        with duckdb.connect() as db:
            self.assertEqual(
                build_candles(db, self.root, pending, START, END), (END - START) // 300
            )

    def test_trade_pages_retry_partial_seconds_and_merge_disjoint_intervals(self):
        def row(i, t):
            return {
                "contract": self.gate.symbol,
                "create_time": str(t) + ".123",
                "price": "0.25",
                "size": -2,
                "id": i,
            }

        rows = [row(i, START + 1 if i < 10 else START + 301) for i in range(1000)]
        upper, text = trade_page(rows, self.gate.symbol, START, START + 600)
        self.assertEqual((upper, len(text.splitlines())), (START + 2, 990))
        next_t, first = trade_page(rows[:10], self.gate.symbol, START, upper)
        self.assertEqual((next_t, len(first.splitlines())), (START, 10))
        for data in (text, first, first):
            with tempfile.TemporaryDirectory(dir=self.root) as work:
                raw = Path(work) / "trades.csv"
                raw.write_text(data, encoding="ascii")
                publish_trades(self.root, self.gate, "2023-01", raw, START, START + 600)
        with duckdb.connect() as db:
            for path in destinations(self.root, self.gate, "2023-01"):
                self.assertEqual(
                    db.execute(
                        "SELECT sum(trade_count),sum(quote_volume),sum(taker_buy_volume) FROM read_parquet(?)",
                        [str(path)],
                    ).fetchone(),
                    (1000, 50, 0),
                )

    def test_trade_second_larger_than_a_page_requires_a_unique_complete_tail(
        self,
    ) -> None:
        symbol = self.gate.symbol
        rows = [
            {
                "id": i,
                "contract": symbol,
                "create_time": f"{START + 2}.5",
                "price": "1.01",
                "size": 1,
            }
            for i in range(2000)
        ]
        page = AsyncMock(side_effect=[rows[:1000], rows[1000:], []])
        upper, text = asyncio.run(_trade_slice(page, symbol, START, START + 3))
        self.assertEqual((upper, len(text.splitlines())), (START + 2, 2000))
        self.assertEqual(
            page.await_args_list,
            [
                call(symbol, START, START + 3),
                call(symbol, START + 2, START + 3, offset=1000),
                call(symbol, START + 2, START + 3, offset=2000),
            ],
        )
        page = AsyncMock(side_effect=[rows[:1000], rows[:1]])
        with self.assertRaisesRegex(ValueError, "Overlapping"):
            asyncio.run(_trade_slice(page, symbol, START, START + 3))

    def test_refresh_retains_published_payments_without_the_download_cache(
        self,
    ) -> None:
        until = START + 31 * 86400
        for listing in (self.gate, self.binance):
            with duckdb.connect() as db:
                build_candles(db, self.root, listing, START, until)
            funding = partition(self.root, listing, "funding")
            with duckdb.connect() as db:
                build_financing(db, self.root, listing, START, until)
                original = db.execute(
                    "FROM read_parquet(?) ORDER BY paid_ms", [str(funding)]
                ).fetchall()
            self.assertTrue(original)
            compact(self.root.resolve(), listing, START, until, True)
            folder = self.src / listing.venue / "funding" / listing.symbol
            for path in folder.glob("*.json"):
                path.unlink()
            with duckdb.connect() as db:
                build_financing(db, self.root, listing, START, until)
                refreshed = db.execute(
                    "FROM read_parquet(?) ORDER BY paid_ms", [str(funding)]
                ).fetchall()
            self.assertEqual(original, refreshed)

    def test_late_trades_enrich_an_already_compacted_month(self):
        root = self.root.resolve()
        until = START + 31 * 86400
        for build in (build_candles, build_financing):
            with duckdb.connect() as db:
                build(db, root, self.gate, START, until)
        compact(root, self.gate, START, until, True)
        short, flow = destinations(root, self.gate, "2023-01")
        trades = root / "trades.csv.gz"
        atomic(trades, gzip.compress(f"{START}.1,1,0.18,1.5\n".encode()))
        summarize(trades, short, flow, Decimal("0.1"), START, until)
        for _ in range(2):
            with duckdb.connect() as db:
                build_candles(db, root, self.gate, START, until)
            compact(root, self.gate, START, until, True)
            self.assertFalse(flow.exists())
            self.assertTrue(short.exists())
            publish_catalog(root, START, until)
            with connect(root) as db:
                row = db.execute(
                    "SELECT trade_count,quote_volume,close FROM candles WHERE t=?",
                    [START],
                ).fetchone()
                self.assertEqual(row, (1, Decimal("0.027"), Decimal(PRICE)))

    def test_exact_carry_separate_venues_and_funding(self):
        self.build()
        self.build()
        with connect(self.root) as db:
            self.assertEqual(
                db.execute("SELECT symbol FROM contracts ORDER BY symbol").fetchall(),
                [("1INCHUSDT",), ("1INCH_USDT",), ("待定USDT",)],
            )
            rows = db.execute(
                """SELECT open,high,low,close,volume,trade_count,synthetic,reported
                    FROM candles WHERE venue='gate' AND t IN (?,?) ORDER BY t""",
                [START + 300, START + 600],
            ).fetchall()
            self.assertEqual(
                rows,
                [
                    (Decimal(PRICE),) * 4 + (0, 0, True, present)
                    for present in (False, True)
                ],
            )
            self.assertEqual(
                db.execute(
                    "SELECT min(t),count(*),sum(synthetic) FROM candles WHERE venue='binance'"
                ).fetchone(),
                (START + 300, 47, 45),
            )
            self.assertEqual(
                db.execute(
                    "SELECT base_volume,trade_count FROM trading WHERE venue='gate' AND t=?",
                    [START],
                ).fetchone(),
                (Decimal("0.15"), None),
            )
            self.assertEqual(
                db.execute(
                    "SELECT taker_sell_volume FROM trading WHERE venue='binance' AND t=?",
                    [START + 300],
                ).fetchone()[0],
                Decimal("2.8"),
            )
            self.assertEqual(
                db.execute(
                    "SELECT count(*),count(mark) FROM funding WHERE venue='gate'"
                ).fetchone(),
                (4, 3),
            )
            self.assertEqual(
                db.execute(
                    "SELECT event_type,mark FROM funding WHERE venue='binance' ORDER BY paid_ms"
                ).fetchall(),
                [("Regular", Decimal("10.1")), ("Special", Decimal("10.2"))],
            )
            self.assertEqual(db.execute("SELECT count(*) FROM depth").fetchone()[0], 0)

    def test_dashboard_reads_closed_bars_and_preserves_delayed_payment(self):
        self.build()
        with open_history(
            self.root.parent / "test.db", self.root.parent, START, END, local_only=True
        ) as history:
            bars = history.bars(
                self.gate.symbol, "5m", start=START + 300, end=START + 900
            )
            self.assertEqual([bar.close for bar in bars.values()], [Decimal(PRICE)] * 2)
            self.assertEqual(history.flat_bars, 2)
            hourly = history.bars(self.gate.symbol, "1h", start=START, end=START + 3600)
            self.assertEqual(hourly[START].volume, Decimal("5.5"))
            rates = history.settlements(self.gate.symbol, start=START, end=START + 7200)
            self.assertEqual(
                rates[START + 3622], (Decimal("-0.000105"), Decimal(PRICE))
            )
            self.assertEqual(history.requests, 0)

    def test_snapshot_limits_include_warmup_and_only_trades_supply_closes(self) -> None:
        self.build()
        with open_history(
            self.root.parent / "history.sqlite3",
            self.root.parent,
            START,
            END + 300,
            local_only=True,
        ) as history:
            with self.assertRaises(WindowChange) as change:
                history.check_launch([self.gate.symbol], START, 300, 600)
            self.assertEqual(
                (change.exception.start, change.exception.end), (START + 600, END)
            )
            history.restrict(START + 600, END)
            history.check_launch([self.gate.symbol], START + 600, 300, 600)
        with patch("shared_data.gate_bars.connect", return_value=connect(self.root)):
            self.assertEqual(
                trade_closes("1INCH", START),
                (Decimal(PRICE), None, None, Decimal("0.20"), *([None] * 8)),
            )

    def test_missing_marks_are_not_treated_as_zero_cost(self):
        self.build()
        with open_history(
            self.root.parent / "test.db", self.root.parent, START, END, local_only=True
        ) as history:
            with self.assertRaisesRegex(ValueError, "funding|mark"):
                history.settlements(self.gate.symbol)
            self.assertEqual(history.requests, 0)

    def test_catalogue_ignores_complete_stale_replay_and_does_not_fill_from_it(
        self,
    ) -> None:
        self.build()
        folder = self.root.parent
        path = folder / "history.sqlite3"
        symbol = self.gate.symbol
        with open_history(path, folder, START, END):
            pass

        with closing(sqlite3.connect(path)) as db, db:
            db.execute("INSERT INTO contracts VALUES (?,?)", (symbol, "{}"))
            db.executemany(
                "INSERT INTO candles VALUES (?,?,'9','9','9','9','1')",
                [(symbol, t) for t in range(START, END + 300, 300)],
            )
            db.executemany(
                "INSERT INTO settlements VALUES (?,?,'0.001','9')",
                [(symbol, t) for t in range(START, END, 3600)],
            )

        (folder / "gate.json").write_bytes(b"corrupt legacy data")
        with open_history(path, folder, START, END + 300, local_only=True) as history:
            self.assertEqual(history.contract(symbol)["name"], symbol)
            self.assertEqual(history.bars(symbol, end=END)[START].close, Decimal(PRICE))
            funding = history.settlements(symbol, end=START + 3600)
            self.assertEqual(funding[START], (Decimal("-0.000105"), Decimal(PRICE)))
            with self.assertRaises(MissingHistory) as missing:
                history.bars(symbol)
            self.assertEqual(missing.exception.t, END)
            with self.assertRaises(MissingHistory) as missing:
                history.settlements(symbol, end=END)
            self.assertEqual(missing.exception.t, START + 3 * 3600)
            self.assertEqual((history.requests, history.inserted), (0, 0))

    def test_missing_catalogue_cannot_fall_back_to_a_study_snapshot(self) -> None:
        folder = self.root.parent
        (folder / "gate.json").write_bytes((self.src / "gate.json").read_bytes())
        path = folder / "history.sqlite3"
        with open_history(path, folder, START, END, local_only=True) as history:
            with self.assertRaises(MissingHistory):
                history.contract(self.gate.symbol)
            with self.assertRaises(MissingHistory):
                history.bars(self.gate.symbol)
        self.assertFalse(path.exists())

    def test_signed_gate_trades_drive_ten_second_bars_and_five_minute_turnover(self):
        source = self.root / "records.csv.gz"
        source.write_bytes(
            gzip.compress(
                f"{START}.123456,4,0.175,-0.2\n{START}.123456,3,0.180,1.3\n{START + 20},5,0.177,2\n".encode()
            )
        )
        short, flow = destinations(self.root, self.gate, "2023-01")
        self.assertEqual(summarize(source, short, flow, Decimal("0.1"), START, END), 3)
        self.build()
        with connect(self.root) as db:
            self.assertEqual(
                db.execute(
                    "SELECT open,close,trade_count FROM candles_10s WHERE t=?", [START]
                ).fetchone(),
                (Decimal("0.18"), Decimal("0.175"), 2),
            )
            self.assertEqual(
                db.execute(
                    "SELECT close,volume,synthetic FROM gate_bars_10s('1INCH_USDT',?,?) WHERE t=?",
                    [START, START + 30, START + 10],
                ).fetchone(),
                (Decimal("0.175"), 0, True),
            )
            self.assertEqual(
                db.execute(
                    "SELECT volume,base_volume,quote_volume,taker_buy_quote_volume,trade_count FROM trading WHERE venue='gate' AND t=?",
                    [START],
                ).fetchone(),
                (
                    Decimal("3.5"),
                    Decimal("0.35"),
                    Decimal("0.0623"),
                    Decimal("0.0588"),
                    3,
                ),
            )

    def test_ten_second_replay_cannot_seed_from_a_previous_listing(self) -> None:
        path = self.src / "gate.json"
        specs = json.loads(path.read_bytes())
        specs[0]["launch_time"] = START + 301
        atomic(path, json.dumps(specs).encode())
        self.gate = listings(self.root)[0]
        source = self.root / "trades.csv"
        source.write_text(f"{START},1,9,1\n{START + 311},2,2,1\n", encoding="ascii")
        short, flow = destinations(self.root, self.gate, "2023-01")
        summarize(source, short, flow, Decimal("0.1"), START, END)
        self.build()
        with connect(self.root) as db:
            self.assertEqual(
                db.execute("SELECT t,close FROM candles_10s").fetchall(),
                [(START + 310, 2)],
            )
            self.assertEqual(
                db.execute(
                    "SELECT t,close FROM gate_bars_10s('1INCH_USDT',?,?) ORDER BY t",
                    [START + 300, START + 320],
                ).fetchall(),
                [(START + 310, 2)],
            )

    def test_ten_second_source_stays_sparse_for_execution(self):
        path = archive(self.root, self.gate, "short", "2023-01").path
        atomic(
            path, gzip.compress(f"{START},2,2,2,2,2\n{START + 10},0,2,2,2,2\n".encode())
        )
        self.assertEqual(
            build_short(self.root, self.gate, "2023-01", START, END, []), 1
        )
        self.build()
        with connect(self.root) as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM candles_10s").fetchone()[0], 1
            )

    def test_index_and_metadata_keep_original_observation_time(self):
        for kind in ("index", "marks"):
            path = archive(self.root, self.binance, kind, "2023-01").path
            atomic(path, zipped(kline(START, "10" if kind == "marks" else "10.123")))
        for delta, size in ((10, "1"), (30, "1"), (60, "2"), (86400, "2")):
            spec = json.loads((self.src / "gate.json").read_bytes())
            spec[0]["order_size_min"] = size
            atomic(
                self.src / "metadata" / "gate" / f"{(START + delta) * 1000}.json",
                json.dumps(spec).encode(),
            )
        self.build()
        with connect(self.root) as db:
            self.assertEqual(
                db.execute(
                    "SELECT t,mark,index_price FROM marks WHERE venue='binance'"
                ).fetchall(),
                [(START + 300, 10, Decimal("10.123"))],
            )
            self.assertEqual(
                db.execute(
                    "SELECT observed_ms FROM contract_history WHERE venue='gate' AND observed_ms<=? ORDER BY 1",
                    [(START + 86400) * 1000],
                ).fetchall(),
                [((START + d) * 1000,) for d in (10, 60, 86400)],
            )

    def test_funding_updates_fill_only_verified_missing_gate_marks(self) -> None:
        updates = archive(self.root, self.gate, "funding_updates", "2023-01").path
        last = START + 3 * 3600
        raw = (
            f"{START},-0.000105,0,0,0,42,45,1\n"
            f"{START + 300},0,0,0,0,1,2,2\n"
            f"{START + 300},0,0,0,0,3,4,3\n"
            f"{START + 360},0,0,0,0,2,3,4\n"
            f"{START + 540},0,0,0,0,4,5,5\n"
            f"{last},-0.000105,0,0,0,0.123456789123,0.13,1\n"
        )
        atomic(updates, gzip.compress(raw.encode()))
        self.build()
        with connect(self.root) as db:
            self.assertEqual(
                db.execute(
                    "SELECT mark,mark_source FROM funding WHERE venue='gate' ORDER BY t"
                ).fetchall(),
                [(Decimal(PRICE), "5m")] * 3
                + [(Decimal("0.123456789123"), "funding_update")],
            )
            self.assertEqual(
                db.execute(
                    "SELECT t,index_price FROM marks WHERE t IN (?,?,?) ORDER BY t",
                    [START, START + 300, last],
                ).fetchall(),
                [(START, None), (last, Decimal("0.13"))],
            )
            self.assertEqual(
                db.execute(
                    """SELECT t,mark,index_price,observed_ns,source FROM marks
                       WHERE venue='gate' AND t BETWEEN ? AND ? ORDER BY t""",
                    [START + 600, START + 900],
                ).fetchall(),
                [
                    (
                        START + 600,
                        4,
                        5,
                        (START + 540) * 1_000_000_000,
                        "funding_update_tick",
                    )
                ],
            )

    def test_delayed_funding_requires_an_exact_update_and_survives_compaction(
        self,
    ) -> None:
        until = START + 31 * 86400
        last = START + 4 * 3600
        payments = [
            {"t": last + 60, "r": "-0.01"},
            {"t": last + 3660, "r": "0.01"},
            {"t": last + 7260, "r": "0.01"},
        ]
        atomic(self.funding, json.dumps(payments).encode())
        raw = (
            f"{last + 60},-0.01,0,0,0,4,5,1\n"
            f"{last + 3660},-0.01,0,0,0,4,5,1\n"
            f"{last + 7261},0.01,0,0,0,4,5,1\n"
        )
        updates = archive(self.root, self.gate, "funding_updates", "2023-01").path
        atomic(updates, gzip.compress(raw.encode()))
        with duckdb.connect() as db:
            build_candles(db, self.root, self.gate, START, until)

        for _ in range(2):
            with duckdb.connect() as db:
                build_financing(db, self.root, self.gate, START, until)
                rows = db.execute(
                    "SELECT paid_ms,mark FROM read_parquet(?) WHERE t>=? ORDER BY t",
                    [str(partition(self.root, self.gate, "funding")), last],
                ).fetchall()
                self.assertEqual(
                    rows,
                    [
                        ((last + 60) * 1000, 4),
                        ((last + 3660) * 1000, None),
                        ((last + 7260) * 1000, None),
                    ],
                )
            compact(self.root.resolve(), self.gate, START, until, True)
            updates.unlink(missing_ok=True)

    def test_binance_prints_reconcile_conflicting_archive_sizes(self):
        t = START + 300
        raw = zipped(
            f"id,price,qty,quote_qty,time,is_buyer_maker\n1,10,1,10,{t * 1000},false\n2,10,2,20,{t * 1000 + 1},true\n3,10,1,10,{t * 1000 + 2},false\n"
        )
        v = self.src / "binance"
        atomic(
            v / "trading" / self.binance.symbol / f"{t}.json", aggregate_trades(raw, t)
        )
        minutes = [
            [ms, 10, 10, 10, 10, 1, ms + 59999, 10, 1, 1, 10, 0]
            for ms in range(t * 1000, (t + 300) * 1000, 60000)
        ]
        atomic(
            v / "verification" / self.binance.symbol / f"{t}.json",
            json.dumps(minutes).encode(),
        )
        self.build()
        with connect(self.root) as db:
            self.assertEqual(
                db.execute(
                    "SELECT quote_volume,taker_buy_quote_volume FROM trading WHERE venue='binance' AND t=?",
                    [t],
                ).fetchone(),
                (40, 20),
            )

    def test_verified_previous_close_seeds_a_missing_archive(self):
        earlier = START - 14400
        config = json.loads((self.src / "gate.json").read_bytes())
        config[0]["launch_time"] = earlier
        atomic(self.src / "gate.json", json.dumps(config).encode())
        self.gate = listings(self.root)[0]
        self.raw.unlink()
        atomic(
            self.src / "gate" / "seed" / self.gate.symbol / f"{START}.json",
            json.dumps([{"t": earlier, "c": "0.122"}]).encode(),
        )
        self.build()
        with connect(self.root) as db:
            self.assertEqual(
                db.execute(
                    "SELECT min(close),sum(synthetic),sum(volume) FROM candles WHERE venue='gate'"
                ).fetchone(),
                (Decimal("0.122"), 48, 0),
            )

    def test_previous_month_seed_and_no_future_leak(self):
        seed = archive(self.root, self.binance, "candles", "2022-12").path
        atomic(seed, zipped(kline(START - 300, "8.2")))
        self.build()
        with connect(self.root) as db:
            result = db.execute(
                "SELECT close,volume,synthetic FROM candles WHERE venue='binance' AND t=?",
                [START],
            ).fetchone()
            self.assertEqual(result, (Decimal("8.2"), 0, True))

    def test_conflict_and_overprecision_leave_existing_partition_intact(self):
        self.build()
        for extra in (
            kline(START + 300, "1") + kline(START + 300, "2"),
            kline(START + 300, "1.0000000000000000001"),
        ):
            atomic(self.binraw, zipped(extra))
            with duckdb.connect() as db, self.assertRaises(ValueError):
                build_candles(db, self.root, self.binance, START, END)
        with connect(self.root) as db:
            self.assertEqual(
                db.execute(
                    "SELECT min(close) FROM candles WHERE venue='binance'"
                ).fetchone()[0],
                10,
            )

    def test_price_ticks_and_depth_do_not_look_ahead(self):
        data = gzip.compress(b"100.01,9.2,9.7,9\n299.999,9.3,10,9\n300,10,11,10\n")
        rows = gzip.decompress(mark_closes(data, self.root)).splitlines()
        self.assertEqual(rows, [b"299.999000000,9.3,10", b"300.000000000,10,11"])
        raw = gzip.compress(
            b"3600,set,99,4,1,0\n3600,set,100,2.5,1,0\n3600,set,101,-9,1,0\n"
        )
        snapshot = gate_depth(raw)
        self.assertEqual(
            (
                snapshot["bid"],
                snapshot["ask"],
                snapshot["bid_depth"],
                snapshot["ask_depth"],
            ),
            (100, 101, Decimal("2.5"), 9),
        )
        with self.assertRaises(ValueError):
            gate_depth(raw[:-8])
        pair = binance_depth(
            zipped(
                "timestamp,percentage,depth,notional\n2023-01-01 00:00:01,-1,8,88\n2023-01-01 00:00:02,-1,5,55\n2023-01-01 00:00:02,1,2,22\n"
            )
        )
        self.assertEqual(
            pair, {"ts_ms": (START + 2) * 1000, "bid_depth": 5, "ask_depth": 2}
        )
