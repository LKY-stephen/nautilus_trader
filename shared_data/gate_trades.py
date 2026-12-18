"""Build Gate ten-second candles and five-minute trade summaries without retaining raw fills."""

import argparse
import asyncio
import shutil
import time
from collections import Counter
from decimal import Decimal
from pathlib import Path
from tempfile import NamedTemporaryFile

import duckdb
import httpx

from .archives import ROOT, START, STEP, Listing, archive, inventory, listings, months
from .normalize import partition, publish, sql_path


def destinations(root: Path, listing: Listing, month: str):
    return tuple(
        partition(root, listing, table).with_name(f"{month}.parquet")
        for table in ("short", "flow")
    )


def summarize(
    source: Path, short: Path, flow: Path, multiplier: Decimal, start: int, end: int
):
    """Order exchange prints by timestamp and trade ID. Volumes are signed contracts."""
    if (
        not multiplier.is_finite()
        or multiplier <= 0
        or multiplier.as_tuple().exponent < -4
    ):
        raise ValueError("Unsupported contract multiplier")
    with duckdb.connect(config={"threads": 1, "memory_limit": "800MB"}) as db:
        db.execute(f"""CREATE TEMP VIEW records AS
            SELECT (floor(ts)::BIGINT//10)*10 AS t,ts,ident,p,v,
                   abs(v)*p AS turnover
            FROM read_csv({sql_path(source)},header=false,auto_detect=false,
                 columns={{'ts':'DECIMAL(18,6)','ident':'BIGINT','p':'DECIMAL(20,12)','v':'DECIMAL(18,5)'}})
        """)
        db.execute(f"""CREATE TEMP TABLE bars AS
            SELECT t,first(p ORDER BY ts,ident) AS open,max(p) AS high,min(p) AS low,
                   last(p ORDER BY ts,ident) AS close,sum(abs(v)) AS volume,
                   sum(turnover)*{multiplier} AS quote_volume,
                   count(*) AS trade_count,sum(if(v>0,v,0)) AS taker_buy_volume,
                   sum(if(v>0,turnover,0))*{multiplier} AS taker_buy_quote_volume,
                   countif(v=0 OR p<=0 OR p IS NULL OR v IS NULL OR ts IS NULL OR ident IS NULL) AS invalid
            FROM records GROUP BY t ORDER BY t""")
        rows, bad = db.execute(
            "SELECT sum(trade_count),sum(invalid) FROM bars"
        ).fetchone()
        if not rows or bad:
            raise ValueError(f"Invalid exchange trades in {source.name}")
        db.execute("DELETE FROM bars WHERE t<? OR t>=?", [start, end])
        publish(db, short, "SELECT * EXCLUDE (invalid) FROM bars ORDER BY t")
        publish(
            db,
            flow,
            """SELECT t//300*300 AS start_t,
                 arg_min(open,t) AS open,max(high) AS high,min(low) AS low,arg_max(close,t) AS close,
                 sum(volume) AS volume,sum(quote_volume) AS quote_volume,
                 sum(trade_count)::BIGINT AS trade_count,sum(taker_buy_volume) AS taker_buy_volume,
                 sum(taker_buy_quote_volume) AS taker_buy_quote_volume
                 FROM bars GROUP BY start_t ORDER BY start_t""",
        )
        return rows


async def collect(args):
    selected = [
        s
        for s in listings(args.root)
        if s.venue == "gate"
        and s.active
        and (not args.symbol or s.symbol in args.symbol)
    ]
    selected.sort(
        key=lambda s: (s.symbol not in {"BTC_USDT", "ETH_USDT", "1INCH_USDT"}, s.symbol)
    )
    sealed = {s.symbol: inventory(args.root, s).get("end", 0) for s in selected}
    jobs = (
        (s, period, left, right)
        for period, left, right in reversed(list(months(args.start, args.end)))
        if right <= args.end
        for s in selected
        if s.launch < right
    )
    counts = Counter()
    clock = time.monotonic()
    next_request = 0
    async with httpx.AsyncClient(
        follow_redirects=False, timeout=httpx.Timeout(90, connect=22)
    ) as client:

        async def worker():
            nonlocal next_request
            for listing, month, left, right in jobs:
                short, flow = destinations(args.root, listing, month)
                # Gate can publish candles a month before the prints.
                # A compacted OHLC-only partition still needs its trades.
                if (
                    (right <= sealed[listing.symbol] or flow.exists())
                    and short.exists()
                    and db.execute(
                        "SELECT bool_and(trade_count IS NOT NULL) FROM read_parquet(?)",
                        [str(short)],
                    ).fetchone()
                    == (True,)
                ):
                    counts["cached"] += 1
                    continue
                src = archive(args.root, listing, "trades", month)
                for attempt in range(3):
                    now = time.monotonic()
                    due = max(next_request, now)
                    next_request = due + args.delay
                    await asyncio.sleep(due - now)
                    if shutil.disk_usage(args.root).free < args.reserve_gib * 1024**3:
                        raise OSError("Disk reserve reached")
                    temp = None
                    try:
                        with NamedTemporaryFile(
                            dir=args.root, suffix=".csv.gz", delete=False
                        ) as stream:
                            temp = Path(stream.name)
                            async with client.stream("GET", src.url) as response:
                                if response.status_code == 404:
                                    await response.aread()
                                    counts["404"] += 1
                                    print(
                                        "unavailable", month, listing.symbol, flush=True
                                    )
                                    break
                                if response.status_code in {403, 418, 429}:
                                    raise RuntimeError(
                                        f"Throttled at {response.status_code}"
                                    )
                                response.raise_for_status()
                                async for chunk in response.aiter_bytes(
                                    chunk_size=262144
                                ):
                                    await asyncio.to_thread(stream.write, chunk)
                        count = await asyncio.to_thread(
                            summarize,
                            temp,
                            short,
                            flow,
                            Decimal(listing.spec["quanto_multiplier"]),
                            left,
                            right,
                        )
                        counts["saved"] += 1
                        counts["trades"] += count
                        counts["bytes"] += temp.stat().st_size
                        if counts["saved"] % 100 == 0:
                            print(
                                round(time.monotonic() - clock),
                                month,
                                dict(counts),
                                flush=True,
                            )
                        break
                    except (httpx.HTTPError, duckdb.Error, ValueError) as exc:
                        if attempt == 2 or not isinstance(exc, httpx.HTTPError):
                            counts["failed"] += 1
                            print(
                                "failed",
                                listing.symbol,
                                month,
                                type(exc).__name__,
                                str(exc)[:240],
                                flush=True,
                            )
                            break
                        await asyncio.sleep(2**attempt)
                    finally:
                        if temp is not None:
                            temp.unlink(missing_ok=True)

        with duckdb.connect(config={"threads": 1}) as db:
            await asyncio.gather(*(worker() for _ in range(args.workers)))
    print("finished", dict(counts), flush=True)
    if counts["failed"]:
        raise SystemExit(1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", type=int, default=START)
    parser.add_argument("--end", type=int, default=int(time.time()) // STEP * STEP)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument("--delay", type=float, default=0.1)
    parser.add_argument("--reserve-gib", type=int, default=40)
    parser.add_argument("--symbol", action="append")
    args = parser.parse_args()
    if (
        args.workers < 1
        or args.delay < 0
        or args.start >= args.end
        or args.reserve_gib < 0
        or args.end > time.time()
    ):
        parser.error("Invalid window or resource limits")
    asyncio.run(collect(args))


if __name__ == "__main__":
    main()
