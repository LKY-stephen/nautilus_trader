"""Validate archived exchange supplements and bind them to a new research catalogue."""

import csv
import hashlib
import io
import json
import re
import zipfile
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .archives import STEP
from .normalize import PRICE, sql_path


def _checked_file(path: Path, digest: str) -> bytes:
    if not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("Invalid SHA-256 digest")
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError(f"Checksum mismatch for {path}")
    return data


def _close_time(value: str) -> int:
    dt = datetime.fromisoformat(value)
    if dt.utcoffset() != timedelta(0) or dt.microsecond or dt.timestamp() % STEP:
        raise ValueError(f"Invalid UTC closing boundary {value}")
    return int(dt.timestamp())


def _bars(rows, first: int, end: int, seconds: int):
    bars = {}
    for row in rows:
        ms, last_ms = int(row[0]), int(row[6])
        if ms % (seconds * 1000) or last_ms + 1 != ms + seconds * 1000:
            raise ValueError(f"Invalid Binance bar boundary {ms}")
        t = (last_ms + 1) // 1000
        if t < first or t >= end or t % STEP:
            continue
        o, h, low, c = (Decimal(value) for value in row[1:5])
        if not all(
            v.is_finite() and v.as_tuple().exponent >= -18 for v in (o, h, low, c)
        ):
            raise ValueError(f"Invalid index precision at {t}")
        if not 0 < low <= min(o, c) <= max(o, c) <= h or int(row[8]) < 0:
            raise ValueError(f"Invalid index price or count at {t}")
        if t in bars:
            raise ValueError(f"Duplicate Binance index bar at {t}")
        bars[t] = (o, h, low, c, int(row[8]))
    if sorted(bars) != list(range(first, end, STEP)):
        raise ValueError(f"Incomplete index window from {first} to {end}")
    return bars


def _rest(data: bytes, url: str, symbol: str, first: int, end: int, minutes: int):
    source = urlsplit(url)
    query = parse_qs(source.query)
    if (
        source.scheme != "https"
        or source.netloc != "fapi.binance.com"
        or source.path != "/fapi/v1/indexPriceKlines"
        or query.get("pair") != [symbol]
        or query.get("interval") != [f"{minutes}m"]
        or int(query["startTime"][0]) > (first - STEP) * 1000
        or int(query["endTime"][0]) < (end - STEP) * 1000 - 1
    ):
        raise ValueError(f"Unexpected Binance index source {url}")
    return _bars(json.loads(data, parse_float=Decimal), first, end, minutes * 60)


def _index_rows(directory: Path):
    """Require matching REST and archived bars, or a matching one-minute close."""
    raw = directory / "raw"
    with (directory / "manifest.csv").open(encoding="utf-8", newline="") as stream:
        for record in csv.DictReader(stream):
            symbol = record["symbol"]
            first = _close_time(record["first_close_utc"])
            end = _close_time(record["exclusive_end_close_utc"])
            if end <= first or end - first != int(record["bars"]) * STEP:
                raise ValueError(f"Invalid window for {symbol}")
            url = record["five_minute_url"]
            digest = record["response_sha256"]
            primary = _rest(
                _checked_file(raw / digest, digest), url, symbol, first, end, 5
            )
            check_url = record["cross_check_url"]
            check_hash = record["cross_check_sha256"]
            data = _checked_file(raw / check_hash, check_hash)
            if check_url.endswith(".zip"):
                prefix = "https://data.binance.vision/data/futures/um/monthly/indexPriceKlines"
                month = datetime.fromtimestamp(first - STEP, UTC).strftime("%Y-%m")
                if check_url != f"{prefix}/{symbol}/5m/{symbol}-5m-{month}.zip":
                    raise ValueError(f"Unexpected index archive {check_url}")
                checksum = (raw / f"{check_hash}.CHECKSUM").read_text().split()
                if checksum != [check_hash, Path(urlsplit(check_url).path).name]:
                    raise ValueError("Invalid Binance ZIP checksum")
                with zipfile.ZipFile(io.BytesIO(data)) as archive:
                    (member,) = archive.namelist()
                    with archive.open(member) as source:
                        rows = csv.reader(io.TextIOWrapper(source, encoding="utf-8"))
                        reference = _bars(
                            (r for r in rows if r[0] != "open_time"), first, end, STEP
                        )
                if reference != primary:
                    raise ValueError(f"Conflicting archived index bars for {symbol}")
            else:
                reference = _rest(data, check_url, symbol, first, end, 1)
                if any(bar[3] != reference[t][3] for t, bar in primary.items()):
                    raise ValueError(
                        f"Conflicting one-minute index closes for {symbol}"
                    )
            for t, (_, _, _, close, reported_count) in primary.items():
                yield (
                    "binance",
                    symbol,
                    t,
                    close,
                    (t - STEP) * 1000,
                    t * 1000 - 1,
                    reported_count,
                    url,
                    digest,
                    check_url,
                    check_hash,
                    date.fromisoformat(record["checked_utc_date"]),
                )


def _register_indices(db, directory: Path, start: int, end: int):
    db.execute(f"""CREATE TABLE index_observations(
        venue VARCHAR, symbol VARCHAR, t BIGINT, index_price {PRICE} NOT NULL,
        open_ms BIGINT, close_ms BIGINT, reported_count BIGINT,
        source_url VARCHAR, sha256 VARCHAR, cross_check_url VARCHAR,
        cross_check_sha256 VARCHAR, checked_utc_date DATE,
        PRIMARY KEY (venue,symbol,t))""")
    rows = list(_index_rows(directory))
    if not rows:
        raise ValueError("Empty index supplement")
    db.executemany(
        "INSERT INTO index_observations VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows
    )

    # A refreshed catalogue can have a different window or a relisted symbol
    db.execute(
        """
        DELETE FROM index_observations i WHERE t NOT BETWEEN ? AND ? OR NOT EXISTS (
            SELECT 1 FROM contracts c WHERE c.venue=i.venue AND c.symbol=i.symbol
            AND c.launch*1000<=i.open_ms)""",
        [start, end],
    )
    db.execute("ALTER VIEW marks RENAME TO raw_marks")
    for symbol, first, last in db.execute("""
        SELECT symbol,min(t),max(t) FROM index_observations GROUP BY symbol""").fetchall():
        conflict = db.execute(
            """
            SELECT t FROM raw_marks m JOIN index_observations i USING (venue,symbol,t)
            WHERE m.venue='binance' AND m.symbol=? AND m.t BETWEEN ? AND ?
            AND m.index_price<>i.index_price LIMIT 1""",
            [symbol, first, last],
        ).fetchone()
        if conflict:
            raise ValueError(f"Conflicting index price for {symbol} at {conflict[0]}")

    # Keep mark provenance and every published index, including on future rebuilds
    db.execute("""CREATE VIEW marks AS
        SELECT m.* REPLACE (coalesce(m.index_price,i.index_price) AS index_price)
        FROM raw_marks m LEFT JOIN index_observations i USING (venue,symbol,t)""")
    db.execute("""CREATE VIEW index_only AS
        SELECT i.* FROM index_observations i ANTI JOIN raw_marks USING (venue,symbol,t)""")


def register_backfills(db, root: Path, start: int, end: int) -> None:
    """Load immutable evidence separately from the exchange partitions and option chains."""
    sources = root / "sources" / "backfill"
    indices = sources / "binance_index"
    if indices.is_dir():
        _register_indices(db, indices, start, end)
    underlying = sources / "option_underlying"
    if underlying.is_dir():
        path = underlying / "option_underlying.parquet"
        _checked_file(path, path.with_suffix(".sha256").read_text().strip())
        db.execute(
            f"CREATE TABLE option_underlying AS FROM read_parquet({sql_path(path)})"
        )
        db.execute("ALTER TABLE option_underlying ADD PRIMARY KEY (underlying,t)")
        if db.execute("""SELECT 1 FROM option_underlying
            WHERE t%60<>0 OR close_t<>t+60 OR received_ns<close_t::BIGINT*1000000000
            OR low<=0 OR low>least(open,close) OR high<greatest(open,close)
            OR open IS NULL OR high IS NULL OR low IS NULL OR close IS NULL
            OR close_t IS NULL OR received_ns IS NULL OR source_url IS NULL
            OR sha256 IS NULL OR NOT regexp_full_match(sha256, '[0-9a-f]{64}') LIMIT 1""").fetchone():
            raise ValueError("Invalid Gate option underlying bar")
