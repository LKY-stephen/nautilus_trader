"""Import Gate ten-second candles and partial recent trade windows for short-delay replays."""

import argparse
import gzip
import json
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import duckdb

from .archives import ROOT, START, STEP, archive, inventory, listings, months
from .normalize import GATE_COLUMNS, PRICE, load_csv, partition, publish, series_csv


def recent_trades(root):
    files = defaultdict(list)
    base = root / "sources" / "gate" / "trades"
    for path in base.glob("*/*USDT.json.gz"):
        stamp = int(path.parent.name)
        name = path.name.removesuffix("USDT.json.gz") + "_USDT"
        files[name, datetime.fromtimestamp(stamp, UTC).strftime("%Y-%m")].append(path)
    return files


def aggregate(paths):
    buckets = {}
    for path in paths:
        with gzip.open(path) as stream:
            trades = json.load(stream, parse_float=Decimal)
        for t, ident, p, v in sorted(
            trades, key=lambda row: (Decimal(row[0]), int(row[1]))
        ):
            price = Decimal(p)
            size = abs(Decimal(v))
            stamp = int(Decimal(t)) // 10 * 10
            if (
                price <= 0
                or not size
                or not int(path.parent.name) <= stamp < int(path.parent.name) + 300
            ):
                raise ValueError(f"Invalid trade in {path}")
            bar = buckets.setdefault(stamp, [Decimal(0), price, price, price, price])
            bar[0] += size
            bar[1] = price
            bar[2] = max(bar[2], price)
            bar[3] = min(bar[3], price)
    return "".join(
        f"{t},{v},{c},{h},{low},{o}\n" for t, (v, c, h, low, o) in buckets.items()
    ).encode()


def build_short(root, listing, period, left, end, trades):
    target = partition(root, listing, "short").with_name(period + ".parquet")
    flow = partition(root, listing, "flow").with_name(period + ".parquet")
    if flow.exists() or (
        target.exists() and end <= inventory(root, listing).get("end", 0)
    ):
        return 0
    original = archive(root, listing, "short", period).path
    data = []
    if original.exists():
        data.append(gzip.decompress(original.read_bytes()))
    else:
        if trades:
            data.append(aggregate(trades))
        for path in (root / "sources" / "gate" / "short" / listing.symbol).glob(
            "*.json"
        ):
            first, last = map(int, path.stem.split("-"))
            if last > left and first < end:
                data.append(series_csv(path, True))
    if not data:
        return 0
    with duckdb.connect(config={"threads": 1, "memory_limit": "768MB"}) as db:
        load_csv(db, "raw", GATE_COLUMNS, data, root)
        db.execute(
            "DELETE FROM raw WHERE t<? OR t>=? OR v=0",
            [max(left, listing.launch // 10 * 10), end],
        )
        bad = db.execute("""SELECT t FROM raw WHERE t%10<>0 OR v<0 OR l<=0 OR l>least(o,c)
                       OR h<greatest(o,c) OR v IS NULL OR c IS NULL LIMIT 1""").fetchone()
        if bad:
            raise ValueError(f"Invalid 10s candle at {bad[0]}")
        conflict = db.execute(
            """SELECT t FROM raw GROUP BY t HAVING count(DISTINCT(o,h,l,c,v))>1 LIMIT 1"""
        ).fetchone()
        if conflict:
            raise ValueError(f"Conflicting 10s candle at {conflict[0]}")
        return publish(
            db,
            target,
            f"""SELECT t,o AS open,h AS high,l AS low,c AS close,v AS volume,
            max(q) AS quote_volume,NULL::BIGINT AS trade_count,NULL::{PRICE} AS taker_buy_volume,
            NULL::{PRICE} AS taker_buy_quote_volume FROM raw GROUP BY ALL ORDER BY t""",
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--start", type=int, default=START)
    parser.add_argument("--end", type=int, default=int(time.time()) // STEP * STEP)
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    if (
        args.start % 10
        or args.end % 10
        or args.start >= args.end
        or args.end > time.time()
    ):
        parser.error("Expected a closed 10s window")
    trades = recent_trades(args.root)
    selected = [s for s in listings(args.root) if s.venue == "gate" and s.active]
    jobs = [
        (s, month, left, min(stop, args.end))
        for month, left, stop in months(args.start, args.end)
        for s in selected
        if s.launch < stop
    ]

    def run(job):
        s, period, left, right = job
        try:
            return build_short(
                args.root, s, period, left, right, trades[s.symbol, period]
            )
        except (ValueError, ArithmeticError, duckdb.Error) as exc:
            print("failed", period, s.symbol, str(exc)[:180], flush=True)
            return -1

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        numbers = list(pool.map(run, jobs))
    print("short bars", sum(max(0, n) for n in numbers), "failed", numbers.count(-1))
    if -1 in numbers:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
