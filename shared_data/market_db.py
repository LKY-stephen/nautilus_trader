"""Publish the normalized market partitions as a read-only DuckDB research database."""

import argparse
import csv
import json
import time
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb

from .archives import ROOT, START, STEP, archive, inventory, listings, months
from .backfill import register_backfills
from .gate_spot import PARTITION as SPOT_PARTITION
from .normalize import PRICE, catalog_path, json_rows, partition, sql_path

DATABASE = "market.duckdb"


def connect(root: Path = ROOT) -> duckdb.DuckDBPyConnection:
    """Open the catalogue read-only and resolve its partitions in this checkout."""
    db = duckdb.connect(
        str(root / DATABASE),
        read_only=True,
        config={"threads": 2, "file_search_path": str(root.resolve())},
    )
    try:
        # The original spread studies pin the catalogue file's digest
        _register_spot(db, root, temporary=True)
        return db
    except Exception:
        db.close()
        raise


def _register_spot(
    db: duckdb.DuckDBPyConnection, root: Path, *, temporary: bool
) -> None:
    path = root / SPOT_PARTITION
    if not path.is_file():
        return

    if (
        temporary
        and db.execute(
            "SELECT 1 FROM duckdb_views() WHERE view_name='spot_candles_4h'"
        ).fetchone()
    ):
        return
    db.execute(f"""CREATE {"TEMP " if temporary else ""}VIEW spot_candles_4h AS
        FROM read_parquet({catalog_path(root, path)})""")


def depth_rows(root, contracts):
    """Depth is a point observation. Never forward-fill quotes or pair different times."""
    for venue, symbol in contracts:
        path = root / "sources" / venue / "depth" / symbol
        for file in sorted(path.glob("*.json")):
            row = json_rows(file)
            yield (
                venue,
                symbol,
                row["ts_ms"],
                row.get("bid"),
                row.get("ask"),
                row.get("bid_size"),
                row.get("ask_size"),
                row["bid_depth"],
                row["ask_depth"],
                "monthly",
            )
    for venue in ("gate", "binance"):
        gate = venue == "gate"
        folder = root / "sources" / "quotes"
        for file in sorted(folder.glob(f"{venue}*.json")):
            for row in json_rows(file):
                symbol = row["contract" if gate else "symbol"]
                if (venue, symbol) not in contracts:
                    continue
                if gate:
                    time_ms = row["cur_time"]
                    keys = (
                        "highest_bid",
                        "lowest_ask",
                        "highest_size",
                        "lowest_size",
                    )
                else:
                    time_ms = row["time"]
                    keys = ("bidPrice", "askPrice", "bidQty", "askQty")
                if not all(row.get(key) for key in keys):
                    continue
                bid, ask, bv, av = (Decimal(str(row[key])) for key in keys)
                if 0 < bid < ask and min(bv, av) > 0:
                    yield (
                        venue,
                        symbol,
                        time_ms,
                        bid,
                        ask,
                        bv,
                        av,
                        None,
                        None,
                        "quote",
                    )


def contract_history(db, root, contracts):
    """Keep dated terms and changes as observed. Never backdate current terms to launch."""
    db.execute("""CREATE TABLE contract_history(
        venue VARCHAR,symbol VARCHAR,observed_ms BIGINT,spec JSON,
        PRIMARY KEY(venue,symbol,observed_ms))""")
    snapshots = []
    for venue in ("gate", "binance"):
        files = {
            int(p.stem): p
            for p in (root / "sources" / "metadata" / venue).glob("*.json")
        }
        path = root / "sources" / f"{venue}.json"
        if path.exists():
            files[path.stat().st_mtime_ns // 1000000] = path
        previous = {}
        for stamp, path in sorted(files.items()):
            rows = json_rows(path)
            if venue == "binance":
                rows = rows["symbols"]
            for row in rows:
                symbol = row["name" if venue == "gate" else "symbol"]
                if (venue, symbol) not in contracts:
                    continue
                terms = row
                if venue == "gate":
                    terms = {
                        k: row.get(k)
                        for k in (
                            "name",
                            "status",
                            "in_delisting",
                            "is_pre_market",
                            "launch_time",
                            "quanto_multiplier",
                            "order_size_min",
                            "order_size_max",
                            "order_price_round",
                            "mark_price_round",
                            "enable_decimal",
                            "maker_fee_rate",
                            "taker_fee_rate",
                            "funding_interval",
                            "funding_offset",
                            "leverage_max",
                        )
                    }
                encoded = json.dumps(terms, sort_keys=True, default=str)
                key = (stamp // 86400000, encoded)
                if previous.get(symbol) != key:
                    snapshots.append((venue, symbol, stamp, encoded))
                    previous[symbol] = key
    if snapshots:
        db.executemany("INSERT INTO contract_history VALUES (?,?,?,?)", snapshots)


def create_catalog(db, root: Path, start: int, end: int):
    from .gate_options import register_options

    # Register options first to set the snapshot directory for all Parquet views
    register_options(db, root)
    _register_spot(db, root, temporary=False)
    contracts = {(s.venue, s.symbol): s for s in listings(root) if s.active}
    contract_history(db, root, contracts)
    db.execute("""CREATE TABLE contracts(
        venue VARCHAR,symbol VARCHAR,launch BIGINT,status VARCHAR,volume_unit VARCHAR,
        multiplier DECIMAL(18,6),spec JSON,PRIMARY KEY (venue,symbol))""")
    db.executemany(
        "INSERT INTO contracts VALUES (?,?,?,?,?,?,?)",
        [
            (
                s.venue,
                s.symbol,
                s.launch,
                s.status,
                "contract" if s.venue == "gate" else "base",
                s.spec["quanto_multiplier"] if s.venue == "gate" else "1",
                json.dumps(s.spec, default=str),
            )
            for s in contracts.values()
        ],
    )
    db.execute(f"""CREATE TABLE depth(
        venue VARCHAR,symbol VARCHAR,ts_ms BIGINT,bid {PRICE},ask {PRICE},
        bid_size {PRICE},ask_size {PRICE},bid_depth {PRICE},ask_depth {PRICE},source VARCHAR,
        PRIMARY KEY (venue,symbol,ts_ms,source),
        CHECK (bid>0 AND bid<ask AND bid_size>0 AND ask_size>0 AND bid_depth>=0 AND ask_depth>=0))""")
    with TemporaryDirectory(dir=root) as temp:
        path = Path(temp) / "quotes.csv"
        with path.open("w", encoding="utf-8", newline="") as out:
            csv.writer(out).writerows(depth_rows(root, contracts))
        if path.stat().st_size:
            db.execute("CREATE TEMP TABLE samples AS FROM depth LIMIT 0")
            db.execute(f"COPY samples FROM {sql_path(path)} (HEADER false)")
            db.execute(
                "INSERT INTO depth SELECT DISTINCT * FROM samples WHERE ts_ms>=? AND ts_ms<?",
                [start * 1000, end * 1000],
            )
    for name in ("candles", "marks", "funding"):
        pattern = root / "tables" / name / "venue=*" / "symbol=*" / "data.parquet"
        db.execute(f"""CREATE VIEW {name} AS
           SELECT d.* FROM read_parquet({catalog_path(root, pattern)},hive_partitioning=true) d
           SEMI JOIN contracts USING (venue,symbol)
           WHERE t >= {int(start)} AND t {"<=" if name == "marks" else "<"} {int(end)}""")
    register_backfills(db, root, start, end)
    short = root / "tables" / "short"
    if any(short.glob("*/*/*.parquet")):
        # A venue can reuse a ticker. A monthly trade file may also contain
        # prints from a previous listing that must not seed this contract.
        db.execute(f"""CREATE VIEW candles_10s AS
            SELECT d.* FROM read_parquet({catalog_path(root, short / "*/*/*.parquet")},
                                         hive_partitioning=true,union_by_name=true) d
            JOIN contracts USING(venue,symbol)
            WHERE t>=greatest({int(start)},launch//10*10) AND t<{int(end)}""")
        db.execute("""CREATE VIEW short_coverage AS
            SELECT venue,symbol,min(t) AS first_t,max(t)+10 AS end_t,count(*) AS traded_bars,
                   count(trade_count) AS counted_bars,sum(trade_count) AS trades
            FROM candles_10s GROUP BY ALL""")
        # Generate the valuation grid on demand. The traded series remains
        # sparse so a strategy cannot accidentally treat a synthetic bar as a fill.
        db.execute(f"""CREATE MACRO gate_bars_10s(contract,begin_t,end_t) AS TABLE
            WITH prior AS (
                SELECT arg_max(close,t) AS price FROM candles_10s
                WHERE symbol=contract AND venue='gate' AND t<begin_t
            ), data AS (
                SELECT grid.t,open,high,low,volume,quote_volume,trade_count,
                       coalesce(last_value(close IGNORE NULLS) OVER
                       (ORDER BY grid.t ROWS UNBOUNDED PRECEDING),prior.price) AS price,
                       close IS NULL AS synthetic
                FROM range(greatest(begin_t,{int(start)}),least(end_t,{int(end)}),10) grid(t)
                CROSS JOIN prior LEFT JOIN
                    (SELECT * FROM candles_10s WHERE symbol=contract AND venue='gate'
                     AND t>=begin_t AND t<end_t) observations USING(t)
            )
            SELECT t,coalesce(open,price) AS open,coalesce(high,price) AS high,
                   coalesce(low,price) AS low,price AS close,coalesce(volume,0) AS volume,
                   if(synthetic,0,quote_volume) AS quote_volume,
                   if(synthetic,0,trade_count) AS trade_count,synthetic
            FROM data WHERE price IS NOT NULL ORDER BY t""")
    db.execute("""CREATE VIEW trading AS
        SELECT c.venue,c.symbol,t,volume,volume_unit,
               volume::DECIMAL(32,12)*multiplier AS base_volume,quote_volume,trade_count,
               taker_buy_volume,volume-taker_buy_volume AS taker_sell_volume,
               taker_buy_quote_volume,quote_volume-taker_buy_quote_volume AS taker_sell_quote_volume,
               synthetic,reported
        FROM candles c JOIN contracts USING (venue,symbol)""")
    db.execute(
        "CREATE TABLE snapshot AS SELECT ?::BIGINT AS start_t,?::BIGINT AS end_t",
        [start, end],
    )
    db.execute("""CREATE TABLE absent_archives(venue VARCHAR,symbol VARCHAR,kind VARCHAR,
                                                start_t BIGINT,end_t BIGINT)""")
    absent = []
    for s in contracts.values():
        imported = inventory(root, s).get("archives", {})
        kinds = (
            ["candles", "marks"]
            if s.venue == "gate"
            else ["candles", "marks", "funding", "index"]
        )
        for name, first, stop in months(max(start, s.launch), end):
            if stop <= end:
                for kind in kinds:
                    if (
                        name not in imported.get(kind, [])
                        and not archive(root, s, kind, name).path.is_file()
                    ):
                        absent.append((s.venue, s.symbol, kind, first, stop))
    if absent:
        db.executemany("INSERT INTO absent_archives VALUES (?,?,?,?,?)", absent)
    db.execute(f"""CREATE TABLE range_corrections(
        venue VARCHAR,symbol VARCHAR,t BIGINT,original_high {PRICE},original_low {PRICE})""")
    db.execute("""CREATE TABLE checked_funding_gaps(
        venue VARCHAR,symbol VARCHAR,previous_t BIGINT,next_t BIGINT,
        PRIMARY KEY(venue,symbol,previous_t,next_t))""")
    checked = []
    for venue, symbol in contracts:
        for path in (root / "sources" / venue / "funding" / symbol).glob("*-*.json"):
            left, right = map(int, path.stem.split("-"))
            if right - left <= 9 * 3600:
                continue
            rows = json_rows(path)
            if len(rows) != 2:
                continue
            times = sorted(
                (row["t"] if venue == "gate" else row["fundingTime"] // 1000)
                // 3600
                * 3600
                for row in rows
            )
            if times == [left, right - 3600]:
                checked.append((venue, symbol, *times))
    if checked:
        db.executemany("INSERT INTO checked_funding_gaps VALUES (?,?,?,?)", checked)
    corrections = []
    for item in contracts.values():
        metadata = partition(root, item, "candles").with_suffix(".json")
        if metadata.exists():
            corrections.extend(
                (item.venue, item.symbol, *values)
                for values in json_rows(metadata)["original_ranges"]
            )
    if corrections:
        db.executemany("INSERT INTO range_corrections VALUES (?,?,?,?,?)", corrections)
    db.execute("""CREATE VIEW coverage AS
        WITH c AS (SELECT venue,symbol,min(t) AS first_t,max(t)+300 AS last_exclusive,
            count(*) AS bars,countif(synthetic) AS carried,countif(NOT reported) AS missing_rows,
            countif(quote_volume IS NULL) AS missing_turnover,
            countif(trade_count IS NULL) AS missing_count,
            countif(taker_buy_quote_volume IS NULL) AS missing_taker_buy
            FROM candles GROUP BY ALL),
        f AS (SELECT venue,symbol,min(t) AS first_payment,max(t) AS last_payment,
            count(*) AS payments,countif(mark IS NULL) AS unpriced,
            max(t-previous) AS longest_payment_gap
            FROM (SELECT *,lag(t) OVER(PARTITION BY venue,symbol ORDER BY t) AS previous FROM funding)
            GROUP BY ALL),
        m AS (SELECT venue,symbol,count(*) AS marks,count(index_price) AS indices FROM marks GROUP BY ALL),
        d AS (SELECT venue,symbol,countif(source='monthly') AS depth_samples,
                     countif(source='quote') AS quotes FROM depth GROUP BY ALL)
        SELECT venue,symbol,launch,status,first_t,last_exclusive,bars,carried,missing_rows,
               (last_exclusive-first_t)//300-bars AS candle_gaps,
               (first_t-greatest(start_t,launch//300*300))//300 AS leading_slots,
               (end_t-last_exclusive)//300 AS trailing_slots,
               first_payment,last_payment,payments,unpriced,longest_payment_gap,
               marks,indices,depth_samples,quotes,missing_turnover,missing_count,missing_taker_buy
        FROM contracts CROSS JOIN snapshot LEFT JOIN c USING(venue,symbol) LEFT JOIN f USING(venue,symbol)
        LEFT JOIN m USING(venue,symbol) LEFT JOIN d USING(venue,symbol)""")


def publish_catalog(root: Path, start: int, end: int):
    """Replace the catalogue only after all tables and views bind successfully."""
    root = root.resolve()
    with TemporaryDirectory(dir=root) as directory:
        new = Path(directory) / DATABASE
        with duckdb.connect(str(new), config={"threads": 4}) as db:
            db.execute("BEGIN")
            create_catalog(db, root, start, end)
            db.execute("COMMIT")
        new.replace(root / DATABASE)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--start", type=int, default=START)
    parser.add_argument("--end", type=int, default=int(time.time()) // STEP * STEP)
    parser.add_argument("--audit", action="store_true")
    args = parser.parse_args()
    if (
        args.start % STEP
        or args.end % STEP
        or args.start >= args.end
        or args.end > time.time()
    ):
        parser.error("Expected a closed UTC window")
    publish_catalog(args.root, args.start, args.end)
    if args.audit:
        with connect(args.root) as db:
            path = args.root / "coverage.csv"
            db.execute(
                f"COPY (SELECT * FROM coverage ORDER BY venue,symbol) TO {sql_path(path)} (HEADER)"
            )
            summary = db.execute(
                """SELECT venue,count(*) AS contracts,count(bars) AS priced,
                sum(bars) AS candles,sum(carried) AS carried,sum(candle_gaps) AS gaps,
                sum(payments) AS payments,sum(unpriced) AS unpriced,sum(marks) AS marks,
                sum(depth_samples) AS depth FROM read_csv_auto(?) GROUP BY venue""",
                [str(path)],
            )
            for row in summary.fetchall():
                print(dict(zip((c[0] for c in summary.description), row, strict=True)))
            for name in (
                "short_coverage",
                "option_coverage",
                "option_contract_coverage",
            ):
                if db.execute(
                    "SELECT 1 FROM duckdb_views() WHERE view_name=?", [name]
                ).fetchone():
                    target = args.root / f"{name}.csv"
                    db.execute(
                        f"COPY (SELECT * FROM {name} ORDER BY 1,2) TO {sql_path(target)} (HEADER)"
                    )


if __name__ == "__main__":
    main()
