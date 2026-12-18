"""Exchange supplement checks with offline fixtures."""

import csv
import hashlib
import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

import duckdb

from shared_data.backfill import register_backfills


def _bar(start, seconds, close):
    return [
        start * 1000,
        "1",
        "3",
        "1",
        close,
        "0",
        (start + seconds) * 1000 - 1,
        "0",
        0,
    ]


class TestMarketBackfill(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.enterContext(duckdb.connect())
        self.db.execute("""CREATE TABLE contracts AS SELECT 'binance' AS venue,
            'PAIR' AS symbol,0 AS launch""")
        self.db.execute("""CREATE TABLE source_prices AS SELECT * FROM (
            VALUES ('binance','PAIR',600,4,NULL::DECIMAL(38,18),'1m',600000000000),
                   ('binance','PAIR',900,5,NULL,'5m',900000000000),
                   ('gate','PAIR',600,6,NULL,'tick',599000000000)
            ) m(venue,symbol,t,mark,index_price,source,observed_ns)""")
        self.db.execute("CREATE VIEW marks AS FROM source_prices")
        self.directory = self.root / "sources" / "backfill"

    def _store(self, rows):
        raw = self.directory / "binance_index" / "raw"
        raw.mkdir(parents=True, exist_ok=True)
        data = json.dumps(rows).encode()
        digest = hashlib.sha256(data).hexdigest()
        (raw / digest).write_bytes(data)
        return digest

    def _evidence(self, second="2", end_ms=599999):
        bars = [_bar(0, 300, "1.25"), _bar(300, 300, "2")]
        bars[1][6] = end_ms
        digest = self._store(bars)
        check = self._store([_bar(240, 60, "1.25"), _bar(540, 60, second)])
        url = "https://fapi.binance.com/fapi/v1/indexPriceKlines?pair=PAIR&startTime=0&endTime=599999&interval="
        record = {
            "symbol": "PAIR",
            "checked_utc_date": "2026-12-18",
            "first_close_utc": "1970-01-01T00:05:00Z",
            "exclusive_end_close_utc": "1970-01-01T00:15:00Z",
            "bars": "2",
            "five_minute_url": url + "5m",
            "response_sha256": digest,
            "cross_check_url": url + "1m",
            "cross_check_sha256": check,
        }
        with (self.directory / "binance_index" / "manifest.csv").open(
            "w", newline=""
        ) as file:
            writer = csv.DictWriter(file, fieldnames=list(record))
            writer.writeheader()
            writer.writerow(record)
        return self.directory / "binance_index" / "raw" / digest

    def test_exact_key_overlay_and_independent_indices(self):
        self._evidence()
        register_backfills(self.db, self.root, 0, 900)
        self.assertEqual(
            self.db.execute("SELECT * FROM marks ORDER BY venue,t").fetchall(),
            [
                ("binance", "PAIR", 600, 4, Decimal(2), "1m", 600000000000),
                ("binance", "PAIR", 900, 5, None, "5m", 900000000000),
                ("gate", "PAIR", 600, 6, None, "tick", 599000000000),
            ],
        )
        self.assertEqual(
            self.db.execute(
                "SELECT t,index_price,reported_count FROM index_only"
            ).fetchall(),
            [(300, Decimal("1.25"), 0)],
        )
        self.assertEqual(
            self.db.execute("SELECT count(index_price) FROM raw_marks").fetchone(), (0,)
        )

    def test_prelaunch_bar_excluded(self):
        self._evidence()
        self.db.execute("UPDATE contracts SET launch=120")
        register_backfills(self.db, self.root, 0, 600)
        self.assertEqual(
            self.db.execute("SELECT t FROM index_observations").fetchall(), [(600,)]
        )

    def test_existing_conflicting_observation_rejected(self):
        self._evidence()
        self.db.execute("UPDATE source_prices SET index_price=3")
        with self.assertRaisesRegex(ValueError, "Conflicting index"):
            register_backfills(self.db, self.root, 0, 900)

    def test_modified_response_rejected(self):
        self._evidence().write_bytes(b"[]")
        with self.assertRaisesRegex(ValueError, "Checksum mismatch"):
            register_backfills(self.db, self.root, 0, 900)

    def test_bad_close_boundary_rejected(self):
        self._evidence(end_ms=600000)
        with self.assertRaisesRegex(ValueError, "bar boundary"):
            register_backfills(self.db, self.root, 0, 900)

    def test_mismatched_one_minute_control_rejected(self):
        self._evidence(second="1.5")
        with self.assertRaisesRegex(ValueError, "Conflicting one-minute"):
            register_backfills(self.db, self.root, 0, 900)

    def _underlying(self, close_t):
        folder = self.directory / "option_underlying"
        folder.mkdir(parents=True)
        path = folder / "option_underlying.parquet"
        self.db.execute(
            f"""COPY (SELECT 'BTC_USDT' AS underlying,0 AS t,{close_t} AS close_t,
            2 AS open,3 AS high,1 AS low,2 AS close,60000000000 AS received_ns,
            'https://api.gateio.ws/api/v4/options/underlying/candlesticks' AS source_url,
            repeat('a',64) AS sha256)
            TO ? (FORMAT PARQUET)""",
            [str(path)],
        )
        path.with_suffix(".sha256").write_text(
            hashlib.sha256(path.read_bytes()).hexdigest()
        )

    def test_underlying_is_independent(self):
        self._underlying(60)
        register_backfills(self.db, self.root, 0, 900)
        self.assertEqual(
            self.db.execute("SELECT t,close_t FROM option_underlying").fetchall(),
            [(0, 60)],
        )
        self.assertEqual(
            self.db.execute("SELECT count(index_price) FROM marks").fetchone(), (0,)
        )
        self.assertNotIn(
            "option_minutes", [n for (n,) in self.db.execute("SHOW TABLES").fetchall()]
        )

    def test_incomplete_underlying_interval_rejected(self):
        self._underlying(59)
        with self.assertRaisesRegex(ValueError, "Invalid Gate"):
            register_backfills(self.db, self.root, 0, 900)
