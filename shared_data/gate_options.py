"""Ingest public Gate BTC and ETH option minute snapshots, including expired strikes."""

import argparse
import asyncio
import csv
import hashlib
import json
import re
import shutil
import time
from collections import defaultdict
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from tempfile import NamedTemporaryFile
from xml.etree import ElementTree

import duckdb
import httpx

from .archives import ROOT, START, months
from .normalize import catalog_path, publish, sql_path

API = "https://api.gateio.ws/api/v4/options/"
BUCKET = "https://gateio-public-data.s3.amazonaws.com/"
DOWNLOAD = "https://download.gatedata.org/"
ASSETS = ("BTC_USDT", "ETH_USDT")
NS = 1_000_000_000
ARCHIVE_START = 1756684800
BLOCK = 6 * 3600
IDENTITY = r"(BTC_USDT|ETH_USDT)-([0-9]{8})-([0-9]+[.]?[0-9]*)(?:-test)?-([CP])"
COLUMNS = "mark,mark_iv,bid_size,bid,bid_iv,ask_size,ask,ask_iv,delta,gamma,theta,vega"
VALUE = "DECIMAL(18,9)"


async def request(client, url, params=None):
    """Bounded retries with backoff. Record receipt only after reading the entire body."""
    for attempt in range(6):
        try:
            response = await client.get(url, params=params)
            received = time.time_ns()
            response.raise_for_status()
            return response, received
        except httpx.HTTPError as exc:
            if isinstance(
                exc, httpx.HTTPStatusError
            ) and exc.response.status_code not in {408, 429, 500, 502, 503, 504}:
                raise
            if attempt == 5:
                raise
            delay = 2**attempt
            if isinstance(exc, httpx.HTTPStatusError):
                retry = exc.response.headers.get("retry-after", "")
                if retry.isdigit():
                    delay = max(delay, int(retry))
            await asyncio.sleep(delay)
    raise RuntimeError("Failed to read public data")


def write_quotes(path: Path, minutes, quarantine: Path | None = None):
    """Normalize one non-overlapping UTC block. Zero-size sides are absent quotes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    seen = set()
    with NamedTemporaryFile(dir=path.parent, suffix=".txt", delete=False) as stream:
        temp = Path(stream.name)
    try:
        with temp.open("wb") as stream:
            for stamp, receipt, raw in minutes:
                if stamp in seen or stamp % 60 or receipt <= 0:
                    raise ValueError("Invalid or duplicate option minute")
                seen.add(stamp)
                prefix = f"{stamp} {receipt} ".encode()
                rows = [
                    line
                    for line in raw.splitlines()
                    if line.startswith((b"BTC_USDT-", b"ETH_USDT-"))
                ]
                if not rows:
                    raise ValueError(f"No BTC or ETH contracts at {stamp}")
                # Gate sometimes repeats the identical line at expiry rolls.
                # Different observations for one key need separate handling.
                data = b"\n".join(prefix + line for line in dict.fromkeys(rows))
                if re.search(rb"\.[0-9]{9}[0-9]*[1-9]|[0-9][eE]", data):
                    raise ValueError(f"Unexpected option precision at {stamp}")
                stream.write(data + b"\n")
        types = {
            "t": "BIGINT",
            "receipt_ns": "BIGINT",
            "contract": "VARCHAR",
            **dict.fromkeys(COLUMNS.split(","), VALUE),
        }
        with duckdb.connect(config={"threads": 2, "memory_limit": "1200MB"}) as db:
            db.execute(
                f"""CREATE TEMP TABLE quotes AS SELECT * FROM read_csv(?,delim=' ',
                        header=false,auto_detect=false,columns={types})""",
                [str(temp)],
            )
            invalid = db.execute(
                """SELECT t,contract FROM quotes
                 WHERE NOT regexp_full_match(contract,?) OR mark<0 OR mark_iv<0 OR bid<0 OR ask<0
                 OR abs(delta)>1 OR mark IS NULL OR delta IS NULL OR mark_iv IS NULL
                 OR bid_size IS NULL OR ask_size IS NULL LIMIT 1""",
                [IDENTITY],
            ).fetchone()
            if invalid:
                raise ValueError(f"Invalid archived option {invalid}")
            duplicate = db.execute(
                """SELECT t,contract FROM quotes GROUP BY ALL HAVING count(*)>1 LIMIT 1"""
            ).fetchone()
            if duplicate:
                if quarantine is None:
                    raise ValueError(f"Duplicate option quote {duplicate}")
                # No intra-minute clock exists in a slice. Neither position
                # within the file nor the tighter quote establishes priority.
                db.execute("""CREATE TEMP TABLE conflicts AS SELECT * FROM quotes
                              QUALIFY count(*) OVER (PARTITION BY contract,t)>1""")
                evidence = "SELECT * FROM conflicts"
                if quarantine.exists():
                    evidence = f"""SELECT * FROM read_parquet({sql_path(quarantine)})
                       UNION ALL SELECT * FROM conflicts ANTI JOIN
                       read_parquet({sql_path(quarantine)}) USING(contract,t)"""
                publish(db, quarantine, evidence)
                db.execute("""DELETE FROM quotes USING conflicts
                           WHERE quotes.t=conflicts.t AND quotes.contract=conflicts.contract""")
            query = """SELECT contract,t,receipt_ns,mark,mark_iv,
                   if(bid_size=0 OR bid=0,NULL,bid) AS bid,if(bid=0 OR bid_size=0,NULL,abs(bid_size)) AS bid_size,
                   if(ask_size=0 OR ask=0,NULL,ask) AS ask,if(ask=0 OR ask_size=0,NULL,abs(ask_size)) AS ask_size,
                   bid_iv,ask_iv,delta,gamma,theta,vega FROM quotes"""
            if path.exists():
                # Keep the original receipt clock on a retry of a partial block.
                query = f"""SELECT * FROM read_parquet({sql_path(path)})
                            UNION ALL SELECT * FROM ({query}) ANTI JOIN
                            read_parquet({sql_path(path)}) USING(contract,t)"""
            return publish(db, path, query + " ORDER BY contract,t")
    finally:
        temp.unlink(missing_ok=True)


async def minute_keys(client, first, end):
    """Enumerate the exchange's actual files, including missing publication intervals."""
    prefix = f"options_ticker/{datetime.fromtimestamp(first, UTC):%Y%m}/slice_options_ticker_"
    params = {
        "list-type": "2",
        "prefix": prefix,
        "start-after": prefix + str(first - 1),
    }
    while True:
        response, _ = await request(client, BUCKET, params)
        doc = ElementTree.fromstring(response.content)
        for item in doc.findall("{*}Contents"):
            name = item.findtext("{*}Key")
            if not name.startswith(prefix) or not name.removeprefix(prefix).isdigit():
                raise ValueError(f"Unexpected archive key {name!r}")
            stamp = int(name.removeprefix(prefix))
            if stamp >= end:
                return
            if stamp < first or stamp % 60:
                raise ValueError(f"Invalid snapshot time {stamp}")
            # The exchange sometimes lists a zero-byte object during an
            # outage. Leave the minute missing and recheck it on a later run.
            if item.findtext("{*}Size") == "0":
                print("empty archive", stamp, flush=True)
                continue
            yield stamp, name, item.findtext("{*}ETag").strip('"')
        token = doc.findtext("{*}NextContinuationToken")
        if not token:
            return
        params.pop("start-after", None)
        params["continuation-token"] = token


def _other_options_only(raw: bytes) -> bool:
    """Recognize a valid slice containing only out-of-universe contracts."""
    if not raw or re.search(rb"^(?:BTC|ETH)_USDT-", raw, re.MULTILINE):
        return False
    return all(
        len(line.split()) == 13
        and re.match(rb"^[A-Z0-9]+_USDT-\d{8}-\d+(?:\.\d+)?-[CP] ", line)
        for line in raw.splitlines()
    )


async def quote_archive(args):
    base = args.root / "tables" / "option_quotes"
    start = max(ARCHIVE_START, args.start)
    if start >= args.end:
        return
    sem = asyncio.Semaphore(args.workers)
    clock = time.monotonic()
    # Use a persistent HTTP/2 connection to the CDN. Opening a socket per
    # minute can exhaust a connection pool before an archive day completes.
    limits = httpx.Limits(
        max_connections=3, max_keepalive_connections=3, keepalive_expiry=60
    )
    async with httpx.AsyncClient(
        http2=True, limits=limits, timeout=httpx.Timeout(30, connect=10)
    ) as client:

        async def fetch(key):
            stamp, name, tag = key
            async with sem:
                r, received = await request(client, DOWNLOAD + name)
                if (
                    re.fullmatch("[0-9a-f]{32}", tag)
                    and hashlib.md5(r.content, usedforsecurity=False).hexdigest() != tag
                ):
                    raise ValueError(f"Checksum mismatch for {name}")
                return stamp, received, r.content

        blocks = defaultdict(list)
        total = 0
        for month, left, right in reversed(list(months(start, args.end))):
            folder = base / month
            begin, stop = max(start, left), min(args.end, right)
            async for key in minute_keys(client, begin, stop):
                blocks[key[0] // BLOCK * BLOCK].append(key)
            for stamp in reversed(range(begin // BLOCK * BLOCK, stop, BLOCK)):
                if shutil.disk_usage(args.root).free < args.reserve_gib * 1024**3:
                    raise OSError("Disk reserve reached")
                path = folder / f"{stamp}.parquet"
                keys = blocks.pop(stamp, [])
                if not keys:
                    print("no files", stamp, flush=True)
                    continue
                if path.exists():
                    with duckdb.connect() as db:
                        existing = {
                            t
                            for (t,) in db.execute(
                                "SELECT DISTINCT t FROM read_parquet(?)", [str(path)]
                            ).fetchall()
                        }
                    keys = [key for key in keys if key[0] not in existing]
                    if not keys:
                        continue
                results = await asyncio.gather(
                    *(fetch(k) for k in keys), return_exceptions=True
                )
                minutes = []
                other = 0
                for key, result in zip(keys, results, strict=True):
                    if isinstance(result, httpx.HTTPError):
                        print("unavailable", key[0], type(result).__name__, flush=True)
                    elif isinstance(result, BaseException):
                        raise result
                    elif _other_options_only(result[2]):
                        print("other underlyings only", key[0], flush=True)
                        other += 1
                    else:
                        minutes.append(result)
                if other == len(keys):
                    continue
                if not minutes:
                    raise RuntimeError("Gate returned no readable minute files")
                quarantine = base.parent / "option_conflicts" / month / path.name
                count = await asyncio.to_thread(write_quotes, path, minutes, quarantine)
                total += len(minutes)
                print(
                    round(time.monotonic() - clock),
                    month,
                    stamp,
                    "rows",
                    count,
                    "minutes",
                    len(minutes),
                    "total",
                    total,
                    flush=True,
                )
                del minutes
                del results


def check_contract(name, asset):
    match = re.fullmatch(IDENTITY, name)
    if not match or match[1] != asset or Decimal(match[3]) <= 0:
        raise ValueError(f"Unexpected contract {name!r}")
    return match


async def records(client, kind, asset, start, end):
    """Bisect any saturated page, including settlements sharing an expiry second."""
    response, received = await request(
        client,
        API + kind,
        {"underlying": asset, "from": start, "to": end, "limit": 1000},
    )
    rows = json.loads(response.content, parse_float=Decimal)
    if not isinstance(rows, list):
        raise TypeError("Missing Gate option history")
    if len(rows) >= 1000:
        if start + 1 == end:
            raise ValueError(
                f"Overlapping option events exceed one API page at {start}"
            )
        middle = (start + end) // 2
        for left, right in ((start, middle), (middle, end)):
            async for record in records(client, kind, asset, left, right):
                yield record
        return
    for row in rows:
        t = int(row["time" if kind == "settlements" else "create_time"])
        if start <= t < end:
            check_contract(row["contract"], asset)
            yield row, t, received


def trade_minutes(records):
    trades = {}
    minutes = {}
    for row, event, receipt in records:
        name = row["contract"]
        key = name, int(row["id"])
        price = Decimal(str(row["price"]))
        size = int(row["size"])
        if not size or size != row["size"] or price <= 0 or not price.is_finite():
            raise ValueError(f"Invalid trade {key}")
        value = (event, price, size)
        if key in trades:
            if trades[key] != value:
                raise ValueError(f"Conflicting option trade {key}")
            continue
        trades[key] = value
        slot = (name, event // 60 * 60)
        volume, count, stamp, received = minutes.get(slot, (0, 0, 0, 0))
        minutes[slot] = (
            volume + abs(size),
            count + 1,
            max(stamp, event * NS),
            max(received, receipt),
        )
    return [(*key, *value) for key, value in sorted(minutes.items())]


def settlements(records):
    settled = {}
    for row, t, received in records:
        name = row["contract"]
        strike = Decimal(str(row["strike_price"]))
        price = Decimal(str(row["settle_price"]))
        if strike != Decimal(name.split("-")[2]) or not price.is_finite() or price <= 0:
            raise ValueError(f"Unexpected settlement for {name}")
        key = (name, t)
        if key in settled and settled[key][1] != price:
            raise ValueError(f"Conflicting settlement for {name}")
        settled[key] = (t, price, t * NS, received)
    return [(key[0], *value) for key, value in sorted(settled.items())]


DEFINITIONS = {
    "option_contract_history": "contract VARCHAR,listed BIGINT,expiry BIGINT,terms JSON,event_ns BIGINT,receipt_ns BIGINT",
    "option_interest": "contract VARCHAR,t BIGINT,open_interest BIGINT,event_ns BIGINT,receipt_ns BIGINT",
    "option_settlements": "contract VARCHAR,expiry BIGINT,settle_price DECIMAL(38,18),event_ns BIGINT,receipt_ns BIGINT",
    "option_trading": "contract VARCHAR,t BIGINT,volume BIGINT,trade_count BIGINT,event_ns BIGINT,receipt_ns BIGINT",
    "option_windows": "underlying VARCHAR,start_t BIGINT,end_t BIGINT",
}


def save_rows(path, table, rows):
    """Use typed CSV staging and a single atomic Parquet publish for each batch."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, suffix=".csv", delete=False) as stream:
        temp = Path(stream.name)
    try:
        with temp.open("w", encoding="utf-8", newline="") as out:
            csv.writer(out).writerows(rows)
        with duckdb.connect(config={"threads": 2}) as db:
            db.execute(f"CREATE TEMP TABLE batch({DEFINITIONS[table]})")
            if temp.stat().st_size:
                db.execute(f"COPY batch FROM {sql_path(temp)} (HEADER false)")
            data = "SELECT * FROM batch"
            if path.exists():
                keys = {
                    "option_settlements": "contract,event_ns",
                    "option_trading": "contract,t",
                    "option_interest": "contract,t",
                    "option_windows": "underlying,start_t",
                    "option_contract_history": "contract,event_ns",
                }
                columns = keys[table]
                if table == "option_windows":
                    data = f"SELECT underlying,start_t,max(end_t) AS end_t FROM (FROM read_parquet({sql_path(path)}) UNION ALL FROM batch) GROUP BY ALL"
                else:
                    data += f" UNION ALL SELECT * FROM read_parquet({sql_path(path)}) ANTI JOIN batch USING({columns})"
            publish(db, path, data)
    finally:
        temp.unlink(missing_ok=True)


DYNAMIC = {
    "mark_price",
    "mark_price_up",
    "mark_price_down",
    "last_price",
    "bid1_price",
    "ask1_price",
    "bid1_size",
    "ask1_size",
    "trade_id",
    "orderbook_id",
    "trade_size",
    "position_size",
    "underlying_price",
}


async def live_metadata(client, root):
    """Record observed changes to listed contract terms and dated open interest."""
    table = "option_contract_history"
    path = root / "tables" / table / "terms.parquet"
    old = {}
    if path.exists():
        with duckdb.connect() as db:
            old = dict(
                db.execute(
                    "SELECT contract,arg_max(terms,event_ns) FROM read_parquet(?) GROUP BY contract",
                    [str(path)],
                ).fetchall()
            )
    terms = []
    interest = []
    for asset in ASSETS:
        response, receipt = await request(
            client, API + "contracts", {"underlying": asset}
        )
        event = int(response.headers["x-out-time"]) * 1000
        items = json.loads(response.content, parse_float=Decimal)
        if not items or len({row["name"] for row in items}) != len(items):
            raise ValueError("Empty or duplicate option listing")
        for item in items:
            name = item["name"]
            parsed = check_contract(name, asset)
            if (
                item["underlying"] != asset
                or (parsed[4] == "C") != item["is_call"]
                or Decimal(parsed[3]) != Decimal(item["strike_price"])
                or datetime.fromtimestamp(item["expiration_time"], UTC).strftime(
                    "%Y%m%d"
                )
                != parsed[2]
            ):
                raise ValueError(f"Inconsistent contract terms for {name}")
            encoded = json.dumps(
                {k: v for k, v in item.items() if k not in DYNAMIC},
                sort_keys=True,
                default=str,
            )
            if old.get(name) != encoded:
                terms.append(
                    (
                        name,
                        item["create_time"],
                        item["expiration_time"],
                        encoded,
                        event,
                        receipt,
                    )
                )
            if item.get("position_size") is not None:
                interest.append(
                    (
                        name,
                        event // NS // 60 * 60,
                        item["position_size"],
                        event,
                        receipt,
                    )
                )
    if terms:
        save_rows(path, table, terms)
    day = datetime.fromtimestamp(event // NS, UTC).strftime("%Y-%m-%d")
    save_rows(
        root / "tables" / "option_interest" / f"{day}.parquet",
        "option_interest",
        interest,
    )
    print("changed terms", len(terms), "open interest", len(interest), flush=True)


async def history(args):
    tables = args.root / "tables"
    async with httpx.AsyncClient(timeout=httpx.Timeout(40, connect=15)) as client:
        if args.kind == "snapshot":
            for i in range(args.minutes):
                if i:
                    await asyncio.sleep(60 - time.time() % 60)
                await live_metadata(client, args.root)
            return
        await live_metadata(client, args.root)
        for kind, table in (
            ("settlements", "option_settlements"),
            ("trades", "option_trading"),
        ):
            for period, start, stop in reversed(list(months(args.start, args.end))):
                left, right = max(start, args.start), min(stop, args.end)
                windows = tables / "option_windows" / f"{period}.parquet"
                path = tables / table / f"{period}.parquet"
                if path.is_file() and windows.is_file():
                    with duckdb.connect() as db:
                        complete = db.execute(
                            "SELECT count(DISTINCT underlying) FROM read_parquet(?) WHERE start_t<=? AND end_t>=?",
                            [str(windows), left, right],
                        ).fetchone()[0]
                    if complete == len(ASSETS):
                        continue
                entries = []
                for asset in ASSETS:
                    entries.extend(
                        [row async for row in records(client, kind, asset, left, right)]
                    )
                rows = (
                    settlements(entries)
                    if kind == "settlements"
                    else trade_minutes(entries)
                )
                save_rows(path, table, rows)
                if kind == "trades":
                    save_rows(
                        windows,
                        "option_windows",
                        [(asset, left, right) for asset in ASSETS],
                    )
                print(period, table, len(rows), flush=True)


def register_options(db: duckdb.DuckDBPyConnection, root: Path) -> None:
    """Bind options independently of the active perpetual universe and its date filters."""
    db.execute("SET file_search_path = ?", [str(root.resolve())])
    tables = root / "tables"
    for name, definition in DEFINITIONS.items():
        folder = tables / name
        if any(folder.glob("*.parquet")):
            pattern = catalog_path(root, folder / "*.parquet")
            db.execute(f"CREATE VIEW {name} AS FROM read_parquet({pattern})")
        else:
            db.execute(f"CREATE TABLE {name}({definition})")
    conflicts = tables / "option_conflicts"
    if any(conflicts.glob("*/*.parquet")):
        pattern = catalog_path(root, conflicts / "*/*.parquet")
        db.execute(f"""CREATE VIEW option_quote_conflicts AS SELECT *,t*1000000000 AS event_ns
                  FROM read_parquet({pattern})""")
    folder = tables / "option_quotes"
    if any(folder.glob("*/*.parquet")):
        pattern = catalog_path(root, folder / "*/*.parquet")
        db.execute(f"""CREATE VIEW option_quotes AS SELECT *, t*1000000000 AS event_ns,
                     'archive_minute' AS clock_source FROM read_parquet({pattern})""")
    else:
        values = ",".join(f"{name} {VALUE}" for name in COLUMNS.split(","))
        db.execute(f"""CREATE TABLE option_quotes (contract VARCHAR,t BIGINT,receipt_ns BIGINT,
                      {values},event_ns BIGINT,clock_source VARCHAR)""")
    db.execute("""CREATE VIEW option_contracts AS
        WITH names AS (
            SELECT contract FROM option_contract_history UNION SELECT contract FROM option_settlements
            UNION SELECT DISTINCT contract FROM option_quotes UNION SELECT DISTINCT contract FROM option_trading
        ), identities AS (
            SELECT contract,epoch(strptime(split_part(contract,'-',2),'%Y%m%d'))::BIGINT
                +28800 AS scheduled_expiry FROM names
        ), expired AS (
            SELECT contract,min(expiry) AS expiry,
                   if(min(settle_price)=max(settle_price),min(settle_price),NULL) AS settle_price,
                   min(event_ns) AS event_ns, arg_min(receipt_ns,event_ns) AS receipt_ns,
                   count(*) AS settlement_events
            FROM option_settlements GROUP BY contract
        ), latest AS (
            SELECT * FROM option_contract_history QUALIFY row_number() OVER
            (PARTITION BY contract ORDER BY event_ns DESC)=1
        ) SELECT contract,split_part(contract,'-',1) AS underlying,
           split_part(contract,'-',3)::DECIMAL(28,10) AS strike,contains(contract,'-test-') AS is_test,
           if(ends_with(contract,'-C'),'Call','Put') AS option_type,
           coalesce(h.expiry,scheduled_expiry) AS expiry,
           CASE WHEN h.expiry IS NOT NULL THEN 'listing' WHEN s.expiry=scheduled_expiry THEN 'settlement'
                ELSE 'contract_name_08_utc' END AS expiry_source,
           h.listed,h.terms,h.event_ns AS terms_event_ns,h.receipt_ns AS terms_receipt_ns,
           s.settle_price,s.event_ns AS settlement_event_ns,s.receipt_ns AS settlement_receipt_ns,
           s.settlement_events
        FROM identities LEFT JOIN latest h USING(contract) LEFT JOIN expired s USING(contract)""")
    db.execute("""CREATE VIEW option_minutes AS
        WITH ordered AS (
            SELECT *,max(end_t) OVER(PARTITION BY underlying ORDER BY start_t
                 ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) AS prior_end FROM option_windows
        ), grouped AS (
            SELECT *,sum(if(start_t>prior_end,1,0)) OVER(PARTITION BY underlying ORDER BY start_t) AS segment
            FROM ordered
        ), spans AS (
            SELECT underlying,min(start_t) AS first_t,max(end_t) AS stop_t FROM grouped
            GROUP BY underlying,segment
        )
        SELECT q.*,i.open_interest,i.event_ns AS interest_event_ns,i.receipt_ns AS interest_receipt_ns,
            CASE WHEN v.volume IS NOT NULL THEN v.volume
                 WHEN w.first_t IS NOT NULL THEN 0 END AS volume,
            v.event_ns AS last_trade_ns,v.receipt_ns AS trade_receipt_ns,
            coalesce(q.bid>0 AND q.ask>q.bid AND q.bid_size>0 AND q.ask_size>0,false) AS two_sided
        FROM option_quotes q LEFT JOIN option_interest i USING(contract,t)
        LEFT JOIN option_trading v USING(contract,t)
        LEFT JOIN spans w ON w.underlying=split_part(q.contract,'-',1)
            AND q.t>=w.first_t AND q.t+60<=w.stop_t""")
    db.execute("""CREATE VIEW option_training_minutes AS
        SELECT q.contract,c.underlying,c.strike,c.expiry,c.expiry_source,c.option_type,
               q.t,q.event_ns,q.receipt_ns,q.bid,q.bid_size,q.ask,q.ask_size,q.mark_iv,q.delta,
               q.gamma,q.vega,q.theta,q.mark,q.open_interest,q.interest_event_ns,
               q.interest_receipt_ns,q.volume,q.last_trade_ns,q.trade_receipt_ns
        FROM option_minutes q JOIN option_contracts c USING(contract)
        WHERE NOT c.is_test AND c.strike>0 AND q.t<c.expiry
          AND (c.listed IS NULL OR q.t>=c.listed)
          AND q.two_sided AND q.mark_iv>0 AND abs(q.delta)<=1
          AND q.event_ns>0 AND q.receipt_ns>=q.event_ns""")
    db.execute("""CREATE MACRO option_quote_gaps(begin_t,stop_t) AS TABLE
        WITH assets(underlying) AS (VALUES ('BTC_USDT'),('ETH_USDT')),
        observed AS (
            SELECT DISTINCT split_part(contract,'-',1) AS underlying,t FROM option_quotes
            WHERE t>=begin_t AND t<stop_t AND NOT contains(contract,'-test-')
            UNION ALL SELECT underlying,begin_t::BIGINT-60 FROM assets
            UNION ALL SELECT underlying,stop_t::BIGINT FROM assets
        ), spans AS (
            SELECT underlying,lag(t) OVER (PARTITION BY underlying ORDER BY t)+60 AS start_t,
                t AS end_t FROM observed
        )
        SELECT underlying,start_t,end_t,(end_t-start_t)//60 AS missing_minutes
        FROM spans WHERE start_t<end_t ORDER BY underlying,start_t""")
    # A strike can disappear from a slice while the rest of its chain is present.
    # First and last quotes bound observed coverage, not the listing lifetime.
    db.execute("""CREATE VIEW option_contract_coverage AS
        WITH seen AS (
            SELECT contract,min(t) AS first_t,max(t)+60 AS end_t,
                   arg_min(receipt_ns,t) AS first_receipt_ns,count(*) AS minutes,
                   countif(bid>0 AND ask>bid AND bid_size>0 AND ask_size>0) AS two_sided
            FROM option_quotes GROUP BY contract
        )
        SELECT c.contract,c.underlying,c.strike,c.option_type,c.expiry,c.expiry_source,
               c.listed,c.terms_event_ns,c.terms_receipt_ns,
               s.first_t,s.first_receipt_ns,s.end_t,coalesce(s.minutes,0) AS minutes,
               coalesce(s.two_sided,0) AS two_sided,
               (s.end_t-s.first_t)//60-s.minutes AS missing_inside
        FROM option_contracts c LEFT JOIN seen s USING(contract) WHERE NOT c.is_test""")
    db.execute("""CREATE VIEW option_coverage AS
        SELECT split_part(contract,'-',1) AS underlying,t//86400*86400 AS day_t,
               min(t) AS first_t,max(t)+60 AS end_t,count(DISTINCT t) AS minutes,
               count(DISTINCT contract) AS contracts,count(*) AS observations,
               countif(two_sided) AS two_sided,count(mark_iv) AS iv_rows,count(delta) AS delta_rows,
               count(gamma) AS gamma_rows,count(vega) AS vega_rows,count(theta) AS theta_rows,
               count(mark) AS mark_rows,count(open_interest) AS interest_rows,count(volume) AS volume_rows,
               countif(receipt_ns IS NULL OR event_ns IS NULL OR receipt_ns<event_ns) AS bad_clocks,
               countif(bid IS NULL OR bid_size IS NULL) AS missing_bid,
               countif(ask IS NULL OR ask_size IS NULL) AS missing_ask,
               countif(bid>=ask) AS crossed_or_locked
        FROM option_minutes GROUP BY ALL""")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind", choices=("history", "snapshot", "quotes"))
    parser.add_argument("--start", type=int, default=START)
    parser.add_argument("--end", type=int, default=int(time.time()) // 60 * 60)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--workers", type=int, default=24)
    parser.add_argument(
        "--minutes",
        type=int,
        default=1,
        help="Number of once-per-minute live snapshots",
    )
    parser.add_argument("--reserve-gib", type=int, default=40)
    args = parser.parse_args()
    if (
        args.start >= args.end
        or args.end > time.time()
        or args.start % 60
        or args.end % 60
        or args.workers < 1
        or args.minutes < 1
        or (args.kind != "snapshot" and args.minutes != 1)
        or args.reserve_gib < 0
    ):
        parser.error("Use complete UTC minutes in the past and positive concurrency")
    args.root.mkdir(parents=True, exist_ok=True)
    asyncio.run(quote_archive(args) if args.kind == "quotes" else history(args))


if __name__ == "__main__":
    main()
