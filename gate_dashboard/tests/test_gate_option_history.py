"""Offline tests for archived Gate option chains and distinct observation clocks."""

import asyncio
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

import duckdb
import httpx

from shared_data.gate_options import (
    NS,
    _other_options_only,
    minute_keys,
    register_options,
    save_rows,
    settlements,
    trade_minutes,
    write_quotes,
)

STAMP = 1793491200
NAME = "BTC_USDT-20261104-84000-C"
ETH = "ETH_USDT-20261104-2200-P"
QUOTE = f"""{NAME} 43 0.4541 1 26 0.4182 -4 66 0.4911 0.03306 0.000021 -37.19715 5.45997
{ETH} 184 0.4106 0 0 0 0 0 0 -0.61 0.00001 -38.00045 5.10939
SOL_USDT-20261104-100-P 1 1 1 1 1 1 1 1 1 1 1 1
""".encode()


class TestOptionHistory(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.tables = self.root / "tables"
        self.path = self.tables / "option_quotes" / "2026-11" / "test.parquet"

    def test_expired_chain_volumes_and_clocks(self):
        receipt = STAMP * NS + 12345
        write_quotes(self.path, [(STAMP, receipt, QUOTE)])
        write_quotes(
            self.path,
            [(STAMP, receipt + 1, QUOTE), (STAMP + 60, receipt + 61 * NS, QUOTE)],
        )
        trade = {"id": 1, "contract": NAME, "size": -5, "price": "41"}
        events = [(trade, STAMP + 10, receipt + 11 * NS)] * 2 + [
            (dict(trade, id=2, size=3), STAMP + 21, receipt + 25 * NS)
        ]
        table = "option_trading"
        save_rows(self.tables / table / "one.parquet", table, trade_minutes(events))
        table = "option_windows"
        save_rows(
            self.tables / table / "one.parquet",
            table,
            [("BTC_USDT", STAMP, STAMP + 120)],
        )
        table = "option_settlements"
        item = {
            "contract": NAME,
            "settle_price": "84100.000001",
            "strike_price": "84000",
        }
        save_rows(
            self.tables / table / "one.parquet",
            table,
            settlements([(item, STAMP + 288000, receipt + 300000 * NS)]),
        )
        with duckdb.connect() as db:
            register_options(db, self.root)
            self.assertEqual(
                db.execute("SELECT count(*) FROM option_contracts").fetchone()[0], 2
            )
            self.assertEqual(
                db.execute(
                    "SELECT option_type,strike,expiry_source,settle_price FROM option_contracts WHERE contract=?",
                    [NAME],
                ).fetchone(),
                ("Call", 84000, "settlement", Decimal("84100.000001")),
            )
            self.assertEqual(
                db.execute(
                    "SELECT t,event_ns,receipt_ns,bid,ask,bid_size,ask_size,volume,mark_iv,delta,gamma,theta,vega FROM option_minutes WHERE contract=? ORDER BY t",
                    [NAME],
                ).fetchone(),
                (
                    STAMP,
                    STAMP * NS,
                    receipt,
                    26,
                    66,
                    1,
                    4,
                    8,
                    Decimal("0.4541"),
                    Decimal("0.03306"),
                    Decimal("0.000021"),
                    Decimal("-37.19715"),
                    Decimal("5.45997"),
                ),
            )
            self.assertEqual(
                db.execute(
                    "SELECT volume FROM option_minutes WHERE t=? AND contract=?",
                    [STAMP + 60, NAME],
                ).fetchone(),
                (0,),
            )
            self.assertEqual(
                db.execute(
                    "SELECT bid,ask,two_sided,volume FROM option_minutes WHERE contract=?",
                    [ETH],
                ).fetchone(),
                (None, None, False, None),
            )

    def test_conflicts_fail_without_replacing_existing_observations(self):
        write_quotes(self.path, [(STAMP, STAMP * NS, QUOTE)])
        before = self.path.read_bytes()
        for bad in (
            QUOTE + QUOTE.replace(b"0.4541", b"0.4444"),
            QUOTE.replace(b"0.4541", b"0.12345678901"),
            QUOTE.replace(b"84000-C", b"84000-X"),
        ):
            with self.assertRaises(ValueError):
                write_quotes(self.path, [(STAMP, STAMP * NS, bad)])
            self.assertEqual(before, self.path.read_bytes())
        trade = {"id": 2, "contract": ETH, "size": -5, "price": "10"}
        with self.assertRaises(ValueError):
            trade_minutes([(trade, STAMP, 1), (dict(trade, size=1), STAMP, 2)])

    def test_empty_exchange_file_does_not_hide_the_next_snapshot(self) -> None:
        prefix = "options_ticker/202611/slice_options_ticker_"
        body = f"""<ListBucketResult>
            <Contents><Key>{prefix}{STAMP}</Key><Size>0</Size></Contents>
            <Contents><Key>{prefix}{STAMP + 60}</Key><Size>10</Size><ETag>"abc"</ETag></Contents>
            </ListBucketResult>"""

        async def collect():
            transport = httpx.MockTransport(lambda _: httpx.Response(200, text=body))
            async with httpx.AsyncClient(transport=transport) as client:
                return [item async for item in minute_keys(client, STAMP, STAMP + 120)]

        self.assertEqual(
            asyncio.run(collect()), [(STAMP + 60, f"{prefix}{STAMP + 60}", "abc")]
        )
        with self.assertRaisesRegex(ValueError, "No BTC or ETH"):
            write_quotes(self.path, [(STAMP, STAMP * NS, b"")])
        self.assertFalse(self.path.exists())

    def test_only_well_formed_other_asset_files_can_be_skipped(self) -> None:
        sol = QUOTE.splitlines()[-1]
        self.assertTrue(_other_options_only(sol))
        self.assertFalse(_other_options_only(sol + b"\n" + QUOTE))
        self.assertFalse(_other_options_only(b""))
        self.assertFalse(_other_options_only(b"error"))
        self.assertFalse(_other_options_only(sol.rsplit(b" ", 1)[0]))

    def test_missing_minutes_include_edges_and_an_entirely_absent_underlying(
        self,
    ) -> None:
        btc = QUOTE.splitlines()[0]
        first = STAMP + 60
        last = STAMP + 180
        write_quotes(self.path, [(first, first * NS, btc), (last, last * NS, btc)])

        with duckdb.connect() as db:
            register_options(db, self.root)
            gaps = db.execute(
                "SELECT * FROM option_quote_gaps(?,?) ORDER BY underlying,start_t",
                [STAMP, STAMP + 300],
            ).fetchall()
            self.assertEqual(
                gaps,
                [
                    ("BTC_USDT", STAMP, first, 1),
                    ("BTC_USDT", first + 60, last, 1),
                    ("BTC_USDT", last + 60, STAMP + 300, 1),
                    ("ETH_USDT", STAMP, STAMP + 300, 5),
                ],
            )
            self.assertEqual(
                db.execute(
                    """SELECT contract,listed,first_t,first_receipt_ns,end_t,minutes,missing_inside
                       FROM option_contract_coverage"""
                ).fetchall(),
                [(NAME, None, first, first * NS, last + 60, 2, 1)],
            )

    def test_training_keeps_expired_quotes_and_excludes_incomplete_sides(self) -> None:
        expiry = STAMP + 288000
        table = "option_settlements"
        save_rows(
            self.tables / table / "set.parquet",
            table,
            [(NAME, expiry + 3, "84100", (expiry + 3) * NS, (expiry + 4) * NS)],
        )
        write_quotes(
            self.path,
            [
                (STAMP, STAMP * NS + 1, QUOTE),
                (STAMP + 60, (STAMP + 61) * NS, QUOTE.replace(b"-4 66", b"-4 25")),
                (expiry, (expiry + 1) * NS, QUOTE),
            ],
        )
        with duckdb.connect() as db:
            register_options(db, self.root)
            self.assertEqual(
                db.execute(
                    """SELECT contract,strike,expiry,option_type,event_ns,receipt_ns
                       FROM option_training_minutes"""
                ).fetchall(),
                [(NAME, 84000, expiry, "Call", STAMP * NS, STAMP * NS + 1)],
            )
            self.assertEqual(
                db.execute("SELECT count(*) FROM option_minutes").fetchone(), (6,)
            )
            self.assertEqual(
                db.execute(
                    "SELECT sum(missing_bid),sum(missing_ask),sum(crossed_or_locked) FROM option_coverage"
                ).fetchone(),
                (3, 3, 1),
            )

    def test_exact_repeats_collapse_and_ambiguous_sizes_are_preserved_separately(self):
        quarantine = self.tables / "option_conflicts" / "2026-11" / "one.parquet"
        minute = QUOTE + QUOTE + QUOTE.replace(b" -4 66", b" -5 66")
        write_quotes(self.path, [(STAMP, STAMP * NS, minute)], quarantine)
        with duckdb.connect() as db:
            register_options(db, self.root)
            self.assertEqual(
                db.execute("SELECT contract FROM option_minutes").fetchall(), [(ETH,)]
            )
            self.assertEqual(
                db.execute(
                    "SELECT ask_size FROM option_quote_conflicts ORDER BY 1"
                ).fetchall(),
                [(-5,), (-4,)],
            )
            self.assertEqual(
                db.execute(
                    "SELECT observations,bad_clocks FROM option_coverage"
                ).fetchall(),
                [(1, 0)],
            )

    def test_settlement_revisions_remain_separate_without_duplicate_contracts(self):
        item = {
            "contract": NAME,
            "settle_price": "84100.000001",
            "strike_price": "84000",
        }
        events = settlements(
            [(item, STAMP, 1), (dict(item, settle_price="84101"), STAMP + 3, 2)]
        )
        table = "option_settlements"
        save_rows(self.tables / table / "set.parquet", table, events)
        with duckdb.connect() as db:
            register_options(db, self.root)
            self.assertEqual(
                db.execute(
                    "SELECT settlement_events,settle_price FROM option_contracts"
                ).fetchall(),
                [(2, None)],
            )

    def test_repeated_metadata_observations_keep_changes(self):
        table = "option_contract_history"
        path = self.tables / table / "terms.parquet"
        for i in (1, 2, 2):
            save_rows(
                path,
                table,
                [(NAME, STAMP, STAMP + 288000, '{"round":"0.1"}', i * NS, i * NS + 1)],
            )
        with duckdb.connect() as db:
            register_options(db, self.root)
            self.assertEqual(
                db.execute("SELECT count(*) FROM option_contract_history").fetchone()[
                    0
                ],
                2,
            )
            self.assertEqual(
                db.execute(
                    "SELECT terms_event_ns,terms_receipt_ns FROM option_contracts"
                ).fetchone(),
                (2 * NS, 2 * NS + 1),
            )
