"""Verify published perpetual history and retire its redundant monthly download cache."""

import argparse
import json
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import duckdb

from .archives import ROOT, archive, atomic, inventory, listings, months, receipt_path
from .market_db import connect
from .normalize import json_rows, partition, sql_path


def check_prices(db, path):
    """Validate the entire ordered series, including the previous close of each gap."""
    result = db.execute(f"""
        WITH bars AS (
            SELECT *,lag(t) OVER w AS prev_t,lag(close) OVER w AS prev
            FROM read_parquet({sql_path(path)}) WINDOW w AS (ORDER BY t)
        ) SELECT min(t),max(t)+300,count(*),countif(synthetic),
        countif(t IS NULL OR t%300<>0 OR t-prev_t<>300 OR close<=0 OR low<=0
           OR low>least(close,open) OR high<greatest(open,close)
           OR volume<0 OR volume IS NULL OR open IS NULL OR close IS NULL OR high IS NULL OR low IS NULL
           OR quote_volume<0 OR trade_count<0 OR taker_buy_volume NOT BETWEEN 0 AND volume
           OR taker_buy_quote_volume NOT BETWEEN 0 AND quote_volume
           OR synthetic IS NULL OR reported IS NULL
           OR (synthetic AND (volume<>0 OR trade_count IS DISTINCT FROM 0 OR open<>close
               OR high<>close OR low<>close OR close<>prev OR quote_volume IS DISTINCT FROM 0
               OR taker_buy_volume IS DISTINCT FROM 0 OR taker_buy_quote_volume IS DISTINCT FROM 0))
           OR (NOT synthetic AND (volume<=0 OR NOT reported)))
        FROM bars""").fetchone()
    if not result[2] or result[4]:
        raise ValueError(f"Bad candles in {path}: {result}")
    return result[:4]


def check_partition(db, root, listing, start, end):
    bars = partition(root, listing, "candles")
    meta = json_rows(bars.with_suffix(".json"))
    if (meta["start"], meta["end"]) != (start, end):
        raise ValueError(f"Stale candle metadata for {listing.symbol}")
    first, stop, count, carried = check_prices(db, bars)
    if (first, stop) != (meta["first"], end):
        raise ValueError(f"Inconsistent date range for {listing.symbol}")
    for table, key, invalid in (
        (
            "marks",
            "t",
            "t%300<>0 OR mark IS NULL OR mark<=0 OR index_price<=0 OR observed_ns>t*1000000000 OR observed_ns<(t-300)*1000000000",
        ),
        ("funding", "paid_ms", "rate IS NULL OR paid_ms<t*1000 OR mark<=0"),
    ):
        path = partition(root, listing, table)
        errors, duplicates = (
            db.execute(f"""SELECT countif({invalid}),count(*)-count(DISTINCT {key})
                                         FROM read_parquet({sql_path(path)})""").fetchone()
        )
        if errors or duplicates:
            raise ValueError(f"Invalid {table} in {path}")
    return count, carried


def candidates(root, listing, start, end):
    """Only consider complete months of normalized import scratch data."""
    old = inventory(root, listing)
    consumed = old.get("archives", {})
    files = []
    through = old.get("end", 0)
    for month, left, right in months(max(start, listing.launch), end):
        if right > end or left < start:
            continue
        if listing.venue == "gate":
            flow = partition(root, listing, "flow").with_name(month + ".parquet")
            short = partition(root, listing, "short").with_name(month + ".parquet")
            if flow.is_file() and short.is_file():
                files.append((flow, partition(root, listing, "candles")))
        if right <= through:
            continue
        through = right
        for kind in (
            ("candles", "marks")
            if listing.venue == "gate"
            else ("candles", "marks", "index")
        ):
            output = partition(
                root, listing, "candles" if kind == "candles" else "marks"
            )
            directory = root / "sources" / listing.venue / kind / listing.symbol
            path = archive(root, listing, kind, month).path
            if path.is_file():
                consumed.setdefault(kind, []).append(month)
                if path.parent == directory:
                    files.append((path, output))
            if listing.venue == "binance":
                files.extend(
                    (p, output) for p in directory.glob(f"{month}-[0-9][0-9].zip")
                )
    if not through:
        return [], old
    for kind in ("candles", "marks", "index", "mark4h"):
        directory = root / "sources" / listing.venue / kind / listing.symbol
        for path in directory.glob("*.json"):
            if (
                re.fullmatch(r"\d+-\d+", path.stem)
                and int(path.stem.split("-")[1]) <= through
            ):
                files.append(
                    (
                        path,
                        partition(
                            root, listing, "candles" if kind == "candles" else "marks"
                        ),
                    )
                )
    for path, output in files:
        if (
            path.is_symlink()
            or path.resolve() != path
            or path.stat().st_mtime_ns > output.stat().st_mtime_ns
        ):
            raise ValueError(f"Cannot retire a redirected or newer source: {path}")
    receipt = {"start": start, "end": through, "archives": consumed}
    if old.get("financing_end", 0) > through:
        receipt["financing_end"] = old["financing_end"]
    return [p for p, _ in files], receipt


def compact(root, listing, start, end, apply):
    with duckdb.connect(config={"threads": 1, "memory_limit": "1200MB"}) as db:
        count, carried = check_partition(db, root, listing, start, end)
    files, receipt = candidates(root, listing, start, end)
    size = sum(p.stat().st_size for p in files)
    if apply and files:
        # Commit the receipt before unlinking. The full validated partitions
        # remain readable, including when a cleanup is interrupted.
        atomic(
            receipt_path(root, listing), json.dumps(receipt, sort_keys=True).encode()
        )
        for path in files:
            path.unlink()
    return count, carried, len(files), size


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--venue", choices=["gate", "binance"])
    parser.add_argument("--symbol", action="append")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    root = args.root.resolve()
    with connect(root) as db:
        start, end = db.execute("SELECT * FROM snapshot").fetchone()
        contracts = set(db.execute("SELECT venue,symbol FROM contracts").fetchall())
    selected = [
        s
        for s in listings(root)
        if s.active
        and (s.venue, s.symbol) in contracts
        and (not args.venue or args.venue == s.venue)
        and (not args.symbol or s.symbol in args.symbol)
        and partition(root, s, "candles").is_file()
    ]

    def run(s):
        return compact(root, s, start, end, args.apply)

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        totals = list(pool.map(run, selected))
    print(
        "applied" if args.apply else "dry run",
        len(totals),
        "contracts, candles, carried, files, bytes",
        list(map(sum, zip(*totals, strict=True))),
    )


if __name__ == "__main__":
    main()
