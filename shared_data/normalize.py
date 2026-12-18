"""Build exact, partitioned five-minute series from the public exchange caches."""

import argparse
import gzip
import json
import re
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from tempfile import NamedTemporaryFile

import duckdb

from .archives import (
    DAY,
    ROOT,
    START,
    STEP,
    Listing,
    archive,
    atomic,
    checked_bytes,
    imported_until,
    inventory,
    listings,
    months,
)

# Keep integers for UTC times and fixed-point decimals for market quantities. DuckDB
# rounds on decimal casts, so reject out-of-scale input before it reaches the cast.
PRICE = "DECIMAL(38,18)"
OVERPRECISION = re.compile(rb"\.[0-9]{18}[0-9]*[1-9]")
SCIENTIFIC = re.compile(rb"[0-9]+(?:\.[0-9]+)?[eE][+-]?[0-9]+")
GATE_COLUMNS = "t,v,c,h,l,o,q"
BINANCE_COLUMNS = "ms,o,h,l,c,v,end_ms,q,n,b,bq,ignored"


def sources(root: Path, listing: Listing, kind: str, start: int, end: int):
    """Read archives plus the REST tail, including one month for a previous close."""
    left = start - 31 * DAY if kind in ("candles", "marks", "mark4h") else start
    if kind != "mark4h" and (
        kind not in {"funding", "index"} or listing.venue == "binance"
    ):
        for month, _, stop in months(max(left, listing.launch), end):
            path = archive(root, listing, kind, month).path
            if path.is_file():
                yield path
    directory = root / "sources" / listing.venue / kind / listing.symbol
    if listing.venue == "binance" and kind in ("candles", "marks", "index"):
        yield from sorted(directory.glob("????-??-??.zip"))
    for path in sorted(directory.glob("*.json")):
        bounds = path.stem.split("-")
        if len(bounds) == 2 and (int(bounds[0]) >= end or int(bounds[1]) <= left):
            continue
        yield path


def json_rows(path: Path):
    return json.loads(path.read_bytes(), parse_float=Decimal)


def series_csv(path: Path, gate: bool) -> bytes:
    if path.suffix != ".json":
        data = checked_bytes(path, path.read_bytes())
        if data.startswith(b"open_time,"):
            data = data.partition(b"\n")[2]
        return data
    rows = json_rows(path)
    if gate:
        return "".join(
            f"{r['t']},{r['v']},{r['c']},{r['h']},{r['l']},{r['o']},{r.get('sum', '')}\n"
            for r in rows
        ).encode()
    return "".join(",".join(map(str, row)) + "\n" for row in rows).encode()


def sql_path(path: Path | str) -> str:
    return "'" + str(path).replace("'", "''") + "'"


def catalog_path(root: Path, pattern: Path) -> str:
    """Resolve a published Parquet glob against the checkout at query time."""
    # DuckDB splits file_search_path on commas for relative paths. Join the single
    # snapshot root explicitly so a comma in a directory name cannot select another dataset.
    relative = pattern.relative_to(root).as_posix()
    return f"path_join(current_setting('file_search_path'), {sql_path(relative)})"


def load_csv(db, name: str, columns: str, chunks, root: Path):
    """Combine only one symbol at a time, keeping memory bounded during a rebuild."""
    with NamedTemporaryFile(dir=root, suffix=".csv", delete=False) as stream:
        path = Path(stream.name)
    try:
        with path.open("wb") as stream:
            for data in chunks:
                if not data.strip():
                    continue
                if b"E" in data or b"e" in data:
                    data = SCIENTIFIC.sub(
                        lambda m: format(Decimal(m[0].decode()), "f").encode(), data
                    )
                if OVERPRECISION.search(data):
                    raise ValueError(f"Unsupported decimal precision in {name}")
                stream.write(data.rstrip() + b"\n")
        types = {
            key: (
                "VARCHAR"
                if key == "event_type"
                else "BIGINT"
                if key in {"t", "ms", "end_ms", "n", "step", "period"}
                else PRICE
            )
            for key in columns.split(",")
        }
        if path.stat().st_size:
            db.execute(
                f"""CREATE TEMP TABLE {name} AS SELECT * FROM
                read_csv(?,header=false,auto_detect=false,null_padding=true,columns={types})""",
                [str(path)],
            )
        else:
            definition = ",".join(f"{key} {kind}" for key, kind in types.items())
            db.execute(f"CREATE TEMP TABLE {name}({definition})")
    finally:
        path.unlink(missing_ok=True)


def partition(root: Path, listing: Listing, table: str) -> Path:
    return (
        root
        / "tables"
        / table
        / f"venue={listing.venue}"
        / f"symbol={listing.symbol}"
        / "data.parquet"
    )


def publish(db, path: Path, query: str) -> int:
    """Publish only an entirely validated partition, with no half-written files."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, suffix=".part", delete=False) as stream:
        temp = Path(stream.name)
    try:
        count = db.execute(
            f"COPY ({query}) TO {sql_path(temp)} (FORMAT parquet, COMPRESSION zstd, ROW_GROUP_SIZE 16384)"
        ).fetchone()[0]
        temp.replace(path)
        return count
    finally:
        temp.unlink(missing_ok=True)


def verify_kline(db, root, listing, t):
    """Require a matching independent aggregation before resolving a disagreement."""
    path = root / "sources" / "binance" / "verification" / listing.symbol / f"{t}.json"
    if listing.venue != "binance" or not path.is_file():
        raise ValueError(f"Conflicting candles at {t}")
    rows = json_rows(path)
    if len(rows) != 5 or any(
        row[0] != (t + i * 60) * 1000 or row[6] != row[0] + 59999
        for i, row in enumerate(rows)
    ):
        raise ValueError(f"Incomplete evidence at {t}")
    values = (
        Decimal(rows[0][1]),
        max(Decimal(r[2]) for r in rows),
        min(Decimal(r[3]) for r in rows),
        Decimal(rows[-1][4]),
        *(sum(Decimal(r[i]) for r in rows) for i in (5, 7, 8, 9, 10)),
    )
    matches = db.execute(
        "SELECT o,h,l,c,v,q,n,b,bq FROM bars WHERE t=?", [t]
    ).fetchall()
    trades = root / "sources" / "binance" / "trading" / listing.symbol / f"{t}.json"
    if trades.is_file():
        values = tuple(Decimal(str(value)) for value in json_rows(trades))
        # Some exchange files and REST pages disagree on different volume
        # fields. Require the trade reconstruction to match prices and count.
        if not any(row[:4] == values[:4] and row[6] == values[6] for row in matches):
            raise ValueError(
                f"Trade summary disagrees with kline prices or count at {t}"
            )
    elif values not in matches:
        raise ValueError(f"Unresolved candle at {t}")
    db.execute("DELETE FROM bars WHERE t=?", [t])
    db.execute("INSERT INTO bars VALUES (?,?,?,?,?,?,?,?,?,?)", [t, *values])


def sealed_end(root, listing, start, end, kind):
    receipt = inventory(root, listing)
    if not receipt:
        return 0
    sealed = imported_until(receipt, kind)
    if start != receipt["start"] or end < sealed:
        raise ValueError(
            "Cannot truncate compacted history. Use a separate import root."
        )
    return sealed


def build_candles(db, root: Path, listing: Listing, start: int, end: int) -> int:
    gate = listing.venue == "gate"
    sealed = sealed_end(root, listing, start, end, "candles")
    path = partition(root, listing, "candles")
    paths = sources(root, listing, "candles", sealed or start, end)
    load_csv(
        db,
        "raw",
        GATE_COLUMNS if gate else BINANCE_COLUMNS,
        (series_csv(path, gate) for path in paths),
        root,
    )
    time_column = "t" if gate else "ms // 1000"
    trades = f"NULL::BIGINT n,NULL::{PRICE} b,NULL::{PRICE} bq" if gate else "n,b,bq"
    if (
        not gate
        and db.execute(
            "SELECT 1 FROM raw WHERE ms%300000<>0 OR end_ms<>ms+299999 OR n<0 OR b<0 OR bq<0 LIMIT 1"
        ).fetchone()
    ):
        raise ValueError("Invalid Binance kline")
    db.execute(
        f"""CREATE TEMP TABLE bars AS SELECT {time_column} AS t,o,h,l,c,v,q,{trades}
                   FROM raw WHERE {time_column} >= ? AND {time_column} < ?""",
        [max(sealed, listing.launch // STEP * STEP), end],
    )
    invalid = db.execute("""SELECT t FROM bars WHERE t IS NULL OR t%300<>0 OR v IS NULL OR v<0 OR q<0
        OR o IS NULL OR c IS NULL OR l IS NULL OR h IS NULL
        OR least(l,h,o,c)<=0 OR l>h LIMIT 1""").fetchone()
    if invalid:
        raise ValueError(f"Invalid candle at {invalid[0]}")
    # A few archived Gate closes lie outside the published range. Widen only the
    # affected bound, retaining the original two values for audit.
    corrections = db.execute(
        "SELECT t,h,l FROM bars WHERE l>least(o,c) OR h<greatest(o,c)"
    ).fetchall()
    if corrections:
        db.execute(
            "UPDATE bars SET h=greatest(o,c,h),l=least(o,c,l) WHERE l>least(o,c) OR h<greatest(o,c)"
        )
    # A repeated REST page may overlap another page or a newly published archive.
    # Retain richer trade statistics but never silently choose between different prices.
    revised = 0
    disputed = set()
    if not gate:
        disputed.update(
            int(path.stem)
            for path in (
                root / "sources" / "binance" / "trading" / listing.symbol
            ).glob("*.json")
            if max(sealed, start) <= int(path.stem) < end
        )
    if (
        disputed
        or db.execute("SELECT count(*)<>count(DISTINCT t) FROM bars").fetchone()[0]
    ):
        if gate:
            # The Gate REST response reports exact quantities and turnover.
            # A more recent exchange response can also revise a boundary print.
            # Prefer the complete REST row and record how many archive rows changed.
            revised = db.execute("""SELECT count(*) FROM bars a JOIN bars b USING (t)
                WHERE a.q IS NULL AND b.q IS NOT NULL
                AND (a.o,a.h,a.l,a.c,a.v)<>(b.o,b.h,b.l,b.c,b.v)""").fetchone()[0]
            db.execute("""DELETE FROM bars AS a USING bars AS b
                WHERE a.t=b.t AND a.q IS NULL AND b.q IS NOT NULL""")
        conflicts = db.execute("""SELECT t FROM bars GROUP BY t HAVING
            count(DISTINCT (o,h,l,c,v))>1 OR count(DISTINCT q)>1 OR count(DISTINCT (n,b,bq))>1""").fetchall()
        disputed.update(t for (t,) in conflicts)
        for t in disputed:
            verify_kline(db, root, listing, t)
        db.execute(
            "CREATE OR REPLACE TEMP TABLE bars AS SELECT DISTINCT ON(t) * FROM bars ORDER BY t,q NULLS LAST"
        )
    if sealed:
        # Only replay traded or explicitly reported bars. Regenerate gaps from
        # earlier closes so an absent row remains distinguishable on refresh.
        previous = json_rows(path.with_suffix(".json"))
        corrections.extend(
            row for row in previous["original_ranges"] if row[0] < sealed
        )
        revised += previous["revised_by_api"]
        db.execute(
            f"""INSERT INTO bars SELECT t,open,high,low,close,volume,quote_volume,
                       trade_count,taker_buy_volume,taker_buy_quote_volume
                       FROM read_parquet({sql_path(path)}) WHERE t<? AND reported""",
            [sealed],
        )
    flow = partition(root, listing, "flow").parent
    if gate and flow.is_dir() and any(flow.glob("*.parquet")):
        # Preserve exchange OHLC while recovering fractional quantities and
        # turnover directly from the prints. A real trade can also seed a gap.
        db.execute(
            f"""CREATE TEMP TABLE prints AS
            SELECT start_t AS t,open,high,low,close,volume,quote_volume,trade_count,
               taker_buy_volume,taker_buy_quote_volume
            FROM read_parquet({sql_path(flow / "*.parquet")},hive_partitioning=false)
            WHERE start_t>=? AND start_t<?""",
            [max(start, listing.launch // STEP * STEP), end],
        )
        db.execute("""CREATE OR REPLACE TEMP TABLE bars AS SELECT
            t,if(a.v>0 OR f.t IS NULL,a.o,f.open) AS o,if(a.v>0 OR f.t IS NULL,a.h,f.high) AS h,
            if(a.v>0 OR f.t IS NULL,a.l,f.low) AS l,if(a.v>0 OR f.t IS NULL,a.c,f.close) AS c,
            coalesce(f.volume,a.v) AS v,coalesce(f.quote_volume,a.q) AS q,
            coalesce(f.trade_count,a.n) AS n,coalesce(f.taker_buy_volume,a.b) AS b,
            coalesce(f.taker_buy_quote_volume,a.bq) AS bq
            FROM bars a FULL OUTER JOIN prints f USING(t)""")
    if not gate:
        invalid = db.execute("SELECT t FROM bars WHERE b>v OR bq>q LIMIT 1").fetchone()
        if invalid:
            raise ValueError(f"Taker volume exceeds total volume at {invalid[0]}")
    first = db.execute("SELECT min(t) FROM bars WHERE v>0").fetchone()[0]
    seed = None
    if sealed and (first is None or first > start):
        previous_close = db.execute(
            f"""SELECT close FROM read_parquet({sql_path(path)})
                                        WHERE t=? AND synthetic""",
            [start],
        ).fetchone()
        if previous_close:
            seed = previous_close[0]
            first = start
    seed_file = root / "sources" / "gate" / "seed" / listing.symbol / f"{start}.json"
    if gate and (first is None or first > start) and seed_file.exists():
        # A closed four-hour candle ending exactly at the requested boundary
        # establishes the same prior close, even when the 5m archive is absent.
        for row in json_rows(seed_file):
            if row["t"] + 14400 == start and listing.launch <= row["t"]:
                seed = Decimal(str(row["c"]))
                if not seed.is_finite() or seed <= 0 or seed.as_tuple().exponent < -18:
                    raise ValueError("Invalid previous close")
                first = start
    if first is None:
        return 0
    lower = max(start, listing.launch // STEP * STEP, first)
    # Include a prior seed in the window, then clip the result. Never use a future close.
    query = f"""
        WITH grid AS (
            SELECT g.t, o,h,l,c,v,q,n,b,bq,
                   coalesce(last_value(CASE WHEN v>0 THEN c END IGNORE NULLS)
                   OVER (ORDER BY g.t ROWS UNBOUNDED PRECEDING),{seed if seed else "NULL"}::{PRICE}) AS prior
            FROM range({first},{end},300) AS g(t) LEFT JOIN bars USING(t)
        )
        SELECT t,if(v>0,o,prior) AS open,if(v>0,h,prior) AS high,if(v>0,l,prior) AS low,
               prior AS close,coalesce(v,0) AS volume,if(v>0,q,0) AS quote_volume,
               if(v>0,n,0) AS trade_count,if(v>0,b,0) AS taker_buy_volume,
               if(v>0,bq,0) AS taker_buy_quote_volume,coalesce(v,0)=0 AS synthetic,
               v IS NOT NULL AS reported
        FROM grid WHERE t>={lower} ORDER BY t
    """
    count = publish(db, path, query)
    atomic(
        path.with_suffix(".json"),
        json.dumps(
            {
                "start": start,
                "end": end,
                "first": lower,
                "seed": seed,
                "original_ranges": corrections,
                "revised_by_api": revised,
            },
            default=str,
        ).encode(),
    )
    return count


def funding_csv(path: Path, gate: bool) -> bytes:
    if path.suffix == ".zip":
        raw = checked_bytes(path, path.read_bytes())
        if raw.startswith(b"calc_time,"):
            raw = raw.partition(b"\n")[2]
        return raw
    if gate:
        return "".join(
            f"{int(row['t']) * 1000},,{row['r']},\n" for row in json_rows(path)
        ).encode()
    return "".join(
        f"{row['fundingTime']},,{row['fundingRate']},{row.get('markPrice') or ''},{row.get('rateType', '')}\n"
        for row in json_rows(path)
    ).encode()


def _recover_gate_marks(
    db: duckdb.DuckDBPyConnection,
    root: Path,
    listing: Listing,
    start: int,
    end: int,
) -> None:
    directory = root / "sources" / "gate" / "funding_updates" / listing.symbol

    if directory.is_dir():
        load_csv(
            db,
            "updates",
            "t,rate,interest,premium_bid,premium_ask,mark,index_price,samples",
            (gzip.decompress(p.read_bytes()) for p in sorted(directory.glob("*.gz"))),
            root,
        )

        # Multiple funding estimates may share a timestamp. Only use prices when
        # the observations at that exact time agree.
        db.execute(
            """CREATE TEMP TABLE observations AS
            SELECT t,min(mark) AS mark,min(index_price) AS index_price
            FROM updates WHERE t BETWEEN ? AND ? GROUP BY t
            HAVING count(mark)=count(*) AND min(mark)>0 AND min(mark)=max(mark)
               AND count(index_price)=count(*) AND min(index_price)>0
               AND min(index_price)=max(index_price)""",
            [max(start, listing.launch), end],
        )
        db.execute("""UPDATE closes AS c SET index_price=o.index_price
            FROM observations o WHERE c.t=o.t AND c.mark=o.mark AND c.index_price IS NULL""")
        db.execute("""INSERT INTO closes
            SELECT t,mark,index_price,t*1000000000,'funding_update' FROM observations
            ANTI JOIN closes USING(t) WHERE t%300=0""")

        # Preserve the scheduled mark whenever available. A delayed payment can
        # use a price published with the matching rate at the actual payment time.
        db.execute("""UPDATE payments AS p SET paid_mark=o.mark
            FROM observations o JOIN updates u USING(t)
            WHERE p.paid_ms=o.t*1000 AND p.rate=u.rate
            AND NOT EXISTS (SELECT 1 FROM closes c WHERE c.t=p.t)""")

        # As with the mark tick archive, retain the last real observation of
        # an otherwise empty bucket. Never carry a prior boundary forward.
        db.execute("""INSERT INTO closes
            WITH latest AS (
                SELECT (t+299)//300*300 AS boundary,max(t) AS observed
                FROM updates GROUP BY boundary
            )
            SELECT b.boundary,o.mark,o.index_price,o.t*1000000000,'funding_update_tick'
            FROM latest b JOIN observations o ON o.t=b.observed
            ANTI JOIN closes c ON c.t=b.boundary WHERE o.t<b.boundary""")


def build_financing(db, root: Path, listing: Listing, start: int, end: int) -> int:
    """Keep signed payments and marks known by the actual publication time."""
    gate = listing.venue == "gate"
    sealed = sealed_end(root, listing, start, end, "funding")
    marks = list(sources(root, listing, "marks", sealed or start, end))
    if gate:
        load_csv(
            db,
            "ticks",
            "ts,i,m",
            (
                gzip.decompress(path.read_bytes())
                for path in marks
                if path.suffix == ".gz"
            ),
            root,
        )
        load_csv(
            db,
            "bars",
            GATE_COLUMNS,
            (series_csv(path, True) for path in marks if path.suffix == ".json"),
            root,
        )
        load_csv(
            db,
            "coarse",
            GATE_COLUMNS,
            (
                series_csv(path, True)
                for path in sources(root, listing, "mark4h", sealed or start, end)
            ),
            root,
        )
        load_csv(
            db,
            "indices",
            GATE_COLUMNS,
            (
                series_csv(path, True)
                for path in sources(root, listing, "index", sealed or start, end)
            ),
            root,
        )
        db.execute("""
            CREATE TEMP TABLE prices AS
            SELECT (floor(ts)::BIGINT // 300+1)*300 AS t, m AS mark,i AS index_price,
                   (ts::DECIMAL(20,9)*1000000000)::BIGINT AS observed_ns, 3 AS priority
            FROM ticks
            UNION ALL SELECT t+300,bars.c,indices.c,(t+300)*1000000000,1 FROM bars LEFT JOIN indices USING(t)
            UNION ALL SELECT t+14400,c,NULL,(t+14400)*1000000000,2 FROM coarse
        """)
    else:
        load_csv(
            db,
            "bars",
            BINANCE_COLUMNS,
            (series_csv(path, False) for path in marks),
            root,
        )
        load_csv(
            db,
            "indices",
            BINANCE_COLUMNS,
            (
                series_csv(path, False)
                for path in sources(root, listing, "index", sealed or start, end)
            ),
            root,
        )
        if db.execute("""SELECT ms FROM indices GROUP BY ms HAVING ms%300000<>0 OR
               min(c)<=0 OR min(c)<>max(c) OR min(end_ms)<>ms+299999 LIMIT 1""").fetchone():
            raise ValueError("Invalid or conflicting index prices")
        db.execute("""CREATE TEMP TABLE prices AS
            SELECT (ms+300000)//1000 AS t,c AS mark,idx AS index_price,
                   (ms+300000)*1000000 AS observed_ns,1 AS priority
                   FROM bars LEFT JOIN (SELECT ms,max(c) idx FROM indices GROUP BY ms) USING(ms)""")
        if db.execute(
            "SELECT 1 FROM bars WHERE ms%300000<>0 OR end_ms<>ms+299999 LIMIT 1"
        ).fetchone():
            raise ValueError("Misaligned Binance mark")
    if db.execute("""SELECT t FROM prices WHERE t%300<>0 OR mark IS NULL OR mark<=0
                    OR index_price<=0 LIMIT 1""").fetchone():
        raise ValueError("Invalid mark price")
    if db.execute("""SELECT t FROM prices GROUP BY t,priority
                   HAVING min(mark)<>max(mark) LIMIT 1""").fetchone():
        raise ValueError("Conflicting marks from the same source")
    db.execute(
        """CREATE TEMP TABLE closes AS
        SELECT t,arg_min(mark,priority) AS mark,max(index_price) AS index_price,
               arg_min(observed_ns,priority) AS observed_ns,
               CASE min(priority) WHEN 1 THEN '5m' WHEN 2 THEN '4h' ELSE 'tick' END AS source
        FROM prices WHERE t>=? AND t<=? GROUP BY t""",
        [max(start, listing.launch, sealed + 1), end],
    )
    if sealed:
        path = partition(root, listing, "marks")
        db.execute(
            f"""INSERT INTO closes SELECT t,mark,index_price,observed_ns,source
                       FROM read_parquet({sql_path(path)}) WHERE t<=?""",
            [sealed],
        )
    load_csv(
        db,
        "rates",
        "ms,period,rate,paid_mark,event_type",
        (
            funding_csv(path, gate)
            for path in sources(root, listing, "funding", start, end)
        ),
        root,
    )
    # Binance uses a zero mark on some first settlements at launch. Preserve
    # the payment, but do not value it at zero or use a later candle.
    if not gate:
        db.execute("UPDATE rates SET paid_mark=NULL WHERE paid_mark=0")

    if sealed:
        # Retain payment-specific prices separately from scheduled closing marks
        prior = partition(root, listing, "funding")
        db.execute(
            f"""INSERT INTO rates
                SELECT paid_ms,interval_hours,rate,
                    CASE WHEN mark_source='payment' OR
                        (mark_source='funding_update' AND paid_ms<>t*1000) THEN mark END,
                    event_type
                FROM read_parquet({sql_path(prior)}) WHERE paid_ms<?""",
            [sealed * 1000],
        )

    conflict = db.execute("""SELECT ms FROM rates GROUP BY ms
        HAVING min(rate)<>max(rate) OR min(paid_mark)<>max(paid_mark)
               OR count(rate)<>count(*) OR count(DISTINCT event_type)>1 OR min(paid_mark)<=0 LIMIT 1""").fetchone()
    if conflict:
        raise ValueError(f"Invalid or conflicting payment at {conflict[0]}")
    # Regular and special payments can share a scheduled hour. Only identical
    # publication times may be collapsed across overlapping pages.
    db.execute(
        """CREATE TEMP TABLE payments AS
        SELECT ms//3600000*3600 AS t,ms AS paid_ms,max(period) AS interval_hours,
               max(rate) AS rate,max(paid_mark) AS paid_mark,max(event_type) AS event_type
        FROM rates WHERE ms>=? AND ms<? GROUP BY ms""",
        [max(start, listing.launch) * 1000, end * 1000],
    )
    if gate:
        _recover_gate_marks(db, root, listing, start, end)

    publish(db, partition(root, listing, "marks"), "SELECT * FROM closes ORDER BY t")
    return publish(
        db,
        partition(root, listing, "funding"),
        f"""
        SELECT t,paid_ms,rate,interval_hours,coalesce(paid_mark,mark) AS mark,
               if(paid_mark IS NULL,source,'{"funding_update" if gate else "payment"}')
                   AS mark_source,event_type
        FROM payments LEFT JOIN closes USING (t) ORDER BY paid_ms
    """,
    )


def build_one(args, listing):
    if shutil.disk_usage(args.root).free < args.reserve_gib * 1024**3:
        raise OSError("Market import stopped at disk reserve")
    try:
        with duckdb.connect(config={"threads": 1, "memory_limit": "1200MB"}) as db:
            build = build_financing if args.kind == "funding" else build_candles
            return build(db, args.root, listing, args.start, args.end)
    except (ValueError, ArithmeticError, duckdb.Error, OSError) as e:
        print("failed", listing.venue, listing.symbol, str(e)[:350], flush=True)
        return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "kind", nargs="?", default="candles", choices=["candles", "funding"]
    )
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--venue", choices=["gate", "binance"])
    parser.add_argument("--symbol", action="append")
    parser.add_argument("--start", type=int, default=START)
    parser.add_argument("--end", type=int, default=int(time.time()) // STEP * STEP)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--reserve-gib", type=int, default=30)
    args = parser.parse_args()
    if (
        args.start % STEP
        or args.end % STEP
        or args.start >= args.end
        or args.end > time.time()
        or args.reserve_gib < 0
        or args.workers < 1
    ):
        parser.error("Expected a closed five-minute UTC window")
    selected = sorted(
        (
            s
            for s in listings(args.root)
            if s.active
            and s.launch < args.end
            and (not args.venue or s.venue == args.venue)
            and (not args.symbol or s.symbol in args.symbol)
        ),
        key=lambda s: s.launch,
    )
    t = time.monotonic()
    count = errors = empty = 0
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        for i, n in enumerate(pool.map(lambda s: build_one(args, s), selected), 1):
            errors += int(n is None)
            empty += int(n == 0)
            count += n or 0
            if i % 50 == 0 or i == len(selected):
                print(
                    round(time.monotonic() - t),
                    i,
                    "rows",
                    count,
                    "errors",
                    errors,
                    "empty",
                    empty,
                    flush=True,
                )
    if errors:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
