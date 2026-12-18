"""Recover unpublished Gate months from dated public trade pages without storing fills."""

import argparse
import asyncio
import json
import shutil
import time
from collections import Counter
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb
import httpx

from .archives import ROOT, STEP, atomic, listings, months
from .binance_gate import GATE
from .gate_trades import destinations, summarize
from .normalize import json_rows, partition, publish, sql_path


def trade_page(rows, symbol, left, right, *, complete_second=False):
    """Discard the oldest partial second on a full page and request it again in full."""
    if complete_second and right - left != 1:
        raise ValueError("Offset pagination requires a single second")
    if len(rows) > 1000 and not complete_second:
        raise ValueError("Unexpected trade page size")
    trades = []
    for row in rows:
        if row["contract"] != symbol:
            raise ValueError("Incorrect Gate contract")
        stamp = Decimal(str(row["create_time"]))
        price = Decimal(str(row["price"]))
        size = Decimal(str(row["size"]))
        if (
            not all(x.is_finite() for x in (stamp, price, size))
            or not left <= stamp < right
            or price <= 0
            or not size
            or stamp.as_tuple().exponent < -6
            or price.as_tuple().exponent < -12
            or size.as_tuple().exponent < -5
        ):
            raise ValueError(f"Invalid trade for {symbol}")
        trades.append((stamp, int(row["id"]), price, size))
    partial = len(rows) == 1000 and not complete_second
    next_t = int(min(r[0] for r in trades)) + 1 if partial else left
    if next_t >= right:
        raise ValueError(
            f"More than one page of trades in a second for {symbol} at {right - 1}"
        )
    output = [row for row in trades if next_t <= row[0] < right]
    if len({r[1] for r in output}) != len(output):
        raise ValueError("Duplicate trade identifiers")
    return next_t, "".join(f"{t:f},{ident},{p:f},{v:f}\n" for t, ident, p, v in output)


async def _trade_slice(page, symbol, left, right):
    rows = await page(symbol, left, right)
    if len(rows) != 1000 or any(
        Decimal(str(row["create_time"])) < right - 1 for row in rows
    ):
        return trade_page(rows, symbol, left, right)

    # A saturated second cannot be split using Gate's integer time bounds.
    # Request offsets within just that second until a short page confirms its end.
    seen = {int(row["id"]) for row in rows}
    while True:
        extra = await page(symbol, right - 1, right, offset=len(rows))
        if len(extra) > 1000 or any(int(row["id"]) in seen for row in extra):
            raise ValueError("Overlapping or oversized Gate trade page")
        seen.update(int(row["id"]) for row in extra)
        rows.extend(extra)
        if len(extra) < 1000:
            return trade_page(rows, symbol, right - 1, right, complete_second=True)


def publish_trades(root, s, period, source, left, right):
    """Merge a verified slice with other ten-second observations for the same month."""
    short, flow = destinations(root, s, period)
    stage = source.parent
    rows = summarize(
        source,
        stage / "short.parquet",
        stage / "flow.parquet",
        Decimal(s.spec["quanto_multiplier"]),
        left,
        right,
    )
    with duckdb.connect(config={"threads": 1}) as db:
        for target, name, key in ((short, "short", "t"), (flow, "flow", "start_t")):
            data = f"SELECT * FROM read_parquet({sql_path(stage / (name + '.parquet'))},hive_partitioning=false)"
            if target.exists():
                prior = f"read_parquet({sql_path(target)},hive_partitioning=false)"
                data += (
                    f" UNION ALL SELECT * FROM {prior} ANTI JOIN ({data}) USING({key})"
                )
            publish(db, target, data + " ORDER BY " + key)
    return rows


async def collect(args):
    selected = {
        s.symbol: s
        for s in listings(args.root)
        if s.venue == "gate"
        and s.active
        and (not args.symbol or s.symbol in args.symbol)
    }
    if not selected:
        raise ValueError("No active contracts selected")

    def estimate(s):
        candles = partition(args.root, s, "candles")
        if not candles.exists():
            return 0
        return db.execute(
            """SELECT coalesce(sum(trade_count),0) FROM read_parquet(?)
            WHERE t>=? AND t<?""",
            [str(candles), args.start - 31 * 86400, args.start],
        ).fetchone()[0]

    with duckdb.connect(config={"threads": 2}) as db:
        ordered = sorted(selected.values(), key=estimate)
    blocks = list(months(args.start, args.end))
    if len(blocks) != 1:
        raise ValueError("Select one calendar month per run")
    period = blocks[0][0]
    receipt = args.root / "inventory" / "recent" / f"{args.start}-{args.end}.json"
    done = json_rows(receipt) if receipt.exists() else {}
    jobs = iter(s for s in ordered if s.launch < args.end and s.symbol not in done)
    clock = time.monotonic()
    due = 0
    stats = Counter()

    async def page(symbol, left, stop, offset=0):
        nonlocal due
        params = {
            "contract": symbol,
            "from": left,
            "to": stop,
            "limit": 1000,
            "offset": offset,
        }
        for attempt in range(6):
            due = max(due, time.monotonic()) + args.delay
            await asyncio.sleep(max(0, due - time.monotonic()))
            try:
                r = await client.get(GATE + "/trades", params=params)
                if r.status_code in {403, 418, 429}:
                    due = max(due, time.monotonic() + 60)
                    if r.status_code != 429:
                        raise RuntimeError(f"Gate returned {r.status_code}")
                r.raise_for_status()
                stats["pages"] += 1
                return json.loads(r.content, parse_float=Decimal)
            except httpx.HTTPError:
                if attempt == 5:
                    raise
                await asyncio.sleep(2**attempt)

    async def worker():
        for s in jobs:
            if shutil.disk_usage(args.root).free < args.reserve_gib * 1024**3:
                raise OSError("Disk reserve reached")
            first = max(args.start, s.launch // STEP * STEP)
            try:
                with TemporaryDirectory(dir=args.root) as work:
                    raw = Path(work) / "trades.csv"
                    upper = args.end
                    with raw.open("w", encoding="ascii", newline="") as stream:
                        while upper > first:
                            upper, text = await _trade_slice(
                                page, s.symbol, first, upper
                            )
                            stream.write(text)
                    count = 0
                    if raw.stat().st_size:
                        count = await asyncio.to_thread(
                            publish_trades, args.root, s, period, raw, first, args.end
                        )
                done[s.symbol] = count
                stats["trades"] += count
                stats["contracts"] += 1
                atomic(receipt, json.dumps(done, sort_keys=True).encode())
                if stats["contracts"] % 20 == 0:
                    print(round(time.monotonic() - clock), dict(stats), flush=True)
            except (httpx.HTTPError, duckdb.Error, ValueError) as exc:
                print("failed", s.symbol, str(exc)[:180], flush=True)
                stats["failed"] += 1

    async with httpx.AsyncClient(
        timeout=httpx.Timeout(25, connect=10),
        http2=True,
        headers={"X-Gate-Size-Decimal": "1"},
    ) as client:
        await asyncio.gather(*(worker() for _ in range(args.workers)))
    print("finished", dict(stats), flush=True)
    if stats["failed"]:
        raise SystemExit(1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--start", type=int, required=True)
    parser.add_argument("--end", type=int, required=True)
    parser.add_argument("--symbol", action="append")
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument("--delay", type=float, default=0.1)
    parser.add_argument("--reserve-gib", type=int, default=40)
    args = parser.parse_args()
    if (
        args.start % STEP
        or args.end % STEP
        or args.end > time.time()
        or args.start >= args.end
        or args.workers < 1
        or args.delay < 0
        or args.reserve_gib < 0
    ):
        parser.error(
            "Use closed aligned five-minute periods and positive worker counts"
        )
    asyncio.run(collect(args))


if __name__ == "__main__":
    main()
